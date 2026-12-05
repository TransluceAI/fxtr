"""Modal's VM sandboxes (`vms.py`) and the host provider over them (`hosts.py`), against a fake
Modal client: how a request becomes a VM sandbox, what each network policy turns into, the host's
lifetime and teardown, and how a finished sandbox's status is translated."""

from datetime import UTC, datetime
from typing import Any

import anyio
import pytest

from behaviors.rollouts.agents.containers import UnsupportedCapabilityError
from behaviors.rollouts.agents.driver_watch import HEARTBEAT_FILE
from behaviors.rollouts.agents.hosts import (
    HostError,
    HostExpired,
    HostImage,
    HostNetwork,
    HostRequest,
    InMemorySnapshotIndex,
    NetworkGap,
    SnapshotImages,
    SnapshotRecord,
    StopReason,
)
from behaviors.rollouts.agents.modal_vm import hosts as modal_hosts
from behaviors.rollouts.agents.modal_vm import modal_docker_provider
from behaviors.rollouts.agents.modal_vm import vms as modal_vms
from behaviors.rollouts.agents.modal_vm.hosts import (
    ModalHosts,
    ModalSnapshotIndex,
    classify_stop,
)
from behaviors.rollouts.agents.modal_vm.store import ModalStore
from behaviors.rollouts.agents.modal_vm.store_images import StoreImages
from behaviors.rollouts.agents.modal_vm.vms import ModalVms, finish_of

from .fake_modal import FakeModal, FakeProcess, FakeStream

pytestmark = pytest.mark.anyio

DNS = frozenset({NetworkGap.PROVIDER_DNS})
# What Modal's matching of names leaves wider than a request asks, besides its resolver.
NAMES = DNS | {NetworkGap.DOMAIN_FRONTING}
WILDCARDS = NAMES | {NetworkGap.WILDCARD_APEX}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> FakeModal:
    world = FakeModal()
    world.install(monkeypatch)
    return world


def _request(**changes: Any) -> HostRequest:
    return HostRequest(
        **{"cpus": 2, "memory_mb": 8192, "disk_gb": 100, "lifetime_s": 3600.0, **changes}
    )


# --- a request in Modal's terms -----------------------------------------------------------------


async def test_a_host_is_a_vm_sandbox_running_dockerd_with_hard_limits(world: FakeModal) -> None:
    async with ModalHosts(ModalVms(app_name="hosts")).host(_request(owner="sweep-7")) as host:
        (sandbox,) = world.sandboxes
        assert host.id == "sb-1"
        with anyio.fail_after(5):
            while not sandbox.execs:  # the first heartbeat, from the block's own task group
                await anyio.sleep(0.01)
    shell, flag, script = sandbox.command
    assert (shell, flag) == ("sh", "-c") and script.endswith("& exec dockerd"), (
        "the watch is left running, and the shell becomes the daemon"
    )
    assert "limit=300" in script and "kill -TERM $$" in script, "the watch ends dockerd"
    assert (("touch", HEARTBEAT_FILE), {"timeout": 30, "text": False}) in sandbox.execs
    options = sandbox.options
    assert options["runtime"] == "vm"
    assert options["timeout"] == 3600, "Modal ends the host at its lifetime by itself"
    assert options["cpu"] == (2, 2) and options["memory"] == (8192, 8192), (
        "pairs: a single number would be a reservation the host may exceed"
    )
    assert options["readiness_probe"] == ("docker", "info")
    assert options["tags"]["behaviors-role"] == "docker-host"
    assert options["tags"]["behaviors-owner"] == "sweep-7"
    tagged = datetime.fromisoformat(options["tags"]["behaviors-expires-at"])
    assert tagged == host.expires_at.replace(microsecond=0)
    assert world.lookups == [("hosts", {"create_if_missing": True, "environment_name": None})]
    assert world.log == ["create sb-1", "ready sb-1", "terminate sb-1"]


async def test_a_host_without_a_driver_timeout_runs_dockerd_alone(world: FakeModal) -> None:
    async with ModalHosts().host(_request(driver_timeout_s=None)):
        await anyio.sleep(0.01)
        (sandbox,) = world.sandboxes
    assert sandbox.command == ("dockerd",) and sandbox.execs == []
    with pytest.raises(UnsupportedCapabilityError, match="at least 15s"):
        async with ModalHosts().host(_request(driver_timeout_s=3.0)):
            pass
    assert len(world.sandboxes) == 1, "refused before a VM exists"


