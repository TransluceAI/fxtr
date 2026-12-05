"""The Modal store on real Modal (opt in: `pytest -m modal_integration`).

Needs a Modal token and the local `docker` CLI, as `test_modal_hosts_integration.py` does. Each
test uses a Volume and a Dict of its own, deleted at the end with every snapshot it cached; VMs
run in the `behaviors-docker-hosts` app.
"""

import gzip
import hashlib
import json
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from datetime import timedelta
from typing import Any, cast

import anyio
import anyio.to_thread
import pytest

from behaviors.rollouts.agents.containers import (
    EnvironmentSpec,
    PreparedEnvironment,
    ProviderPolicy,
)
from behaviors.rollouts.agents.hosts import HostedDockerProvider, NetworkGap, PinState
from behaviors.rollouts.agents.hosts.images import SnapshotRecord
from behaviors.rollouts.agents.modal_vm.hosts import ModalHosts
from behaviors.rollouts.agents.modal_vm.janitor import reclaim_once
from behaviors.rollouts.agents.modal_vm.store import (
    ArtifactRecord,
    ModalStore,
    artifact_dir,
    snapshot_cache_key,
)
from behaviors.rollouts.agents.modal_vm.store_images import StoreImages
from behaviors.rollouts.agents.modal_vm.vms import ModalVms

pytestmark = [pytest.mark.anyio, pytest.mark.modal_integration]

ALPINE = "alpine@sha256:d9e853e87e55526f6b2917df91a2115c36dd7c696a35be12163d44e6e2a4b6bc"
COMPOSE = f"""
services:
  agent:
    build: {{context: ./agent}}
    command: ["sleep", "infinity"]
    networks: [net]
    cpus: 1
    mem_limit: 1g
  peer:
    image: {ALPINE}
    command: ["sh", "-c", "while true; do echo pong | nc -l -p 7000; done"]
    networks: [net]
    cpus: 1
    mem_limit: 1g
networks:
  net: {{internal: true}}
"""
DOCKERFILE = (
    f"FROM {ALPINE}\nRUN echo built-on-the-build-host > /marker\n"
    "HEALTHCHECK --interval=1s CMD test -f /marker\n"
)
REACH = [
    "sh",
    "-c",
    # TCP, not ping: under userns-remap a container without NET_RAW can't ping.
    "for i in 1 2 3 4 5; do"
    ' [ "$(nc -w 3 peer 7000 </dev/null)" = pong ] && echo peer && break;'
    " sleep 1; done;"
    " wget -q -T 3 -O- http://1.1.1.1 >/dev/null 2>&1 && echo internet || echo cut-off",
]


def _delete_store(store: ModalStore) -> None:
    """Delete every snapshot the store cached, then its Dict and Volume."""
    import modal
    import modal.experimental

    claims = modal.Dict.from_name(store.dict_name)
    for key in list(claims.keys()):
        value = claims.get(key)
        if str(key).startswith("snapshot/") and isinstance(value, str):
            image_id = SnapshotRecord.from_json(value).image.reference
            cast(Any, modal.experimental).image_delete(image_id)  # blocking at run time
    modal.Dict.objects.delete(store.dict_name, allow_missing=True)
    modal.Volume.objects.delete(store.volume_name, allow_missing=True)


@pytest.fixture
async def store() -> AsyncIterator[ModalStore]:
    name = f"behaviors-store-test-{uuid.uuid4().hex[:8]}"
    store = ModalStore(volume_name=name, dict_name=name)
    try:
        yield store
    finally:
        with anyio.CancelScope(shield=True):
            await anyio.to_thread.run_sync(_delete_store, store)


def _provider(store: ModalStore, policy: ProviderPolicy = ProviderPolicy()) -> HostedDockerProvider:
    """A provider with fresh process state: a new step, sharing only the store."""
    vms = ModalVms()
    images = StoreImages(vms, store, policy=policy, build_cpus=2, build_memory_mb=4096)
    return HostedDockerProvider(
        ModalHosts(vms),
        images,
        cpus=2,
        memory_mb=4096,
        lifetime_s=1800.0,
        egress_tolerate=frozenset({NetworkGap.PROVIDER_DNS, NetworkGap.DOMAIN_FRONTING}),
    )


