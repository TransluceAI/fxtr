"""Unit tests for prepared environments: what a record must hold, that starting one never builds
or substitutes anything, and that its manifest restores it exactly."""

import json

import pytest

from behaviors.rollouts.agents.containers import (
    ContainerError,
    DockerConnection,
    DockerProvider,
    EnvironmentSpec,
    EnvironmentSpecError,
    PreparedEnvironment,
    ProviderPolicy,
    StoredImage,
)
from behaviors.rollouts.agents.containers import docker as docker_module
from behaviors.rollouts.agents.containers.dockerfile import is_digest_pinned
from behaviors.rollouts.agents.containers.policy import admit
from behaviors.rollouts.agents.containers.prepared import STORED_SIDECAR, is_immutable_reference

from .env_specs import compose_spec

_PINNED = "alpine@sha256:" + "ab" * 32
_IMAGE_ID = "sha256:" + "cd" * 32
_SIDECAR = "gost@sha256:" + "ef" * 32


def _spec(egress: str = "network_mode: none") -> EnvironmentSpec:
    return compose_spec(
        "services:\n  agent:\n    build: ./agent\n    " + egress + "\n"
        f"  db:\n    image: {_PINNED}\n    network_mode: none\n",
        {"agent/Dockerfile": f"FROM {_PINNED}\n".encode()},
    )


def _prepared(
    policy: ProviderPolicy = ProviderPolicy(), **overrides: object
) -> PreparedEnvironment:
    spec = _spec()
    fields: dict[str, object] = {
        "spec": spec,
        "admitted": admit(spec, policy),
        "platform": "linux/arm64",
        "images": {"agent": _IMAGE_ID, "db": _PINNED},
    }
    fields.update(overrides)
    return PreparedEnvironment(**fields)  # type: ignore[arg-type]


def test_a_prepared_environment_names_an_immutable_image_for_every_service() -> None:
    assert _prepared().images["db"] == _PINNED
    with pytest.raises(ContainerError, match="agent=agent-env:latest"):
        _prepared(images={"agent": "agent-env:latest", "db": _PINNED})
    with pytest.raises(ContainerError, match="exactly the spec's services"):
        _prepared(images={"agent": _IMAGE_ID})


def test_a_prepared_environment_cannot_be_changed_after_construction() -> None:
    images = {"agent": _IMAGE_ID, "db": _PINNED}
    prepared = _prepared(images=images)
    images["agent"] = "agent-env:latest"  # the caller's own dictionary, not the record's
    assert prepared.images["agent"] == _IMAGE_ID
    with pytest.raises(TypeError):
        prepared.images["agent"] = "agent-env:latest"  # type: ignore[index]
    service = prepared.spec.compose.services["agent"]
    with pytest.raises(TypeError):
        prepared.spec.files["agent/Dockerfile"] = b"FROM elsewhere\n"  # type: ignore[index]
    with pytest.raises(TypeError):
        service.normalized["command"] = ["sh"]  # type: ignore[index]


_MANIFEST = "sha256:" + "ef" * 32
_CONFIG = "sha256:" + "12" * 32


def _stored(config: str = _CONFIG, manifest: str = _MANIFEST) -> StoredImage:
    return StoredImage("modal-volume:images", "artifact-1", manifest, config)


def test_stored_copies_are_named_for_every_service_or_none() -> None:
    assert _prepared().stored == {}, "a local daemon keeps no copy"
    both = _prepared(
        images={"agent": _CONFIG, "db": _CONFIG}, stored={"agent": _stored(), "db": _stored()}
    )
    assert both.stored["agent"].artifact_id == "artifact-1"
    with pytest.raises(ContainerError, match="for every service .* or for none"):
        _prepared(images={"agent": _CONFIG, "db": _PINNED}, stored={"agent": _stored()})
    with pytest.raises(TypeError):
        both.stored["agent"] = _stored()  # type: ignore[index]


