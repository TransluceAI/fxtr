# ruff: noqa: E501 - compose fixtures are one-line YAML strings
"""Unit tests for `EnvironmentSpec` validation, identity, policy admission and the spec helpers.

Construction lints through the real compose CLI (config only, no daemon), so these need
`docker compose` on PATH, as CI has.
"""

import pytest

from behaviors.rollouts.agents.containers import (
    BuildDefinition,
    DockerfileFragment,
    EgressAllow,
    EgressFull,
    EnvironmentSpec,
    EnvironmentSpecError,
    ProviderPolicy,
    combine_fragments,
    single_service_environment,
)
from behaviors.rollouts.agents.containers.policy import admit, entry_covered
from behaviors.rollouts.agents.containers.spec import build_content_hash

from .env_specs import DOCKERFILE, PINNED_ALPINE, compose_spec, one_service_spec

pytestmark = pytest.mark.anyio


def _rejects(compose_yaml: str, match: str, files: dict[str, bytes] | None = None) -> None:
    with pytest.raises(EnvironmentSpecError, match=match):
        compose_spec(compose_yaml, files)


# --- the raw pass: what normalization would erase --------------------------------------------


def test_include_and_extends_are_rejected_before_compose_sees_them() -> None:
    _rejects(
        f"include: [other.yaml]\nservices:\n  a:\n    image: {PINNED_ALPINE}\n    x-egress: full\n",
        "top-level key.*include",
    )
    _rejects(
        f"services:\n  a:\n    extends: {{service: b}}\n    image: {PINNED_ALPINE}\n    x-egress: full\n",
        r"services\.a: key\(s\) not allowed.*extends",
    )


def test_environment_inheriting_from_the_driver_is_rejected() -> None:
    _rejects(
        f"services:\n  a:\n    image: {PINNED_ALPINE}\n    x-egress: full\n    environment: [SECRET]\n",
        r"environment: must be a mapping",
    )
    _rejects(
        f"services:\n  a:\n    image: {PINNED_ALPINE}\n    x-egress: full\n    environment:\n      SECRET:\n",
        r"environment\.SECRET: must be a literal",
    )


@pytest.mark.parametrize("value", ["$NAME", "${NAME}", "a$b", "${NAME:-x}"])
def test_dollar_outside_a_double_dollar_is_rejected(value: str) -> None:
    _rejects(
        f'services:\n  a:\n    image: {PINNED_ALPINE}\n    x-egress: full\n    command: ["sh", "-c", "echo {value}"]\n',
        r"command\[2\].*\$\$",
    )


def test_double_dollar_is_accepted_and_carried_verbatim() -> None:
    spec = one_service_spec(extra='    working_dir: "/tmp/$$HOME"')
    command = spec.compose.services["agent"].normalized["working_dir"]
    assert command == "/tmp/$$HOME"


# --- the allowlist: rejected keys at their path --------------------------------------------


@pytest.mark.parametrize(
    ("snippet", "path"),
    [
        ("    privileged: true", r"services\.a: key\(s\) not allowed: \['privileged'\]"),
        ("    cap_add: [NET_ADMIN]", r"services\.a: key\(s\) not allowed.*cap_add"),
        ('    ports: ["8080:80"]', r"services\.a: key\(s\) not allowed.*ports"),
        ("    network_mode: host", r"network_mode: only `none`"),
        ("    restart: always", r"restart: only \"no\""),
        (
            "    healthcheck: {test: [CMD, true], disable: true}",
            r"healthcheck: key\(s\) not allowed.*disable",
        ),
        ('    volumes: ["/host:/mnt"]', r"volumes\[0\].*declared volume"),
        (
            "    depends_on:\n      b: {condition: service_healthy, restart: true}",
            r"depends_on\.b: key\(s\) not allowed.*restart",
        ),
        (
            "    networks:\n      net: {ipv4_address: 10.0.0.5}",
            r"networks\.net: key\(s\) not allowed.*ipv4_address",
        ),
    ],
)
def test_service_keys_outside_the_allowlist_are_rejected_at_their_path(
    snippet: str, path: str
) -> None:
    _rejects(
        f"services:\n  a:\n    image: {PINNED_ALPINE}\n    x-egress: full\n    networks: [net]\n{snippet}\n"
        f"  b:\n    image: {PINNED_ALPINE}\n    networks: [net]\nnetworks:\n  net: {{internal: true}}\n",
        path,
    )