async def _run(provider: HostedDockerProvider, prepared: PreparedEnvironment) -> None:
    async with provider.environment(prepared) as environment:
        agent = environment.services["agent"]
        marker = await agent.exec(["cat", "/marker"])
        assert marker.stdout == "built-on-the-build-host\n", "the built image"
        reach = await agent.exec(REACH)
        assert reach.stdout.split() == ["peer", "cut-off"]


async def _check_layout(store: ModalStore, artifact_id: str, record: ArtifactRecord) -> None:
    """Through the Volume's API: each manifest is Docker v2s2 with its config intact (the built
    image's HEALTHCHECK kept), and each layer blob is gzip and matches its digest."""
    directory = artifact_dir(artifact_id)

    async def blob(digest: str) -> bytes:
        data = await store.read(f"{directory}/blobs/{digest.replace(':', '/')}")
        assert data is not None, digest
        assert "sha256:" + hashlib.sha256(data).hexdigest() == digest
        return data

    for name, (manifest_digest, config_digest) in record.images.items():
        manifest = json.loads(await blob(manifest_digest))
        assert manifest["mediaType"] == "application/vnd.docker.distribution.manifest.v2+json"
        config = json.loads(await blob(config_digest))
        if name == "agent":
            assert config["config"]["Healthcheck"]["Test"] == ["CMD-SHELL", "test -f /marker"]
        for layer in manifest["layers"]:
            assert layer["mediaType"] == "application/vnd.docker.image.rootfs.diff.tar.gzip"
            gzip.decompress(await blob(layer["digest"]))


@pytest.fixture
def timer() -> Iterator[dict[str, float]]:
    started = time.monotonic()
    marks: dict[str, float] = {}
    yield marks
    marks["total"] = time.monotonic() - started
    print({name: round(seconds, 1) for name, seconds in marks.items()})


async def test_a_spec_is_stored_once_and_runs_blocked_from_a_snapshot_or_the_store(
    store: ModalStore, timer: dict[str, float]
) -> None:
    """Built and stored once; run on a blocked VM; prepared again by a provider with fresh
    state without a rebuild; and, with the cached snapshot gone, loaded again from the Volume."""
    spec = EnvironmentSpec(
        {"compose.yaml": COMPOSE.encode(), "agent/Dockerfile": DOCKERFILE.encode()}
    )
    started = time.monotonic()
    prepared = await _provider(store).prepare(spec)
    timer["build and store"] = time.monotonic() - started
    (artifact_id,) = await store.artifact_ids()
    record = await store.record(artifact_id)
    assert record is not None and set(record.images) == {"agent", "peer"}
    for name, (manifest_digest, config_digest) in record.images.items():
        stored = prepared.stored[name]
        assert (stored.manifest_digest, stored.config_digest) == (manifest_digest, config_digest)
        assert prepared.images[name] == config_digest, "runs by its config digest, the image ID"
        assert manifest_digest != config_digest
    (pin,) = await store.pins()
    assert pin.state is PinState.ACTIVE and pin.artifacts == (artifact_id,)
    await _check_layout(store, artifact_id, record)

    started = time.monotonic()
    await _run(_provider(store), prepared)
    timer["first run (load, snapshot, run)"] = time.monotonic() - started

    started = time.monotonic()
    again = await _provider(store).prepare(spec)
    timer["second prepare"] = time.monotonic() - started
    assert again == prepared
    assert timer["second prepare"] < 30.0, "reused, not rebuilt"
    assert await store.artifact_ids() == [artifact_id]

    key = snapshot_cache_key(
        (stored.manifest_digest, stored.config_digest) for stored in prepared.stored.values()
    )
    cached = await store.cached_snapshot(key)
    assert cached is not None
    assert await store.forget_snapshot(key) == cached.image.reference
    started = time.monotonic()
    await _run(_provider(store), again)
    timer["run after the snapshot was deleted"] = time.monotonic() - started
    reloaded = await store.cached_snapshot(key)
    assert reloaded is not None and reloaded.image.reference != cached.image.reference
    assert await store.artifact_ids() == [artifact_id], "loaded from the Volume, not rebuilt"


