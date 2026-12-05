"""Environment specs: a compose project as a file tree, validated against an explicit allowlist.

An environment is `compose.yaml` at the root of a small file tree plus the Dockerfiles and build
contexts it references, all as inline bytes. Its identity is the hash of the tree. Which containers
see each other is network membership (every user-defined network is internal); whether a service
has a route out is its own `x-egress` key (`{allow: [...]}` for a filtered uplink, `full` for an
unrestricted one, absent for none), which the providers enforce. A filtered uplink may also
name `provider_tools`, the families of provider-side tools (web search, hosted MCP, ...) its
harness may offer the model; those run at the provider, outside the allowlist, and the capture
proxy refuses any other.

Validation runs at construction, in two passes:

1. over the raw YAML, because compose's normalization erases things the policy must reject
   (`include` and `extends` are resolved away; `environment: [NAME]` and bare `$NAME` inherit
   from the process environment without any `${` to spot);
2. over `docker compose config --no-interpolate --format json`, which gives compose's own schema
   validation and a canonical shape for the structural checks.

Both passes are allowlists: any key not listed is rejected with its path. Dollar signs have one
representation, compose's own (`$$` is a literal `$`, anything else is interpolation), and the
raw pass rejects every `$` that is not part of a `$$`. Author strings are then carried into the
provider's generated file untouched, so compose's interpolation at `up` turns `$$` into the `$`
they meant.
"""

import functools
import hashlib
import ipaddress
import math
import posixpath
import re
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Literal, Protocol, cast

import yaml

from behaviors.rollouts.agents.containers import dockerfile as dockerfile_lint
from behaviors.rollouts.agents.containers.compose_cli import compose_args, run_docker_sync
from behaviors.rollouts.agents.containers.dockerfile import DockerfileFragment
from behaviors.rollouts.agents.containers.egress import validate_allowlist_entry
from behaviors.rollouts.agents.containers.errors import EnvironmentSpecError
from behaviors.types.json import JSONObject, JSONValue
from behaviors.types.provider_tool import ALLOWABLE_PROVIDER_TOOL_FAMILIES, ProviderToolFamily

COMPOSE_FILE = "compose.yaml"

# Generated sidecars and uplinks carry this prefix, so it is denied to authors.
RESERVED_NAME_PREFIX = "egress-"

_NAME_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")
_VOLUME_MOUNT_RE = re.compile(r"([a-zA-Z0-9][a-zA-Z0-9_.-]*):(/[^:]*)(?::(ro|rw))?")
_BYTE_SIZE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([kmgKMG]?[bB]?)$")
_DEPENDS_CONDITIONS = frozenset(
    {"service_started", "service_healthy", "service_completed_successfully"}
)
_HEALTHCHECK_KEYS = frozenset({"test", "interval", "timeout", "retries", "start_period"})
_BUILD_KEYS = frozenset({"context", "dockerfile", "args", "target"})
# An `x-layer` is a build the provider runs on top of the service's image; it has no args/target.
_LAYER_KEYS = frozenset({"context", "dockerfile"})
_SERVICE_KEYS = frozenset(
    {
        "image",
        "build",
        "command",
        "entrypoint",
        "working_dir",
        "user",
        "environment",
        "healthcheck",
        "depends_on",
        "networks",
        "volumes",
        "cpus",
        "mem_limit",
        "profiles",
        "restart",
        "stop_grace_period",
        "tty",
        "stdin_open",
        "labels",
        "network_mode",
        "x-egress",
        "x-layer",
    }
)
_TOP_LEVEL_KEYS = frozenset({"services", "networks", "volumes"})
_EMPTY: dict[str, object] = {}
_NORMALIZATION_TIMEOUT_S = 120.0
_LINT_PROJECT_NAME = "envlint"


# --- egress -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class EgressAllow:
    """A filtered uplink: TCP to the listed hostnames, wildcard domains, IPs or CIDRs only.

    `provider_tools` are the families of provider-side tools (web search, hosted MCP, ...;
    `behaviors.types.provider_tool`) the service's harness may offer its model: those run at
    the provider, outside the allowlist, so they are granted separately and by family. Empty
    by default; the capture proxy refuses a request declaring any other.
    """

    allow: tuple[str, ...]
    provider_tools: frozenset[ProviderToolFamily] = frozenset()
    kind: Literal["allow"] = "allow"


@dataclass(frozen=True)
class EgressFull:
    """An unrestricted uplink, provider-side tools included."""

    kind: Literal["full"] = "full"

    @property
    def provider_tools(self) -> frozenset[ProviderToolFamily]:
        return frozenset(ALLOWABLE_PROVIDER_TOOL_FAMILIES)


EgressPolicy = EgressAllow | EgressFull


def is_ip_entry(entry: str) -> bool:
    """Whether an allowlist entry is an IP address or CIDR (as opposed to a hostname)."""
    try:
        ipaddress.ip_network(entry, strict=False)
    except ValueError:
        return False
    return True


# --- frozen JSON ---------------------------------------------------------------------------------

type FrozenJSONValue = (
    str | int | float | bool | None | Mapping[str, FrozenJSONValue] | tuple[FrozenJSONValue, ...]
)
type FrozenJSONObject = Mapping[str, FrozenJSONValue]


