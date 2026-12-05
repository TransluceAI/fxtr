"""The Modal store (`store.py`) and its image step (`store_images.py`), against the fake Modal
client: pins and their checks, building into the store once and reusing it, and runtime images
as snapshots of a VM that loaded the store's copies and checked their IDs."""

import contextlib
import hashlib
import json
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import pytest

from behaviors.rollouts.agents.containers import (
    ContainerError,
    DockerConnection,
    DockerProvider,
    EnvironmentSpec,
    PreparedEnvironment,
    ProviderPolicy,
    StoredImage,
)
from behaviors.rollouts.agents.containers.compose_cli import RegistryAuth
from behaviors.rollouts.agents.containers.policy import admit
from behaviors.rollouts.agents.containers.prepared import STORED_SIDECAR
from behaviors.rollouts.agents.hosts import PinError, PinState
from behaviors.rollouts.agents.modal_vm.store import ArtifactRecord, ModalStore, artifact_dir
from behaviors.rollouts.agents.modal_vm.store_images import MOUNT, StoreImages
from behaviors.rollouts.agents.modal_vm.vms import ModalVm, ModalVms

from .env_specs import PINNED_ALPINE, compose_spec
from .fake_modal import FakeModal, FakeProcess, FakeSandbox, FakeStream, FakeVolume

pytestmark = pytest.mark.anyio

BUILT = "sha256:" + "b1" * 32
PULLED = "sha256:" + "f0" * 32
SIDECAR_PINNED = "gost@sha256:" + "5c" * 32
SIDECAR = "sha256:" + "5d" * 32
SPEC_YAML = (
    "services:\n  agent:\n    build: ./agent\n    network_mode: none\n"
    f"  peer:\n    image: {PINNED_ALPINE}\n    network_mode: none\n"
)


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _spec() -> EnvironmentSpec:
    return compose_spec(SPEC_YAML, {"agent/Dockerfile": f"FROM {PINNED_ALPINE}\n".encode()})


@dataclass
class Vms:
    """What the build and load VMs do, against the fake world's Volume.

    The build VM's daemon has `ids` (reference → image ID); a copy into the store writes a
    layout whose config digest is the image ID, unless `rewrite_config`. The load VM's daemon
    reports the IDs it loaded, or `load_ids` in their place."""

    world: FakeModal
    ids: dict[str, str] = field(
        default_factory=lambda: {BUILT: BUILT, PINNED_ALPINE: PULLED, SIDECAR_PINNED: SIDECAR}
    )
    rewrite_config: bool = False
    load_ids: list[str] | None = None
    copies: dict[str, list[tuple[str, str]]] = field(
        default_factory=dict[str, list[tuple[str, str]]]
    )
    loaded: dict[str, list[str]] = field(default_factory=dict[str, list[str]])

    def _volume(self, sandbox: FakeSandbox) -> FakeVolume:
        return sandbox.options["volumes"][MOUNT]

    def _path(self, path: str) -> str:
        return path.removeprefix(MOUNT + "/")

    def __call__(self, sandbox: FakeSandbox, command: tuple[str, ...]) -> FakeProcess:
        blocked = sandbox.options.get("block_network", False)
        if command[:3] == ("docker", "image", "inspect"):
            references = command[5:]
            if not blocked:
                found = [self.ids[r] for r in references]
            else:
                found = self.load_ids or [
                    r for r in references if r in self.loaded.get(sandbox.object_id, [])
                ]
                if len(found) != len(references):
                    return FakeProcess(1, stderr=FakeStream(b"No such image"))
            return FakeProcess(0, FakeStream(("\n".join(found) + "\n").encode()))
        if command[0] == "skopeo":
            assert command[2:5] == ("--quiet", "--format", "v2s2"), "gzip layers, config intact"
            source, destination = command[-2], command[-1]
            layout, name = destination.removeprefix("oci:").rsplit(":", 1)
            if source.startswith("docker://"):  # from a registry: its config is the image ID
                assert "--authfile" in command
                image_id = self.ids[source.removeprefix("docker://")]
            else:
                image_id = source.removeprefix("docker-daemon:")
            self.copies.setdefault(self._path(layout), []).append((name, image_id))
            return FakeProcess(0)
        if command[0] == "python3":
            return self._write_layout(sandbox, self._path(command[-1]))
        if command[0] == "bash":
            directory = self._path(command[-1])
            index = json.loads(self._volume(sandbox).files[f"{directory}/index.json"][0])
            for descriptor in index["manifests"]:
                manifest_path = f"{directory}/blobs/{descriptor['digest'].replace(':', '/')}"
                manifest = json.loads(self._volume(sandbox).files[manifest_path][0])
                self.loaded.setdefault(sandbox.object_id, []).append(manifest["config"]["digest"])
            return FakeProcess(0)
        return FakeProcess(0)

    def _write_layout(self, sandbox: FakeSandbox, directory: str) -> FakeProcess:
        volume = self._volume(sandbox)
        descriptors: list[dict[str, Any]] = []
        images: dict[str, list[str]] = {}
        for name, image_id in self.copies[directory]:
            config = "sha256:" + "99" * 32 if self.rewrite_config else image_id
            manifest = json.dumps({"config": {"digest": config}, "layers": []}).encode()
            digest = _digest(manifest)
            volume.write(f"{directory}/blobs/{digest.replace(':', '/')}", manifest)
            volume.write(f"{directory}/blobs/{config.replace(':', '/')}", b"{}")
            annotations = {"org.opencontainers.image.ref.name": name}
            descriptors.append({"digest": digest, "annotations": annotations})
            images[name] = [digest, config]
        volume.write(f"{directory}/index.json", json.dumps({"manifests": descriptors}).encode())
        volume.write(f"{directory}/oci-layout", b"{}")
        volume.write(f"{directory}/manifest.json", b"[]")
        sizes = {
            path.removeprefix(directory + "/"): len(data)
            for path, (data, _) in volume.files.items()
            if path.startswith(directory + "/")
        }
        output = json.dumps({"images": images, "sizes": sizes}).encode()
        return FakeProcess(0, FakeStream(output))


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> FakeModal:
    world = FakeModal()
    world.install(monkeypatch)
    return world