def test_build_keys_outside_the_allowlist_are_rejected() -> None:
    _rejects(
        "services:\n  a:\n    build: {context: ./a, ssh: default}\n    x-egress: full\n",
        r"build: key\(s\) not allowed.*ssh",
        {"a/Dockerfile": DOCKERFILE.encode()},
    )


def test_image_and_build_together_are_rejected() -> None:
    _rejects(
        f"services:\n  a:\n    image: {PINNED_ALPINE}\n    build: ./a\n    x-egress: full\n",
        "exactly one of `image` and `build`",
        {"a/Dockerfile": DOCKERFILE.encode()},
    )


def test_networks_must_be_internal_and_plain() -> None:
    base = f"services:\n  a:\n    image: {PINNED_ALPINE}\n    networks: [net]\n"
    _rejects(base + "networks:\n  net: {}\n", "internal: true")
    _rejects(base + "networks:\n  net: {internal: false}\n", "internal: true")
    _rejects(
        base + "networks:\n  net: {internal: true, driver_opts: {x: y}}\n",
        r"key\(s\) not allowed.*driver_opts",
    )
    _rejects(
        base + "networks:\n  net: {internal: true, name: shared}\n", r"key\(s\) not allowed.*name"
    )
    _rejects(
        base + "networks:\n  net: {internal: true, external: true}\n",
        r"key\(s\) not allowed.*external",
    )


def test_volumes_must_be_empty_declarations() -> None:
    _rejects(
        f"services:\n  a:\n    image: {PINNED_ALPINE}\n    x-egress: full\n    volumes: [data:/data]\nvolumes:\n  data: {{driver_opts: {{device: /host}}}}\n",
        r"volumes\.data: must be empty",
    )
    _rejects(
        f"services:\n  a:\n    image: {PINNED_ALPINE}\n    x-egress: full\n    volumes: [data:/data]\nvolumes:\n  data: {{name: shared}}\n",
        r"volumes\.data: must be empty",
    )


def test_a_service_on_no_network_needs_egress_or_none() -> None:
    _rejects(
        f"services:\n  a:\n    image: {PINNED_ALPINE}\n",
        "must declare `x-egress` or `network_mode: none`",
    )
    assert one_service_spec(egress="x-egress: {allow: [pypi.org]}").compose.services[
        "agent"
    ].egress == EgressAllow(("pypi.org",))
    assert one_service_spec(egress="network_mode: none").compose.services["agent"].network_mode_none


def test_x_egress_provider_tools_are_parsed_validated_and_serialized() -> None:
    spec = one_service_spec(
        egress="x-egress: {allow: [pypi.org], provider_tools: [web_search, mcp]}"
    )
    assert spec.compose.services["agent"].egress == EgressAllow(
        ("pypi.org",), provider_tools=frozenset({"web_search", "mcp"})
    )
    _rejects(
        f"services:\n  a:\n    image: {PINNED_ALPINE}\n"
        "    x-egress: {allow: [], provider_tools: [teleport]}\n",
        "provider_tools: unknown family 'teleport'",
    )
    _rejects(
        f"services:\n  a:\n    image: {PINNED_ALPINE}\n    x-egress: {{provider_tools: []}}\n",
        "mapping with `allow`",
    )
    built = single_service_environment(
        DOCKERFILE, egress=EgressAllow(("pypi.org",), provider_tools=frozenset({"web_search"}))
    )
    assert built.compose.services["agent"].egress == EgressAllow(
        ("pypi.org",), provider_tools=frozenset({"web_search"})
    )