@pytest.mark.parametrize(
    ("network", "arguments"),
    [
        (HostNetwork.blocked(), {"block_network": True}),
        (
            HostNetwork.only("10.1.2.3/32", tolerate=DNS),
            {"outbound_cidr_allowlist": ["10.1.2.3/32"]},
        ),
        (
            HostNetwork.only(domains=("pypi.org", "*.pythonhosted.org"), tolerate=WILDCARDS),
            {"outbound_domain_allowlist": ["pypi.org", "*.pythonhosted.org"]},
        ),
        (
            HostNetwork.only("10.1.2.3/32", domains=("pypi.org",), tolerate=NAMES),
            {
                "outbound_cidr_allowlist": ["10.1.2.3/32"],
                "outbound_domain_allowlist": ["pypi.org"],
            },
        ),
        (HostNetwork.open(), {"outbound_cidr_allowlist": ["0.0.0.0/0"]}),
    ],
    ids=["blocked", "addresses", "names", "addresses and names", "open"],
)
async def test_each_network_policy_in_modals_terms(
    world: FakeModal, network: HostNetwork, arguments: dict[str, Any]
) -> None:
    async with ModalHosts().host(_request(network=network)):
        options = world.sandboxes[0].options
    network_options = {
        name: options[name]
        for name in ("block_network", "outbound_cidr_allowlist", "outbound_domain_allowlist")
        if name in options
    }
    assert network_options == arguments


async def test_an_allowlist_needs_the_resolver_gap_accepted(world: FakeModal) -> None:
    with pytest.raises(UnsupportedCapabilityError, match="leaves provider_dns reachable"):
        async with ModalHosts().host(_request(network=HostNetwork.only("10.1.2.3/32"))):
            raise AssertionError("never created")
    assert world.sandboxes == []


@pytest.mark.parametrize(
    ("domains", "tolerate", "left_open"),
    [
        (("pypi.org",), DNS, "domain_fronting"),
        (("*.pythonhosted.org",), DNS, "domain_fronting, wildcard_apex"),
        (("pypi.org", "*.pythonhosted.org"), NAMES, "wildcard_apex"),
    ],
)
async def test_names_need_the_gaps_of_modals_matching_accepted(
    world: FakeModal, domains: tuple[str, ...], tolerate: frozenset[NetworkGap], left_open: str
) -> None:
    """Modal matches a name on the TLS server name alone, and its wildcards take in the domain
    itself: wider than what a request asks, so nothing gets it without saying so."""
    network = HostNetwork.only(domains=domains, tolerate=tolerate)
    with pytest.raises(UnsupportedCapabilityError, match=f"leaves {left_open} reachable"):
        async with ModalHosts().host(_request(network=network)):
            raise AssertionError("never created")
    assert world.sandboxes == []


@pytest.mark.parametrize(
    ("changes", "problem"),
    [
        ({"lifetime_s": 25 * 3600.0}, "over its 86400s cap"),
        ({"disk_gb": 600}, "600 GB of disk is over its 504"),
        ({"memory_mb": 131072}, "over its 65536"),
    ],
)
async def test_more_than_modal_offers_is_refused_before_a_sandbox_exists(
    world: FakeModal, changes: dict[str, Any], problem: str
) -> None:
    with pytest.raises(UnsupportedCapabilityError, match=problem):
        async with ModalHosts().host(_request(**changes)):
            raise AssertionError("never created")
    assert world.sandboxes == []


async def test_a_host_boots_the_snapshot_a_request_names(world: FakeModal) -> None:
    async with ModalHosts().host(_request(image=HostImage("modal", "im-snapshot"))):
        assert world.sandboxes[0].options["image"].object_id == "im-snapshot"