@pytest.fixture
def vms(world: FakeModal, monkeypatch: pytest.MonkeyPatch) -> Vms:
    """The VMs' behaviour, a daemon connection to nowhere, and a `DockerProvider.prepare` that
    records the built image by its ID and the pulled one by its pinned reference."""
    responder = Vms(world)
    world.responder = responder

    @contextlib.asynccontextmanager
    async def connection(vm: ModalVm) -> AsyncIterator[DockerConnection]:
        yield DockerConnection()

    async def prepare(provider: DockerProvider, spec: EnvironmentSpec) -> PreparedEnvironment:
        admitted = admit(spec, provider.policy)
        egress = any(grant.egress is not None for grant in admitted.values())
        return PreparedEnvironment(
            spec=spec,
            admitted=admitted,
            platform="linux/amd64",
            images={"agent": BUILT, "peer": PINNED_ALPINE},
            sidecar_image=SIDECAR_PINNED if egress else None,
            recipes={"agent": "agent-recipe"},
        )

    monkeypatch.setattr(ModalVm, "docker_connection", connection)
    monkeypatch.setattr(DockerProvider, "prepare", prepare)
    return responder


def _store(world: FakeModal, **changes: Any) -> ModalStore:
    fields: dict[str, Any] = {"volume_name": "images", "dict_name": "images"}
    return ModalStore(**{**fields, "clock": lambda: world.now, **changes})


def _step(world: FakeModal, store: ModalStore | None = None) -> StoreImages:
    return StoreImages(ModalVms(app_name="hosts"), store or _store(world))


def _files(world: FakeModal) -> dict[str, tuple[bytes, int]]:
    return world.volume("images").files


@contextlib.contextmanager
def _no_new_sandboxes(world: FakeModal) -> Iterator[None]:
    before = len(world.sandboxes)
    yield
    assert len(world.sandboxes) == before, "no VM was needed"


async def _publish(store: ModalStore, artifact_id: str) -> None:
    await store.publish(
        ArtifactRecord(artifact_id, "key", store.now(), {"agent": (BUILT, BUILT)}, {})
    )


# --- pins ---------------------------------------------------------------------------------------