def test_provider_tools_are_admitted_against_the_policy_ceiling() -> None:
    spec = one_service_spec(egress="x-egress: {allow: [pypi.org], provider_tools: [web_search]}")
    with pytest.raises(EnvironmentSpecError, match="provider_tools: not granted.*web_search"):
        admit(spec, ProviderPolicy(egress_ceiling=frozenset({"pypi.org"})))
    granted = admit(
        spec,
        ProviderPolicy(
            egress_ceiling=frozenset({"pypi.org"}), provider_tool_ceiling=frozenset({"web_search"})
        ),
    )
    assert granted["agent"].egress == EgressAllow(
        ("pypi.org",), provider_tools=frozenset({"web_search"})
    )
    # `full` is granted whole by `allow_full`, provider-side tools included.
    full = admit(one_service_spec(egress="x-egress: full"), ProviderPolicy(allow_full=True))
    assert full["agent"].egress == EgressFull()


def test_network_mode_none_with_egress_is_contradictory() -> None:
    _rejects(
        f"services:\n  a:\n    image: {PINNED_ALPINE}\n    network_mode: none\n    x-egress: full\n",
        "contradict",
    )


def test_reserved_names_are_rejected() -> None:
    _rejects(
        f"services:\n  egress-a:\n    image: {PINNED_ALPINE}\n    x-egress: full\n",
        "reserved prefix",
    )
    _rejects(
        f"services:\n  a:\n    image: {PINNED_ALPINE}\n    networks: [egress-x]\nnetworks:\n  egress-x: {{internal: true}}\n",
        "reserved prefix",
    )
    _rejects(
        f"services:\n  a:\n    image: {PINNED_ALPINE}\n    networks: [default]\nnetworks:\n  default: {{internal: true}}\n",
        "reserved",
    )


def test_env_file_anywhere_in_the_tree_is_rejected() -> None:
    _rejects(
        one_service_spec().files["compose.yaml"].decode(),
        r"\.env",
        {"agent/.env": b"COMPOSE_PROFILES=all"},
    )


@pytest.mark.parametrize(
    "snippet", ["    cpus: 0", "    mem_limit: 0", '    mem_limit: "0m"', "    cpus: -1"]
)
def test_zero_resource_limits_are_rejected(snippet: str) -> None:
    _rejects(
        f"services:\n  a:\n    image: {PINNED_ALPINE}\n    x-egress: full\n{snippet}\n",
        "must be positive",
    )


@pytest.mark.parametrize(
    "snippet",
    [
        '    cpus: "nan"',
        '    cpus: "inf"',
        "    cpus: .nan",
        "    cpus: .inf",
        "    mem_limit: .inf",
        "    mem_limit: .nan",
    ],
)
def test_resource_limits_that_are_not_finite_are_rejected(snippet: str) -> None:
    # A NaN compares false with every bound, a policy's ceiling included.
    _rejects(
        f"services:\n  a:\n    image: {PINNED_ALPINE}\n    x-egress: full\n{snippet}\n",
        "finite",
    )


def test_names_and_mounts_ending_in_a_newline_are_rejected() -> None:
    _rejects(
        f'services:\n  "a\\n":\n    image: {PINNED_ALPINE}\n    x-egress: full\n',
        "not a valid compose name",
    )
    _rejects(
        f'services:\n  a:\n    image: "{PINNED_ALPINE}\\n"\n    x-egress: full\n',
        "digest-pinned",
    )
    _rejects(
        f'services:\n  a:\n    image: {PINNED_ALPINE}\n    x-egress: full\n    volumes: ["data:/data:ro\\n"]\nvolumes:\n  data:\n',
        "declared volume",
    )


def test_resource_limits_are_parsed() -> None:
    service = one_service_spec(extra='    cpus: 1.5\n    mem_limit: "512m"').compose.services[
        "agent"
    ]
    assert service.cpus == 1.5 and service.memory_mb == 512


@pytest.mark.parametrize(
    "snippet", ['    cpus: "0.0000000001"', "    cpus: 0.009", '    mem_limit: "5m"']
)
def test_limits_below_dockers_floor_are_rejected(snippet: str) -> None:
    # Below 0.01 CPUs Docker's NanoCPUs truncate to zero, which is unlimited.
    _rejects(
        f"services:\n  a:\n    image: {PINNED_ALPINE}\n    x-egress: full\n{snippet}\n",
        "at least",
    )


