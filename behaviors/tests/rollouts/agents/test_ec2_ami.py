"""Host image bakes against stand-in EC2 images and a records bucket: an image is published only
after validation and only through its record, publication and reclamation can't both win, a bake
only ever reclaims its own draft, and a failed or cancelled bake leaves a reclaiming record (with
everything it knows) instead of a draft."""

import contextlib
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import anyio
import pytest

from behaviors.rollouts.agents.containers.interfaces import ExecResult
from behaviors.rollouts.agents.ec2 import ami, names
from behaviors.rollouts.agents.ec2 import lease as lease_module
from behaviors.rollouts.agents.ec2.lease import LeaseError, StackInfo

from .fake_images import FakeImages
from .fake_s3 import FakeS3

STACK = StackInfo(
    stack="behaviors-ec2",
    runtime_vpc="vpc-runtime",
    build_vpc="vpc-build",
    runtime_subnets=("subnet-a",),
    build_subnets=("subnet-c",),
    endpoint_security_group="sg-endpoints",
    driver_role="arn:aws:iam::111122223333:role/driver",
    records_bucket="records",
    installation_id="installation-1",
)
BASE = "ami-canonical"


class _Session:
    region_name = "us-west-2"

    def __init__(self, ec2: FakeImages, s3: FakeS3) -> None:
        self.ec2, self.s3 = ec2, s3

    def client(self, service: str) -> Any:
        return self.s3 if service == "s3" else self.ec2


@pytest.fixture
def hosts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    """Leases, SSH and the installation check as stand-ins. `validation` decides the validation
    host's Docker check: "ok", "fail", "no-userns" or "hang"; `refuse` makes the installation
    check refuse."""
    state: dict[str, Any] = {"validation": "ok", "leases": [], "checks": [], "refuse": False}

    class _Host:
        def __init__(self, image_id: str) -> None:
            self.instance_id = f"i-{image_id}"
            directory = tmp_path / f"lease-{len(state['leases'])}"
            directory.mkdir()
            (directory / "id_ed25519").write_text("key")
            self.keys = lease_module.LeaseKeys(directory)
            self.ssh = lease_module.SshTarget("ubuntu@203.0.113.9")

        async def run(self, command: object, *, timeout_s: float = 300.0) -> ExecResult:
            if state["validation"] == "hang":
                await anyio.sleep(3600)
            if state["validation"] == "no-userns":
                return ExecResult('["name=seccomp,profile=builtin"]', "", 0)
            ok = state["validation"] == "ok"
            security = '["name=seccomp,profile=builtin","name=userns"]'
            return ExecResult(security if ok else "", "", 0 if ok else 1)

    @contextlib.asynccontextmanager
    async def lease_host(session: object, stack: object, config: Any) -> AsyncIterator[_Host]:
        state["leases"].append(config.image_id)
        yield _Host(config.image_id)

    async def ssh_run(
        target: Any, command: object, *, timeout_s: float, input: bytes | None = None
    ) -> ExecResult:
        # The validation's attempt with the bake key is refused; the bake's scripts succeed.
        refused = target.identity_file is not None and "bake-key" in str(target.identity_file)
        return ExecResult("", "", 255 if refused else 0)

    async def check_installation(
        session: object, stack: object, profile: object, *, minimum_version: object = None
    ) -> None:
        state["checks"].append(minimum_version)
        if state["refuse"]:
            raise LeaseError("can't lease: too old")

    monkeypatch.setattr(ami, "lease_host_as_installer", lease_host)
    monkeypatch.setattr(ami, "ssh_run", ssh_run)
    monkeypatch.setattr(ami, "check_installation", check_installation)
    monkeypatch.setattr(ami, "_RETRY_S", 0.0)
    monkeypatch.setattr(lease_module, "_CLEANUP_STEP_S", 3.0)
    return state


async def _bake(ec2: FakeImages, s3: FakeS3) -> ami.BakeResult:
    session: Any = _Session(ec2, s3)
    return await ami.bake_host_image(session, STACK, report=lambda message: None)


def _records(s3: FakeS3) -> dict[str, dict[str, Any]]:
    """Bake ID → record."""
    records = [json.loads(body) for body, _, _ in s3.objects.values()]
    return {record["bake_id"]: record for record in records}


