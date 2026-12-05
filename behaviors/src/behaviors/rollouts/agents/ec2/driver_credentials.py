"""Per-machine driver keys: credentials for drivers that must not depend on an interactive login.

The installer runs `add`, `rotate` and `remove` for a named machine. Each machine gets an IAM user
(`bhv-<installation>-<machine>`, tagged with the installation's ID, its only permission
`sts:AssumeRole` on the installation's driver role) whose access key goes straight into a local
store: the OS keychain via `keyring`, or a 0600 file where there is none (a headless node). The
key never appears in CloudFormation, the console or the terminal. A profile in the AWS config
file runs `behaviors-ec2 credential-process`, which reads the stored *current* key afresh on
each call and prints the driver role's temporary credentials, so one profile is all a driver
needs and a running sweep picks up a rotated key at its next refresh.

The store holds one record per machine, written atomically, with a *current* key and optionally a
*pending* or a *retiring* one; `rotate` follows a recovery contract (see `rotate`) so that
re-running it after an interruption at any step converges. Commands that change a machine's
credentials hold a per-machine lock, so two never interleave.

Ownership is per installation: the user's name and tag, the store's entry and the profile's
marker are all derived from the installation's ID (unique to one creation of its storage stack),
never from the stack name alone, so another account's or Region's installation of the same name
is never touched.
"""

import contextlib
import fcntl
import hashlib
import json
import os
import re
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from behaviors.rollouts.agents.ec2 import aws, names
from behaviors.rollouts.agents.ec2.janitor import error_code

if TYPE_CHECKING:
    import boto3
    from mypy_boto3_iam import IAMClient
    from mypy_boto3_sts import STSClient

USER_PATH = "/behaviors/"
TAG_MACHINE = "behaviors:machine"
_POLICY_NAME = "assume-driver-role"
_MACHINE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,39}$")
_SESSION_S = 3600
# New keys take a few seconds to work everywhere.
_VERIFY_ATTEMPTS = 12
_VERIFY_RETRY_S = 5.0
_LOCK_WAIT_S = 30.0
# Errors meaning the key presented isn't (or is no longer, or not yet) a valid key.
_BAD_KEY = frozenset({"InvalidClientTokenId", "SignatureDoesNotMatch", "AccessDenied"})
KEY_MAX_AGE_DAYS = 90


class CredentialsError(Exception):
    """A driver-credentials operation can't proceed; the message says what to do."""


def home() -> Path:
    """Where this machine keeps behaviors-ec2 state: stored keys (with the file store) and locks."""
    return Path(os.environ.get("BEHAVIORS_EC2_HOME", Path.home() / ".config" / "behaviors-ec2"))


@dataclass(frozen=True)
class Installation:
    """What machine keys need to know about the installation they drive."""

    stack: str
    installation_id: str
    driver_role: str  # "" when only removing (the main stack, and its role, may be gone)
    account: str
    region: str

    @property
    def profile(self) -> str:
        return profile_name(self.account, self.region, self.stack)


def check_machine_name(machine: str) -> None:
    if not _MACHINE_NAME.fullmatch(machine):
        raise CredentialsError(
            f"{machine!r} isn't a usable machine name: letters, digits and hyphens, at most 40"
        )


def user_name(installation_id: str, machine: str) -> str:
    """The machine's IAM user: account-wide, so named after the installation, not the stack."""
    return f"bhv-{installation_id.replace('-', '')[:8]}-{machine}"


# --- the local record ------------------------------------------------------------------------


@dataclass(frozen=True)
class AccessKey:
    key_id: str
    secret: str


@dataclass(frozen=True)
class KeyRecord:
    """One machine's keys. `current` is the only one ever used to obtain credentials; `pending`
    (created, not yet verified) and `retiring` (replaced, not yet deleted in IAM) exist only
    while a rotation is in progress. `role_arn` and `region` let `credential-process` work with
    nothing but the record."""

    role_arn: str
    region: str
    current: AccessKey
    pending: AccessKey | None = None
    retiring: AccessKey | None = None

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> "KeyRecord":
        data = json.loads(text)

        def key(value: Any) -> AccessKey | None:
            return AccessKey(**value) if value else None

        current = key(data["current"])
        assert current is not None
        return cls(
            role_arn=data["role_arn"],
            region=data["region"],
            current=current,
            pending=key(data.get("pending")),
            retiring=key(data.get("retiring")),
        )