async def test_a_service_granted_egress_reaches_only_its_allowlist(store: ModalStore) -> None:
    """The sidecar's image is stored and loaded with the services', the host of an environment
    with egress has a network, and the sidecar there lets the service reach the listed host and
    nothing else; its peer, without egress, still reaches nothing. The host itself is held to
    the same list from outside: a process on its own network, past every sidecar as one that
    escaped its container would be, reaches the listed host and nothing else either."""
    compose = COMPOSE.replace(
        'command: ["sleep", "infinity"]\n',
        'command: ["sleep", "infinity"]\n    x-egress: {allow: [pypi.org]}\n',
        1,
    )
    spec = EnvironmentSpec(
        {"compose.yaml": compose.encode(), "agent/Dockerfile": DOCKERFILE.encode()}
    )
    provider = _provider(store, ProviderPolicy(egress_ceiling=frozenset({"pypi.org"})))
    prepared = await provider.prepare(spec)
    assert prepared.stored_sidecar is not None
    assert prepared.sidecar_image == prepared.stored_sidecar.config_digest
    fetch = "wget -q -T 15 -O /dev/null https://{}/ && echo reached || echo refused"
    async with provider.environment(prepared) as environment:
        agent, peer = environment.services["agent"], environment.services["peer"]
        listed = await agent.exec(["sh", "-c", fetch.format("pypi.org")], timeout_s=60.0)
        other = await agent.exec(["sh", "-c", fetch.format("example.com")], timeout_s=60.0)
        reach = await agent.exec(REACH)
        cut_off = await peer.exec(["sh", "-c", fetch.format("pypi.org")], timeout_s=60.0)
        on_the_host = [
            await environment.connection.run(
                [
                    *("run", "--rm", "--userns=host", "--network", "host"),
                    *(environment.image_ids["agent"], "sh", "-c", fetch.format(name)),
                ],
                timeout_s=120.0,
            )
            for name in ("pypi.org", "example.com")
        ]
    assert (listed.stdout.strip(), other.stdout.strip()) == ("reached", "refused"), listed.stderr
    assert [stdout.strip() for _, stdout, _ in on_the_host] == ["reached", "refused"], on_the_host
    assert reach.stdout.split() == ["peer", "cut-off"], "peers by name, and 1.1.1.1 is not listed"
    assert cut_off.stdout.strip() == "refused", "a service without egress has no route"


async def test_the_janitor_reclaims_what_no_live_pin_keeps(store: ModalStore) -> None:
    """Artifacts written through the API (no VM): with a tiny idle period, an unpinned one and
    one whose pin was released are deleted, a pinned one is kept, and the released pin, past a
    tiny grace period, is deleted too."""
    store = replace(store, idle=timedelta(seconds=1))
    for artifact_id in ("unpinned", "pinned", "released"):
        await store.write_once(f"{artifact_dir(artifact_id)}/blobs/sha256/{'cc' * 32}", b"layer")
        await store.publish(
            ArtifactRecord(
                artifact_id,
                f"key-{artifact_id}",
                store.now(),
                {"agent": ("sha256:" + "aa" * 32, "sha256:" + "bb" * 32)},
                {},
            )
        )
    kept = await store.pin(["pinned"], purpose="test")
    ended = await store.pin(["released"], purpose="test")
    assert await store.release(ended.pin_id)
    await anyio.sleep(2)
    report = await reclaim_once(store, grace_s=2.0, pin_grace=timedelta(seconds=1))
    assert sorted(report.reclaimed) == ["released", "unpinned"], report
    assert report.deleted_pins == [ended.pin_id], "an ended pin is deleted after its grace"
    assert not report.failures, report
    assert await store.artifact_ids() == ["pinned"]
    assert await store.record("unpinned") is None
    assert await store.claimed("unpinned") is False, "the claim is removed after deleting"
    assert (await store.get(kept.pin_id)) == kept