async def test_a_pin_of_a_published_artifact_is_active_until_released(world: FakeModal) -> None:
    store = _store(world)
    await _publish(store, "a1")
    pin = await store.pin(["a1"], purpose="sweep", owner="me")
    assert pin.state is PinState.ACTIVE and pin.artifacts == ("a1",)
    assert {f"pins/{pin.pin_id}.json", f"pins/{pin.pin_id}.active"} <= set(_files(world))
    assert await store.get(pin.pin_id) == pin
    assert await store.release(pin.pin_id)
    released = await store.get(pin.pin_id)
    assert released is not None and released.state is PinState.RELEASED
    assert await store.release(pin.pin_id), "releasing again is a success"
    assert not await store.release("nothing-by-that-id")
    assert await store.get("nothing-by-that-id") is None


@pytest.mark.parametrize("why", ["unpublished", "claimed", "late"])
async def test_a_pin_that_cannot_keep_its_artifacts_is_abandoned(
    world: FakeModal, why: str
) -> None:
    calls: list[None] = []

    def slow_clock() -> Any:  # 9 minutes pass after the pin is written
        calls.append(None)
        return world.now + (timedelta(minutes=9) if len(calls) > 1 else timedelta())

    store = _store(world, clock=slow_clock) if why == "late" else _store(world)
    if why != "unpublished":
        await _store(world).publish(
            ArtifactRecord("a1", "key", world.now, {"agent": (BUILT, BUILT)}, {})
        )
    if why == "claimed":
        assert await store.claim("a1")
    message = {
        "unpublished": "isn't in the store",
        "claimed": "being reclaimed",
        "late": "deadline",
    }
    with pytest.raises(PinError, match=message[why]):
        await store.pin(["a1"], purpose="sweep")
    (record,) = [name for name in _files(world) if name.endswith(".json") and "pins/" in name]
    pin = await _store(world).get(record.removeprefix("pins/").removesuffix(".json"))
    assert pin is not None and pin.state is PinState.ABANDONED
    assert not any(name.endswith(".active") for name in _files(world))


async def test_a_record_is_written_once(world: FakeModal) -> None:
    store = _store(world)
    await _publish(store, "a1")
    with pytest.raises(FileExistsError):
        await _publish(store, "a1")


# --- prepare ------------------------------------------------------------------------------------


async def test_a_spec_is_built_into_the_store_once(world: FakeModal, vms: Vms) -> None:
    step = _step(world)
    prepared = await step.prepare(_spec())
    (build,) = world.sandboxes
    assert build.options["outbound_cidr_allowlist"] == ["0.0.0.0/0"], "builds reach their sources"
    mount = build.options["volumes"][MOUNT]
    assert mount.writable and mount.name == "images"
    assert prepared.images == {"agent": BUILT, "peer": PULLED}, "each runs by its config digest"
    agent, peer = prepared.stored["agent"], prepared.stored["peer"]
    assert agent.artifact_id == peer.artifact_id and agent.store == "modal-volume:images"
    assert (agent.config_digest, peer.config_digest) == (BUILT, PULLED)
    assert prepared.recipes == {"agent": "agent-recipe"}
    directory = artifact_dir(agent.artifact_id)
    record = await step.store.record(agent.artifact_id)
    assert record is not None and record.manifest["stored"] == {
        name: stored.to_json() for name, stored in prepared.stored.items()
    }
    assert f"{directory}/last_used" in _files(world)
    (pin,) = await step.store.pins()
    assert pin.state is PinState.ACTIVE and pin.artifacts == (agent.artifact_id,)
    assert pin.expires_at == world.now + timedelta(hours=24)
    assert build.exit_code is not None, "the build VM is terminated"

    with _no_new_sandboxes(world):
        again = await _step(world).prepare(_spec())
    assert again == prepared, "a fresh step with the same store reuses the artifact"
    assert len(await step.store.pins()) == 2, "and pins it again"


@pytest.mark.parametrize("why", ["record gone", "claimed", "index lost"])
async def test_an_artifact_that_cannot_be_pinned_is_built_again(
    world: FakeModal, vms: Vms, why: str
) -> None:
    step = _step(world)
    first = await step.prepare(_spec())
    artifact_id = first.stored["agent"].artifact_id
    if why == "record gone":
        world.volume("images").remove_file(f"{artifact_dir(artifact_id)}/record.json")
    elif why == "claimed":
        await step.store.claim(artifact_id)
    else:
        world.dicts["images"].clear()
    second = await _step(world).prepare(_spec())
    assert len(world.sandboxes) == 2, "built again"
    assert second.stored["agent"].artifact_id != artifact_id


