"""The host machine image: baked into the user's account from Canonical's Ubuntu, then validated.

A bake leases a host from Canonical's current Ubuntu LTS image, installs Docker with its compose
and buildx plugins, configures the daemon (with userns-remap: `HOST_IMAGE_FEATURES`) and sshd,
then removes everything specific to that host before `CreateImage`: the bake's authorized key, the
SSH host keys, cloud-init's record of having run, the machine ID and Docker's engine ID. A fresh
lease from the new image then has to accept its own key, refuse the bake key, present the host
key generated for it, and run Docker with userns-remap.

An image is a draft until that validation passes, and only then published; nothing uses a draft
but its own bake's validation. Whether an image is published is decided by its bake's image
record, written before the image is requested; the janitor module documents the record's states
and the cleanup they drive, which this module runs too. Each bake has its own ID, carried in its
image's name, tags and record, so concurrent bakes never mistake each other's images. A bake
that fails or is cancelled decides to reclaim its draft (unless publication already won) and
runs cleanup passes; the janitor finishes whatever they leave, and reclaims any draft whose
bake died, once the draft expires.

Published images carry the digest of what went into them, so baking the same inputs twice
returns the existing image.
"""

import hashlib
import logging
import shutil
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio

from behaviors.rollouts.agents.containers.remote import SshTarget
from behaviors.rollouts.agents.ec2 import aws, names
from behaviors.rollouts.agents.ec2.bootstrap import SSH_USER, HostProfile
from behaviors.rollouts.agents.ec2.lease import (
    HostConfig,
    LeaseError,
    LeaseOwner,
    StackInfo,
    check_installation,
    lease_host_as_installer,
    outcome_uncertain,
    ssh_run,
)
from behaviors.rollouts.agents.ec2.records import ImageRecords, image_cleanup

if TYPE_CHECKING:
    import boto3
    from mypy_boto3_ec2 import EC2Client
    from mypy_boto3_ssm import SSMClient

logger = logging.getLogger(__name__)

TAG_IMAGE_ROLE = "behaviors:image-role"
TAG_BAKE_INPUTS = "behaviors:bake-inputs"
# Long enough to create and validate an image; after it, the janitor removes an unpublished one.
_DRAFT_LIFETIME = timedelta(hours=4)
_BAKE_LEASE_S = 3600.0
_VALIDATION_LEASE_S = 1800.0
# How many times, and how often, to look for an image whose `CreateImage` reply was lost.
_LOOKUPS = 6
_RETRY_S = 10.0
_CANONICAL_UBUNTU = (
    "/aws/service/canonical/ubuntu/server/24.04/stable/current/{arch}/hvm/ebs-gp3/ami-id"
)
_ARCHITECTURES = {"x86_64": "amd64", "arm64": "arm64"}
HOST_IMAGE_FEATURES = frozenset({"userns-remap"})
"""What every host image this code leases has, recorded on its image record. Containers run
under a remapped user namespace (`"userns-remap": "default"`), so root in a container is an
unprivileged user on the host; the daemon then uses Docker's classic image store, whose image
IDs are config digests (which `provider.EcrImages` checks). Images without a feature are never
chosen."""

# Docker's own address pools must not overlap the stack's VPCs (10.42/16, 10.43/16).
_INSTALL = f"""
set -euxo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y ca-certificates curl
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
chmod a+r /etc/apt/keyrings/docker.asc
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] \\
https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo $VERSION_CODENAME) stable" \\
  > /etc/apt/sources.list.d/docker.list
apt-get update
apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
cat > /etc/docker/daemon.json <<'JSON'
{{
  "no-new-privileges": true,
  "userns-remap": "default",
  "log-driver": "json-file",
  "log-opts": {{"max-size": "50m", "max-file": "3"}},
  "default-address-pools": [{{"base": "10.200.0.0/14", "size": 24}}]
}}
JSON
systemctl restart docker
usermod -aG docker {SSH_USER}
cat > /etc/ssh/sshd_config.d/50-behaviors.conf <<'SSHD'
PasswordAuthentication no
MaxStartups 100:30:200
AllowTcpForwarding local
AllowStreamLocalForwarding local
SSHD
"""

