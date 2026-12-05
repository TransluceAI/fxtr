"""Dockerfile fragments a provider layers onto a service's image, and the digest-pin check.

Dockerfile *content* is not parsed here. The rules about it (every `FROM` pinned, no remote
`ADD`, no frontend switching) are enforced by the builder itself at build time, through the source
policy and frontend pin in `build_policy.py`; a check that re-implements BuildKit's grammar could
only disagree with it.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field

_DIGEST_PINNED_RE = re.compile(r"[^@\s]+@sha256:[0-9a-f]{64}")
_FROM_LINE_RE = re.compile(r"^\s*FROM\b", re.IGNORECASE | re.MULTILINE)


def is_digest_pinned(reference: str) -> bool:
    return _DIGEST_PINNED_RE.fullmatch(reference) is not None


@dataclass(frozen=True)
class DockerfileFragment:
    """Instructions layered onto a service's image after it is built, plus the files they `COPY`.

    A provider applies a fragment as its own build: `FROM <the service's image>`, `USER 0`, the
    fragment, then the image's recorded user restored. A line starting with `FROM` is refused as
    feedback to the author, since it would start a new stage and the layer would no longer extend
    the service's image; it is not a boundary (a fragment already runs as root), and Dockerfile
    grammar is not parsed here, so a continuation can get a `FROM` past it. Whatever a fragment
    names, the build policy still pins.

    Attributes:
        content: Dockerfile instructions.
        context: Files the instructions reference, as paths relative to the layer's build context.
    """

    content: str
    context: Mapping[str, bytes] = field(default_factory=dict[str, bytes])

    def __post_init__(self) -> None:
        if _FROM_LINE_RE.search(self.content):
            raise ValueError("a DockerfileFragment may not contain FROM: the provider supplies it")


def combine_fragments(*fragments: DockerfileFragment) -> DockerfileFragment:
    """One fragment applying `fragments` in order, with their context files merged.

    Raises `ValueError` if two fragments provide different contents for the same path.
    """
    files: dict[str, bytes] = {}
    for fragment in fragments:
        for path, data in fragment.context.items():
            if path in files and files[path] != data:
                raise ValueError(f"fragments disagree about the contents of {path!r}")
            files[path] = data
    content = "\n".join(fragment.content.strip("\n") for fragment in fragments) + "\n"
    return DockerfileFragment(content=content, context=files)
