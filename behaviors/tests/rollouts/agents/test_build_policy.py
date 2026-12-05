"""Unit tests for the source policy and frontend pin every image build runs under."""

from typing import cast

from behaviors.rollouts.agents.containers.build_policy import (
    DOCKERFILE_FRONTEND,
    LOCAL_IMAGE_IDENTIFIER_PREFIX,
    denied_source,
    frontend_build_args,
    layer_dockerfile,
    source_policy,
)
from behaviors.types.json import JSONObject


def _rules(policy: JSONObject) -> list[tuple[str, str, str | None]]:
    result: list[tuple[str, str, str | None]] = []
    for entry in cast(list[JSONObject], policy["rules"]):
        selector = cast(JSONObject, entry["selector"])
        match_type = selector.get("match_type")
        result.append(
            (
                str(entry["action"]),
                str(selector["identifier"]),
                str(match_type) if match_type is not None else None,
            )
        )
    return result


def test_policy_denies_unpinned_images_and_remote_sources_with_deny_before_allow() -> None:
    rules = _rules(source_policy())
    # The engine lets the last matching rule win, so the broad denial must come first.
    assert rules[:2] == [
        ("DENY", "docker-image://*", "WILDCARD"),
        ("ALLOW", "docker-image://*@sha256:*", "WILDCARD"),
    ]
    assert {rule for rule in rules[2:]} == {
        ("DENY", "http://*", "WILDCARD"),
        ("DENY", "https://*", "WILDCARD"),
        ("DENY", "git://*", "WILDCARD"),
    }


def test_layer_bases_get_an_exact_allow_after_the_denial() -> None:
    rules = _rules(source_policy(local_images=["agent-env:abc"]))
    exact = ("ALLOW", f"{LOCAL_IMAGE_IDENTIFIER_PREFIX}agent-env:abc", None)
    assert exact in rules and rules.index(exact) > rules.index(
        ("DENY", "docker-image://*", "WILDCARD")
    )


def test_frontend_is_pinned_by_digest_through_the_build_argument() -> None:
    assert "@sha256:" in DOCKERFILE_FRONTEND
    assert frontend_build_args() == ["--build-arg", f"BUILDKIT_SYNTAX={DOCKERFILE_FRONTEND}"]


def test_denied_source_is_read_from_buildkits_message() -> None:
    stderr = (
        "ERROR: failed to build: failed to solve: alpine:3.21: failed to resolve source metadata "
        "for docker.io/library/alpine:3.21: could not resolve image due to policy: source "
        '"docker-image://docker.io/library/alpine:3.21" denied by policy: source denied by policy'
    )
    assert denied_source(stderr) == "docker-image://docker.io/library/alpine:3.21"
    assert denied_source("ERROR: pull access denied, repository does not exist") is None


def test_layer_dockerfile_applies_the_fragment_as_uid_0_and_restores_the_user() -> None:
    assert layer_dockerfile("agent-env:abc", "RUN npm i -g x\n", "1000:1000") == (
        "FROM agent-env:abc\nUSER 0\nRUN npm i -g x\nUSER 1000:1000\n"
    )
    # A root base (empty or absent User) is restored numerically: a named `root` needs the
    # image's /etc/passwd, which a scratch-based image lacks.
    for user in (None, ""):
        assert layer_dockerfile("alpine@sha256:" + "ab" * 32, "RUN true", user).endswith(
            "USER 0\nRUN true\nUSER 0\n"
        )