# Everything specific to the bake host, removed so every instance of the image is its own.
_FINALIZE = f"""
set -eux
systemctl stop docker.socket docker containerd
rm -f /var/lib/docker/engine-id
rm -f /etc/ssh/ssh_host_*
rm -f /home/{SSH_USER}/.ssh/authorized_keys /root/.ssh/authorized_keys
cloud-init clean --logs --seed
truncate -s 0 /etc/machine-id
rm -f /var/lib/dbus/machine-id
rm -rf /tmp/* /var/tmp/*
rm -f /root/.bash_history /home/{SSH_USER}/.bash_history
sync
"""


@dataclass(frozen=True)
class BakeResult:
    image_id: str
    reused: bool


def bake_inputs(base_image: str) -> str:
    """Identifies what an image is built from: the base image and both scripts."""
    digest = hashlib.sha256()
    for part in (base_image, _INSTALL, _FINALIZE):
        digest.update(part.encode())
        digest.update(b"\0")
    return digest.hexdigest()


async def _architecture(ec2: "EC2Client", instance_type: str) -> str:
    found = await aws.call(ec2.describe_instance_types, InstanceTypes=[instance_type])
    for described in found.get("InstanceTypes", []):
        for architecture in described.get("ProcessorInfo", {}).get("SupportedArchitectures", []):
            if architecture in _ARCHITECTURES:
                return architecture
    raise LeaseError(f"{instance_type} supports none of {sorted(_ARCHITECTURES)}")


async def latest_host_image(
    session: "boto3.Session", stack: StackInfo, instance_type: str
) -> str | None:
    """The newest published host image for `instance_type`'s architecture that has every one of
    `HOST_IMAGE_FEATURES`."""
    ec2: EC2Client = aws.client(session, "ec2")
    architecture = await _architecture(ec2, instance_type)
    for record in await _records(session, stack).published():
        if record.architecture == architecture and HOST_IMAGE_FEATURES <= record.features:
            return record.image_id
    return None


def _records(session: "boto3.Session", stack: StackInfo) -> ImageRecords:
    return ImageRecords(aws.client(session, "s3"), image_cleanup(stack))


@dataclass
class _Bake:
    """What one bake has asked for, which its cleanup undoes."""

    bake_id: str
    record_requested: bool = False
    image_id: str = ""  # "" until `CreateImage` answers (or if its reply is lost)


