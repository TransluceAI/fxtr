"""Host leases against a stand-in EC2: uncertain launches resolve to one instance, refusals move
to the next zone, and a failure or cancellation at any stage leaves nothing behind."""

import dataclasses
import itertools
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import anyio
import pytest
import yaml
from botocore.exceptions import ClientError, ReadTimeoutError

from behaviors.rollouts.agents.containers.interfaces import ExecResult
from behaviors.rollouts.agents.driver_watch import HEARTBEAT_FILE
from behaviors.rollouts.agents.ec2 import lease as lease_module
from behaviors.rollouts.agents.ec2 import names
from behaviors.rollouts.agents.ec2.bootstrap import HostProfile
from behaviors.rollouts.agents.ec2.capacity import (
    RECHECK_INTERVAL,
    Allocation,
    CapacityRegistry,
    InstanceShape,
)
from behaviors.rollouts.agents.ec2.lease import (
    HostConfig,
    LeaseError,
    LeaseExpired,
    StackInfo,
    lease_host,
)

STACK = StackInfo(
    stack="behaviors-ec2",
    runtime_vpc="vpc-runtime",
    build_vpc="vpc-build",
    runtime_subnets=("subnet-a", "subnet-b"),
    build_subnets=("subnet-c", "subnet-d"),
    endpoint_security_group="sg-endpoints",
    driver_role="arn:aws:iam::111122223333:role/driver",
    records_bucket="records",
    installation_id="installation-1",
)
CONFIG = HostConfig(HostProfile.RUNTIME, "m7i.large", "ami-1", deadline_s=3600.0)


def _error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, "Operation")


class _Waiter:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    def wait(self, **kwargs: Any) -> None:
        if self.error is not None:
            raise self.error