class KeyStore(Protocol):
    """Where a machine's record lives; each write replaces the whole record atomically."""

    def read(self, installation_id: str, machine: str) -> KeyRecord | None: ...
    def write(self, installation_id: str, machine: str, record: KeyRecord) -> None: ...
    def delete(self, installation_id: str, machine: str) -> None: ...


class FileStore:
    """Records as 0600 files in a 0700 directory, replaced by rename."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = root or home() / "keys"

    def _path(self, installation_id: str, machine: str) -> Path:
        return self.root / installation_id / f"{machine}.json"

    def read(self, installation_id: str, machine: str) -> KeyRecord | None:
        path = self._path(installation_id, machine)
        return KeyRecord.from_json(path.read_text()) if path.exists() else None

    def write(self, installation_id: str, machine: str, record: KeyRecord) -> None:
        path = self._path(installation_id, machine)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".record-")
        try:
            os.fchmod(handle, 0o600)
            with os.fdopen(handle, "w") as file:
                file.write(record.to_json())
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, path)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise

    def delete(self, installation_id: str, machine: str) -> None:
        self._path(installation_id, machine).unlink(missing_ok=True)


class KeyringStore:
    """Records as one item each in the OS keychain."""

    SERVICE = "behaviors-ec2"

    def read(self, installation_id: str, machine: str) -> KeyRecord | None:
        import keyring

        text = keyring.get_password(self.SERVICE, f"{installation_id}/{machine}")
        return KeyRecord.from_json(text) if text else None

    def write(self, installation_id: str, machine: str, record: KeyRecord) -> None:
        import keyring

        keyring.set_password(self.SERVICE, f"{installation_id}/{machine}", record.to_json())

    def delete(self, installation_id: str, machine: str) -> None:
        import keyring
        import keyring.errors

        with contextlib.suppress(keyring.errors.PasswordDeleteError):
            keyring.delete_password(self.SERVICE, f"{installation_id}/{machine}")


def default_store() -> KeyStore:
    """The OS keychain if this machine has a usable one, else files. `BEHAVIORS_EC2_KEY_STORE`
    (`keyring` or `file`) overrides; every command on a machine must agree, so set it in the
    environment rather than per command."""
    chosen = os.environ.get("BEHAVIORS_EC2_KEY_STORE")
    if chosen == "file":
        return FileStore()
    if chosen == "keyring":
        return KeyringStore()
    try:
        import keyring

        backend: Any = keyring.get_keyring()
        if getattr(backend, "priority", 0) >= 1 and "fail" not in type(backend).__module__:
            return KeyringStore()
    except Exception:
        pass
    return FileStore()


@contextlib.contextmanager
def machine_lock(installation_id: str, machine: str) -> Iterator[None]:
    """Serialize changes to one machine's credentials on this machine."""
    try:
        with _exclusive(home() / "locks" / f"{installation_id}-{machine}.lock"):
            yield
    except CredentialsError as exc:
        if "held by another command" not in str(exc):
            raise
        raise CredentialsError(
            f"another driver-credentials command for {machine} is still running"
        ) from None


# --- the AWS config file -----------------------------------------------------------------------


def config_path() -> Path:
    return Path(os.environ.get("AWS_CONFIG_FILE", Path.home() / ".aws" / "config"))


_INSTALLATION_KEY = "# behaviors-installation"
_MACHINE_KEY = "# behaviors-machine"


@dataclass(frozen=True)
class ProfileOwner:
    """Who wrote a profile: the installation and the machine name whose key it uses."""

    installation_id: str
    machine: str


def _owner(lines: list[str]) -> ProfileOwner | None:
    values: dict[str, str] = {}
    for line in lines:
        key, _, value = line.strip().partition("=")
        values[key.strip()] = value.strip()
    if _INSTALLATION_KEY not in values:
        return None
    return ProfileOwner(values[_INSTALLATION_KEY], values.get(_MACHINE_KEY, ""))


def _sections(text: str) -> list[tuple[str | None, list[str]]]:
    """The file as (section header or None for the preamble, lines) pairs, in order."""
    sections: list[tuple[str | None, list[str]]] = [(None, [])]
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            sections.append((stripped[1:-1].strip(), [line]))
        else:
            sections[-1][1].append(line)
    return sections


def _owned(lines: list[str], installation_id: str) -> bool:
    owner = _owner(lines)
    return owner is not None and owner.installation_id == installation_id