def test_a_disabled_healthcheck_is_not_a_healthcheck() -> None:
    disabled = one_service_spec(extra='    healthcheck:\n      test: ["NONE"]')
    assert disabled.compose.services["agent"].has_healthcheck is False
    declared = one_service_spec(extra="    healthcheck:\n      test: ['CMD', 'true']")
    assert declared.compose.services["agent"].has_healthcheck is True


# --- pins, referenced files and layers ------------------------------------------------------


def test_unpinned_image_is_rejected() -> None:
    _rejects("services:\n  a:\n    image: alpine:3.21\n    x-egress: full\n", "digest-pinned")


def test_dockerfile_content_is_left_to_the_builder() -> None:
    # An unpinned FROM is not a construction error: the build's source policy refuses it
    # (`build_policy.py`), which is the one check that cannot disagree with BuildKit's own reading
    # of the file.
    spec = compose_spec(
        "services:\n  a:\n    build: ./a\n    x-egress: full\n",
        {"a/Dockerfile": b"FROM alpine:3.21\nADD https://example.com/x /x\n"},
    )
    assert spec.compose.services["a"].build is not None


def test_layer_is_a_build_without_args_target_or_from() -> None:
    compose = (
        f"services:\n  a:\n    image: {PINNED_ALPINE}\n    x-egress: full\n    x-layer: ./layer\n"
    )
    spec = compose_spec(compose, {"layer/Dockerfile": b"RUN echo hi\n", "layer/tool.sh": b"echo"})
    layer = spec.compose.services["a"].layer
    assert layer is not None and (layer.context, layer.dockerfile) == ("layer", "layer/Dockerfile")
    assert spec.context_files(layer) == {"Dockerfile": b"RUN echo hi\n", "tool.sh": b"echo"}
    assert spec.compose.services["a"].image == PINNED_ALPINE, "the base stays the pinned image"
    _rejects(compose, "not in the tree", {"other": b""})
    _rejects(
        f"services:\n  a:\n    image: {PINNED_ALPINE}\n    x-egress: full\n"
        "    x-layer: {context: ./layer, args: {X: y}}\n",
        r"x-layer: key\(s\) not allowed.*args",
        {"layer/Dockerfile": b"RUN true\n"},
    )
    _rejects(
        compose, "may not contain FROM", {"layer/Dockerfile": f"FROM {PINNED_ALPINE}\n".encode()}
    )
    assert compose_spec(compose, {"layer/Dockerfile": b"RUN true\n"}).compose.services["a"].layer


def test_missing_dockerfile_or_context_is_rejected() -> None:
    _rejects(
        "services:\n  a:\n    build: ./a\n    x-egress: full\n",
        "Dockerfile 'a/Dockerfile' is not in the tree",
    )
    _rejects(
        "services:\n  a:\n    build: {context: ./a, dockerfile: other.Dockerfile}\n    x-egress: full\n",
        "not in the tree",
        {"a/Dockerfile": DOCKERFILE.encode()},
    )


def test_tree_paths_must_be_normalized_and_relative() -> None:
    for path in ("/abs/compose.yaml", "./compose.yaml", "a/../compose.yaml", "a//b"):
        with pytest.raises(EnvironmentSpecError, match="file path"):
            EnvironmentSpec({path: b"", "compose.yaml": b"services: {}"})


# --- identity ------------------------------------------------------------------------------------


def test_environment_id_covers_every_byte_of_the_tree() -> None:
    base = one_service_spec()
    same = EnvironmentSpec(dict(base.files))
    assert same.environment_id == base.environment_id
    changed = EnvironmentSpec(
        {**base.files, "compose.yaml": base.files["compose.yaml"] + b"\n# note\n"}
    )
    assert changed.environment_id != base.environment_id
    extra_file = EnvironmentSpec({**base.files, "agent/extra": b""})
    assert extra_file.environment_id != base.environment_id