async def test_a_host_otherwise_boots_ubuntu_with_docker_and_the_daemon_configuration(
    world: FakeModal,
) -> None:
    async with ModalHosts().host(_request()):
        image = world.sandboxes[0].options["image"]
    assert image.base == "ubuntu:24.04"
    script = "\n".join(image.commands)
    assert "docker-ce" in script and "docker-compose-plugin" in script
    assert '"no-new-privileges": true' in script and "10.200.0.0/14" in script
    assert '"userns-remap": "default"' in script


# --- lifetime and teardown ----------------------------------------------------------------------


async def test_the_block_is_cancelled_before_the_deadline_and_the_host_terminated(
    world: FakeModal, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(modal_hosts, "TEARDOWN_RESERVE_S", 0.9)
    with pytest.raises(HostExpired, match="sb-1 reached its deadline"):
        async with ModalHosts().host(_request(lifetime_s=1.0)):
            await anyio.sleep_forever()
    assert world.log[-1] == "terminate sb-1"


async def test_a_cancelled_block_terminates_the_host(world: FakeModal) -> None:
    with anyio.move_on_after(0.1) as scope:
        async with ModalHosts().host(_request()):
            await anyio.sleep_forever()
    assert scope.cancelled_caught
    assert world.log == ["create sb-1", "ready sb-1", "terminate sb-1"]


async def test_a_daemon_that_never_answers_fails_the_host_and_terminates_it(
    world: FakeModal,
) -> None:
    world.ready_error = TimeoutError("probe timed out")
    with pytest.raises(HostError, match="did not become ready"):
        async with ModalHosts().host(_request()):
            raise AssertionError("never ready")
    assert world.log[-1] == "terminate sb-1"


async def test_a_refused_create_is_a_host_error(world: FakeModal) -> None:
    world.create_error = RuntimeError("workspace over its sandbox limit")
    with pytest.raises(HostError, match="could not create a VM sandbox: RuntimeError: workspace"):
        async with ModalHosts().host(_request()):
            raise AssertionError("never created")


# --- using a host -------------------------------------------------------------------------------


def _commands(sandbox: Any) -> list[tuple[tuple[str, ...], dict[str, Any]]]:
    """What a test ran on a sandbox, without the heartbeats the host's block sends beside it
    (the first of which may land before or after the test's own command)."""
    return [call for call in sandbox.execs if call[0] != ("touch", HEARTBEAT_FILE)]


async def test_run_returns_the_commands_output_and_exit_code(world: FakeModal) -> None:
    async with ModalHosts().host(_request()) as host:
        sandbox = world.sandboxes[0]
        sandbox.next_process = FakeProcess(3, FakeStream(b"out"), FakeStream(b"err"))
        result = await host.run(["sh", "-c", "exit 3"], timeout_s=20.0, input=b"secret")
    assert (result.stdout, result.stderr, result.exit_code) == ("out", "err", 3)
    ((command, options),) = _commands(sandbox)
    assert command == ("sh", "-c", "exit 3") and options == {"timeout": 20, "text": False}
    assert sandbox.next_process.stdin.written == [b"secret"]
    assert sandbox.next_process.stdin.closed


async def test_an_exit_code_of_128_from_a_stopped_sandbox_is_not_the_commands(
    world: FakeModal,
) -> None:
    """Modal returns 128 from an exec whose sandbox was terminated under it."""
    async with ModalHosts().host(_request()) as host:
        sandbox = world.sandboxes[0]
        sandbox.next_process = FakeProcess(128)
        assert (await host.run(["true"])).exit_code == 128, "the command's own, while it runs"
        sandbox.exit_code = 137
        with pytest.raises(HostError, match="stopped while `true` ran"):
            await host.run(["true"])


async def test_a_snapshot_is_a_modal_image_kept_for_keep_s(world: FakeModal) -> None:
    async with ModalHosts().host(_request()) as host:
        image = await host.snapshot(keep_s=3600.0)
        kept = await host.snapshot()
    assert (image.provider, image.reference) == ("modal", "im-of-sb-1")
    assert image.expires_at is not None and kept.expires_at is None
    assert "snapshot sb-1 ttl=3600" in world.log and "snapshot sb-1 ttl=None" in world.log
    first, _ = _commands(world.sandboxes[0])[0]
    assert first == ("sync",), "flushed before the disk is captured"


# --- stops -------------------------------------------------------------------------------------


async def test_a_running_host_has_not_stopped_and_a_terminated_one_has(world: FakeModal) -> None:
    hosts = ModalHosts()
    async with hosts.host(_request()) as host:
        assert await hosts.stop(host.id) is None
    assert await hosts.stop(host.id) is not None


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        ("TIMEOUT", StopReason.LIFETIME),
        ("IDLE_TIMEOUT", StopReason.LIFETIME),
        ("TERMINATED", StopReason.RELEASED),
        ("SUCCESS", StopReason.GUEST_EXIT),
        ("FAILURE", StopReason.GUEST_EXIT),
        ("KERNEL_OOM_KILL", StopReason.OUT_OF_MEMORY),
        ("INTERNAL_FAILURE", StopReason.HOST_LOST),
        ("SOMETHING_NEW", StopReason.UNKNOWN),
        ("", StopReason.UNKNOWN),
    ],
)
def test_a_finished_sandboxes_status_is_translated(
    world: FakeModal, monkeypatch: pytest.MonkeyPatch, status: str, reason: StopReason
) -> None:
    monkeypatch.setattr(modal_vms, "_status", lambda sandbox: (status, "Modal's words"))
    world.install(monkeypatch)
    import modal

    sandbox: Any = modal.Sandbox.create("dockerd", app=None)
    assert classify_stop(finish_of(sandbox)) is None
    sandbox.exit_code = 124
    stop = classify_stop(finish_of(sandbox))
    assert stop is not None and (stop.reason, stop.exit_code) == (reason, 124)
    assert stop.detail == (f"{status}: Modal's words" if status else "Modal's words")


