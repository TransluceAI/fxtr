"""What an image build may fetch: the BuildKit source policy and frontend pin every build gets.

A Docker provider hands each `docker build` a source policy file
(`EXPERIMENTAL_BUILDKIT_SOURCE_POLICY`) and selects the Dockerfile frontend itself, so the builder
enforces these rules itself instead of a lint reading Dockerfiles for them:

* every image source must be digest-pinned: `FROM name:tag`, `COPY --from=name:tag` and the
  inherited `ONBUILD` triggers of a base all resolve through the same source operation, which the
  policy denies unless the identifier carries `@sha256:`;
* nothing is fetched from the network by `ADD`: HTTP(S) and Git sources are denied;
* the frontend is the pinned `DOCKERFILE_FRONTEND`, passed as the `BUILDKIT_SYNTAX` build
  argument, which BuildKit consults before any `# syntax=` directive in the file (authors cannot
  pass `BUILDKIT_*` arguments; the compose lint rejects them).

Two facts about the policy engine shape the rules (verified live, Docker Desktop 29.1.3 /
buildx 0.30.1): the *last* matching rule wins, so the broad `DENY docker-image://*` comes before
the pinned `ALLOW`; and an identifier is evaluated again after resolution with its digest
appended, so a locally built tag that a layer build starts from needs an exact `ALLOW` for the
tag (the pinned wildcard covers the resolved form). A digest reference to a local-only image is
looked up in the registry instead, so layers reference their base by tag.

`BUILD_POLICY_VERSION` and the frontend pin are part of every image tag's identity: an image built
before a rule or pin changed is not the same image.
"""

import re
from collections.abc import Iterable

from behaviors.types.json import JSONObject, JSONValue

# `docker/dockerfile:1` as of 2026-09-18. The frontend image is itself subject to the policy, so
# it must be pinned by digest.
DOCKERFILE_FRONTEND = (
    "docker/dockerfile:1@sha256:ecfaec9ed6d810b56388c508f4121597bfbba70d41a6dfeee4d8cad5f295fc32"
)
# Bump when the rules below or `DOCKERFILE_FRONTEND` change.
BUILD_POLICY_VERSION = 1
POLICY_ENV_VAR = "EXPERIMENTAL_BUILDKIT_SOURCE_POLICY"
# How BuildKit names an image with no registry or namespace, as our local tags are.
LOCAL_IMAGE_IDENTIFIER_PREFIX = "docker-image://docker.io/library/"

_DENIED_RE = re.compile(r'source "([^"]+)" denied by policy')


def _rule(action: str, identifier: str, *, wildcard: bool) -> JSONObject:
    selector: JSONObject = {"identifier": identifier}
    if wildcard:
        selector["match_type"] = "WILDCARD"
    return {"action": action, "selector": selector}


def source_policy(*, local_images: Iterable[str] = ()) -> JSONObject:
    """The policy document for one build. `local_images` are locally built tags the build may
    start from (a layer's base); everything else must be digest-pinned."""
    rules: list[JSONValue] = [
        _rule("DENY", "docker-image://*", wildcard=True),
        _rule("ALLOW", "docker-image://*@sha256:*", wildcard=True),
        *(
            _rule("ALLOW", f"{LOCAL_IMAGE_IDENTIFIER_PREFIX}{tag}", wildcard=False)
            for tag in local_images
        ),
        _rule("DENY", "http://*", wildcard=True),
        _rule("DENY", "https://*", wildcard=True),
        _rule("DENY", "git://*", wildcard=True),
    ]
    return {"rules": rules}


def frontend_build_args() -> list[str]:
    """`docker build` arguments selecting the pinned frontend ahead of any `# syntax=` line."""
    return ["--build-arg", f"BUILDKIT_SYNTAX={DOCKERFILE_FRONTEND}"]


def denied_source(build_stderr: str) -> str | None:
    """The source identifier a failed build was denied for, or None if it failed otherwise."""
    match = _DENIED_RE.search(build_stderr)
    return match.group(1) if match is not None else None


def layer_dockerfile(base: str, fragment: str, user: str | None) -> str:
    """The Dockerfile of a layer build: the fragment applied as uid 0 on top of `base`, then the
    base image's recorded user (its config's `User`; None or empty means root) restored, always.
    Root is written numerically because a name has to resolve through the image's `/etc/passwd`,
    which a scratch-based image does not have; uid 0 needs no account."""
    lines = [f"FROM {base}", "USER 0", fragment.strip("\n"), f"USER {user or '0'}"]
    return "\n".join(lines) + "\n"