def test_build_content_hash_covers_dockerfile_context_args_and_target() -> None:
    def make(
        dockerfile: str = DOCKERFILE, extra: bytes = b"1", args: str = "", target: str = ""
    ) -> str:
        spec = compose_spec(
            f"services:\n  a:\n    build:\n      context: ./a\n{args}{target}    x-egress: full\n",
            {"a/Dockerfile": dockerfile.encode(), "a/data": extra},
        )
        build = spec.compose.services["a"].build
        assert build is not None
        return build_content_hash(spec, build)

    baseline = make()
    assert make() == baseline
    assert make(dockerfile=DOCKERFILE + "RUN echo more\n") != baseline
    assert make(extra=b"2") != baseline
    assert make(args="      args: {X: y}\n") != baseline
    assert make(target="      target: builder\n") != baseline


def test_build_content_hash_is_not_fooled_by_delimiter_bytes_inside_files() -> None:
    def make(files: dict[str, bytes]) -> str:
        spec = compose_spec(
            "services:\n  a:\n    build: ./a\n    x-egress: full\n",
            {"a/Dockerfile": DOCKERFILE.encode(), **files},
        )
        build = spec.compose.services["a"].build
        assert build is not None
        return build_content_hash(spec, build)

    # One file whose bytes spell out a second (path, bytes) pair must not hash like that pair.
    assert make({"a/x": b"one\0y\0two"}) != make({"a/x": b"one", "a/y": b"two"})


# --- policy admission ----------------------------------------------------------------------------


def test_egress_outside_the_ceiling_fails_by_name() -> None:
    spec = one_service_spec(egress="x-egress: {allow: [pypi.org, evil.example]}")
    with pytest.raises(EnvironmentSpecError, match=r"not granted.*\['evil.example'\]"):
        admit(spec, ProviderPolicy(egress_ceiling=frozenset({"pypi.org"})))
    with pytest.raises(EnvironmentSpecError, match="not granted"):
        admit(spec, ProviderPolicy())  # empty by default: nothing is allowed


@pytest.mark.parametrize("entry", [".pythonhosted.org", "pypi.org.", "a..b", "*", "py*.org"])
def test_egress_entries_that_are_not_a_hostname_wildcard_ip_or_cidr_are_rejected(
    entry: str,
) -> None:
    _rejects(
        f'services:\n  a:\n    image: {PINNED_ALPINE}\n    x-egress: {{allow: ["{entry}"]}}\n',
        "allowlist entry",
    )


def test_full_egress_needs_allow_full() -> None:
    spec = one_service_spec(egress="x-egress: full")
    with pytest.raises(EnvironmentSpecError, match="`full` is not granted"):
        admit(spec, ProviderPolicy())
    assert admit(spec, ProviderPolicy(allow_full=True))["agent"].egress == EgressFull()


def test_defaults_apply_to_a_service_without_limits() -> None:
    admitted = admit(one_service_spec(), ProviderPolicy(default_cpus=1.0, default_memory_mb=512))
    assert (admitted["agent"].cpus, admitted["agent"].memory_mb) == (1.0, 512)
    declared = admit(
        one_service_spec(extra='    cpus: 3\n    mem_limit: "2g"'),
        ProviderPolicy(default_cpus=1.0, default_memory_mb=512),
    )
    assert (declared["agent"].cpus, declared["agent"].memory_mb) == (3.0, 2048)


def test_a_ceiling_below_the_default_lowers_it_for_a_service_without_limits() -> None:
    # The default is the policy's own choice, not a request the spec made.
    admitted = admit(one_service_spec(), ProviderPolicy(max_cpus=1, max_memory_mb=1024))
    assert (admitted["agent"].cpus, admitted["agent"].memory_mb) == (1, 1024)
    roomy = admit(one_service_spec(), ProviderPolicy(max_cpus=8, max_memory_mb=8192))
    assert (roomy["agent"].cpus, roomy["agent"].memory_mb) == (2.0, 4096)


def test_declared_limits_above_the_ceiling_are_refused() -> None:
    spec = one_service_spec(extra='    cpus: 3\n    mem_limit: "2g"')
    with pytest.raises(EnvironmentSpecError, match="cpus: 3.0 exceeds"):
        admit(spec, ProviderPolicy(max_cpus=2))
    with pytest.raises(EnvironmentSpecError, match="mem_limit: 2048 MiB exceeds"):
        admit(spec, ProviderPolicy(max_memory_mb=1024))