def test_a_status_that_cannot_be_read_leaves_the_exit_code(world: FakeModal) -> None:
    import modal

    sandbox: Any = modal.Sandbox.create("dockerd", app=None)
    sandbox.exit_code = 1
    stop = classify_stop(finish_of(sandbox))
    assert stop is not None
    assert (stop.reason, stop.detail) == (StopReason.UNKNOWN, "exit code 1")


def test_the_assembled_provider_builds_open_and_runs_blocked(world: FakeModal) -> None:
    provider = modal_docker_provider(app_name="hosts", cpus=4, memory_mb=16384, lifetime_s=7200.0)
    assert isinstance(provider.hosts, ModalHosts) and provider.hosts.vms.app_name == "hosts"
    assert provider.network == HostNetwork.blocked(), "nothing to tolerate: no interface at all"
    assert provider.egress_network == "allowlists", "a host with egress reaches only the grants"
    assert provider.egress_tolerate == WILDCARDS, "every gap of Modal's allowlist, by name"
    assert provider.hosts.limits.domain_gaps == WILDCARDS - DNS
    assert modal_docker_provider(egress_network=HostNetwork.open()).egress_network.kind == "open"  # type: ignore[union-attr]
    runtime = provider.request()
    assert (runtime.cpus, runtime.memory_mb, runtime.lifetime_s) == (4, 16384, 7200.0)
    stored = provider.images
    assert isinstance(stored, StoreImages), "images go through the installation's store"
    assert stored.store == ModalStore() and stored.vms.app_name == "hosts"
    named = modal_docker_provider(store=ModalStore(volume_name="mine")).images
    assert isinstance(named, StoreImages) and named.store.volume_name == "mine"
    images = modal_docker_provider(images="snapshot").images
    assert isinstance(images, SnapshotImages)
    assert images.build.network == HostNetwork.open()
    assert isinstance(images.index, ModalSnapshotIndex)
    local = modal_docker_provider(images="snapshot", shared_snapshots=False).images
    assert isinstance(local, SnapshotImages) and isinstance(local.index, InMemorySnapshotIndex)


async def test_the_snapshot_index_is_a_modal_dict(world: FakeModal) -> None:
    index = ModalSnapshotIndex(name="snapshots")
    assert await index.get("key") is None
    record = SnapshotRecord(HostImage("modal", "im-1", datetime(2027, 1, 1, tzinfo=UTC)), {"v": 1})
    await index.put("key", record)
    assert await ModalSnapshotIndex(name="snapshots").get("key") == record
    assert await ModalSnapshotIndex(name="others").get("key") is None