def test_a_service_runs_its_stored_copy_by_config_or_manifest_digest() -> None:
    by_config = {"agent": _CONFIG, "db": _CONFIG}
    by_manifest = {"agent": f"registry.example/repo@{_MANIFEST}", "db": _CONFIG}
    for images in (by_config, by_manifest):
        _prepared(images=images, stored={"agent": _stored(), "db": _stored()})
    with pytest.raises(ContainerError, match="must run its stored copy.*agent=sha256:cdcd"):
        _prepared(
            images={"agent": _IMAGE_ID, "db": _CONFIG},
            stored={"agent": _stored(), "db": _stored()},
        )


def test_the_sidecar_has_a_stored_copy_exactly_when_the_services_do() -> None:
    spec = _spec(egress="x-egress: full")
    fields: dict[str, object] = {
        "spec": spec,
        "admitted": admit(spec, ProviderPolicy(allow_full=True)),
        "platform": "linux/amd64",
    }
    local = {"images": {"agent": _IMAGE_ID, "db": _PINNED}, "sidecar_image": _SIDECAR}
    stored = {
        "images": {"agent": _CONFIG, "db": _CONFIG},
        "stored": {"agent": _stored(), "db": _stored()},
        "sidecar_image": _IMAGE_ID,
    }
    sidecar = _stored(config=_IMAGE_ID)
    assert PreparedEnvironment(**fields, **local).stored_by_name() == {}  # type: ignore[arg-type]
    kept = PreparedEnvironment(**fields, **stored, stored_sidecar=sidecar)  # type: ignore[arg-type]
    assert kept.stored_by_name() == {**kept.stored, STORED_SIDECAR: sidecar}
    for wrong in (
        {**local, "stored_sidecar": sidecar},  # a copy of the sidecar alone
        stored,  # stored services whose sidecar has no copy
    ):
        with pytest.raises(ContainerError, match="stored copy of its sidecar exactly when"):
            PreparedEnvironment(**fields, **wrong)  # type: ignore[arg-type]
    with pytest.raises(ContainerError, match="the sidecar must run its stored copy"):
        PreparedEnvironment(**fields, **stored, stored_sidecar=_stored())  # type: ignore[arg-type]


def test_a_stored_image_names_its_store_artifact_and_digests() -> None:
    with pytest.raises(ContainerError, match="config_digest must be a sha256 digest"):
        _stored(config="abc")
    with pytest.raises(ContainerError, match="needs its store and artifact"):
        StoredImage("", "artifact-1", _MANIFEST, _CONFIG)
    assert StoredImage.from_json(_stored().to_json()) == _stored()


def test_a_service_named_like_the_sidecar_is_still_validated() -> None:
    spec = compose_spec(f"services:\n  sidecar:\n    image: {_PINNED}\n    x-egress: full\n")
    admitted = admit(spec, ProviderPolicy(allow_full=True))
    with pytest.raises(ContainerError, match="sidecar=alpine:latest"):
        PreparedEnvironment(
            spec=spec,
            admitted=admitted,
            platform="linux/arm64",
            images={"sidecar": "alpine:latest"},
            sidecar_image=_SIDECAR,
        )


def test_a_service_with_egress_needs_the_sidecar_image() -> None:
    spec = _spec(egress="x-egress: full")
    admitted = admit(spec, ProviderPolicy(allow_full=True))
    images = {"agent": _IMAGE_ID, "db": _PINNED}
    with pytest.raises(ContainerError, match="sidecar"):
        PreparedEnvironment(spec=spec, admitted=admitted, platform="linux/arm64", images=images)
    PreparedEnvironment(
        spec=spec, admitted=admitted, platform="linux/arm64", images=images, sidecar_image=_SIDECAR
    )


