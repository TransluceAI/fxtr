"""Unit tests for the Docker provider's generated compose file and its controlled environment."""

import json
import os
from pathlib import Path
from typing import cast

import pytest
import yaml

from behaviors.rollouts.agents.containers import (
    EgressRelay,
    ProviderPolicy,
    UnsupportedCapabilityError,
    compose_cli,
)
from behaviors.rollouts.agents.containers.egress import EGRESS_SIDECAR_IMAGE
from behaviors.rollouts.agents.containers.overlay import OverlayOptions, render_overlay
from behaviors.rollouts.agents.containers.policy import admit
from behaviors.rollouts.agents.containers.spec import EnvironmentSpec
from behaviors.types.json import JSONObject

from .env_specs import (
    PINNED_ALPINE,
    PINNED_POSTGRES,
    compose_spec,
    one_service_spec,
    two_service_spec,
)

_POLICY = ProviderPolicy(egress_ceiling=frozenset({"pypi.org", "10.9.0.0/16"}), allow_full=True)


def _overlay(spec: EnvironmentSpec, **overrides: object) -> JSONObject:
    options = OverlayOptions(
        project="p1",
        admitted=admit(spec, _POLICY),
        internal_cidrs={
            network: f"172.3{index}.0.0/16" for index, network in enumerate(spec.compose.networks)
        },
        images={
            name: f"agent-env:{name}tag" for name, svc in spec.compose.services.items() if svc.build
        },
        sidecar_cpus=1.0,
        sidecar_memory_mb=256,
        **overrides,  # type: ignore[arg-type]
    )
    return render_overlay(spec, options)


def _service(document: JSONObject, name: str) -> JSONObject:
    return cast(JSONObject, cast(JSONObject, document["services"])[name])


def test_allowlisted_service_gets_a_sidecar_and_joins_its_namespace() -> None:
    document = _overlay(two_service_spec())
    agent = _service(document, "agent")
    sidecar = _service(document, "egress-agent")
    assert agent["network_mode"] == "service:egress-agent"
    assert "networks" not in agent
    assert cast(JSONObject, agent["depends_on"])["egress-agent"] == {
        "condition": "service_healthy",
        "required": True,
    }
    assert agent["image"] == "agent-env:agenttag" and "build" not in agent
    assert sidecar["image"] == EGRESS_SIDECAR_IMAGE
    assert sidecar["cap_add"] == ["NET_ADMIN"]
    assert cast(JSONObject, sidecar["healthcheck"])["test"] == [
        "CMD",
        "test",
        "-f",
        "/tmp/egress-ready",
    ]
    # The sidecar carries the service's networks and answers to its name on them.
    assert cast(JSONObject, sidecar["networks"]) == {
        "egress-agent": None,
        "net": {"aliases": ["agent"]},
    }
    networks = cast(JSONObject, document["networks"])
    assert networks["net"] == {"external": True, "name": "p1-net"}
    assert networks["egress-agent"] == {"driver": "bridge"}


def test_every_workload_container_is_hardened_and_bounded() -> None:
    document = _overlay(two_service_spec())
    for name in ("agent", "db"):
        service = _service(document, name)
        assert service["cap_drop"] == ["NET_RAW"]
        assert service["init"] is True
        assert service["pull_policy"] == "never"
        assert service["security_opt"] == ["no-new-privileges:true"]
        assert service["cpus"] == 2.0 and service["mem_limit"] == "4096m"
    sidecar = _service(document, "egress-agent")
    assert sidecar["cpus"] == 1.0 and sidecar["mem_limit"] == "256m"
    waived = _overlay(two_service_spec(), no_new_privileges=False)
    assert "security_opt" not in _service(waived, "agent")


def test_a_layered_pinned_image_runs_the_layer_tag() -> None:
    spec = compose_spec(
        f"services:\n  a:\n    image: {PINNED_ALPINE}\n    x-egress: full\n    x-layer: ./layer\n",
        {"layer/Dockerfile": b"RUN true\n"},
    )
    options = OverlayOptions(
        project="p1",
        admitted=admit(spec, _POLICY),
        internal_cidrs={},
        images={"a": "agent-env:layered"},
        sidecar_cpus=1.0,
        sidecar_memory_mb=256,
    )
    rendered = _service(render_overlay(spec, options), "a")
    assert rendered["image"] == "agent-env:layered" and "x-layer" not in rendered


def test_no_keepalive_is_injected() -> None:
    document = _overlay(two_service_spec())
    assert "command" not in _service(document, "db")
    assert _service(document, "agent")["command"] == ["sleep", "infinity"]


def test_sidecar_script_bypasses_internal_networks_and_refuses_the_listener_port() -> None:
    document = _overlay(two_service_spec(), listener_port=9911)
    script = cast(list[str], _service(document, "egress-agent")["entrypoint"])[2]
    assert "ip daddr 172.30.0.0/16 return" in script
    assert "ip daddr 172.30.0.0/16 accept" in script
    assert "tcp dport { 12345, 9911 } reject" in script
    # Overlay-emitted strings are encoded for compose interpolation.
    assert "$$!" in script and "$!" not in script.replace("$$!", "")


def test_author_strings_are_carried_untouched() -> None:
    spec = one_service_spec(
        egress="x-egress: {allow: [pypi.org]}",
        extra='    environment:\n      PROMPT: "$$HOME is home"',
    )
    document = _overlay(spec)
    environment = cast(JSONObject, _service(document, "agent")["environment"])
    assert environment["PROMPT"] == "$$HOME is home"
    assert _service(document, "agent")["command"] == ["sleep", "infinity"]


