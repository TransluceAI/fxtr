"""Environment-spec builders shared by the unit tests.

`EnvironmentSpec` construction lints the tree through the real compose CLI, so every test that
needs a spec pays one `docker compose config` (cached by tree content). The helpers here keep the
trees small and the fake digests valid in form.
"""

from collections.abc import Mapping

from behaviors.rollouts.agents.containers import EnvironmentSpec

PINNED_ALPINE = "alpine@sha256:" + "ab" * 32
PINNED_POSTGRES = "postgres:16@sha256:" + "cd" * 32
DOCKERFILE = f"FROM {PINNED_ALPINE}\nRUN echo hi\n"


def compose_spec(compose_yaml: str, files: Mapping[str, bytes] | None = None) -> EnvironmentSpec:
    """A spec from a `compose.yaml` text plus extra tree files."""
    tree: dict[str, bytes] = {"compose.yaml": compose_yaml.encode("utf-8")}
    tree.update(files or {})
    return EnvironmentSpec(tree)


def one_service_spec(
    *, egress: str = "x-egress: {allow: []}", extra: str = "", command: bool = True
) -> EnvironmentSpec:
    """A one-service `image:` spec on no network; `egress` is the line selecting its route out."""
    command_line = '    command: ["sleep", "infinity"]\n' if command else ""
    return compose_spec(
        f"""
services:
  agent:
    image: {PINNED_ALPINE}
{command_line}    {egress}
{extra}
"""
    )


def two_service_spec() -> EnvironmentSpec:
    """An agent with egress plus a peer on a shared internal network."""
    return compose_spec(
        f"""
services:
  agent:
    build: {{context: ./agent}}
    command: ["sleep", "infinity"]
    networks: [net]
    x-egress: {{allow: [pypi.org]}}
  db:
    image: {PINNED_POSTGRES}
    networks: [net]
networks:
  net: {{internal: true}}
""",
        {"agent/Dockerfile": DOCKERFILE.encode("utf-8")},
    )