@pytest.fixture
def daemon(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """A stand-in daemon: its platform and whether the prepared images are on it. Building is a
    failure, since starting a prepared environment must never build."""
    state: dict[str, object] = {"platform": "linux/arm64", "present": True}

    async def no_requirements(connection: object) -> None:
        return None

    async def platform(connection: object) -> str:
        return str(state["platform"])

    async def images_present(connection: object, references: object) -> bool:
        return bool(state["present"])

    async def build(self: object, spec: object) -> None:
        raise AssertionError("starting a prepared environment built something")

    monkeypatch.setattr(docker_module, "_ensure_requirements", no_requirements)
    monkeypatch.setattr(docker_module, "_platform", platform)
    monkeypatch.setattr(docker_module, "_images_present", images_present)
    monkeypatch.setattr(DockerProvider, "build", build)
    return state


@pytest.mark.anyio
async def test_a_missing_prepared_image_is_an_error_not_a_rebuild(
    daemon: dict[str, object],
) -> None:
    daemon["present"] = False
    with pytest.raises(ContainerError, match="prepare it again"):
        await DockerProvider(connection=DockerConnection()).start(_prepared())


@pytest.mark.anyio
async def test_a_prepared_environment_must_match_the_daemon_and_the_policy(
    daemon: dict[str, object],
) -> None:
    provider = DockerProvider(connection=DockerConnection())
    daemon["platform"] = "linux/amd64"
    with pytest.raises(ContainerError, match="prepared for linux/arm64"):
        await provider.start(_prepared())
    daemon["platform"] = "linux/arm64"
    for other in (ProviderPolicy(default_cpus=0.5), ProviderPolicy(no_new_privileges=False)):
        with pytest.raises(EnvironmentSpecError, match="different grants or execution settings"):
            await DockerProvider(policy=other, connection=DockerConnection()).start(_prepared())


def test_a_manifest_restores_the_prepared_environment_exactly() -> None:
    from behaviors.rollouts.agents.containers.policy import AdmittedService
    from behaviors.rollouts.agents.containers.prepared import from_manifest, to_manifest
    from behaviors.rollouts.agents.containers.spec import EgressAllow, EgressFull

    spec = compose_spec(
        "services:\n"
        "  a:\n    image: alpine@sha256:" + "ab" * 32 + "\n    x-egress: {allow: [pypi.org]}\n"
        "  b:\n    image: alpine@sha256:" + "ab" * 32 + "\n    x-egress: full\n"
    )
    prepared = PreparedEnvironment(
        spec=spec,
        admitted={
            "a": AdmittedService(
                cpus=1.5,
                memory_mb=2048,
                egress=EgressAllow(
                    allow=("pypi.org",), provider_tools=frozenset({"web_search", "mcp"})
                ),
            ),
            "b": AdmittedService(cpus=2.0, memory_mb=4096, egress=EgressFull()),
        },
        platform="linux/arm64",
        images={"a": "r/a@sha256:" + "1" * 64, "b": "r/b@sha256:" + "2" * 64},
        no_new_privileges=False,
        sidecar_image="gost@sha256:" + "3" * 64,
    )
    data = json.loads(json.dumps(to_manifest(prepared)))
    assert from_manifest(spec, data) == prepared
    assert from_manifest(spec, data).admitted["a"].egress == prepared.admitted["a"].egress
    stored = PreparedEnvironment(
        spec=spec,
        admitted=prepared.admitted,
        platform="linux/amd64",
        images={"a": _CONFIG, "b": _CONFIG},
        sidecar_image=_IMAGE_ID,
        stored={"a": _stored(), "b": _stored()},
        stored_sidecar=_stored(config=_IMAGE_ID),
    )
    assert from_manifest(spec, json.loads(json.dumps(to_manifest(stored)))) == stored
    other = compose_spec(
        "services:\n  a:\n    image: alpine@sha256:" + "ab" * 32 + "\n    network_mode: none\n"
    )
    with pytest.raises(ContainerError, match="different spec"):
        from_manifest(other, data)


def test_an_image_reference_followed_by_a_newline_is_not_immutable() -> None:
    # Unstripped command output, say. `$` alone would match before the newline.
    for reference in (_IMAGE_ID, _PINNED):
        assert is_immutable_reference(reference)
        assert not is_immutable_reference(reference + "\n")
    assert is_digest_pinned(_PINNED) and not is_digest_pinned(_PINNED + "\n")
    with pytest.raises(ContainerError, match="digests or image IDs"):
        _prepared(images={"agent": _IMAGE_ID + "\n", "db": _PINNED})