def _states(s3: FakeS3) -> dict[str, str]:
    return {bake: record["state"] for bake, record in _records(s3).items()}


def _draft_of_another_bake(ec2: FakeImages, s3: FakeS3) -> str:
    """A concurrent bake's draft from the same inputs, record and all."""
    image_id = ec2.add_image(
        {names.TAG_INSTALLATION: STACK.installation_id, names.TAG_BAKE: "another-bake"}
    )
    record = {
        "bake_id": "another-bake",
        "state": names.IMAGE_DRAFT,
        "architecture": "x86_64",
        "inputs": ami.bake_inputs(BASE),
        "expires_at": "2099-01-01T00:00:00+00:00",
        "image_ids": [image_id],
        "snapshot_ids": [],
    }
    s3.put_object(
        Bucket="records", Key="images/another-bake.json", Body=json.dumps(record).encode()
    )
    return image_id


pytestmark = pytest.mark.anyio


async def test_an_image_is_published_only_once_validated(hosts: dict[str, Any]) -> None:
    ec2, s3 = FakeImages(), FakeS3()
    result = await _bake(ec2, s3)
    tags = ec2.tags(result.image_id)
    (record,) = _records(s3).values()
    assert record["state"] == names.IMAGE_PUBLISHED and record["bake_id"] == tags[names.TAG_BAKE]
    assert record["image_ids"] == [result.image_id]
    assert record["snapshot_ids"] == [result.image_id.replace("ami-", "snap-")]
    assert tags[names.TAG_IMAGE_STATE] == names.IMAGE_PUBLISHED  # the mirror, for people
    assert tags[names.TAG_INSTALLATION] == STACK.installation_id
    assert tags[names.TAG_BAKE][:12] in ec2.images[result.image_id]["Name"]
    assert hosts["leases"] == [BASE, result.image_id], "baked, then validated from the image"
    assert hosts["checks"] == [names.IMAGE_LIFECYCLE_VERSION]
    session: Any = _Session(ec2, s3)
    assert await ami.latest_host_image(session, STACK, "m7i.large") == result.image_id
    again = await _bake(ec2, s3)
    assert again == ami.BakeResult(result.image_id, reused=True)


async def test_an_image_without_userns_remap_is_neither_chosen_nor_reused(
    hosts: dict[str, Any],
) -> None:
    ec2, s3 = FakeImages(), FakeS3()
    older = await _bake(ec2, s3)
    (record,) = _records(s3).values()
    record["features"] = []  # baked before userns-remap
    s3.put_object(
        Bucket="records", Key=f"images/{record['bake_id']}.json", Body=json.dumps(record).encode()
    )
    session: Any = _Session(ec2, s3)
    assert await ami.latest_host_image(session, STACK, "m7i.large") is None
    newer = await _bake(ec2, s3)
    assert not newer.reused and newer.image_id != older.image_id
    assert await ami.latest_host_image(session, STACK, "m7i.large") == newer.image_id


async def test_a_validation_host_without_userns_remap_fails_the_bake(
    hosts: dict[str, Any],
) -> None:
    hosts["validation"] = "no-userns"
    ec2, s3 = FakeImages(), FakeS3()
    with pytest.raises(LeaseError, match="without userns-remap"):
        await _bake(ec2, s3)
    assert {record["state"] for record in _records(s3).values()} == {names.IMAGE_RECLAIMING}


async def test_a_stack_whose_janitor_cant_reclaim_drafts_is_refused_before_anything(
    hosts: dict[str, Any],
) -> None:
    hosts["refuse"] = True
    ec2, s3 = FakeImages(), FakeS3()
    with pytest.raises(LeaseError, match="too old"):
        await _bake(ec2, s3)
    assert hosts["checks"] == [names.IMAGE_LIFECYCLE_VERSION]
    assert s3.objects == {} and ec2.images == {} and hosts["leases"] == []