def test_full_egress_gets_a_namespace_owning_sidecar_without_gost() -> None:
    spec = compose_spec(
        f"services:\n  a:\n    image: {PINNED_ALPINE}\n    networks: [n]\n    x-egress: full\n"
        f"  b:\n    image: {PINNED_POSTGRES}\n    networks:\n      n: {{aliases: [database]}}\n"
        "networks:\n  n: {internal: true}\n"
    )
    document = _overlay(spec, host_gateway="host.docker.internal")
    a = _service(document, "a")
    sidecar = _service(document, "egress-a")
    assert a["network_mode"] == "service:egress-a" and "networks" not in a
    assert sidecar["networks"] == {"egress-a": None, "n": {"aliases": ["a"]}}
    assert sidecar["extra_hosts"] == ["host.docker.internal:host-gateway"]
    assert cast(JSONObject, document["networks"])["egress-a"] == {"driver": "bridge"}
    script = cast(list[str], sidecar["entrypoint"])[2]
    assert "gost" not in script and "redirect" not in script
    assert 'iifname != "lo" tcp dport { 8971 } reject' in script
    assert _service(document, "b")["networks"] == {"n": {"aliases": ["database"]}}


def test_network_mode_none_stays_none_and_profiles_are_left_alone() -> None:
    spec = compose_spec(
        f"services:\n  a:\n    image: {PINNED_ALPINE}\n    network_mode: none\n"
        f"  job:\n    image: {PINNED_ALPINE}\n    x-egress: {{allow: []}}\n    profiles: [later]\n"
    )
    document = _overlay(spec)
    assert _service(document, "a")["network_mode"] == "none"
    assert _service(document, "job")["profiles"] == ["later"]
    assert _service(document, "job")["network_mode"] == "service:egress-job"


def test_host_gateway_placement_reaches_the_sidecar_script() -> None:
    document = _overlay(
        one_service_spec(egress="x-egress: {allow: [pypi.org]}"),
        host_gateway="host.docker.internal",
    )
    sidecar = _service(document, "egress-agent")
    assert sidecar["extra_hosts"] == ["host.docker.internal:host-gateway"]
    script = cast(list[str], sidecar["entrypoint"])[2]
    assert '$$2 == "host.docker.internal"' in script
    assert "hostname: host.docker.internal" in script


def test_a_relay_reaches_every_allowlist_sidecar_and_can_carry_no_unrestricted_one() -> None:
    """On a daemon whose machine has no route of its own, each allowlist sidecar sends what it
    lets through to the relay; an unrestricted uplink has nothing to go through."""
    relay = EgressRelay("203.0.113.7", 4000)
    spec = compose_spec(
        f"services:\n  a:\n    image: {PINNED_ALPINE}\n    x-egress: {{allow: [pypi.org]}}\n"
        f"  b:\n    image: {PINNED_POSTGRES}\n    x-egress: {{allow: [10.9.1.2]}}\n"
        f"  c:\n    image: {PINNED_ALPINE}\n    network_mode: none\n"
    )
    document = _overlay(spec, relay=relay)
    for name, listed in (("egress-a", "pypi.org:443"), ("egress-b", "10.9.1.2")):
        script = cast(list[str], _service(document, name)["entrypoint"])[2]
        assert "addr: 203.0.113.7:4000" in script and f"\n{listed}\n" in script
        assert "meta mark 114514 ip daddr 203.0.113.7 tcp dport 4000 accept" in script
    assert "egress-c" not in cast(JSONObject, document["services"])
    assert "dns" not in _service(document, "egress-a"), "the daemon's own resolver"
    resolving = _overlay(spec, relay=EgressRelay("203.0.113.7", 4000, resolves=True))
    assert _service(resolving, "egress-a")["dns"] == ["203.0.113.7"]
    assert "dns" not in _service(resolving, "a") and "dns" not in _service(resolving, "c")
    assert (
        "203.0.113.7" not in cast(list[str], _service(_overlay(spec), "egress-a")["entrypoint"])[2]
    )
    full = compose_spec(f"services:\n  a:\n    image: {PINNED_ALPINE}\n    x-egress: full\n")
    with pytest.raises(UnsupportedCapabilityError, match="unrestricted egress"):
        _overlay(full, relay=relay)


def test_generated_document_is_valid_yaml_and_round_trips_dollars() -> None:
    document = _overlay(two_service_spec())
    text = yaml.safe_dump(document, sort_keys=False)
    loaded = yaml.safe_load(text)
    assert loaded == document


# --- the controlled environment every compose invocation runs with --------------------------------


def test_docker_environment_carries_only_what_docker_needs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = tmp_path / "userdocker"
    source.mkdir()
    (source / "config.json").write_text(
        json.dumps(
            {
                "auths": {"ghcr.io": {"auth": "abc"}},
                "currentContext": "desktop-linux",
                "proxies": {"default": {"httpProxy": "http://user:pw@proxy:3128"}},
            }
        )
    )
    (source / "contexts").mkdir()
    monkeypatch.setenv("DOCKER_CONFIG", str(source))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")
    monkeypatch.setenv("COMPOSE_PROFILES", "everything")
    monkeypatch.setattr(compose_cli, "_config_dirs", {})

    env = compose_cli.docker_environment()
    assert "OPENAI_API_KEY" not in env and "COMPOSE_PROFILES" not in env
    assert env["PATH"] == os.environ["PATH"]
    config_dir = Path(env["DOCKER_CONFIG"])
    assert config_dir != source
    written = json.loads((config_dir / "config.json").read_text())
    assert "proxies" not in written
    assert written["auths"] == {"ghcr.io": {"auth": "abc"}}
    assert written["currentContext"] == "desktop-linux"
    assert (config_dir / "contexts").is_symlink()
    assert compose_cli.compose_args("up")[:3] == ["compose", "--env-file", "/dev/null"]