@contextlib.contextmanager
def _exclusive(path: Path) -> Iterator[None]:
    """Hold an exclusive lock file, waiting a while for another holder."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("w") as handle:
        deadline = time.monotonic() + _LOCK_WAIT_S
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise CredentialsError(f"{path} is held by another command") from None
                time.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _rewrite_config(edit: Callable[[list[tuple[str | None, list[str]]]], None]) -> None:
    """Read, edit and replace the AWS config file under one lock: profiles of different
    installations (and machines) share it, and a lost update would silently drop one."""
    path = config_path()
    digest = hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:16]
    with _exclusive(home() / "locks" / f"aws-config-{digest}.lock"):
        _rewrite_config_locked(path, edit)


def _rewrite_config_locked(
    path: Path, edit: Callable[[list[tuple[str | None, list[str]]]], None]
) -> None:
    text = path.read_text() if path.exists() else ""
    sections = _sections(text)
    edit(sections)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".config-")
    try:
        os.fchmod(handle, path.stat().st_mode & 0o777 if path.exists() else 0o600)
        with os.fdopen(handle, "w") as file:
            file.write("".join(line for _, lines in sections for line in lines))
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def profile_name(account: str, region: str, stack: str) -> str:
    return f"behaviors-{account}-{region}-{stack}"


def profile_owner(account: str, region: str, stack: str) -> ProfileOwner | None:
    """Who wrote this machine's profile for the stack, if anyone: local ownership metadata that
    outlives both stacks."""
    path = config_path()
    header = f"profile {profile_name(account, region, stack)}"
    for name, lines in _sections(path.read_text() if path.exists() else ""):
        if name == header:
            return _owner(lines)
    return None


def check_profile_writable(installation: Installation) -> None:
    """Raise if the installation's profile name is taken by a section it didn't write."""
    path = config_path()
    header = f"profile {installation.profile}"
    for name, lines in _sections(path.read_text() if path.exists() else ""):
        if name == header and not _owned(lines, installation.installation_id):
            owner = _owner(lines)
            raise CredentialsError(
                f"{path} already has a [{header}] section that this installation didn't write"
                + (
                    f" (it is for installation {owner.installation_id}, an earlier one under "
                    f"this name: clear it with `driver-credentials remove --name {owner.machine} "
                    f"--installation {owner.installation_id}`)"
                    if owner is not None
                    else "; remove or rename it"
                )
                + ", then run add again"
            )


def write_profile(installation: Installation, machine: str, command: str) -> None:
    """Add or replace the installation's profile, refusing to overwrite a section this
    installation didn't write."""
    header = f"profile {installation.profile}"
    body = [
        f"[{header}]\n",
        f"{_INSTALLATION_KEY} = {installation.installation_id}\n",
        f"{_MACHINE_KEY} = {machine}\n",
        f"credential_process = {command} credential-process "
        f"--installation {installation.installation_id} --name {machine}\n",
        f"region = {installation.region}\n",
        "\n",
    ]

    def edit(sections: list[tuple[str | None, list[str]]]) -> None:
        for index, (name, lines) in enumerate(sections):
            if name == header:
                if not _owned(lines, installation.installation_id):
                    raise CredentialsError(
                        f"{config_path()} already has a [{header}] section that this "
                        "installation didn't write; remove or rename it, then run add again"
                    )
                sections[index] = (header, body)
                return
        if sections[-1][1] and not sections[-1][1][-1].endswith("\n"):
            sections[-1][1][-1] += "\n"
        sections.append((header, body))

    _rewrite_config(edit)


def remove_profile(installation: Installation, machine: str) -> bool:
    """Remove the installation's profile if it is this machine name's (another name added later
    on this host has taken it over otherwise); whether one was removed."""
    header = f"profile {installation.profile}"
    removed = False
    owner = ProfileOwner(installation.installation_id, machine)

    def edit(sections: list[tuple[str | None, list[str]]]) -> None:
        nonlocal removed
        for index, (name, lines) in enumerate(sections):
            if name == header and _owner(lines) == owner:
                del sections[index]
                removed = True
                return

    _rewrite_config(edit)
    return removed


# --- AWS --------------------------------------------------------------------------------------

KeyClient = Callable[[AccessKey, str], "STSClient"]