async def bake_host_image(
    session: "boto3.Session",
    stack: StackInfo,
    *,
    instance_type: str = "m7i.large",
    report: Callable[[str], None],
) -> BakeResult:
    """Bake (or find) the host image for `instance_type`'s architecture. Run as the installer:
    creating images is not something drivers may do."""
    # Checked here as well as by the leases: a bake needs a janitor that can reclaim its draft.
    await check_installation(
        session, stack, HostProfile.BAKE, minimum_version=names.IMAGE_LIFECYCLE_VERSION
    )
    ec2: EC2Client = aws.client(session, "ec2")
    ssm: SSMClient = aws.client(session, "ssm")
    records = _records(session, stack)
    architecture = await _architecture(ec2, instance_type)
    parameter = _CANONICAL_UBUNTU.format(arch=_ARCHITECTURES[architecture])
    base = (await aws.call(ssm.get_parameter, Name=parameter))["Parameter"].get("Value", "")
    inputs = bake_inputs(base)
    for record in await records.published():
        if (
            record.inputs == inputs
            and record.architecture == architecture
            and HOST_IMAGE_FEATURES <= record.features
        ):
            report(f"a published image with these inputs exists: {record.image_id}")
            return BakeResult(record.image_id, reused=True)

    bake = _Bake(uuid.uuid4().hex)
    name = f"behaviors-host-{inputs[:12]}-{bake.bake_id[:12]}"
    owner = LeaseOwner()
    bake_key_directory = Path(tempfile.mkdtemp(prefix="bake-key-"))

    async def reclaim_draft() -> None:
        """Decide to reclaim (unless publication won), then run cleanup passes while something
        is still being created; whatever is left, the janitor carries on from the record."""
        if not bake.record_requested:
            return
        await records.reclaim(bake.bake_id)
        while True:
            result = await records.cleanup_pass(ec2, bake.bake_id)
            if result.failures:
                raise LeaseError("; ".join(result.failures))
            if result.state != names.IMAGE_RECLAIMING or not result.blocked:
                return
            await anyio.sleep(_RETRY_S)  # the cleanup step's deadline bounds this

    owner.add(f"bake {bake.bake_id}'s draft image", reclaim_draft)
    try:
        report(f"baking from {base} on a {instance_type} (bake {bake.bake_id})")
        expires_at = datetime.now(UTC) + _DRAFT_LIFETIME
        bake.record_requested = True
        await records.create(
            bake.bake_id,
            architecture=architecture,
            inputs=inputs,
            expires_at=expires_at,
            features=HOST_IMAGE_FEATURES,
        )
        # No driver watch: the bake's host is from Canonical's image, not ours, and is imaged
        # as it stands; its deadline bounds it.
        config = HostConfig(
            HostProfile.BAKE,
            instance_type,
            base,
            deadline_s=_BAKE_LEASE_S,
            owner="bake",
            driver_timeout_s=None,
        )
        async with lease_host_as_installer(session, stack, config) as host:
            shutil.copy(host.keys.client_key, bake_key_directory / "id_ed25519")
            await _run_script(host.ssh, _INSTALL, "install")
            await _run_script(host.ssh, _FINALIZE, "finalize")
            report(f"creating draft image {name}")
            tags = _image_tags(stack, base, inputs, name, bake.bake_id)
            try:
                created = await aws.call(
                    ec2.create_image,
                    InstanceId=host.instance_id,
                    Name=name,
                    Description=f"behaviors host image from {base}",
                    TagSpecifications=[
                        {"ResourceType": kind, "Tags": tags} for kind in ("image", "snapshot")
                    ],
                )
                bake.image_id = created.get("ImageId", "")
            except Exception as exc:
                if not outcome_uncertain(exc):
                    raise
            bake.image_id = bake.image_id or await _find_draft(ec2, bake.bake_id)
            if (
                await records.change(
                    bake.bake_id, {names.IMAGE_DRAFT}, {"image_ids": [bake.image_id]}
                )
                is None
            ):
                raise LeaseError(_reclaimed(bake.bake_id, expires_at))
            await aws.call(
                ec2.get_waiter("image_available").wait,
                ImageIds=[bake.image_id],
                WaiterConfig={"Delay": 15, "MaxAttempts": 160},
            )
        report(f"validating {bake.image_id}")
        await _validate(
            session, stack, instance_type, bake.image_id, bake_key_directory / "id_ed25519"
        )
        (image,) = (await aws.call(ec2.describe_images, ImageIds=[bake.image_id]))["Images"]
        published = await records.change(
            bake.bake_id,
            {names.IMAGE_DRAFT},
            {
                "state": names.IMAGE_PUBLISHED,
                "image_ids": [bake.image_id],
                "snapshot_ids": _snapshots(image),
                "published_at": datetime.now(UTC).isoformat(timespec="seconds"),
            },
        )
        if published is None:
            raise LeaseError(_reclaimed(bake.bake_id, expires_at))
        await _mark_published(ec2, bake.image_id, _snapshots(image))
    except BaseException:
        failures = await owner.release()
        if failures:
            logger.warning(
                "bake %s left its draft for the janitor, which reclaims it after %s: %s",
                bake.bake_id,
                _DRAFT_LIFETIME,
                failures,
            )
        raise
    finally:
        shutil.rmtree(bake_key_directory, ignore_errors=True)
    report(f"published {bake.image_id}")
    return BakeResult(bake.image_id, reused=False)


def _reclaimed(bake_id: str, expires_at: datetime) -> str:
    return (
        f"bake {bake_id}'s draft was reclaimed (it expires {expires_at:%H:%M} UTC) before it "
        "could be published"
    )


