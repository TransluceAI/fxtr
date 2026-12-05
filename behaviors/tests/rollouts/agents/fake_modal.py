"""A stand-in for Modal's client: the few classes the Modal host code calls, recording what they
were asked. Installed as the `modal` module for a test (`install`), so the code under test, which
imports `modal` when it first needs it, gets this one, and the suite needs neither the real
client nor an account.

Volumes and Dicts model what was measured of the real ones: a Volume's create-if-absent refuses
a file that exists when the upload is staged, but two uploads staged before either finishes both
succeed and the last one's content wins (`FakeUpload`); a Dict's `put(..., skip_if_exists=True)`
has exactly one winner; writes through either are visible to the next reader at once.
"""

import contextlib
import sys
import types
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, BinaryIO

import pytest


@dataclass
class FakeStream:
    data: bytes = b""
    written: list[bytes] = field(default_factory=list[bytes])
    closed: bool = False

    def read(self) -> bytes:
        return self.data

    def write(self, data: bytes) -> None:
        self.written.append(data)

    def write_eof(self) -> None:
        self.closed = True

    def drain(self) -> None:
        pass


@dataclass
class FakeProcess:
    exit_code: int = 0
    stdout: FakeStream = field(default_factory=FakeStream)
    stderr: FakeStream = field(default_factory=FakeStream)
    stdin: FakeStream = field(default_factory=FakeStream)

    def wait(self) -> int:
        return self.exit_code


@dataclass
class FakeImage:
    """An image by id, or one being defined: `base` and `commands` record its definition."""

    object_id: str
    base: str = ""
    commands: list[str] = field(default_factory=list[str])

    def env(self, variables: dict[str, str]) -> "FakeImage":
        return self

    def run_commands(self, *commands: str) -> "FakeImage":
        self.commands.extend(commands)
        return self


@dataclass
class FakeSandbox:
    """One sandbox. `exit_code` is what `poll` returns: None while it runs."""

    world: "FakeModal"
    object_id: str
    command: tuple[str, ...]
    options: dict[str, Any]
    exit_code: int | None = None
    execs: list[tuple[tuple[str, ...], dict[str, Any]]] = field(
        default_factory=list[tuple[tuple[str, ...], dict[str, Any]]]
    )
    next_process: FakeProcess = field(default_factory=FakeProcess)

    def wait_until_ready(self, *, timeout: int = 300) -> None:
        self.world.log.append(f"ready {self.object_id}")
        if self.world.ready_error is not None:
            raise self.world.ready_error

    def poll(self) -> int | None:
        return self.exit_code

    def terminate(self) -> None:
        self.world.log.append(f"terminate {self.object_id}")
        self.exit_code = 137

    def exec(self, *command: str, **options: Any) -> FakeProcess:
        self.execs.append((command, options))
        if self.world.responder is not None:
            return self.world.responder(self, command)
        return self.next_process

    def snapshot_filesystem(self, timeout: int = 55, *, ttl: int | None = 2592000) -> FakeImage:
        self.world.log.append(f"snapshot {self.object_id} ttl={ttl}")
        return FakeImage(f"im-of-{self.object_id}")


class NotFoundError(Exception):
    """Modal's own not-found error, which some Volume calls raise."""


class InvalidError(Exception):
    """Modal's error for an invalid request, which removing a missing file raises."""


@dataclass(frozen=True)
class FakeEntry:
    """Modal's `FileEntry`: `type` 1 is a file, 2 a directory."""

    path: str
    type: int
    mtime: int
    size: int


def _clean(path: str) -> str:
    return path.strip("/")


@dataclass
class FakeUpload:
    """A `batch_upload` context: each file is checked when staged and written at the end."""

    volume: "FakeVolume"
    force: bool
    staged: list[tuple[str, bytes]] = field(default_factory=list[tuple[str, bytes]])

    def put_file(self, local_file: BinaryIO, remote_path: str) -> None:
        path = _clean(remote_path)
        if not self.force and path in self.volume.files:
            raise FileExistsError(f"{path} already exists")
        self.staged.append((path, local_file.read()))