def sts_with_key(key: AccessKey, region: str) -> "STSClient":
    """An STS client signing with exactly this key, nothing from the environment."""
    import boto3

    session = boto3.Session(
        aws_access_key_id=key.key_id, aws_secret_access_key=key.secret, region_name=region
    )
    return aws.client(session, "sts")


def assume_driver_role(
    key: AccessKey, record: KeyRecord, machine: str, sts: KeyClient = sts_with_key
) -> dict[str, Any]:
    """The driver role's temporary credentials, obtained with `key`."""
    found = sts(key, record.region).assume_role(
        RoleArn=record.role_arn,
        RoleSessionName=f"behaviors-{machine}",
        DurationSeconds=_SESSION_S,
    )
    return dict(found["Credentials"])


def credential_process(
    installation_id: str,
    machine: str,
    *,
    store: KeyStore | None = None,
    sts: KeyClient = sts_with_key,
) -> str:
    """What the AWS SDK's `credential_process` expects: the driver role's credentials as JSON.

    Reads the record afresh and uses only its *current* key. If that key was deleted meanwhile (a
    rotation finished during this call), rereads the record and retries once."""
    store = store or default_store()
    last: Exception | None = None
    for _ in range(2):
        record = store.read(installation_id, machine)
        if record is None:
            raise CredentialsError(
                f"no driver key for {machine} on this machine; run "
                f"`behaviors-ec2 driver-credentials add --name {machine}` as the installer"
            )
        try:
            credentials = assume_driver_role(record.current, record, machine, sts)
        except Exception as exc:
            if error_code(exc) not in _BAD_KEY:
                raise
            last = exc
            continue
        expiration = credentials["Expiration"]
        return json.dumps(
            {
                "Version": 1,
                "AccessKeyId": credentials["AccessKeyId"],
                "SecretAccessKey": credentials["SecretAccessKey"],
                "SessionToken": credentials["SessionToken"],
                "Expiration": (
                    expiration.isoformat() if isinstance(expiration, datetime) else expiration
                ),
            }
        )
    raise CredentialsError(f"{machine}'s stored key no longer works ({last}); rotate it")