class FakeEc2:
    """Enough of EC2 for a lease. `launches` scripts successive RunInstances calls: "ok",
    "capacity" (refused in that zone), "quota" (the account's vCPU quota is used up), or "lost"
    (the instance is created, but the reply is lost). A new instance stays out of listings for
    `invisible_for` lookups, and lookups by its ID fail as unknown meanwhile, as EC2's do just
    after a launch; with `unlisted`, filtered listings never show it. `fail` names a method that
    raises; `block` names one that blocks until released."""

    class meta:
        region_name = "us-west-2"

    def __init__(
        self, launches: list[str] | None = None, invisible_for: int = 0, unlisted: bool = False
    ) -> None:
        self.launches = launches or ["ok"]
        self.invisible_for = invisible_for
        self.unlisted = unlisted  # new instances never appear in filtered listings
        self.instances: dict[str, dict[str, Any]] = {}
        self.groups: dict[str, dict[str, Any]] = {}
        self.calls: list[str] = []
        self.fail: str | None = None
        self.block: str | None = None
        self.waiter_error: Exception | None = None
        self.launch_client_calls = 0
        self.released = threading.Event()
        self._ids = itertools.count(1)

    def _enter(self, name: str) -> None:
        self.calls.append(name)
        if name == self.fail:
            raise _error("UnauthorizedOperation")
        if name == self.block:
            self.released.wait(timeout=10)

    # security groups
    def create_security_group(self, **kwargs: Any) -> dict[str, str]:
        group_id = f"sg-{next(self._ids)}"
        self.groups[group_id] = {
            "name": kwargs["GroupName"],
            "vpc": kwargs["VpcId"],
            "ssh": set(),
            "other_ingress": set(),  # (port, cidr) beside SSH
            "egress": [],  # every permission authorized, as given
        }
        self._enter("create_security_group")
        return {"GroupId": group_id}

    def describe_security_groups(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append("describe_security_groups")
        filters = {f["Name"]: f["Values"] for f in kwargs.get("Filters", [])}
        found: list[dict[str, Any]] = [
            {
                "GroupId": group_id,
                "IpPermissionsEgress": [],
                "IpPermissions": [
                    {
                        "IpProtocol": "tcp",
                        "FromPort": 22,
                        "ToPort": 22,
                        "IpRanges": [{"CidrIp": cidr} for cidr in sorted(group["ssh"])],
                    }
                ],
            }
            for group_id, group in self.groups.items()
            if group_id in kwargs.get("GroupIds", [group_id])
            and group["name"] in filters.get("group-name", [group["name"]])
        ]
        return {"SecurityGroups": found}

    def delete_security_group(self, GroupId: str) -> None:
        self._enter("delete_security_group")
        if GroupId not in self.groups:
            raise _error("InvalidGroup.NotFound")
        if any(
            i["group"] == GroupId and i["state"] != "terminated" for i in self.instances.values()
        ):
            raise _error("DependencyViolation")
        del self.groups[GroupId]

    def authorize_security_group_ingress(self, **kwargs: Any) -> None:
        self._enter("authorize_security_group_ingress")
        permission = kwargs["IpPermissions"][0]
        cidr = permission["IpRanges"][0]["CidrIp"]
        group = self.groups[kwargs["GroupId"]]
        if permission["FromPort"] != 22:
            rule = (permission["FromPort"], cidr, permission["IpProtocol"])
            if rule in group["other_ingress"]:
                raise _error("InvalidPermission.Duplicate")
            group["other_ingress"].add(rule)
            return
        rules = group["ssh"]
        if cidr in rules:
            raise _error("InvalidPermission.Duplicate")
        rules.add(cidr)

    def revoke_security_group_ingress(self, **kwargs: Any) -> None:
        self._enter("revoke_security_group_ingress")
        cidr = kwargs["IpPermissions"][0]["IpRanges"][0]["CidrIp"]
        rules = self.groups[kwargs["GroupId"]]["ssh"]
        if cidr not in rules:
            raise _error("InvalidPermission.NotFound")
        rules.remove(cidr)

    def authorize_security_group_egress(self, **kwargs: Any) -> None:
        self._enter("authorize_security_group_egress")
        self.groups[kwargs["GroupId"]]["egress"] += kwargs["IpPermissions"]

    def revoke_security_group_egress(self, **kwargs: Any) -> None:
        self._enter("revoke_security_group_egress")

    def describe_managed_prefix_lists(self, **kwargs: Any) -> dict[str, Any]:
        return {"PrefixLists": [{"PrefixListId": "pl-s3"}]}

    # instances
    def run_instances(self, **kwargs: Any) -> dict[str, Any]:
        self._enter("run_instances")
        token = kwargs["ClientToken"]
        for instance_id, instance in self.instances.items():
            if instance["token"] == token:
                return {"Instances": [{"InstanceId": instance_id}]}
        outcome = self.launches.pop(0) if self.launches else "ok"
        if outcome == "capacity":
            raise _error("InsufficientInstanceCapacity")
        if outcome == "quota":
            raise _error("VcpuLimitExceeded")
        interface = kwargs["NetworkInterfaces"][0]
        tags = {t["Key"]: t["Value"] for t in kwargs["TagSpecifications"][0]["Tags"]}
        instance_id = f"i-{next(self._ids)}"
        self.instances[instance_id] = {
            "user_data": kwargs["UserData"],
            "token": token,
            "subnet": interface["SubnetId"],
            "group": interface["Groups"][0],
            "tags": tags,
            "state": "running",
            "metadata": "enabled",
            "hidden": self.invisible_for,
        }
        if outcome == "lost":
            raise ReadTimeoutError(endpoint_url="https://ec2.us-west-2.amazonaws.com")
        if outcome.startswith("error:"):  # a service error response, the instance made anyway
            raise _error(outcome.removeprefix("error:"))
        return {"Instances": [{"InstanceId": instance_id}]}

    def describe_instances(self, **kwargs: Any) -> dict[str, Any]:
        self._enter("describe_instances")
        for instance_id in kwargs.get("InstanceIds", []):
            if self.instances[instance_id]["hidden"]:
                self.instances[instance_id]["hidden"] -= 1
                raise _error("InvalidInstanceID.NotFound")
        filters = {f["Name"]: f["Values"] for f in kwargs.get("Filters", [])}
        found: list[dict[str, Any]] = []
        for instance_id, instance in self.instances.items():
            if instance["hidden"]:
                instance["hidden"] -= 1
                continue
            if "InstanceIds" in kwargs and instance_id not in kwargs["InstanceIds"]:
                continue
            if self.unlisted and "InstanceIds" not in kwargs:
                continue
            if "client-token" in filters and instance["token"] not in filters["client-token"]:
                continue
            lease_filter = filters.get(f"tag:{names.TAG_LEASE}")
            if lease_filter and instance["tags"].get(names.TAG_LEASE) not in lease_filter:
                continue
            if instance["state"] not in filters.get("instance-state-name", [instance["state"]]):
                continue
            found.append(
                {
                    "InstanceId": instance_id,
                    "State": {"Name": instance["state"]},
                    "PublicIpAddress": "203.0.113.9",
                    "MetadataOptions": {"HttpEndpoint": instance["metadata"], "State": "applied"},
                }
            )
        return {"Reservations": [{"Instances": found}]}

    def terminate_instances(self, InstanceIds: list[str]) -> None:
        self._enter("terminate_instances")
        for instance_id in InstanceIds:
            if self.instances[instance_id]["hidden"]:
                self.instances[instance_id]["hidden"] -= 1
                raise _error("InvalidInstanceID.NotFound")
        for instance_id in InstanceIds:
            self.instances[instance_id]["state"] = "terminated"

    def modify_instance_metadata_options(self, **kwargs: Any) -> None:
        self._enter("modify_instance_metadata_options")
        self.instances[kwargs["InstanceId"]]["metadata"] = "disabled"

    def get_waiter(self, name: str) -> _Waiter:
        return _Waiter(self.waiter_error)

    def live(self) -> list[str]:
        return [i for i, instance in self.instances.items() if instance["state"] != "terminated"]


class FakeInstallation:
    """The stack and its janitor heartbeat, as CloudFormation and SSM report them."""

    class exceptions:
        ClientError = ClientError

    def __init__(self) -> None:
        self.status = "UPDATE_COMPLETE"
        self.version = ".".join(map(str, names.TEMPLATE_VERSION))
        self.parameters = {
            names.PARAM_MAINTENANCE: "false",
            names.PARAM_ECR_ENDPOINTS: "on",
        }
        self.heartbeat = datetime.now(UTC).isoformat()
        # Who the session's credentials are: by default already the driver role.
        self.caller = "arn:aws:sts::111122223333:assumed-role/driver/behaviors-laptop"

    def get_caller_identity(self) -> dict[str, str]:
        return {"Arn": self.caller}

    def describe_stacks(self, StackName: str) -> dict[str, Any]:
        return {
            "Stacks": [
                {
                    "StackStatus": self.status,
                    "Parameters": [
                        {"ParameterKey": k, "ParameterValue": v} for k, v in self.parameters.items()
                    ],
                    "Outputs": [
                        {"OutputKey": names.OUTPUT_TEMPLATE_VERSION, "OutputValue": self.version},
                        {"OutputKey": names.OUTPUT_HEARTBEAT_PARAMETER, "OutputValue": "/hb"},
                    ],
                }
            ]
        }

    def get_parameter(self, Name: str) -> dict[str, Any]:
        return {"Parameter": {"Value": self.heartbeat}}


class _LaunchClient:
    """The EC2 client a lease launches through: built without the SDK's own retries."""

    def __init__(self, ec2: FakeEc2) -> None:
        self.ec2 = ec2

    def run_instances(self, **kwargs: Any) -> dict[str, Any]:
        self.ec2.launch_client_calls += 1
        return self.ec2.run_instances(**kwargs)


class _Session:
    region_name = "us-west-2"

    def __init__(self, ec2: FakeEc2, installation: FakeInstallation | None = None) -> None:
        self.ec2 = ec2
        self.installation = installation or FakeInstallation()

    def client(self, service: str, config: Any = None) -> Any:
        if service != "ec2":
            return self.installation
        if config is None:
            return self.ec2
        assert config.retries == {"total_max_attempts": 1}
        return _LaunchClient(self.ec2)


@pytest.fixture
def host_side(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The driver's address and the host's answers over SSH, as scripted stand-ins."""
    state: dict[str, Any] = {"fail": None, "block": None, "commands": [], "key_dirs": []}

    async def public_address() -> str:
        return "198.51.100.7"

    async def ssh_run(
        target: object, command: object, *, timeout_s: float, input: bytes | None = None
    ) -> ExecResult:
        state["commands"].append(command)
        if state["block"] is not None and state["block"](command):
            await anyio.sleep(3600)
        if state["fail"] is not None and state["fail"](command):
            return ExecResult(stdout="", stderr="no", exit_code=1)
        return ExecResult(stdout="", stderr="", exit_code=0)

    real_generate = lease_module.generate_keys

    def generate_keys(lease_id: str) -> Any:
        keys = real_generate(lease_id)
        state["key_dirs"].append(keys.directory)
        return keys

    monkeypatch.setattr(lease_module, "public_address", public_address)
    monkeypatch.setattr(lease_module, "ssh_run", ssh_run)
    monkeypatch.setattr(lease_module, "generate_keys", generate_keys)
    monkeypatch.setattr(lease_module, "_RETRY_S", 0.0)
    monkeypatch.setattr(lease_module, "_CLEANUP_STEP_S", 3.0)  # a stuck cleanup fails, not hangs
    return state


def _assert_nothing_left(ec2: FakeEc2, host_side: dict[str, Any]) -> None:
    assert ec2.live() == [], "an instance outlived its lease"
    assert ec2.groups == {}, "a security group outlived its lease"
    assert all(not Path(d).exists() for d in host_side["key_dirs"]), "keys left on disk"


LARGE = InstanceShape("m7i.large", 2, 8192)


def _registry() -> CapacityRegistry:
    return CapacityRegistry(max_vcpus=8, min_launch_interval_s=0.0)


async def _allocation(registry: CapacityRegistry | None = None) -> Allocation:
    return await (registry or _registry()).reserve(LARGE)


def _assert_every_possible_instance_is_charged(ec2: FakeEc2, registry: CapacityRegistry) -> None:
    """The invariant: each instance EC2 has that isn't terminated is covered by its own charged
    allocation (the one bound to its client token)."""
    charged = {a.token: a for a in registry.charged()}
    for instance_id, instance in ec2.instances.items():
        if instance["state"] != "terminated":
            assert instance["token"] in charged, f"{instance_id} runs uncharged"
    tokens = [instance["token"] for instance in ec2.instances.values()]
    assert len(tokens) == len(set(tokens)), "one launch identity made two instances"


async def _lease(
    ec2: FakeEc2,
    config: HostConfig = CONFIG,
    installation: FakeInstallation | None = None,
    registry: CapacityRegistry | None = None,
) -> CapacityRegistry:
    session: Any = _Session(ec2, installation)
    registry = registry if registry is not None else _registry()
    try:
        async with registry.hold(LARGE) as allocation:
            async with lease_host(session, STACK, config, allocation=allocation) as host:
                assert host.instance_id in ec2.live()
                assert registry.in_use() == 2, "a running host counts"
                _assert_every_possible_instance_is_charged(ec2, registry)
    finally:
        _assert_every_possible_instance_is_charged(ec2, registry)
    return registry


pytestmark = pytest.mark.anyio


async def test_a_lease_launches_one_instance_and_removes_everything_after(
    host_side: dict[str, Any],
) -> None:
    ec2 = FakeEc2()
    await _lease(ec2)
    assert len(ec2.instances) == 1
    (instance,) = ec2.instances.values()
    assert instance["tags"][names.TAG_MANAGED] == "true" and instance["metadata"] == "disabled"
    _assert_nothing_left(ec2, host_side)


async def test_a_new_instance_unknown_to_ec2_for_a_while_is_waited_for(
    host_side: dict[str, Any],
) -> None:
    ec2 = FakeEc2(invisible_for=3)
    await _lease(ec2)
    _assert_nothing_left(ec2, host_side)


async def test_cleanup_terminates_the_launched_instance_even_if_listings_miss_it(
    host_side: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tag listings can lag a new instance; cleanup uses the ID the launch returned."""
    monkeypatch.setattr(lease_module, "_SSH_WAIT_S", 0.3)
    host_side["fail"] = _is_ssh_probe
    ec2 = FakeEc2(unlisted=True)
    with pytest.raises((LeaseError, TimeoutError)):
        await _lease(ec2)
    _assert_nothing_left(ec2, host_side)


@pytest.mark.parametrize("invisible_for", [0, 2])
async def test_a_lost_launch_reply_resolves_to_the_same_instance(
    host_side: dict[str, Any], invisible_for: int
) -> None:
    """Whether the instance shows up in the next listing or only after the retry with the same
    token, the lease ends up with exactly one instance."""
    ec2 = FakeEc2(launches=["lost"], invisible_for=invisible_for)
    await _lease(ec2)
    assert len(ec2.instances) == 1
    _assert_nothing_left(ec2, host_side)


async def test_a_zone_without_capacity_moves_to_the_next_with_a_new_token(
    host_side: dict[str, Any],
) -> None:
    ec2 = FakeEc2(launches=["capacity", "ok"])
    await _lease(ec2)
    (instance,) = ec2.instances.values()
    assert instance["subnet"] == "subnet-b" and instance["token"].endswith("-1")
    _assert_nothing_left(ec2, host_side)


@pytest.mark.parametrize(
    "stage",
    [
        "create_security_group",
        "authorize_security_group_ingress",
        "authorize_security_group_egress",
        "run_instances",
        "modify_instance_metadata_options",
    ],
)
async def test_an_aws_failure_at_any_stage_leaves_nothing(
    host_side: dict[str, Any], stage: str
) -> None:
    ec2 = FakeEc2()
    ec2.fail = stage
    with pytest.raises(LeaseError):
        await _lease(ec2)
    _assert_nothing_left(ec2, host_side)


def _is_ssh_probe(command: object) -> bool:
    return command == ["true"]


def _is_readiness(command: object) -> bool:
    return isinstance(command, list) and "cloud-init" in command


def _is_canary(command: object) -> bool:
    return isinstance(command, str) and "169.254.169.254" in command


@pytest.mark.parametrize(
    "failing", [_is_ssh_probe, _is_readiness, _is_canary], ids=["ssh", "cloud-init", "canary"]
)
async def test_a_host_side_failure_leaves_nothing(
    host_side: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    failing: Callable[[object], bool],
) -> None:
    monkeypatch.setattr(lease_module, "_SSH_WAIT_S", 0.5)
    host_side["fail"] = failing
    ec2 = FakeEc2()
    with pytest.raises((LeaseError, TimeoutError)):
        await _lease(ec2)
    _assert_nothing_left(ec2, host_side)


@pytest.mark.parametrize("stage", ["create_security_group", "run_instances", "ssh"])
async def test_a_cancellation_at_any_stage_leaves_nothing(
    host_side: dict[str, Any], stage: str
) -> None:
    ec2 = FakeEc2()
    if stage == "ssh":
        host_side["block"] = _is_ssh_probe
    else:
        ec2.block = stage
    registry = _registry()
    with anyio.move_on_after(1.0):
        await _lease(ec2, registry=registry)
    # Only an abandoned launch request leaves a possible instance charged.
    assert (registry.in_use() == 2) == (stage == "run_instances")
    ec2.released.set()
    await anyio.sleep(0.2)  # let an abandoned call in its worker thread finish
    _assert_every_possible_instance_is_charged(ec2, registry)
    if stage == "run_instances":
        # The abandoned launch went through after the lease's cleanup had already run, so the
        # instance is the janitor's: it carries the tags and expiry the janitor acts on.
        (leftover,) = [ec2.instances[i] for i in ec2.live()]
        assert leftover["tags"][names.TAG_MANAGED] == "true"
        assert leftover["tags"][names.TAG_STACK] == STACK.stack
        assert leftover["tags"][names.TAG_EXPIRES_AT]
        return
    _assert_nothing_left(ec2, host_side)


def _stale(installation: FakeInstallation) -> None:
    installation.heartbeat = (datetime.now(UTC) - timedelta(hours=1)).isoformat()


def _maintenance(installation: FakeInstallation) -> None:
    installation.parameters[names.PARAM_MAINTENANCE] = "true"


def _incompatible(installation: FakeInstallation) -> None:
    installation.version = f"{names.TEMPLATE_VERSION[0] + 1}.0"


def _no_endpoints(installation: FakeInstallation) -> None:
    installation.parameters[names.PARAM_ECR_ENDPOINTS] = "off"


def _before_runtime_pulls(installation: FakeInstallation) -> None:
    major, minor = names.RUNTIME_PULL_VERSION
    installation.version = f"{major}.{minor - 1}"


@pytest.mark.parametrize(
    "spoil",
    [_stale, _maintenance, _incompatible, _no_endpoints, _before_runtime_pulls],
    ids=["stale-janitor", "maintenance", "incompatible", "no-registry", "before-runtime-pulls"],
)
async def test_an_installation_that_cant_back_a_lease_is_refused_before_anything_is_created(
    host_side: dict[str, Any], spoil: Callable[[FakeInstallation], None]
) -> None:
    ec2, installation = FakeEc2(), FakeInstallation()
    spoil(installation)
    with pytest.raises(LeaseError, match="can't lease"):
        await _lease(ec2, installation=installation)
    assert ec2.calls == [] and host_side["key_dirs"] == []


async def test_only_runtime_hosts_need_the_registry_endpoints(host_side: dict[str, Any]) -> None:
    ec2, installation = FakeEc2(), FakeInstallation()
    _no_endpoints(installation)
    build = HostConfig(HostProfile.BUILD, "m7i.large", "ami-1", deadline_s=3600.0)
    await _lease(ec2, build, installation)
    _assert_nothing_left(ec2, host_side)


async def test_user_data_is_raw_cloud_config_with_a_timer_at_the_lease_expiry(
    host_side: dict[str, Any],
) -> None:
    """boto3 base64-encodes user data itself; encoding it here too would hand cloud-init base64."""
    ec2 = FakeEc2()
    await _lease(ec2)
    (instance,) = ec2.instances.values()
    assert instance["user_data"].startswith("#cloud-config\n")
    expiry = datetime.fromisoformat(instance["tags"][names.TAG_EXPIRES_AT])
    assert f"--on-calendar={expiry:%Y-%m-%d %H:%M:%S} UTC" in instance["user_data"]


async def test_a_host_watches_for_its_driver_which_sends_it_heartbeats(
    host_side: dict[str, Any],
) -> None:
    """The watch starts from user-data and powers the host off; the host is checked to be
    running it; and the lease's block touches the heartbeat file over SSH."""
    ec2 = FakeEc2()
    session: Any = _Session(ec2, None)
    registry = _registry()
    async with registry.hold(LARGE) as allocation:
        async with lease_host(session, STACK, CONFIG, allocation=allocation):
            beat = ["sudo", "-n", "touch", HEARTBEAT_FILE]
            with anyio.fail_after(5):
                while beat not in host_side["commands"]:
                    await anyio.sleep(0.01)
    (instance,) = ec2.instances.values()
    data = yaml.safe_load(instance["user_data"])
    (watch,) = [c for c in data["runcmd"] if "--unit=behaviors-driver-watch" in c]
    assert watch[:2] == ["systemd-run", "--unit=behaviors-driver-watch"]
    assert "limit=300" in watch[-1] and "systemctl poweroff" in watch[-1]
    assert "limit=1500" in watch[-1], "the first heartbeat may take as long as a boot may"
    (canary,) = [c for c in host_side["commands"] if _is_canary(c)]
    assert "systemctl is-active --quiet behaviors-driver-watch.service" in canary


async def test_a_lease_without_a_driver_timeout_starts_no_watch(
    host_side: dict[str, Any],
) -> None:
    ec2 = FakeEc2()
    await _lease(ec2, dataclasses.replace(CONFIG, driver_timeout_s=None))
    (instance,) = ec2.instances.values()
    assert "behaviors-driver-watch" not in instance["user_data"]
    assert not any("behaviors-driver-watch" in str(c) for c in host_side["commands"])
    assert not any(HEARTBEAT_FILE in str(c) for c in host_side["commands"])
    with pytest.raises(LeaseError, match="at least 15s"):
        await _lease(FakeEc2(), dataclasses.replace(CONFIG, driver_timeout_s=2.0))


async def test_the_registry_is_checked_from_runtime_hosts(host_side: dict[str, Any]) -> None:
    await _lease(FakeEc2())
    (canary,) = [c for c in host_side["commands"] if _is_canary(c)]
    assert "https://111122223333.dkr.ecr.us-west-2.amazonaws.com/v2/" in canary
    assert "prod-us-west-2-starport-layer-bucket.s3.us-west-2.amazonaws.com" in canary


async def test_a_lease_ends_itself_at_its_deadline(
    host_side: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever the block is doing, it is cancelled before the expiry, and the host goes."""
    monkeypatch.setattr(lease_module, "TEARDOWN_RESERVE_S", 0.5)
    ec2 = FakeEc2()
    config = HostConfig(HostProfile.RUNTIME, "m7i.large", "ami-1", deadline_s=1.0)
    session: Any = _Session(ec2)
    with pytest.raises(LeaseExpired):
        async with lease_host(session, STACK, config, allocation=await _allocation()):
            await anyio.sleep(30)
    _assert_nothing_left(ec2, host_side)


async def test_an_outer_cancellation_is_not_reported_as_expiry(host_side: dict[str, Any]) -> None:
    ec2 = FakeEc2()
    session: Any = _Session(ec2)
    with anyio.move_on_after(0.5) as outer:
        async with lease_host(session, STACK, CONFIG, allocation=await _allocation()):
            await anyio.sleep(30)
    assert outer.cancelled_caught
    _assert_nothing_left(ec2, host_side)


async def test_ingress_reconciles_from_the_groups_actual_rules(host_side: dict[str, Any]) -> None:
    """An earlier update that added the new rule but died before revoking the old one (or whose
    reply was lost) leaves state a rerun must converge from, not trip over."""
    ec2 = FakeEc2()
    session: Any = _Session(ec2)
    async with lease_host(session, STACK, CONFIG, allocation=await _allocation()) as host:
        rules = ec2.groups[host.security_group]["ssh"]
        rules.add("192.0.2.1/32")  # a half-finished earlier move to this address
        await host.update_ingress("192.0.2.1")
        assert rules == {"192.0.2.1/32"}
        await host.update_ingress("192.0.2.1")  # idempotent
        await host.update_ingress("192.0.2.2")
        assert rules == {"192.0.2.2/32"}


async def test_a_runtime_host_may_also_reach_its_relay_and_nothing_more(
    host_side: dict[str, Any],
) -> None:
    """Beside the registry's endpoints and S3, the group's egress names one address and port:
    the host's egress relay."""
    ec2 = FakeEc2()
    session: Any = _Session(ec2)
    config = dataclasses.replace(
        CONFIG, egress_to=(("203.0.113.7", 18080),), dns_to=("203.0.113.7",)
    )
    async with lease_host(session, STACK, config, allocation=await _allocation()) as host:
        egress = ec2.groups[host.security_group]["egress"]
    to_relay = {
        "IpProtocol": "tcp",
        "FromPort": 18080,
        "ToPort": 18080,
        "IpRanges": [{"CidrIp": "203.0.113.7/32"}],
    }
    dns = [p for p in egress if p.get("FromPort") == 53]
    assert sorted(p["IpProtocol"] for p in dns) == ["tcp", "udp"]
    assert all(p["IpRanges"] == [{"CidrIp": "203.0.113.7/32"}] for p in dns)
    assert to_relay in egress and len(egress) == 5, "the registry, S3, the relay and its DNS"
    assert all(
        r.get("CidrIp") != "0.0.0.0/0"
        for permission in egress
        for r in permission.get("IpRanges", [])
    )
    async with lease_host(session, STACK, CONFIG, allocation=await _allocation()) as plain:
        assert len(ec2.groups[plain.security_group]["egress"]) == 2


def test_extra_egress_is_an_address_and_port_of_a_runtime_host() -> None:
    with pytest.raises(ValueError, match="open egress"):
        HostConfig(
            HostProfile.RELAY, "t3.small", "ami-1", deadline_s=60.0, egress_to=(("203.0.113.7", 1),)
        )
    for bad in (("relay.example", 18080), ("203.0.113.7", 0), ("203.0.113.0/24", 18080)):
        with pytest.raises(ValueError):
            dataclasses.replace(CONFIG, egress_to=(bad,))
    with pytest.raises(ValueError):
        dataclasses.replace(CONFIG, dns_to=("relay.example",))
    with pytest.raises(ValueError, match="open egress"):
        HostConfig(HostProfile.RELAY, "t3.small", "ami-1", deadline_s=60.0, dns_to=("203.0.113.7",))


async def test_a_relays_port_is_opened_to_one_address_beside_the_drivers_ssh(
    host_side: dict[str, Any],
) -> None:
    ec2 = FakeEc2()
    session: Any = _Session(ec2)
    relay = HostConfig(HostProfile.RELAY, "m7i.large", "ami-1", deadline_s=3600.0)
    async with lease_host(session, STACK, relay, allocation=await _allocation()) as host:
        group = ec2.groups[host.security_group]
        assert group["vpc"] == STACK.build_vpc and group["egress"] == [], "open egress, as built"
        await host.allow_ingress("198.51.100.9/32", 18080)
        await host.allow_ingress("198.51.100.9/32", 18080)  # idempotent
        await host.allow_ingress("198.51.100.9/32", 53, "udp")
        opened = {(18080, "198.51.100.9/32", "tcp"), (53, "198.51.100.9/32", "udp")}
        assert group["other_ingress"] == opened
        await host.update_ingress("192.0.2.2")  # the driver moving leaves the relay's rules
        assert group["other_ingress"] == opened
        assert group["ssh"] == {"192.0.2.2/32"}
        ec2.fail = "authorize_security_group_ingress"
        with pytest.raises(LeaseError, match="reach port 18080"):
            await host.allow_ingress("198.51.100.10/32", 18080)


async def test_ingress_failures_are_lease_errors(host_side: dict[str, Any]) -> None:
    ec2 = FakeEc2()
    session: Any = _Session(ec2)
    async with lease_host(session, STACK, CONFIG, allocation=await _allocation()) as host:
        ec2.fail = "revoke_security_group_ingress"
        with pytest.raises(LeaseError, match="SSH ingress"):
            await host.update_ingress("192.0.2.1")
        ec2.fail = None
        await host.update_ingress("192.0.2.1")  # and a retry converges
        assert ec2.groups[host.security_group]["ssh"] == {"192.0.2.1/32"}


async def test_a_lease_acts_as_the_driver_role_whatever_credentials_it_was_given(
    host_side: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Administrator credentials would bypass the driver role's limits, the maintenance deny
    included; the lease assumes the role from them instead."""
    assumed: list[str] = []

    def driver_session(session: Any, role: str) -> Any:
        assumed.append(role)
        return session

    monkeypatch.setattr(lease_module.aws, "driver_session", driver_session)
    installation = FakeInstallation()
    installation.caller = "arn:aws:iam::111122223333:user/admin"
    await _lease(FakeEc2(), installation=installation)
    assert assumed == [STACK.driver_role]
    assumed.clear()
    session: Any = _Session(FakeEc2(), installation)
    async with lease_module.lease_host_as_installer(session, STACK, CONFIG):
        pass
    assert assumed == [], "the installer's own path, for bakes"


# --- capacity -------------------------------------------------------------------------------------


async def test_a_terminated_host_releases_its_allocation(host_side: dict[str, Any]) -> None:
    ec2 = FakeEc2()
    registry = await _lease(ec2)
    assert registry.in_use() == 0
    assert ec2.launch_client_calls == 1, "launched through the client without SDK retries"


async def test_an_unconfirmed_termination_keeps_the_allocation_charged(
    host_side: dict[str, Any],
) -> None:
    ec2 = FakeEc2()
    ec2.fail = "terminate_instances"
    registry = _registry()
    with pytest.raises(LeaseError, match="janitor"):
        await _lease(ec2, registry=registry)
    (charged,) = registry.charged()
    assert charged.instance_id == next(iter(ec2.instances)) and not charged.attached


async def test_a_failed_wait_for_termination_keeps_the_allocation_until_ec2_confirms(
    host_side: dict[str, Any],
) -> None:
    """Released only when the instance is terminated, not when termination is requested: a
    failed wait leaves it to reconciliation, which asks EC2 later."""
    ec2 = FakeEc2()
    ec2.waiter_error = RuntimeError("describe throttled")
    clock = _Clock()
    registry = CapacityRegistry(
        max_vcpus=8,
        min_launch_interval_s=0.0,
        inspector=lease_module.Ec2Inspector(cast(Any, ec2)),
        now=clock,
    )
    with pytest.raises(LeaseError, match="describe throttled"):
        await _lease(ec2, registry=registry)
    assert registry.in_use() == 2
    await registry.reconcile()
    assert registry.in_use() == 2, "not due yet"
    clock.advance(RECHECK_INTERVAL)
    await registry.reconcile()
    assert registry.in_use() == 0, "EC2 reports it terminated"


async def test_a_launch_whose_outcome_stays_unknown_stays_charged(
    host_side: dict[str, Any],
) -> None:
    """Every launch attempt ends in an error after which the request may or may not have been
    carried out, and listings show nothing: cleanup can't confirm there is no instance."""
    ec2 = FakeEc2()

    def unavailable(**kwargs: Any) -> dict[str, Any]:
        raise _error("ServiceUnavailable")

    ec2.run_instances = unavailable  # pyright: ignore[reportAttributeAccessIssue]
    registry = _registry()
    with pytest.raises(LeaseError, match="outcome still unknown"):
        await _lease(ec2, registry=registry)
    assert registry.in_use() == 2


async def test_a_quota_refusal_waits_and_starts_over_as_a_new_lease(
    host_side: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lease_module, "_CAPACITY_RETRY_S", 0.0)
    ec2 = FakeEc2(launches=["quota", "quota", "ok"])
    registry = await _lease(ec2)
    (instance,) = ec2.instances.values()
    assert ec2.calls.count("create_security_group") == 3, "one lease per attempt"
    assert instance["subnet"] == "subnet-a", "a quota refusal doesn't try other zones"
    assert registry.in_use() == 0
    _assert_nothing_left(ec2, host_side)


async def test_no_capacity_in_any_zone_is_waited_out_too(
    host_side: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lease_module, "_CAPACITY_RETRY_S", 0.0)
    ec2 = FakeEc2(launches=["capacity", "capacity", "ok"])
    registry = await _lease(ec2)
    assert len(ec2.live()) == 0 and len(ec2.instances) == 1
    assert registry.in_use() == 0
    _assert_nothing_left(ec2, host_side)


async def test_waiting_for_capacity_gives_up_after_its_budget(
    host_side: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lease_module, "_CAPACITY_RETRY_S", 0.05)
    ec2 = FakeEc2(launches=["quota"] * 100)
    config = HostConfig(
        HostProfile.RUNTIME, "m7i.large", "ami-1", deadline_s=3600.0, capacity_wait_s=0.2
    )
    registry = _registry()
    with pytest.raises(LeaseError, match="no m7i.large capacity"):
        await _lease(ec2, config, registry=registry)
    assert registry.in_use() == 0
    _assert_nothing_left(ec2, host_side)


async def test_the_wait_for_capacity_does_not_use_up_the_lease_duration(
    host_side: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each attempt is a new lease with its own deadline, measured from its own start."""
    monkeypatch.setattr(lease_module, "_CAPACITY_RETRY_S", 0.3)
    ec2 = FakeEc2(launches=["quota", "ok"])
    config = HostConfig(HostProfile.RUNTIME, "m7i.large", "ami-1", deadline_s=120.5)
    await _lease(ec2, config)  # would be cancelled at 0.5s if the first attempt's clock counted
    (instance,) = ec2.instances.values()
    created = datetime.fromisoformat(instance["tags"][names.TAG_CREATED_AT])
    expires = datetime.fromisoformat(instance["tags"][names.TAG_EXPIRES_AT])
    assert expires - created >= timedelta(seconds=120)


def _lost_then(ec2: FakeEc2, code: str) -> None:
    """The first launch goes through but its reply is lost; the retry with the same token is
    refused outright with `code`, which says nothing about the first."""
    real = ec2.run_instances
    attempts = itertools.count()

    def run_instances(**kwargs: Any) -> dict[str, Any]:
        if next(attempts) == 0:
            return real(**kwargs)
        ec2.calls.append("run_instances")
        raise _error(code)

    ec2.launches = ["lost"]
    ec2.run_instances = run_instances  # pyright: ignore[reportAttributeAccessIssue]


async def test_a_refused_retry_does_not_settle_an_earlier_launch_whose_reply_was_lost(
    host_side: dict[str, Any],
) -> None:
    """Also the case of the SDK's own retries: launches go through a client without them, so
    the lost reply reaches the allocation instead of hiding behind the retry's refusal."""
    ec2 = FakeEc2(unlisted=True)  # the instance never shows in listings, even by token
    _lost_then(ec2, "UnauthorizedOperation")
    registry = _registry()
    with pytest.raises(LeaseError, match="earlier outcome is unknown"):
        await _lease(ec2, registry=registry)
    assert len(ec2.live()) == 1, "the first launch made an instance nobody can see yet"
    assert registry.in_use() == 2, "so its capacity stays charged"
    assert ec2.launch_client_calls == 2


@pytest.mark.parametrize("code", ["InsufficientInstanceCapacity", "VcpuLimitExceeded"])
async def test_a_capacity_refusal_after_an_unknown_outcome_never_starts_another_launch(
    host_side: dict[str, Any], monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    """Neither the next zone nor a new lease may launch while the first launch may have an
    instance: that would be two possible instances on one host's charge."""
    monkeypatch.setattr(lease_module, "_CAPACITY_RETRY_S", 0.0)
    ec2 = FakeEc2(unlisted=True)
    _lost_then(ec2, code)
    registry = _registry()
    with pytest.raises(LeaseError, match="earlier outcome is unknown"):
        await _lease(ec2, registry=registry)
    assert len(ec2.instances) == 1, "no second launch"
    assert registry.in_use() == 2


async def test_a_capacity_refusal_after_an_unknown_outcome_finds_the_first_launchs_instance(
    host_side: dict[str, Any],
) -> None:
    ec2 = FakeEc2(invisible_for=1)  # missed by the lookup right after the lost reply only
    _lost_then(ec2, "InsufficientInstanceCapacity")
    registry = await _lease(ec2)  # the lease goes ahead on the instance it found
    assert len(ec2.instances) == 1 and registry.in_use() == 0
    _assert_nothing_left(ec2, host_side)


async def test_an_uncertain_launch_found_by_its_token_at_cleanup_is_terminated_and_released(
    host_side: dict[str, Any],
) -> None:
    ec2 = FakeEc2(invisible_for=2)  # missed by both lookups during the launch
    _lost_then(ec2, "UnauthorizedOperation")
    registry = _registry()
    with pytest.raises(LeaseError, match="earlier outcome is unknown"):
        await _lease(ec2, registry=registry)
    assert ec2.live() == []
    assert registry.in_use() == 0


async def test_zone_fallback_charges_each_launch_separately(host_side: dict[str, Any]) -> None:
    ec2 = FakeEc2(launches=["capacity", "ok"])
    registry = _registry()
    allocations: list[Allocation] = []
    real_reserve = registry.reserve

    async def reserve(shape: InstanceShape, **options: Any) -> Allocation:
        allocation = await real_reserve(shape, **options)
        allocations.append(allocation)
        return allocation

    registry.reserve = reserve  # type: ignore[method-assign]
    await _lease(ec2, registry=registry)
    assert [a.subnet for a in allocations] == ["subnet-a", "subnet-b"]
    assert [a.released_because for a in allocations] == ["refused", "terminated"]


async def test_zone_fallback_of_a_host_reserved_with_another_does_not_wait_in_the_queue(
    host_side: dict[str, Any],
) -> None:
    """A lease whose allocation was reserved together with another host's keeps its charge when
    a zone refuses it. Queued like any other reservation, its next launch would wait behind one
    that the other host's charge keeps from ever being granted."""
    ec2 = FakeEc2(launches=["capacity", "ok"])
    registry = CapacityRegistry(4, min_launch_interval_s=0.0)
    session: Any = _Session(ec2, None)
    order: list[str] = []

    async def waiter() -> None:
        async with registry.hold(InstanceShape("m7i.xlarge", 4, 16384)):
            order.append("waiter")

    async with anyio.create_task_group() as group:
        with anyio.fail_after(10):
            async with registry.hold_together((LARGE, LARGE)) as (_, allocation):
                group.start_soon(waiter)
                await anyio.sleep(0.05)
                async with lease_host(session, STACK, CONFIG, allocation=allocation) as host:
                    assert host.instance_id in ec2.live()
                    assert registry.in_use() == 4 and order == []
                    order.append("leased")
    assert order == ["leased", "waiter"]
    assert [i["subnet"] for i in ec2.instances.values()] == ["subnet-b"]
    assert registry.in_use() == 0


async def test_ec2_inspector_reports_states_and_finds_instances_by_token(
    host_side: dict[str, Any],
) -> None:
    ec2 = FakeEc2()
    await _lease(ec2)
    ((instance_id, instance),) = ec2.instances.items()
    inspector = lease_module.Ec2Inspector(cast(Any, ec2))
    assert await inspector.instance_state(instance_id) == "terminated"
    assert await inspector.instances_for_token(instance["token"]) == [(instance_id, "terminated")]
    assert await inspector.instances_for_token("no-such-token") == []


class _Clock:
    def __init__(self) -> None:
        self.at = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.at

    def advance(self, by: timedelta) -> None:
        self.at += by


async def test_a_new_launch_identity_needs_the_previous_one_settled() -> None:
    """The guard behind zone fallback and new attempts: an allocation whose launch may have an
    instance is never swapped for another launch."""
    registry = _registry()
    capacity = lease_module._LeaseCapacity(await _allocation(registry))  # pyright: ignore[reportPrivateUsage]
    first = await capacity.for_new_launch()
    assert await capacity.for_new_launch() is first, "unused: reused"
    registry.bind(first, lease_id="l", token="l-0", subnet="subnet-a", expires_at=datetime.now(UTC))
    registry.sending(first)
    registry.uncertain(first)
    with pytest.raises(LeaseError, match="isn't settled"):
        await capacity.for_new_launch()
    registry.launched(first, "i-1")
    registry.terminated(first)
    second = await capacity.for_new_launch()
    assert second is not first and capacity.created == [second]
    capacity.detach_created()
    assert registry.in_use() == 0


@pytest.mark.parametrize(
    "code", ["RequestTimeout", "PriorRequestNotComplete", "SomeCodeNobodyHasSeen"]
)
async def test_a_response_that_doesnt_say_nothing_launched_keeps_the_launch_uncertain(
    host_side: dict[str, Any], code: str
) -> None:
    """Only refusals known to mean no instance was started release the charge; after any other
    response the same token is retried, and EC2 hands back the instance the first request made."""
    ec2 = FakeEc2(launches=[f"error:{code}"], unlisted=True)
    registry = await _lease(ec2)
    assert len(ec2.instances) == 1 and registry.in_use() == 0
    _assert_nothing_left(ec2, host_side)


@pytest.mark.parametrize("code", ["InvalidAMIID.NotFound", "UnauthorizedOperation"])
async def test_a_refusal_before_launching_releases_the_charge(
    host_side: dict[str, Any], code: str
) -> None:
    ec2 = FakeEc2()

    def refuse(**kwargs: Any) -> dict[str, Any]:
        raise _error(code)

    ec2.run_instances = refuse  # pyright: ignore[reportAttributeAccessIssue]
    registry = _registry()
    with pytest.raises(LeaseError, match="refused the launch"):
        await _lease(ec2, registry=registry)
    assert registry.in_use() == 0
    _assert_nothing_left(ec2, host_side)


def test_launch_refusals_are_only_the_known_ones() -> None:
    assert lease_module.launch_refused(_error("InsufficientInstanceCapacity"))
    assert lease_module.launch_refused(_error("InvalidSubnetID.NotFound"))
    for code in ("RequestTimeout", "IdempotentParameterMismatch", "InternalError", "Whatever"):
        assert not lease_module.launch_refused(_error(code)), code
    server_error = ClientError(
        cast(Any, {"Error": {"Code": "InvalidThing"}, "ResponseMetadata": {"HTTPStatusCode": 503}}),
        "Op",
    )
    assert not lease_module.launch_refused(server_error), "a 5xx says nothing about the launch"
    assert not lease_module.launch_refused(TimeoutError())