def freeze_json(value: JSONValue) -> FrozenJSONValue:
    """A read-only deep copy: objects become read-only mappings, arrays tuples."""
    if isinstance(value, dict):
        return MappingProxyType({key: freeze_json(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(freeze_json(item) for item in value)
    return value


def thaw_json(value: FrozenJSONValue) -> JSONValue:
    """A mutable deep copy of frozen JSON, e.g. to build a document from."""
    if isinstance(value, Mapping):
        return {key: thaw_json(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [thaw_json(item) for item in value]
    return value


# --- typed views over the normalized document ----------------------------------------------------


@dataclass(frozen=True)
class BuildDefinition:
    """A service's `build:` section, with tree-relative paths.

    Attributes:
        context: The build context directory (tree-relative POSIX path, `.` for the root).
        dockerfile: The Dockerfile's tree-relative path.
        args: Build arguments, literal strings (copied read-only at construction).
        target: The stage to build, or None for the final one.
    """

    context: str
    dockerfile: str
    args: Mapping[str, str] = field(default_factory=dict[str, str])
    target: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "args", MappingProxyType(dict(self.args)))


@dataclass(frozen=True)
class ServiceDefinition:
    """What the lint learned about one author service.

    Attributes:
        name: The service name.
        image: The digest-pinned image reference, or None for a `build:` service.
        build: The build definition, or None for an `image:` service.
        layer: The `x-layer` definition (a Dockerfile without `FROM`, built by the provider on
            top of the service's image), or None.
        egress: The service's `x-egress`, or None when it has no route out.
        network_mode_none: Whether the service declares `network_mode: none`.
        networks: Author networks the service joins, each with its aliases.
        depends_on: Dependencies by name, each with its condition.
        profiles: Compose profiles; a service with any starts on demand.
        has_healthcheck: Whether the service declares a healthcheck.
        cpus: The declared CPU limit, or None.
        memory_mb: The declared memory limit in MiB, or None.
        normalized: The service as compose normalized it (`x-egress` included), for providers
            that overlay their own keys onto it. Read-only, like everything in a
            `ComposeDocument`: specs with the same tree share one.
    """

    name: str
    image: str | None
    build: BuildDefinition | None
    layer: BuildDefinition | None
    egress: EgressPolicy | None
    network_mode_none: bool
    networks: Mapping[str, tuple[str, ...]]
    depends_on: Mapping[str, str]
    profiles: tuple[str, ...]
    has_healthcheck: bool
    cpus: float | None
    memory_mb: int | None
    normalized: FrozenJSONObject


@dataclass(frozen=True)
class ComposeDocument:
    """The normalized, linted compose document."""

    services: Mapping[str, ServiceDefinition]
    networks: tuple[str, ...]
    volumes: tuple[str, ...]
    normalized: FrozenJSONObject

    def startup_services(self) -> tuple[str, ...]:
        """Services without profiles: the ones `up` starts."""
        return tuple(name for name, svc in self.services.items() if not svc.profiles)


# --- helpers -----------------------------------------------------------------------------------

# Docker's own floors. A `cpus` below 0.01 truncates to zero NanoCPUs, which the daemon treats as
# unlimited; the daemon refuses a memory limit under 6 MiB outright.
MIN_CPUS = 0.01
MIN_MEMORY_MB = 6


def parse_memory_mb(value: object, *, where: str) -> int:
    """Parse a compose memory limit (`512m`, `2g`, `1073741824`) into whole MiB, rounding up."""
    if isinstance(value, bool):
        raise EnvironmentSpecError(f"{where}: mem_limit must be a size, got {value!r}")
    if isinstance(value, int):
        size = float(value)
    elif isinstance(value, float):
        size = value
    elif isinstance(value, str):
        match = _BYTE_SIZE_RE.match(value.strip())
        if match is None:
            raise EnvironmentSpecError(f"{where}: mem_limit {value!r} is not a size")
        unit = match.group(2).lower().rstrip("b")
        size = float(match.group(1)) * {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3}[unit]
    else:
        raise EnvironmentSpecError(f"{where}: mem_limit must be a size, got {value!r}")
    if not math.isfinite(size):
        raise EnvironmentSpecError(f"{where}: mem_limit must be a finite size, got {value!r}")
    if size <= 0:
        raise EnvironmentSpecError(f"{where}: mem_limit must be positive (0 means unlimited)")
    memory_mb = max(1, -(-int(size) // (1024**2)))
    if memory_mb < MIN_MEMORY_MB:
        raise EnvironmentSpecError(
            f"{where}: mem_limit must be at least {MIN_MEMORY_MB}m (Docker's minimum)"
        )
    return memory_mb


def parse_cpus(value: object, *, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise EnvironmentSpecError(f"{where}: cpus must be a number, got {value!r}")
    try:
        cpus = float(value)
    except ValueError as exc:
        raise EnvironmentSpecError(f"{where}: cpus must be a number, got {value!r}") from exc
    # `float` reads "nan" and "inf" too, and a NaN compares false with every bound: the ones
    # below and a provider policy's ceiling.
    if not math.isfinite(cpus):
        raise EnvironmentSpecError(f"{where}: cpus must be a finite number, got {value!r}")
    if cpus <= 0:
        raise EnvironmentSpecError(f"{where}: cpus must be positive (0 means unlimited)")
    if cpus < MIN_CPUS:
        raise EnvironmentSpecError(
            f"{where}: cpus must be at least {MIN_CPUS} (a smaller limit rounds down to unlimited)"
        )
    return cpus


def _load_yaml(text: str) -> object:
    try:
        return cast(object, yaml.safe_load(text))
    except yaml.YAMLError as exc:
        raise EnvironmentSpecError(f"{COMPOSE_FILE}: not valid YAML: {exc}") from exc


def _check_tree_path(path: str) -> None:
    if not path or path.startswith("/") or "\\" in path:
        raise EnvironmentSpecError(f"file path {path!r} must be a relative POSIX path")
    if posixpath.normpath(path) != path or path.startswith("./"):
        raise EnvironmentSpecError(f"file path {path!r} must be normalized")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise EnvironmentSpecError(
            f"file path {path!r} must not contain empty, `.` or `..` segments"
        )


def _normalize_relative(path: str, *, where: str) -> str:
    """A tree-relative directory or file path from the author's file; `.` for the root."""
    if not path:
        raise EnvironmentSpecError(f"{where}: must be a relative path")
    if path.startswith("/") or path.startswith("~") or "\\" in path:
        raise EnvironmentSpecError(f"{where}: {path!r} must be a relative path inside the tree")
    normalized = posixpath.normpath(path)
    if normalized == ".." or normalized.startswith("../"):
        raise EnvironmentSpecError(f"{where}: {path!r} escapes the tree")
    return normalized


def _dollar_ok(text: str) -> bool:
    """Whether every `$` in `text` is part of a `$$` pair."""
    index = 0
    while (index := text.find("$", index)) >= 0:
        if text[index : index + 2] != "$$":
            return False
        index += 2
    return True


def _walk_strings(value: object, path: str, visit: Callable[[str, str], None]) -> None:
    if isinstance(value, str):
        visit(value, path)
    elif isinstance(value, dict):
        for key, item in cast(dict[object, object], value).items():
            if isinstance(key, str):
                visit(key, path)
            _walk_strings(item, f"{path}.{key}", visit)
    elif isinstance(value, list):
        for index, item in enumerate(cast(list[object], value)):
            _walk_strings(item, f"{path}[{index}]", visit)


def _expect_mapping(value: object, where: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise EnvironmentSpecError(f"{where}: must be a mapping")
    result: dict[str, object] = {}
    for key, item in cast(dict[object, object], value).items():
        if not isinstance(key, str):
            raise EnvironmentSpecError(f"{where}: keys must be strings, got {key!r}")
        result[key] = item
    return result


def _expect_str_list(value: object, where: str) -> list[str]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) for item in cast(list[object], value)
    ):
        raise EnvironmentSpecError(f"{where}: must be a list of strings")
    return [str(item) for item in cast(list[object], value)]


def _check_name(name: str, kind: str) -> None:
    if not _NAME_RE.fullmatch(name):
        raise EnvironmentSpecError(f"{kind} name {name!r} is not a valid compose name")
    if name.startswith(RESERVED_NAME_PREFIX):
        raise EnvironmentSpecError(
            f"{kind} name {name!r} uses the reserved prefix {RESERVED_NAME_PREFIX!r}"
        )


def _parse_egress(value: object, where: str) -> EgressPolicy:
    if value == "full":
        return EgressFull()
    if isinstance(value, dict):
        mapping = _expect_mapping(cast(object, value), where)
        unknown = set(mapping) - {"allow", "provider_tools"}
        if unknown or "allow" not in mapping:
            raise EnvironmentSpecError(
                f"{where}: must be `full` or a mapping with `allow` and optionally `provider_tools`"
            )
        entries: list[str] = []
        for entry in _expect_str_list(mapping["allow"], f"{where}.allow"):
            try:
                validate_allowlist_entry(entry)
            except ValueError as exc:
                raise EnvironmentSpecError(f"{where}.allow: {exc}") from exc
            if entry not in entries:
                entries.append(entry)
        families: set[ProviderToolFamily] = set()
        if "provider_tools" in mapping:
            for name in _expect_str_list(mapping["provider_tools"], f"{where}.provider_tools"):
                if name not in ALLOWABLE_PROVIDER_TOOL_FAMILIES:
                    raise EnvironmentSpecError(
                        f"{where}.provider_tools: unknown family {name!r}; one of "
                        f"{list(ALLOWABLE_PROVIDER_TOOL_FAMILIES)}"
                    )
                families.add(name)
        return EgressAllow(allow=tuple(entries), provider_tools=frozenset(families))
    raise EnvironmentSpecError(f"{where}: must be `full` or a mapping with `allow`")


# --- pass one: the raw document -------------------------------------------------------------------


@dataclass
class _RawService:
    name: str
    image: str | None = None
    build: BuildDefinition | None = None
    layer: BuildDefinition | None = None
    egress: EgressPolicy | None = None
    network_mode_none: bool = False
    networks: dict[str, tuple[str, ...]] = field(default_factory=dict[str, tuple[str, ...]])
    depends_on: dict[str, str] = field(default_factory=dict[str, str])
    profiles: tuple[str, ...] = ()
    has_healthcheck: bool = False
    cpus: float | None = None
    memory_mb: int | None = None


def _lint_raw(files: Mapping[str, bytes]) -> tuple[dict[str, _RawService], list[str], list[str]]:
    """Validate the author's tree and `compose.yaml`; return services, networks, volumes."""
    for path in files:
        _check_tree_path(path)
        if posixpath.basename(path) == ".env":
            raise EnvironmentSpecError(
                f"{path}: a `.env` file configures compose itself and is not allowed in the tree"
            )
    if COMPOSE_FILE not in files:
        raise EnvironmentSpecError(f"the tree has no {COMPOSE_FILE} at its root")
    try:
        text = files[COMPOSE_FILE].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise EnvironmentSpecError(f"{COMPOSE_FILE}: not UTF-8") from exc
    document = _expect_mapping(_load_yaml(text), COMPOSE_FILE)

    def check_dollars(value: str, path: str) -> None:
        if not _dollar_ok(value):
            raise EnvironmentSpecError(
                f"{COMPOSE_FILE}: {path}: `$` must be written `$$` (a literal dollar); "
                "interpolation is not allowed"
            )

    _walk_strings(document, COMPOSE_FILE, check_dollars)

    unknown = set(document) - _TOP_LEVEL_KEYS
    if unknown:
        raise EnvironmentSpecError(
            f"{COMPOSE_FILE}: top-level key(s) not allowed: {sorted(unknown)}"
        )
    services_raw = _expect_mapping(document.get("services"), f"{COMPOSE_FILE}: services")
    if not services_raw:
        raise EnvironmentSpecError(f"{COMPOSE_FILE}: services must declare at least one service")
    networks_raw = _expect_mapping(document.get("networks") or _EMPTY, f"{COMPOSE_FILE}: networks")
    volumes_raw = _expect_mapping(document.get("volumes") or _EMPTY, f"{COMPOSE_FILE}: volumes")

    for name, network in networks_raw.items():
        _check_name(name, "network")
        if name == "default":
            raise EnvironmentSpecError(
                "network name 'default' is reserved (it is compose's implicit network)"
            )
        where = f"networks.{name}"
        mapping = _expect_mapping(_EMPTY if network is None else network, where)
        unknown = set(mapping) - {"internal", "driver"}
        if unknown:
            raise EnvironmentSpecError(f"{where}: key(s) not allowed: {sorted(unknown)}")
        if mapping.get("internal") is not True:
            raise EnvironmentSpecError(f"{where}: every network must declare `internal: true`")
        if "driver" in mapping and mapping["driver"] != "bridge":
            raise EnvironmentSpecError(f"{where}: driver must be `bridge`")
    for name, volume in volumes_raw.items():
        _check_name(name, "volume")
        if volume is not None and volume != {}:
            raise EnvironmentSpecError(
                f"volumes.{name}: must be empty (no driver options, external, or name)"
            )

    services: dict[str, _RawService] = {}
    for name, raw in services_raw.items():
        _check_name(name, "service")
        services[name] = _lint_raw_service(
            name,
            _expect_mapping(raw, f"services.{name}"),
            files,
            set(networks_raw),
            set(volumes_raw),
        )
    for service in services.values():
        for dependency in service.depends_on:
            if dependency not in services:
                raise EnvironmentSpecError(
                    f"services.{service.name}.depends_on: unknown service {dependency!r}"
                )
    return services, sorted(networks_raw), sorted(volumes_raw)


def _lint_raw_service(
    name: str,
    raw: dict[str, object],
    files: Mapping[str, bytes],
    networks: set[str],
    volumes: set[str],
) -> _RawService:
    where = f"services.{name}"
    unknown = set(raw) - _SERVICE_KEYS
    if unknown:
        raise EnvironmentSpecError(f"{where}: key(s) not allowed: {sorted(unknown)}")
    service = _RawService(name=name)

    if ("image" in raw) == ("build" in raw):
        raise EnvironmentSpecError(f"{where}: declare exactly one of `image` and `build`")
    if "image" in raw:
        image = raw["image"]
        if not isinstance(image, str) or not dockerfile_lint.is_digest_pinned(image):
            raise EnvironmentSpecError(
                f"{where}.image: {image!r} must be digest-pinned (`repo@sha256:<64 hex>`)"
            )
        service.image = image
    else:
        service.build = _lint_build(raw["build"], f"{where}.build", files)
    if "x-layer" in raw:
        service.layer = _lint_layer(raw["x-layer"], f"{where}.x-layer", files)

    for key in ("command", "entrypoint"):
        if key in raw:
            value = raw[key]
            if not isinstance(value, str):
                _expect_str_list(value, f"{where}.{key}")
    for key in ("working_dir", "user", "stop_grace_period"):
        if key in raw and not isinstance(raw[key], str):
            raise EnvironmentSpecError(f"{where}.{key}: must be a string")
    for key in ("tty", "stdin_open"):
        if key in raw and not isinstance(raw[key], bool):
            raise EnvironmentSpecError(f"{where}.{key}: must be a boolean")
    if "environment" in raw:
        environment = _expect_mapping(raw["environment"], f"{where}.environment")
        for variable, value in environment.items():
            if value is None or isinstance(value, (dict, list)):
                raise EnvironmentSpecError(
                    f"{where}.environment.{variable}: must be a literal value (a bare name would "
                    "inherit from the driver's environment)"
                )
    if "labels" in raw:
        labels = raw["labels"]
        if isinstance(labels, dict):
            for key, value in _expect_mapping(cast(object, labels), f"{where}.labels").items():
                if not isinstance(value, (str, int, float, bool)):
                    raise EnvironmentSpecError(f"{where}.labels.{key}: must be a literal value")
        else:
            _expect_str_list(labels, f"{where}.labels")
    if "healthcheck" in raw:
        healthcheck = _expect_mapping(raw["healthcheck"], f"{where}.healthcheck")
        unknown = set(healthcheck) - _HEALTHCHECK_KEYS
        if unknown:
            raise EnvironmentSpecError(
                f"{where}.healthcheck: key(s) not allowed: {sorted(unknown)}"
            )
        if "test" not in healthcheck:
            raise EnvironmentSpecError(f"{where}.healthcheck: needs a `test`")
        # `test: ["NONE"]` disables the image's healthcheck rather than declaring one.
        service.has_healthcheck = healthcheck["test"] not in ("NONE", ["NONE"])
    if "depends_on" in raw:
        service.depends_on = _lint_depends_on(raw["depends_on"], f"{where}.depends_on")
    if "networks" in raw:
        service.networks = _lint_networks(raw["networks"], f"{where}.networks", networks)
    if "volumes" in raw:
        for index, mount in enumerate(_expect_str_list(raw["volumes"], f"{where}.volumes")):
            match = _VOLUME_MOUNT_RE.fullmatch(mount)
            if match is None or match.group(1) not in volumes:
                raise EnvironmentSpecError(
                    f"{where}.volumes[{index}]: {mount!r} must be `<declared volume>:/path[:ro]`"
                )
    if "cpus" in raw:
        service.cpus = parse_cpus(raw["cpus"], where=f"{where}.cpus")
    if "mem_limit" in raw:
        service.memory_mb = parse_memory_mb(raw["mem_limit"], where=f"{where}.mem_limit")
    if "profiles" in raw:
        service.profiles = tuple(_expect_str_list(raw["profiles"], f"{where}.profiles"))
    if "restart" in raw and raw["restart"] != "no":
        raise EnvironmentSpecError(f'{where}.restart: only "no" is allowed')
    if "network_mode" in raw:
        if raw["network_mode"] != "none":
            raise EnvironmentSpecError(f"{where}.network_mode: only `none` is allowed")
        service.network_mode_none = True
    if "x-egress" in raw:
        service.egress = _parse_egress(raw["x-egress"], f"{where}.x-egress")

    if service.network_mode_none and service.egress is not None:
        raise EnvironmentSpecError(
            f"{where}: `network_mode: none` and `x-egress` contradict each other"
        )
    if service.network_mode_none and service.networks:
        raise EnvironmentSpecError(
            f"{where}: `network_mode: none` and `networks` contradict each other"
        )
    if not service.networks and not service.network_mode_none and service.egress is None:
        raise EnvironmentSpecError(
            f"{where}: a service on no network must declare `x-egress` or `network_mode: none` "
            "(compose would otherwise put it on its implicit, non-internal default network)"
        )
    return service


def _lint_build(
    value: object,
    where: str,
    files: Mapping[str, bytes],
    *,
    allowed_keys: frozenset[str] = _BUILD_KEYS,
) -> BuildDefinition:
    if isinstance(value, str):
        mapping: dict[str, object] = {"context": value}
    else:
        mapping = _expect_mapping(value, where)
    unknown = set(mapping) - allowed_keys
    if unknown:
        raise EnvironmentSpecError(f"{where}: key(s) not allowed: {sorted(unknown)}")
    context_value = mapping.get("context")
    if not isinstance(context_value, str):
        raise EnvironmentSpecError(f"{where}: needs a `context` path")
    context = _normalize_relative(context_value, where=f"{where}.context")
    dockerfile_value = mapping.get("dockerfile", "Dockerfile")
    if not isinstance(dockerfile_value, str):
        raise EnvironmentSpecError(f"{where}.dockerfile: must be a string")
    dockerfile_rel = _normalize_relative(dockerfile_value, where=f"{where}.dockerfile")
    dockerfile_path = posixpath.normpath(posixpath.join(context, dockerfile_rel))
    if dockerfile_path == ".." or dockerfile_path.startswith("../"):
        raise EnvironmentSpecError(f"{where}.dockerfile: {dockerfile_value!r} escapes the tree")
    if dockerfile_path not in files:
        raise EnvironmentSpecError(f"{where}: Dockerfile {dockerfile_path!r} is not in the tree")
    if context != "." and not any(
        path == context or path.startswith(context + "/") for path in files
    ):
        raise EnvironmentSpecError(f"{where}.context: {context!r} is not a directory in the tree")
    args: dict[str, str] = {}
    if "args" in mapping:
        for key, item in _expect_mapping(mapping["args"], f"{where}.args").items():
            if item is None or isinstance(item, (dict, list)):
                raise EnvironmentSpecError(f"{where}.args.{key}: must be a literal value")
            if key.upper().startswith("BUILDKIT_"):
                raise EnvironmentSpecError(
                    f"{where}.args.{key}: BUILDKIT_* arguments are the builder's (BUILDKIT_SYNTAX "
                    "selects a frontend, sidestepping the Dockerfile lint)"
                )
            args[key] = str(item)
    target = mapping.get("target")
    if target is not None and not isinstance(target, str):
        raise EnvironmentSpecError(f"{where}.target: must be a string")
    try:
        files[dockerfile_path].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise EnvironmentSpecError(f"{dockerfile_path}: not UTF-8") from exc
    return BuildDefinition(context=context, dockerfile=dockerfile_path, args=args, target=target)


def _lint_layer(value: object, where: str, files: Mapping[str, bytes]) -> BuildDefinition:
    """An `x-layer` is shaped like `build:` (`context`, optional `dockerfile`) but its Dockerfile
    carries no `FROM`: the provider writes one naming the service's own image."""
    layer = _lint_build(value, where, files, allowed_keys=_LAYER_KEYS)
    try:
        DockerfileFragment(content=files[layer.dockerfile].decode("utf-8"))
    except ValueError as exc:
        raise EnvironmentSpecError(f"{where}: {layer.dockerfile}: {exc}") from exc
    return layer


def _lint_depends_on(value: object, where: str) -> dict[str, str]:
    if isinstance(value, list):
        return {name: "service_started" for name in _expect_str_list(cast(object, value), where)}
    result: dict[str, str] = {}
    for name, entry in _expect_mapping(value, where).items():
        mapping = _expect_mapping(entry, f"{where}.{name}")
        unknown = set(mapping) - {"condition"}
        if unknown:
            raise EnvironmentSpecError(f"{where}.{name}: key(s) not allowed: {sorted(unknown)}")
        condition = mapping.get("condition", "service_started")
        if condition not in _DEPENDS_CONDITIONS:
            raise EnvironmentSpecError(
                f"{where}.{name}.condition: {condition!r} is not a condition"
            )
        result[name] = str(condition)
    return result


def _lint_networks(value: object, where: str, declared: set[str]) -> dict[str, tuple[str, ...]]:
    result: dict[str, tuple[str, ...]] = {}
    if isinstance(value, list):
        for name in _expect_str_list(cast(object, value), where):
            result[name] = ()
    else:
        for name, entry in _expect_mapping(value, where).items():
            aliases: tuple[str, ...] = ()
            if entry is not None:
                mapping = _expect_mapping(entry, f"{where}.{name}")
                unknown = set(mapping) - {"aliases"}
                if unknown:
                    raise EnvironmentSpecError(
                        f"{where}.{name}: key(s) not allowed: {sorted(unknown)}"
                    )
                if "aliases" in mapping:
                    aliases = tuple(_expect_str_list(mapping["aliases"], f"{where}.{name}.aliases"))
            result[name] = aliases
    for name in result:
        if name not in declared:
            raise EnvironmentSpecError(f"{where}: unknown network {name!r}")
    return result


# --- pass two: compose's normalized document ------------------------------------------------------


def _write_tree(files: Mapping[str, bytes], root: Path) -> None:
    for path, data in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def normalize_with_compose(files: Mapping[str, bytes]) -> JSONObject:
    """Run `docker compose config --no-interpolate --format json` over the tree."""
    with tempfile.TemporaryDirectory(prefix="compose-lint-") as tmp:
        root = Path(tmp)
        _write_tree(files, root)
        exit_code, stdout, stderr = run_docker_sync(
            compose_args(
                "--project-directory",
                str(root),
                "-p",
                _LINT_PROJECT_NAME,
                "-f",
                str(root / COMPOSE_FILE),
                "config",
                "--no-interpolate",
                "--format",
                "json",
            ),
            timeout_s=_NORMALIZATION_TIMEOUT_S,
        )
    if exit_code != 0:
        raise EnvironmentSpecError(f"compose rejected {COMPOSE_FILE}: {stderr.strip()}")
    try:
        loaded = cast(object, yaml.safe_load(stdout))
    except yaml.YAMLError as exc:
        raise EnvironmentSpecError(f"compose config output was not parseable: {exc}") from exc
    if not isinstance(loaded, dict):
        raise EnvironmentSpecError("compose config output was not a mapping")
    return cast(JSONObject, loaded)


_NORMALIZED_SERVICE_KEYS = _SERVICE_KEYS | {"name"}
_NORMALIZED_NETWORK_KEYS = frozenset({"internal", "driver", "name"})
_NORMALIZED_VOLUME_KEYS = frozenset({"name"})
_NORMALIZED_VOLUME_MOUNT_KEYS = frozenset({"type", "source", "target", "read_only", "volume"})


def _lint_normalized(document: JSONObject, raw_services: Mapping[str, _RawService]) -> None:
    """Allowlist the normalized document, tolerating the shapes compose itself adds."""
    unknown = set(document) - (_TOP_LEVEL_KEYS | {"name"})
    if unknown:
        raise EnvironmentSpecError(
            f"compose config: top-level key(s) not allowed: {sorted(unknown)}"
        )
    services = _expect_mapping(document.get("services"), "compose config: services")
    if set(services) != set(raw_services):
        raise EnvironmentSpecError(
            "compose config: the normalized services differ from the declared ones "
            f"({sorted(set(services) ^ set(raw_services))})"
        )
    for name, raw in services.items():
        where = f"compose config: services.{name}"
        service = _expect_mapping(raw, where)
        unknown = set(service) - _NORMALIZED_SERVICE_KEYS
        if unknown:
            raise EnvironmentSpecError(f"{where}: key(s) not allowed: {sorted(unknown)}")
        if "depends_on" in service:
            for dependency, entry in _expect_mapping(
                service["depends_on"], f"{where}.depends_on"
            ).items():
                keys = set(_expect_mapping(entry, f"{where}.depends_on.{dependency}"))
                if keys - {"condition", "required"}:
                    raise EnvironmentSpecError(
                        f"{where}.depends_on.{dependency}: key(s) not allowed: {sorted(keys)}"
                    )
        if "volumes" in service:
            mounts = service["volumes"]
            if not isinstance(mounts, list):
                raise EnvironmentSpecError(f"{where}.volumes: must be a list")
            for index, mount in enumerate(cast(list[object], mounts)):
                mapping = _expect_mapping(mount, f"{where}.volumes[{index}]")
                if mapping.get("type") != "volume" or set(mapping) - _NORMALIZED_VOLUME_MOUNT_KEYS:
                    raise EnvironmentSpecError(
                        f"{where}.volumes[{index}]: only named volume mounts are allowed"
                    )
        if "networks" in service:
            for network, entry in _expect_mapping(service["networks"], f"{where}.networks").items():
                if entry is not None:
                    keys = set(_expect_mapping(entry, f"{where}.networks.{network}"))
                    if keys - {"aliases"}:
                        raise EnvironmentSpecError(
                            f"{where}.networks.{network}: key(s) not allowed: {sorted(keys)}"
                        )
        if "build" in service:
            keys = set(_expect_mapping(service["build"], f"{where}.build"))
            if keys - _BUILD_KEYS:
                raise EnvironmentSpecError(
                    f"{where}.build: key(s) not allowed: {sorted(keys - _BUILD_KEYS)}"
                )
    for name, raw in _expect_mapping(
        document.get("networks") or _EMPTY, "compose config: networks"
    ).items():
        keys = set(
            _expect_mapping(raw if raw is not None else {}, f"compose config: networks.{name}")
        )
        if disallowed := sorted(keys - _NORMALIZED_NETWORK_KEYS):
            raise EnvironmentSpecError(
                f"compose config: networks.{name}: key(s) not allowed: {disallowed}"
            )
    for name, raw in _expect_mapping(
        document.get("volumes") or _EMPTY, "compose config: volumes"
    ).items():
        keys = set(
            _expect_mapping(raw if raw is not None else {}, f"compose config: volumes.{name}")
        )
        if disallowed := sorted(keys - _NORMALIZED_VOLUME_KEYS):
            raise EnvironmentSpecError(
                f"compose config: volumes.{name}: key(s) not allowed: {disallowed}"
            )


def _service_definitions(
    document: JSONObject, raw_services: Mapping[str, _RawService]
) -> dict[str, ServiceDefinition]:
    services = _expect_mapping(document.get("services"), "compose config: services")
    result: dict[str, ServiceDefinition] = {}
    for name, raw in raw_services.items():
        normalized = cast(JSONObject, services[name])
        result[name] = ServiceDefinition(
            name=name,
            image=raw.image,
            build=raw.build,
            layer=raw.layer,
            egress=raw.egress,
            network_mode_none=raw.network_mode_none,
            networks=MappingProxyType(dict(raw.networks)),
            depends_on=MappingProxyType(dict(raw.depends_on)),
            profiles=raw.profiles,
            has_healthcheck=raw.has_healthcheck,
            cpus=raw.cpus,
            memory_mb=raw.memory_mb,
            normalized=cast(FrozenJSONObject, freeze_json(normalized)),
        )
    return result


class _Digest(Protocol):
    def update(self, data: bytes, /) -> None: ...


def _hash_component(digest: _Digest, data: bytes) -> None:
    """Feed one length-prefixed component, so no arrangement of components can collide with
    another (a delimiter byte can appear inside file contents; a length cannot be forged)."""
    digest.update(len(data).to_bytes(8, "big"))
    digest.update(data)


def _hash_mapping(digest: _Digest, items: Mapping[str, bytes]) -> None:
    _hash_component(digest, len(items).to_bytes(8, "big"))
    for key in sorted(items):
        _hash_component(digest, key.encode("utf-8"))
        _hash_component(digest, items[key])


def _tree_hash(files: Mapping[str, bytes]) -> str:
    digest = hashlib.sha256()
    _hash_mapping(digest, files)
    return digest.hexdigest()


@functools.lru_cache(maxsize=256)
def _lint_cached(tree: tuple[tuple[str, bytes], ...]) -> ComposeDocument:
    files = dict(tree)
    raw_services, networks, volumes = _lint_raw(files)
    document = normalize_with_compose(files)
    _lint_normalized(document, raw_services)
    return ComposeDocument(
        services=MappingProxyType(_service_definitions(document, raw_services)),
        networks=tuple(networks),
        volumes=tuple(volumes),
        normalized=cast(FrozenJSONObject, freeze_json(document)),
    )


# --- the spec ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class EnvironmentSpec:
    """A compose project as a file tree: `compose.yaml` at the root, plus the Dockerfiles and
    build contexts it references. Relative POSIX paths, inline bytes. Validated on construction
    (`EnvironmentSpecError`); construction needs the `docker compose` CLI, not a daemon.

    Validation runs `docker compose config` synchronously, on the order of a hundred
    milliseconds, once per distinct tree in the process (later constructions of the same tree
    hit a cache). Build specs up front rather than inside an event loop's hot path.

    Attributes:
        files: The tree, read-only (copied at construction). Small inline bytes only.
    """

    files: Mapping[str, bytes]
    _compose: ComposeDocument = field(init=False, repr=False, compare=False)
    _environment_id: str = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        files = MappingProxyType(dict(self.files))
        object.__setattr__(self, "files", files)
        object.__setattr__(self, "_environment_id", _tree_hash(files))
        object.__setattr__(self, "_compose", _lint_cached(tuple(sorted(files.items()))))

    @property
    def environment_id(self) -> str:
        """sha256 over the sorted (path, bytes) tree."""
        return self._environment_id

    @property
    def compose(self) -> ComposeDocument:
        """The normalized, linted document."""
        return self._compose

    def dockerfile_text(self, build: BuildDefinition) -> str:
        return self.files[build.dockerfile].decode("utf-8")

    def context_files(self, build: BuildDefinition) -> dict[str, bytes]:
        """The files under a build context, keyed by their path relative to the context."""
        if build.context == ".":
            return dict(self.files)
        prefix = build.context + "/"
        return {
            path[len(prefix) :]: data
            for path, data in self.files.items()
            if path.startswith(prefix)
        }


def build_content_hash(spec: EnvironmentSpec, build: BuildDefinition) -> str:
    """sha256 over everything that determines a build's result on one platform: the Dockerfile,
    the context files, the build arguments and the target."""
    digest = hashlib.sha256()
    _hash_component(digest, spec.files[build.dockerfile])
    _hash_mapping(digest, spec.context_files(build))
    _hash_mapping(digest, {key: value.encode("utf-8") for key, value in build.args.items()})
    _hash_component(digest, b"" if build.target is None else b"\x01" + build.target.encode("utf-8"))
    return digest.hexdigest()


# --- helpers for building specs -------------------------------------------------------------------


def _dump_yaml(document: JSONValue) -> bytes:
    return yaml.safe_dump(document, sort_keys=False, default_flow_style=False).encode("utf-8")


def single_service_environment(
    dockerfile: str,
    *,
    files: Mapping[str, bytes] | None = None,
    egress: EgressPolicy | None,
    command: Sequence[str] | None = ("sleep", "infinity"),
    service: str = "agent",
    cpus: float | None = None,
    memory_mb: int | None = None,
    layer: DockerfileFragment | None = None,
) -> EnvironmentSpec:
    """The tree for the one-container case: a service built from `dockerfile` with `files` as
    its build context, optionally with `layer` (a harness install, say) applied on top by the
    provider as the service's `x-layer`.

    `egress=None` gives the service `network_mode: none` (the exec-based proxy listener still
    reaches it). `command` is written into the author's file: a provider never injects a
    keepalive, since that would override an image's own `CMD`.
    """
    context = service
    tree: dict[str, bytes] = {f"{context}/Dockerfile": dockerfile.encode("utf-8")}
    for path, data in (files or {}).items():
        tree[f"{context}/{path}"] = data
    definition: dict[str, JSONValue] = {"build": {"context": f"./{context}"}}
    if layer is not None:
        layer_context = f"{service}-layer"
        tree[f"{layer_context}/Dockerfile"] = layer.content.encode("utf-8")
        for path, data in layer.context.items():
            tree[f"{layer_context}/{path}"] = data
        definition["x-layer"] = f"./{layer_context}"
    if command is not None:
        definition["command"] = list(command)
    if egress is None:
        definition["network_mode"] = "none"
    elif isinstance(egress, EgressFull):
        definition["x-egress"] = "full"
    else:
        x_egress: dict[str, JSONValue] = {"allow": list(egress.allow)}
        if egress.provider_tools:
            x_egress["provider_tools"] = [str(family) for family in sorted(egress.provider_tools)]
        definition["x-egress"] = x_egress
    if cpus is not None:
        definition["cpus"] = cpus
    if memory_mb is not None:
        definition["mem_limit"] = f"{memory_mb}m"
    tree[COMPOSE_FILE] = _dump_yaml({"services": {service: definition}})
    return EnvironmentSpec(tree)