class MachineKeys:
    """`add`, `rotate` and `remove` for one installation, as the installer."""

    def __init__(
        self,
        session: "boto3.Session",
        installation: Installation,
        *,
        store: KeyStore | None = None,
        sts: KeyClient = sts_with_key,
        sleep: Callable[[float], None] = time.sleep,
        report: Callable[[str], None] = lambda _: None,
    ) -> None:
        self.iam: IAMClient = aws.client(session, "iam")
        self.installation = installation
        self.store = store or default_store()
        self.sts = sts
        self.sleep = sleep
        self.report = report

    # helpers

    def _user(self, machine: str) -> str:
        return user_name(self.installation.installation_id, machine)

    def _owned_user(self, machine: str) -> bool:
        """Whether the machine's user exists; raises if it exists but isn't this installation's."""
        try:
            tags = _user_tags(self.iam, self._user(machine))
        except self.iam.exceptions.NoSuchEntityException:
            return False
        owner = tags.get(names.TAG_INSTALLATION)
        if owner != self.installation.installation_id:
            raise CredentialsError(
                f"IAM user {self._user(machine)} exists but belongs to installation {owner}"
            )
        return True

    def _iam_keys(self, machine: str) -> list[str]:
        return [k.get("AccessKeyId", "") for k in _access_keys(self.iam, self._user(machine))]

    def _delete_iam_key(self, machine: str, key_id: str) -> None:
        with contextlib.suppress(self.iam.exceptions.NoSuchEntityException):
            self.iam.delete_access_key(UserName=self._user(machine), AccessKeyId=key_id)

    def _record(self, record: KeyRecord, machine: str) -> None:
        self.store.write(self.installation.installation_id, machine, record)

    def _works(self, key: AccessKey, record: KeyRecord, machine: str) -> bool:
        """Whether `key` can assume the driver role, allowing a new key time to propagate."""
        for attempt in range(_VERIFY_ATTEMPTS):
            try:
                assume_driver_role(key, record, machine, self.sts)
                return True
            except Exception as exc:
                if error_code(exc) not in _BAD_KEY:
                    raise
            if attempt + 1 < _VERIFY_ATTEMPTS:
                self.sleep(_VERIFY_RETRY_S)
        return False

    # commands

    def add(self, machine: str, *, command: str = "behaviors-ec2") -> None:
        """Create the machine's user and key, store the key, verify it, and publish the profile.

        Resumable: finding its own record from an earlier, interrupted add (the key stored, then
        verification timed out or the process stopped), it verifies that key and publishes the
        profile rather than creating anything new."""
        check_machine_name(machine)
        installation_id = self.installation.installation_id
        with machine_lock(installation_id, machine):
            check_profile_writable(self.installation)  # before anything is created
            record = self.store.read(installation_id, machine)
            if record is None:
                record = self._create_user_and_key(machine)
            elif not (
                self._owned_user(machine) and record.current.key_id in self._iam_keys(machine)
            ):
                raise CredentialsError(
                    f"{machine}'s stored key isn't a key of its user any more (the user was "
                    f"deleted, by destroy say); run `driver-credentials remove --name {machine}`, "
                    "then add"
                )
            else:
                self.report(f"{machine} already has a stored key; finishing setting it up")
            if not self._works(record.current, record, machine):
                raise CredentialsError(
                    f"{self._user(machine)}'s key can't assume the driver role yet; run add again "
                    "in a minute"
                )
            write_profile(self.installation, machine, command)
            self.report(
                f"added {machine}: drivers on this machine use profile {self.installation.profile}"
            )

    def _create_user_and_key(self, machine: str) -> KeyRecord:
        installation_id = self.installation.installation_id
        user = self._user(machine)
        if not self._owned_user(machine):
            self.iam.create_user(
                UserName=user,
                Path=USER_PATH,
                Tags=[
                    {"Key": names.TAG_INSTALLATION, "Value": installation_id},
                    {"Key": names.TAG_STACK, "Value": self.installation.stack},
                    {"Key": TAG_MACHINE, "Value": machine},
                ],
            )
        elif self._iam_keys(machine):
            raise CredentialsError(
                f"{user} already has a key that this machine doesn't hold (added elsewhere, or an "
                f"add interrupted after creating it); run `driver-credentials remove --name "
                f"{machine}` first"
            )
        self.iam.put_user_policy(
            UserName=user,
            PolicyName=_POLICY_NAME,
            PolicyDocument=json.dumps(
                {
                    "Version": "2012-10-17",
                    "Statement": [
                        {
                            "Effect": "Allow",
                            "Action": "sts:AssumeRole",
                            "Resource": self.installation.driver_role,
                        }
                    ],
                }
            ),
        )
        created = self.iam.create_access_key(UserName=user)["AccessKey"]
        record = KeyRecord(
            role_arn=self.installation.driver_role,
            region=self.installation.region,
            current=AccessKey(created["AccessKeyId"], created["SecretAccessKey"]),
        )
        self._record(record, machine)
        return record

    def rotate(self, machine: str) -> None:
        """Replace the machine's key. Every run first finishes or undoes what an interrupted run
        left, then rotates from a clean state:

        1. Resume: a *retiring* key is deleted in IAM and dropped; a *pending* key is verified
           and, if it works, published (step 5), else dropped.
        2. Orphans: IAM keys the record doesn't name (from a run that died before storing them)
           are deleted, leaving exactly the *current* key.
        3. Create a new key and store it as *pending*, which nothing reads.
        4. Verify that *pending* can assume the driver role.
        5. Publish in one write: *pending* becomes *current*, the old *current* *retiring*.
        6. Retire: delete the old key in IAM, then drop *retiring*.

        The user never holds more than two keys."""
        check_machine_name(machine)
        installation_id = self.installation.installation_id
        with machine_lock(installation_id, machine):
            record = self.store.read(installation_id, machine)
            if record is None or not self._owned_user(machine):
                raise CredentialsError(f"{machine} has no driver key on this machine; use add")
            record = self._settle(record, machine)
            self._delete_orphans(record, machine)
            created = self.iam.create_access_key(UserName=self._user(machine))["AccessKey"]
            pending = AccessKey(created["AccessKeyId"], created["SecretAccessKey"])
            record = replace(record, pending=pending)
            self._record(record, machine)
            if not self._works(pending, record, machine):
                raise CredentialsError(
                    f"{machine}'s new key can't assume the driver role yet; run rotate again"
                )
            record = self._publish(record, machine)
            self._retire(record, machine)
            self.report(f"rotated {machine}'s key")

    def _settle(self, record: KeyRecord, machine: str) -> KeyRecord:
        if record.retiring is not None:
            record = self._retire(record, machine)
        if record.pending is not None:
            if record.pending.key_id in self._iam_keys(machine) and self._works(
                record.pending, record, machine
            ):
                record = self._retire(self._publish(record, machine), machine)
            else:
                record = replace(record, pending=None)
                self._record(record, machine)
        return record

    def _publish(self, record: KeyRecord, machine: str) -> KeyRecord:
        assert record.pending is not None
        record = replace(record, current=record.pending, pending=None, retiring=record.current)
        self._record(record, machine)
        return record

    def _retire(self, record: KeyRecord, machine: str) -> KeyRecord:
        assert record.retiring is not None
        self._delete_iam_key(machine, record.retiring.key_id)
        record = replace(record, retiring=None)
        self._record(record, machine)
        return record

    def _delete_orphans(self, record: KeyRecord, machine: str) -> None:
        # Only keys the record doesn't name at all: a pending or retiring key is the resume step's.
        named = {key.key_id for key in (record.current, record.pending, record.retiring) if key}
        for key_id in self._iam_keys(machine):
            if key_id not in named:
                self.report(f"deleting {key_id}, which an interrupted run created but never stored")
                self._delete_iam_key(machine, key_id)

    def remove(self, machine: str) -> None:
        """Delete the machine's user and keys, its stored key on this machine, and the profile."""
        check_machine_name(machine)
        installation_id = self.installation.installation_id
        with machine_lock(installation_id, machine):
            try:
                owned = self._owned_user(machine)
            except CredentialsError as exc:  # a user of another installation: not ours to delete
                self.report(f"leaving {self._user(machine)} alone: {exc}")
                owned = False
            if owned:
                delete_user(self.iam, self._user(machine))
            self.store.delete(installation_id, machine)
            remove_profile(self.installation, machine)
            self.report(f"removed {machine}")


