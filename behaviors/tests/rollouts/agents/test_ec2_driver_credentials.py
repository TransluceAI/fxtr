"""Per-machine driver keys against a stand-in IAM and STS: add, rotate (including resuming after an
interruption at every step), remove, the profile they write, and credential-process."""

import json
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from behaviors.rollouts.agents.ec2 import aws, names
from behaviors.rollouts.agents.ec2 import driver_credentials as dc

from .fake_iam import FakeIam, FakeSts

INSTALLATION = dc.Installation(
    stack="behaviors-ec2",
    installation_id="53505370-c76a-11f1-9bf8-02dafb63e0bb",
    driver_role="arn:aws:iam::111122223333:role/behaviors-ec2-DriverRole-ABC",
    account="111122223333",
    region="us-west-2",
)
USER = dc.user_name(INSTALLATION.installation_id, "laptop")


class _Crash(BaseException):
    """The process dying: not an error anything handles."""


class _Session:
    def __init__(self, iam: FakeIam) -> None:
        self.iam = iam

    def client(self, service: str) -> Any:
        assert service == "iam"
        return self.iam


@pytest.fixture(autouse=True)
def _local_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("BEHAVIORS_EC2_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "aws-config"))
    monkeypatch.setattr(dc, "_VERIFY_RETRY_S", 0.0)
    yield


class _Account:
    def __init__(self, propagation: int = 0) -> None:
        self.iam = FakeIam()
        self.sts = FakeSts(self.iam, propagation)
        self.store = dc.FileStore()

    def keys(self, **options: Any) -> dc.MachineKeys:
        session: Any = _Session(self.iam)
        return dc.MachineKeys(
            session, INSTALLATION, store=self.store, sts=self.sts, sleep=lambda _: None, **options
        )

    def record(self) -> dc.KeyRecord:
        record = self.store.read(INSTALLATION.installation_id, "laptop")
        assert record is not None
        return record

    def iam_keys(self) -> set[str]:
        return set(self.iam.users[USER]["keys"])

    def assert_converged(self) -> None:
        """One key in IAM, the record's current one, which works; no rotation in progress."""
        record = self.record()
        assert record.pending is None and record.retiring is None
        assert self.iam_keys() == {record.current.key_id}
        assert self.iam.max_keys <= 2
        process = dc.credential_process(
            INSTALLATION.installation_id, "laptop", store=self.store, sts=self.sts
        )
        assert json.loads(process)["Version"] == 1


def test_add_creates_a_user_a_stored_key_and_a_profile() -> None:
    account = _Account(propagation=2)  # a new key takes a moment to work
    account.keys().add("laptop")
    user = account.iam.users[USER]
    assert user["tags"][names.TAG_INSTALLATION] == INSTALLATION.installation_id
    policy = json.loads(user["policies"]["assume-driver-role"])
    assert policy["Statement"] == [
        {"Effect": "Allow", "Action": "sts:AssumeRole", "Resource": INSTALLATION.driver_role}
    ]
    record = account.record()
    assert account.iam_keys() == {record.current.key_id}
    config = dc.config_path().read_text()
    assert f"[profile {INSTALLATION.profile}]" in config
    assert f"--installation {INSTALLATION.installation_id} --name laptop" in config
    output = json.loads(
        dc.credential_process(
            INSTALLATION.installation_id, "laptop", store=account.store, sts=account.sts
        )
    )
    assert output["Version"] == 1 and output["AccessKeyId"].startswith("ASIA")
    assert output["Expiration"] == "2026-10-14T17:00:00+00:00"
    account.keys().add("laptop")  # done already: finishing it again changes nothing
    assert account.record() == record and account.iam_keys() == {record.current.key_id}


def test_the_stored_record_is_private() -> None:
    account = _Account()
    account.keys().add("laptop")
    path = dc.home() / "keys" / INSTALLATION.installation_id / "laptop.json"
    assert path.stat().st_mode & 0o777 == 0o600
    assert (dc.home() / "keys").stat().st_mode & 0o777 == 0o700


def test_the_profile_never_overwrites_a_section_this_installation_didnt_write() -> None:
    dc.config_path().write_text(
        "[default]\nregion = us-east-1\n\n"
        f"[profile {INSTALLATION.profile}]\nregion = eu-west-1\n\n"
        "[profile other]\nregion = us-west-2\n"
    )
    account = _Account()
    with pytest.raises(dc.CredentialsError, match="didn't write"):
        account.keys().add("laptop")
    dc.config_path().write_text("[default]\nregion = us-east-1\n\n[profile other]\nregion = x\n")
    account.keys().add("laptop")
    account.keys().remove("laptop")
    assert dc.config_path().read_text() == (
        "[default]\nregion = us-east-1\n\n[profile other]\nregion = x\n"
    )


def test_a_user_of_another_installation_is_never_touched() -> None:
    account = _Account()
    account.iam.create_user(
        UserName=USER, Path="/behaviors/", Tags=[{"Key": names.TAG_INSTALLATION, "Value": "other"}]
    )
    with pytest.raises(dc.CredentialsError, match="belongs to installation other"):
        account.keys().add("laptop")
    account.keys().remove("laptop")  # clears only what is this installation's
    assert USER in account.iam.users


def test_rotate_replaces_the_key_never_holding_more_than_two() -> None:
    account = _Account()
    account.keys().add("laptop")
    old = account.record().current
    account.keys().rotate("laptop")
    assert account.record().current != old and old.key_id not in account.iam_keys()
    account.assert_converged()


# Each crash point: (what fails, which occurrence of it). A rotation calls create_access_key once,
# then writes the record three times: pending, publish, retired; it deletes the old key in IAM
# between the last two.
_CRASHES = [
    ("create_access_key", 1),  # after IAM created the key, before it was stored: an orphan
    ("write", 1),  # storing pending
    ("write", 2),  # publishing
    ("delete_access_key", 1),  # retiring in IAM
    ("write", 3),  # dropping retiring
]


@pytest.mark.parametrize("operation, occurrence", _CRASHES, ids=[f"{o}-{n}" for o, n in _CRASHES])
def test_a_rotation_interrupted_at_any_step_converges_when_run_again(
    operation: str, occurrence: int
) -> None:
    account = _Account()
    account.keys().add("laptop")
    account.iam.max_keys = 0
    crash_after(account, operation, occurrence)
    with pytest.raises(_Crash):
        account.keys().rotate("laptop")
    restore(account)
    account.keys().rotate("laptop")
    account.assert_converged()


def crash_after(account: _Account, operation: str, occurrence: int) -> None:
    """Make the `occurrence`th call of `operation` take effect and then crash."""
    target: Any = account.store if operation == "write" else account.iam
    original: Callable[..., Any] = getattr(target, operation)
    calls = 0

    def crashing(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        result = original(*args, **kwargs)
        if calls == occurrence:
            raise _Crash(operation)
        return result

    setattr(target, operation, crashing)
    account.restore = lambda: setattr(target, operation, original)  # type: ignore[attr-defined]


def restore(account: _Account) -> None:
    account.restore()  # type: ignore[attr-defined]


def test_a_pending_key_is_never_used_for_credentials() -> None:
    account = _Account()
    account.keys().add("laptop")
    record = account.record()
    created = account.iam.create_access_key(UserName=USER)["AccessKey"]
    pending = dc.AccessKey(created["AccessKeyId"], created["SecretAccessKey"])
    account.store.write(INSTALLATION.installation_id, "laptop", replace(record, pending=pending))
    dc.credential_process(
        INSTALLATION.installation_id, "laptop", store=account.store, sts=account.sts
    )
    assert account.sts.used[-1] == record.current.key_id


def test_credential_process_rereads_once_when_a_rotation_finishes_under_it() -> None:
    """It read the record just before a rotation published and retired the old key."""
    account = _Account()
    account.keys().add("laptop")
    stale = account.record()
    account.keys().rotate("laptop")
    fresh = account.record()

    class _Racing:
        def __init__(self) -> None:
            self.reads = [stale, fresh]

        def read(self, installation_id: str, machine: str) -> dc.KeyRecord:
            return self.reads.pop(0)

    store: Any = _Racing()
    output = dc.credential_process(
        INSTALLATION.installation_id, "laptop", store=store, sts=account.sts
    )
    assert json.loads(output)["Version"] == 1
    assert account.sts.used[-2:] == [stale.current.key_id, fresh.current.key_id]


def test_remove_deletes_the_user_and_everything_local_even_if_the_user_is_gone() -> None:
    account = _Account()
    account.keys().add("laptop")
    account.keys().remove("laptop")
    assert USER not in account.iam.users
    assert account.store.read(INSTALLATION.installation_id, "laptop") is None
    assert INSTALLATION.profile not in dc.config_path().read_text()
    account.keys().add("laptop")
    iam: Any = account.iam
    dc.delete_user(iam, USER)  # destroy deleted it
    account.keys().remove("laptop")
    assert account.store.read(INSTALLATION.installation_id, "laptop") is None


def test_changes_to_one_machine_are_serialized(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dc, "_LOCK_WAIT_S", 0.3)
    held, release = threading.Event(), threading.Event()

    def hold() -> None:
        with dc.machine_lock(INSTALLATION.installation_id, "laptop"):
            held.set()
            release.wait(5)

    thread = threading.Thread(target=hold)
    thread.start()
    held.wait(5)
    try:
        with pytest.raises(dc.CredentialsError, match="still running"):
            _Account().keys().add("laptop")
    finally:
        release.set()
        thread.join()


def test_keys_older_than_ninety_days_are_flagged() -> None:
    now = datetime(2026, 10, 14, tzinfo=UTC)
    users = [
        dc.DriverUser("bhv-x-laptop", "laptop", [now - timedelta(days=91)]),
        dc.DriverUser("bhv-x-node", "node", [now - timedelta(days=10)]),
    ]
    assert dc.stale_keys(users, now) == ["laptop"]


def test_machine_names_are_checked() -> None:
    with pytest.raises(dc.CredentialsError, match="isn't a usable machine name"):
        _Account().keys().add("my laptop")


# --- the driver identity, and the installer's credentials ------------------------------------


class _Sts:
    def __init__(self, arn: str) -> None:
        self.arn = arn

    def get_caller_identity(self) -> dict[str, str]:
        return {"Arn": self.arn}


class _CallerSession:
    def __init__(self, arn: str) -> None:
        self.sts = _Sts(arn)

    def client(self, service: str) -> Any:
        return self.sts


def test_a_session_acts_as_the_driver_role_whatever_credentials_it_has(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assumed: list[str] = []
    monkeypatch.setattr(aws, "driver_session", lambda session, role: assumed.append(role) or "role")
    driver: Any = _CallerSession(
        "arn:aws:sts::111122223333:assumed-role/behaviors-ec2-DriverRole-ABC/behaviors-laptop"
    )
    assert aws.as_driver(driver, INSTALLATION.driver_role) is driver and assumed == []
    admin: Any = _CallerSession("arn:aws:iam::111122223333:user/admin")
    assert aws.as_driver(admin, INSTALLATION.driver_role) == "role"
    assert assumed == [INSTALLATION.driver_role]


class _Credentials:
    def __init__(self, method: str, token: str | None) -> None:
        self.method, self.token = method, token


class _CredentialSession:
    def __init__(self, credentials: _Credentials) -> None:
        self.credentials = credentials

    def get_credentials(self) -> _Credentials:
        return self.credentials


@pytest.mark.parametrize(
    "method, token, warned",
    [
        ("shared-credentials-file", "token", True),  # pasted temporary credentials
        ("env", "token", True),
        ("env", None, False),  # long-lived keys
        ("sso", "token", False),  # refreshed by the SDK
        ("assume-role", "token", False),
    ],
)
def test_installers_are_warned_about_temporary_credentials_that_cant_be_refreshed(
    method: str, token: str | None, warned: bool
) -> None:
    session: Any = _CredentialSession(_Credentials(method, token))
    assert (aws.static_temporary_credentials(session) is not None) == warned


# --- resumable add, removal after teardown, the shared config file ----------------------------


def test_an_add_interrupted_after_storing_the_key_finishes_when_run_again() -> None:
    account = _Account()
    crash_after(account, "write", 1)
    with pytest.raises(_Crash):
        account.keys().add("laptop")
    restore(account)
    stored = account.record().current
    assert not dc.config_path().exists() or INSTALLATION.profile not in dc.config_path().read_text()
    account.keys().add("laptop")
    assert account.record().current == stored and account.iam_keys() == {stored.key_id}
    assert f"[profile {INSTALLATION.profile}]" in dc.config_path().read_text()


def test_an_add_whose_key_didnt_verify_in_time_finishes_when_run_again() -> None:
    account = _Account(propagation=dc._VERIFY_ATTEMPTS + 1)  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(dc.CredentialsError, match="run add again"):
        account.keys().add("laptop")
    account.keys().add("laptop")
    account.assert_converged()
    assert f"[profile {INSTALLATION.profile}]" in dc.config_path().read_text()


def test_an_add_whose_user_was_deleted_meanwhile_points_to_remove() -> None:
    account = _Account()
    account.keys().add("laptop")
    iam: Any = account.iam
    dc.delete_user(iam, USER)
    with pytest.raises(dc.CredentialsError, match="driver-credentials remove"):
        account.keys().add("laptop")


def test_concurrent_profile_writes_for_different_installations_both_land(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each write reads the file, edits it and replaces it; unlocked, the slower one's replace
    would drop the faster one's profile."""
    real = dc._sections  # pyright: ignore[reportPrivateUsage]

    def slow_read(text: str) -> Any:
        sections = real(text)
        time.sleep(0.2)
        return sections

    monkeypatch.setattr(dc, "_sections", slow_read)
    others = [replace(INSTALLATION, stack=f"stack-{n}", installation_id=f"id-{n}") for n in (1, 2)]
    threads = [
        threading.Thread(target=dc.write_profile, args=(other, "laptop", "behaviors-ec2"))
        for other in others
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    text = dc.config_path().read_text()
    assert all(f"[profile {other.profile}]" in text for other in others)


def test_the_profile_records_its_owner_installation_and_machine() -> None:
    account = _Account()
    account.keys().add("laptop")
    owner = dc.profile_owner(INSTALLATION.account, INSTALLATION.region, INSTALLATION.stack)
    assert owner == dc.ProfileOwner(INSTALLATION.installation_id, "laptop")


def test_removing_an_older_machine_name_leaves_the_profile_a_newer_one_took_over() -> None:
    account = _Account()
    account.keys().add("laptop")
    account.keys().add("new-laptop")  # the same host, renamed: the profile now uses new-laptop
    account.keys().remove("laptop")
    owner = dc.profile_owner(INSTALLATION.account, INSTALLATION.region, INSTALLATION.stack)
    assert owner == dc.ProfileOwner(INSTALLATION.installation_id, "new-laptop")
    assert account.store.read(INSTALLATION.installation_id, "laptop") is None
    assert USER not in account.iam.users
    dc.credential_process(
        INSTALLATION.installation_id, "new-laptop", store=account.store, sts=account.sts
    )


def test_a_stale_profile_from_an_earlier_installation_blocks_add_with_directions() -> None:
    old = replace(INSTALLATION, installation_id="0ld00000-0000-0000-0000-000000000000")
    dc.write_profile(old, "laptop", "behaviors-ec2")
    with pytest.raises(dc.CredentialsError, match=f"--installation {old.installation_id}"):
        _Account().keys().add("laptop")


# --- leases act as the driver role ------------------------------------------------------------


def test_only_the_same_role_in_the_same_account_counts_as_the_driver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assumed: list[str] = []
    monkeypatch.setattr(aws, "driver_session", lambda session, role: assumed.append(role) or "role")
    elsewhere: Any = _CallerSession(
        "arn:aws:sts::999999999999:assumed-role/behaviors-ec2-DriverRole-ABC/someone"
    )
    assert aws.as_driver(elsewhere, INSTALLATION.driver_role) == "role"
    assert assumed == [INSTALLATION.driver_role]


def test_tracebacks_never_show_local_variables() -> None:
    """A key-store or network error after a key is created would otherwise print its secret."""
    from behaviors.rollouts.agents.ec2 import cli

    apps = [cli.app, *(group.typer_instance for group in cli.app.registered_groups)]
    assert len(apps) == 4  # the app, maintenance, driver-credentials, pins
    assert all(app.pretty_exceptions_show_locals is False for app in apps)