@dataclass
class FakeVolume:
    """A Volume's files by path, each with its contents and modification time."""

    world: "FakeModal"
    name: str
    files: dict[str, tuple[bytes, int]] = field(default_factory=dict[str, tuple[bytes, int]])
    writable: bool = True

    def read_only(self) -> "FakeVolume":
        return FakeVolume(self.world, self.name, self.files, writable=False)

    def write(self, path: str, data: bytes) -> None:
        """A write as a mounted VM makes it, visible at once."""
        self.files[_clean(path)] = (data, int(self.world.now.timestamp()))

    def read_file(self, path: str) -> Iterator[bytes]:
        path = _clean(path)
        if path not in self.files:
            raise FileNotFoundError(path)
        yield self.files[path][0]

    def listdir(self, path: str, *, recursive: bool = False) -> list[FakeEntry]:
        prefix = _clean(path) + "/" if _clean(path) else ""
        entries: dict[str, FakeEntry] = {}
        for name, (data, mtime) in self.files.items():
            if not name.startswith(prefix):
                continue
            rest = name[len(prefix) :]
            if recursive or "/" not in rest:
                entries[name] = FakeEntry(name, 1, mtime, len(data))
            if "/" in rest:
                parts = rest.split("/")[:-1]
                for depth in range(1, len(parts) + 1 if recursive else 2):
                    directory = prefix + "/".join(parts[:depth])
                    entries.setdefault(directory, FakeEntry(directory, 2, mtime, 0))
        if not entries:
            raise NotFoundError(f"no such path {path}")
        return sorted(entries.values(), key=lambda entry: entry.path)

    @contextlib.contextmanager
    def batch_upload(self, force: bool = False) -> Iterator[FakeUpload]:
        if not self.writable:
            raise RuntimeError("Read-only Volume can not be written to")
        upload = FakeUpload(self, force)
        yield upload
        for path, data in upload.staged:
            self.write(path, data)

    def remove_file(self, path: str, recursive: bool = False) -> None:
        path = _clean(path)
        doomed = [n for n in self.files if n == path or (recursive and n.startswith(path + "/"))]
        if not doomed:
            raise InvalidError("No such file or directory.")
        for name in doomed:
            del self.files[name]


@dataclass
class FakeApp:
    app_id: str
    name: str


@dataclass
class FakeModal:
    """The fake client's state: every sandbox made, and a log of lifecycle calls in order."""

    log: list[str] = field(default_factory=list[str])
    sandboxes: list[FakeSandbox] = field(default_factory=list[FakeSandbox])
    lookups: list[tuple[str, dict[str, Any]]] = field(
        default_factory=list[tuple[str, dict[str, Any]]]
    )
    dicts: dict[str, dict[str, Any]] = field(default_factory=dict[str, dict[str, Any]])
    volumes: dict[str, FakeVolume] = field(default_factory=dict[str, FakeVolume])
    deleted_images: list[str] = field(default_factory=list[str])
    create_error: Exception | None = None
    ready_error: Exception | None = None
    responder: Callable[[FakeSandbox, tuple[str, ...]], FakeProcess] | None = None
    now: datetime = field(default_factory=lambda: datetime.now(UTC).replace(microsecond=0))

    def volume(self, name: str) -> FakeVolume:
        return self.volumes.setdefault(name, FakeVolume(self, name))

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        world = self
        module = types.ModuleType("modal")

        class Sandbox:
            @staticmethod
            def create(*command: str, **options: Any) -> FakeSandbox:
                if world.create_error is not None:
                    raise world.create_error
                sandbox = FakeSandbox(world, f"sb-{len(world.sandboxes) + 1}", command, options)
                world.sandboxes.append(sandbox)
                world.log.append(f"create {sandbox.object_id}")
                return sandbox

            @staticmethod
            def from_id(sandbox_id: str) -> FakeSandbox:
                return next(s for s in world.sandboxes if s.object_id == sandbox_id)

        class App:
            @staticmethod
            def lookup(name: str, **options: Any) -> FakeApp:
                world.lookups.append((name, options))
                return FakeApp(f"ap-{name}", name)

        class Image:
            @staticmethod
            def from_id(image_id: str) -> FakeImage:
                return FakeImage(image_id)

            @staticmethod
            def from_registry(tag: str, **options: Any) -> FakeImage:
                return FakeImage("im-defined", base=tag)

        class Probe:
            @staticmethod
            def with_exec(*command: str, interval_ms: int = 100) -> tuple[str, ...]:
                return command

        class Dict:
            def __init__(self, name: str) -> None:
                self._store = world.dicts.setdefault(name, {})

            @classmethod
            def from_name(cls, name: str, **options: Any) -> "Dict":
                return cls(name)

            def get(self, key: str, default: Any = None) -> Any:
                return self._store.get(key, default)

            def put(self, key: str, value: Any, *, skip_if_exists: bool = False) -> bool:
                if skip_if_exists and key in self._store:
                    return False
                self._store[key] = value
                return True

            def pop(self, key: str, *default: Any) -> Any:
                return self._store.pop(key, *default)

        class Volume:
            @staticmethod
            def from_name(name: str, **options: Any) -> FakeVolume:
                return world.volume(name)

        experimental = types.ModuleType("modal.experimental")

        def image_delete(image_id: str) -> None:
            world.deleted_images.append(image_id)

        setattr(experimental, "image_delete", image_delete)
        for name, value in (
            ("Sandbox", Sandbox),
            ("App", App),
            ("Image", Image),
            ("Probe", Probe),
            ("Dict", Dict),
            ("Volume", Volume),
            ("experimental", experimental),
        ):
            setattr(module, name, value)
        monkeypatch.setitem(sys.modules, "modal", module)
        monkeypatch.setitem(sys.modules, "modal.experimental", experimental)