@pytest.mark.parametrize(
    ("requested", "ceiling", "covered"),
    [
        ("pypi.org", {"pypi.org"}, True),
        ("PyPI.org", {"pypi.org"}, True),
        ("files.pythonhosted.org", {"*.pythonhosted.org"}, True),
        ("pythonhosted.org", {"*.pythonhosted.org"}, False),
        # gost reads a leading dot as the domain itself and every subdomain.
        (".pythonhosted.org", {"*.pythonhosted.org"}, False),
        ("*.pythonhosted.org", {"*.pythonhosted.org"}, True),
        ("*.a.pythonhosted.org", {"*.pythonhosted.org"}, True),
        ("*.pythonhosted.org", {"files.pythonhosted.org"}, False),
        ("10.1.2.3", {"10.0.0.0/8"}, True),
        ("10.1.0.0/16", {"10.0.0.0/8"}, True),
        ("10.0.0.0/8", {"10.1.0.0/16"}, False),
        ("10.1.2.3", {"pypi.org"}, False),
        ("pypi.org", {"0.0.0.0/0"}, False),
    ],
)
def test_ceiling_coverage(requested: str, ceiling: set[str], covered: bool) -> None:
    assert entry_covered(requested, ceiling) is covered


# --- helpers -------------------------------------------------------------------------------------


def test_single_service_environment_writes_the_keepalive_into_the_authors_file() -> None:
    spec = single_service_environment(DOCKERFILE, egress=EgressAllow(allow=("pypi.org",)))
    service = spec.compose.services["agent"]
    assert service.normalized["command"] == ("sleep", "infinity")
    assert service.egress == EgressAllow(("pypi.org",))
    assert spec.files["agent/Dockerfile"] == DOCKERFILE.encode()
    none = single_service_environment(DOCKERFILE, egress=None, command=None, files={"x": b"y"})
    assert none.compose.services["agent"].network_mode_none
    assert "command" not in none.compose.services["agent"].normalized
    assert none.files["agent/x"] == b"y"


def test_fragment_rejects_from_and_combines_in_order() -> None:
    with pytest.raises(ValueError, match="may not contain FROM"):
        DockerfileFragment(content=f"RUN true\nFROM {PINNED_ALPINE}\n")
    joined = combine_fragments(
        DockerfileFragment(content="RUN a\n", context={"x": b"1"}),
        DockerfileFragment(content="RUN b", context={"y": b"2"}),
    )
    assert joined.content == "RUN a\nRUN b\n" and joined.context == {"x": b"1", "y": b"2"}
    with pytest.raises(ValueError, match="disagree"):
        combine_fragments(
            DockerfileFragment(content="RUN a", context={"x": b"1"}),
            DockerfileFragment(content="RUN b", context={"x": b"2"}),
        )


def test_single_service_environment_writes_the_layer_next_to_the_build() -> None:
    spec = single_service_environment(
        DOCKERFILE,
        egress=EgressFull(),
        layer=DockerfileFragment(content="RUN npm install -g x@1\n", context={"tool.sh": b"echo"}),
    )
    assert spec.files["agent-layer/Dockerfile"] == b"RUN npm install -g x@1\n"
    assert spec.files["agent-layer/tool.sh"] == b"echo"
    service = spec.compose.services["agent"]
    assert service.build is not None and service.build.context == "agent"
    assert service.layer is not None and service.layer.context == "agent-layer"


def test_build_arguments_are_read_only_and_owned_by_the_definition() -> None:
    args = {"VERSION": "1"}
    build = BuildDefinition(context=".", dockerfile="Dockerfile", args=args)
    args["VERSION"] = "2"
    assert build.args["VERSION"] == "1"
    spec = compose_spec(
        "services:\n  a:\n    build: {context: ./a, args: {VERSION: '1'}}\n"
        "    network_mode: none\n    x-layer: ./layer\n",
        {
            "a/Dockerfile": b"FROM alpine@sha256:" + b"ab" * 32 + b"\n",
            "layer/Dockerfile": b"RUN true\n",
        },
    )
    service = spec.compose.services["a"]
    assert service.build is not None and service.layer is not None
    for definition in (service.build, service.layer):
        with pytest.raises(TypeError):
            definition.args["VERSION"] = "2"  # type: ignore[index]