async def test_the_sidecar_of_a_service_with_egress_is_stored_and_loaded_with_the_services(
    world: FakeModal, vms: Vms
) -> None:
    spec = compose_spec(
        SPEC_YAML.replace("network_mode: none", "x-egress: {allow: [pypi.org]}", 1),
        {"agent/Dockerfile": f"FROM {PINNED_ALPINE}\n".encode()},
    )
    policy = ProviderPolicy(egress_ceiling=frozenset({"pypi.org"}))
    step = StoreImages(ModalVms(app_name="hosts"), _store(world), policy=policy)
    prepared = await step.prepare(spec)
    sidecar = prepared.stored_sidecar
    assert sidecar is not None and prepared.sidecar_image == sidecar.config_digest == SIDECAR
    assert sidecar.artifact_id == prepared.stored["agent"].artifact_id, "one artifact per build"
    assert set(prepared.images) == {"agent", "peer"}, "the sidecar is not a service"
    record = await step.store.record(sidecar.artifact_id)
    assert record is not None and set(record.images) == {"agent", "peer", STORED_SIDECAR}
    await step.boot_image(prepared)
    (loaded,) = vms.loaded.values()
    assert sorted(loaded) == sorted([BUILT, PULLED, SIDECAR]), "loaded and checked with the rest"
    with _no_new_sandboxes(world):
        assert await StoreImages(step.vms, _store(world), policy=policy).prepare(spec) == prepared
    without = await _step(world).prepare(_spec())
    assert without.stored["agent"].artifact_id != sidecar.artifact_id, (
        "another grant, another build"
    )


async def test_a_copy_that_changes_an_image_is_refused(world: FakeModal, vms: Vms) -> None:
    vms.rewrite_config = True
    with pytest.raises(ContainerError, match="the store changed the images of agent"):
        await _step(world).prepare(_spec())
    assert not any(name.endswith("record.json") for name in _files(world)), "never published"


ECR = "111122223333.dkr.ecr.us-west-2.amazonaws.com/behaviors/artifacts/e1"


def _in_ecr(vms: Vms) -> PreparedEnvironment:
    """The spec as EC2 prepares it: each service run from the registry by its manifest digest."""
    spec = _spec()
    stored = {
        name: StoredImage(ECR, "e1", _digest(f"{name} manifest".encode()), config)
        for name, config in (("agent", BUILT), ("peer", PULLED))
    }
    for s in stored.values():
        vms.ids[f"{ECR}@{s.manifest_digest}"] = s.config_digest
    return PreparedEnvironment(
        spec=spec,
        admitted=admit(spec, ProviderPolicy()),
        platform="linux/amd64",
        images={name: f"{s.store}@{s.manifest_digest}" for name, s in stored.items()},
        recipes={"agent": "agent-recipe"},
        stored=stored,
    )


async def test_an_environment_stored_in_a_registry_is_copied_into_the_store(
    world: FakeModal, vms: Vms
) -> None:
    source = _in_ecr(vms)
    step = _step(world)
    copied = await step.copy_in(source, {ECR: RegistryAuth(ECR.partition("/")[0], "AWS", "t")})
    assert copied.images == {"agent": BUILT, "peer": PULLED}, "each runs by its config digest"
    assert {s.store for s in copied.stored.values()} == {"modal-volume:images"}
    assert (copied.spec, copied.admitted, copied.recipes) == (
        source.spec,
        source.admitted,
        source.recipes,
    )
    (copy,) = world.sandboxes
    assert copy.options["outbound_cidr_allowlist"] == ["0.0.0.0/0"], "it reaches the registry"
    (pin,) = await step.store.pins()
    assert pin.artifacts == (copied.stored["agent"].artifact_id,)
    with pytest.raises(PinError):
        await step.store.pin(["e1"], purpose="nothing of that name here")