def _image_tags(stack: StackInfo, base: str, inputs: str, name: str, bake_id: str) -> list[Any]:
    """Tags for the image and its snapshots, applied at creation. Informational, apart from the
    stack tag (which scopes the janitor's permissions) and the bake tag (which finds them)."""
    now = datetime.now(UTC)
    tags = {
        "Name": name,
        names.TAG_MANAGED: "true",
        names.TAG_STACK: stack.stack,
        names.TAG_INSTALLATION: stack.installation_id,
        names.TAG_IMAGE_STATE: names.IMAGE_DRAFT,
        names.TAG_BAKE: bake_id,
        names.TAG_CREATED_AT: now.isoformat(timespec="seconds"),
        TAG_IMAGE_ROLE: "host",
        TAG_BAKE_INPUTS: inputs,
        "behaviors:base-image": base,
    }
    return [{"Key": key, "Value": value} for key, value in tags.items()]


async def _run_script(target: SshTarget, script: str, what: str) -> None:
    result = await ssh_run(target, ["sudo", "bash", "-c", script], timeout_s=1800.0)
    if result.exit_code != 0:
        raise LeaseError(f"the bake's {what} step failed: {result.stderr[-4000:]}")


async def _bake_images(ec2: "EC2Client", bake_id: str) -> list[Any]:
    found = await aws.call(
        ec2.describe_images,
        Owners=["self"],
        Filters=[{"Name": f"tag:{names.TAG_BAKE}", "Values": [bake_id]}],
    )
    return list(found.get("Images", []))


async def _find_draft(ec2: "EC2Client", bake_id: str) -> str:
    """The image a bake requested, when `CreateImage`'s reply was lost: it carries the bake's tag
    from creation, though listings may take a while to show it."""
    for attempt in range(_LOOKUPS):
        for image in await _bake_images(ec2, bake_id):
            return image.get("ImageId", "")
        if attempt + 1 < _LOOKUPS:
            await anyio.sleep(_RETRY_S)
    raise LeaseError(
        f"bake {bake_id}'s image is not listed; if it was created, it is a draft that expires "
        f"and the janitor removes it"
    )


def _snapshots(image: Any) -> list[str]:
    return [
        snapshot
        for mapping in image.get("BlockDeviceMappings", [])
        if (snapshot := mapping.get("Ebs", {}).get("SnapshotId"))
    ]


async def _mark_published(ec2: "EC2Client", image_id: str, snapshots: list[str]) -> None:
    """Mirror the record's state onto the image and its snapshots, for people reading the
    console; nothing reads it back, so a failure only leaves a stale label."""
    try:
        await aws.call(
            ec2.create_tags,
            Resources=[image_id, *snapshots],
            Tags=[{"Key": names.TAG_IMAGE_STATE, "Value": names.IMAGE_PUBLISHED}],
        )
    except Exception as exc:
        logger.warning("could not tag %s published (its record is): %s", image_id, exc)


async def _validate(
    session: "boto3.Session", stack: StackInfo, instance_type: str, image_id: str, bake_key: Path
) -> None:
    """A fresh host from the image accepts its own key and presents its own host key (the lease
    verifies both while bootstrapping), refuses the bake key, and runs Docker with userns-remap."""
    config = HostConfig(
        HostProfile.BUILD, instance_type, image_id, deadline_s=_VALIDATION_LEASE_S, owner="bake"
    )
    async with lease_host_as_installer(session, stack, config) as host:
        refused = await ssh_run(
            SshTarget(
                host.ssh.destination,
                identity_file=bake_key,
                known_hosts_file=host.keys.known_hosts,
                use_user_config=False,
            ),
            ["true"],
            timeout_s=60.0,
        )
        if refused.exit_code == 0:
            raise LeaseError(f"{image_id} still accepts the bake's key")
        docker = await host.run(["docker", "info", "--format", "{{json .SecurityOptions}}"])
        if docker.exit_code != 0:
            raise LeaseError(f"{image_id} can't run Docker: {docker.stderr}")
        if "name=userns" not in docker.stdout:
            raise LeaseError(
                f"{image_id}'s Docker runs without userns-remap: {docker.stdout.strip()}"
            )