async def test_drafts_are_neither_reused_nor_leased(hosts: dict[str, Any]) -> None:
    ec2, s3 = FakeImages(), FakeS3()
    draft = _draft_of_another_bake(ec2, s3)
    session: Any = _Session(ec2, s3)
    assert await ami.latest_host_image(session, STACK, "m7i.large") is None
    result = await _bake(ec2, s3)
    assert not result.reused and result.image_id != draft


async def test_a_failed_validation_reclaims_this_bakes_draft_and_nothing_else(
    hosts: dict[str, Any],
) -> None:
    hosts["validation"] = "fail"
    ec2, s3 = FakeImages(), FakeS3()
    other = _draft_of_another_bake(ec2, s3)
    with pytest.raises(LeaseError, match="can't run Docker"):
        await _bake(ec2, s3)
    assert list(ec2.images) == [other] and list(ec2.snapshots) == [other.replace("ami-", "snap-")]
    (mine,) = [bake for bake in _states(s3) if bake != "another-bake"]
    # The record stays, reclaiming, naming what it deleted: the janitor finishes it later.
    assert _states(s3) == {"another-bake": names.IMAGE_DRAFT, mine: names.IMAGE_RECLAIMING}
    assert _records(s3)[mine]["image_ids"] and _records(s3)[mine]["snapshot_ids"]


async def test_a_lost_create_image_reply_still_ends_with_the_draft_deleted(
    hosts: dict[str, Any],
) -> None:
    hosts["validation"] = "fail"
    ec2, s3 = FakeImages(lose_reply=True), FakeS3()
    with pytest.raises(LeaseError):
        await _bake(ec2, s3)
    assert ec2.images == {} and ec2.snapshots == {}
    assert list(_states(s3).values()) == [names.IMAGE_RECLAIMING]


async def test_a_cancelled_bake_reclaims_its_draft(hosts: dict[str, Any]) -> None:
    hosts["validation"] = "hang"
    ec2, s3 = FakeImages(), FakeS3()
    with anyio.move_on_after(0.5) as scope:
        await _bake(ec2, s3)
    assert scope.cancelled_caught
    assert ec2.images == {} and ec2.snapshots == {}
    assert list(_states(s3).values()) == [names.IMAGE_RECLAIMING]


async def test_reclamation_that_wins_the_race_stops_publication(hosts: dict[str, Any]) -> None:
    """The janitor reclaims the draft (it expired while the bake was paused) just before the
    bake's publication write: the bake must not publish, and the image goes."""
    ec2, s3 = FakeImages(), FakeS3()

    def janitor_first(key: str, body: bytes) -> None:
        if json.loads(body)["state"] == names.IMAGE_PUBLISHED:
            s3.before_put = None
            record = json.loads(s3.objects[key][0]) | {
                "state": names.IMAGE_RECLAIMING,
                "reclaimed_from": names.IMAGE_DRAFT,
                "reclaim_started_at": "2026-10-09T00:00:00+00:00",
            }
            s3.put_object(Bucket="records", Key=key, Body=json.dumps(record).encode())

    s3.before_put = janitor_first
    with pytest.raises(LeaseError, match="reclaimed"):
        await _bake(ec2, s3)
    assert ec2.images == {} and ec2.snapshots == {}
    assert list(_states(s3).values()) == [names.IMAGE_RECLAIMING]


async def test_a_published_image_survives_a_lost_reply_and_a_cancellation_after_it(
    hosts: dict[str, Any],
) -> None:
    """Publication succeeds but its reply is lost, and the bake is cancelled before it returns:
    its cleanup rereads the record (S3 reads are strongly consistent), sees it published, and
    leaves the image alone, whatever the image's tags still say."""
    ec2, s3 = FakeImages(), FakeS3()

    def lose_publication_reply(key: str, body: bytes) -> None:
        if json.loads(body)["state"] == names.IMAGE_PUBLISHED:
            s3.lose_put_reply = True
            ec2.hold_tagging = True

    s3.before_put = lose_publication_reply
    with anyio.move_on_after(1.0) as scope:
        await _bake(ec2, s3)
    ec2.released.set()
    assert scope.cancelled_caught
    (image_id,) = ec2.images
    (record,) = _records(s3).values()
    assert record["state"] == names.IMAGE_PUBLISHED and record["image_ids"] == [image_id]