async def test_a_copy_in_brings_the_sidecar_of_an_environment_with_egress(
    world: FakeModal, vms: Vms
) -> None:
    """On EC2 the sidecar is an import of its own, in its own repository; the copy holds it in
    the one artifact, and the copied environment runs it by its config digest."""
    spec = compose_spec(
        SPEC_YAML.replace("network_mode: none", "x-egress: {allow: [pypi.org]}", 1),
        {"agent/Dockerfile": f"FROM {PINNED_ALPINE}\n".encode()},
    )
    plain = _in_ecr(vms)
    repository = ECR.replace("/e1", "/s9")
    sidecar = StoredImage(repository, "s9", _digest(b"sidecar manifest"), SIDECAR)
    vms.ids[f"{repository}@{sidecar.manifest_digest}"] = SIDECAR
    source = PreparedEnvironment(
        spec=spec,
        admitted=admit(spec, ProviderPolicy(egress_ceiling=frozenset({"pypi.org"}))),
        platform="linux/amd64",
        images=plain.images,
        sidecar_image=f"{repository}@{sidecar.manifest_digest}",
        stored=plain.stored,
        stored_sidecar=sidecar,
    )
    auth = RegistryAuth(ECR.partition("/")[0], "AWS", "t")
    with pytest.raises(ContainerError, match="no credentials to read .*/s9"):
        await _step(world).copy_in(source, {ECR: auth})
    copied = await _step(world).copy_in(source, {ECR: auth, repository: auth})
    assert copied.sidecar_image == SIDECAR and copied.stored_sidecar is not None
    assert copied.stored_sidecar.artifact_id == copied.stored["agent"].artifact_id
    assert copied.stored_sidecar.store == "modal-volume:images"
    assert set(copied.images) == {"agent", "peer"}


async def test_a_copy_in_without_credentials_or_with_another_image_is_refused(
    world: FakeModal, vms: Vms
) -> None:
    source = _in_ecr(vms)
    with pytest.raises(ContainerError, match="no credentials"):
        await _step(world).copy_in(source, {})
    assert world.sandboxes == [], "refused before any VM"
    vms.rewrite_config = True
    auth = {ECR: RegistryAuth(ECR.partition("/")[0], "AWS", "t")}
    with pytest.raises(ContainerError, match="the store changed the images"):
        await _step(world).copy_in(source, auth)
    assert not any(name.endswith("record.json") for name in _files(world)), "never published"


# --- boot_image ---------------------------------------------------------------------------------


async def test_runtime_images_are_snapshots_of_a_blocked_vm_that_loaded_the_store(
    world: FakeModal, vms: Vms
) -> None:
    step = _step(world, _store(world, idle=timedelta(days=3)))
    prepared = await step.prepare(_spec())
    image = await step.boot_image(prepared)
    assert image is not None and image.reference == "im-of-sb-2"
    load = world.sandboxes[1]
    assert load.options["block_network"] is True
    assert not load.options["volumes"][MOUNT].writable, "the store is mounted read-only"
    assert f"snapshot sb-2 ttl={3 * 24 * 3600}" in world.log, "kept no longer than the idle period"
    assert sorted(vms.loaded["sb-2"]) == sorted([BUILT, PULLED])
    with _no_new_sandboxes(world):
        assert await _step(world).boot_image(prepared) == image, "the snapshot is cached"


async def test_a_loaded_image_whose_id_is_not_its_config_digest_fails(
    world: FakeModal, vms: Vms
) -> None:
    step = _step(world)
    prepared = await step.prepare(_spec())
    vms.load_ids = [BUILT, "sha256:" + "00" * 32]
    with pytest.raises(ContainerError, match="aren't their recorded config digests"):
        await step.boot_image(prepared)
    assert not any("snapshot" in line for line in world.log)


async def test_a_reclaimed_artifact_cannot_boot(world: FakeModal, vms: Vms) -> None:
    step = _step(world)
    prepared = await step.prepare(_spec())
    world.volume("images").remove_file(artifact_dir(prepared.stored["agent"].artifact_id), True)
    with pytest.raises(ContainerError, match="no longer in modal-volume:images"):
        await step.boot_image(prepared)


async def test_only_this_stores_images_can_boot(world: FakeModal, vms: Vms) -> None:
    prepared = await _step(world).prepare(_spec())
    with pytest.raises(ContainerError, match="are in modal-volume:images, not modal-volume:other"):
        await _step(world, ModalStore(volume_name="other")).boot_image(prepared)
    unstored = PreparedEnvironment(
        spec=prepared.spec,
        admitted=prepared.admitted,
        platform=prepared.platform,
        images=prepared.images,
    )
    with pytest.raises(ContainerError, match="aren't in a store"):
        await _step(world).boot_image(unstored)