def _access_keys(iam: "IAMClient", user: str) -> list[Any]:
    """Every access key of `user`: IAM listings are paginated, even this one."""
    return [
        key
        for page in iam.get_paginator("list_access_keys").paginate(UserName=user)
        for key in page.get("AccessKeyMetadata", [])
    ]


def _user_tags(iam: "IAMClient", user: str) -> dict[str, str]:
    return {
        tag["Key"]: tag["Value"]
        for page in iam.get_paginator("list_user_tags").paginate(UserName=user)
        for tag in page.get("Tags", [])
    }


def delete_user(iam: "IAMClient", user: str) -> None:
    """Delete an IAM user with its keys and inline policies; already gone is fine."""
    try:
        for key in _access_keys(iam, user):
            with contextlib.suppress(iam.exceptions.NoSuchEntityException):
                iam.delete_access_key(UserName=user, AccessKeyId=key.get("AccessKeyId", ""))
        policies = [
            policy
            for page in iam.get_paginator("list_user_policies").paginate(UserName=user)
            for policy in page.get("PolicyNames", [])
        ]
        for policy in policies:
            with contextlib.suppress(iam.exceptions.NoSuchEntityException):
                iam.delete_user_policy(UserName=user, PolicyName=policy)
        iam.delete_user(UserName=user)
    except iam.exceptions.NoSuchEntityException:
        return


@dataclass(frozen=True)
class DriverUser:
    user: str
    machine: str
    key_created: list[datetime]


def driver_users(iam: "IAMClient", installation_id: str) -> list[DriverUser]:
    """The installation's machine users (by tag, under the behaviors path) and their keys' ages."""
    users: list[DriverUser] = []
    for page in iam.get_paginator("list_users").paginate(PathPrefix=USER_PATH):
        for user in page.get("Users", []):
            name = user.get("UserName", "")
            try:
                tags = _user_tags(iam, name)
                keys = _access_keys(iam, name)
            except iam.exceptions.NoSuchEntityException:
                continue
            if tags.get(names.TAG_INSTALLATION) != installation_id:
                continue
            created = [k["CreateDate"] for k in keys if "CreateDate" in k]
            users.append(DriverUser(name, tags.get(TAG_MACHINE, ""), created))
    return users


def stale_keys(users: list[DriverUser], now: datetime | None = None) -> list[str]:
    """Machines whose key is older than `KEY_MAX_AGE_DAYS`."""
    now = now or datetime.now(UTC)
    return sorted(
        user.machine
        for user in users
        if any((now - created).days > KEY_MAX_AGE_DAYS for created in user.key_created)
    )
