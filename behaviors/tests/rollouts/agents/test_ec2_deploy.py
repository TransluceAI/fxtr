"""Setup, maintenance and destroy at their failure boundaries: what needs stopped drivers, who may
run it, what state an interrupted operation leaves, and how cleanup treats each outcome."""

import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from botocore.exceptions import ClientError

from behaviors.rollouts.agents.ec2 import deploy, names, template

from .fake_iam import FakeIam
from .fake_images import FakeImages
from .fake_s3 import FakeS3

DRIVER_ROLE = "arn:aws:iam::111122223333:role/behaviors-ec2-DriverRole-ABC"
INSTALLER = "arn:aws:iam::111122223333:user/installer"
DRIVER_SESSION = "arn:aws:sts::111122223333:assumed-role/behaviors-ec2-DriverRole-ABC/run-7"


class _Sts:
    def __init__(self, arn: str) -> None:
        self.arn = arn

    def get_caller_identity(self) -> dict[str, str]:
        return {"Account": "111122223333", "Arn": self.arn}


class _Session:
    region_name = "us-west-2"

    def __init__(
        self, caller: str = INSTALLER, clients: Mapping[str, object] | None = None
    ) -> None:
        self._clients: dict[str, object] = {"sts": _Sts(caller), **(clients or {})}

    def client(self, service: str) -> object:
        return self._clients.get(service, object())


def _installation(session: _Session) -> deploy.Installation:
    return deploy.Installation(session=session)  # type: ignore[arg-type]


class _Account:
    """Stand-ins for the AWS calls setup makes. The main stack's maintenance parameters persist
    across calls, as they do in CloudFormation."""

    def __init__(
        self,
        *,
        major: int = names.TEMPLATE_VERSION[0],
        ecr_endpoints: str = "off",
        maintenance: bool = False,
        live: list[list[str]] | None = None,
        deploy_fails: bool = False,
    ) -> None:
        self.parameters = {
            names.PARAM_ECR_ENDPOINTS: ecr_endpoints,
            names.PARAM_MAINTENANCE: "true" if maintenance else "false",
            names.PARAM_MAINTENANCE_NOTE: "someone at some time: something" if maintenance else "",
        }
        self.outputs = {
            names.OUTPUT_TEMPLATE_VERSION: f"{major}.0",
            names.OUTPUT_DRIVER_ROLE: DRIVER_ROLE,
        }
        self.live = live or []
        self.deploy_fails = deploy_fails
        self.steps: list[str] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        storage = deploy.StackState(
            "CREATE_COMPLETE", {}, {names.OUTPUT_DEPLOYMENT_BUCKET: "deployment-bucket"}
        )

        def describe_stack(cloudformation: object, stack: str) -> deploy.StackState:
            if stack.endswith("-storage"):
                return storage
            return deploy.StackState("UPDATE_COMPLETE", dict(self.parameters), self.outputs)

        def fake_deploy(
            installation: object, stack: str, body: str, parameters: Mapping[str, str], **_: Any
        ) -> None:
            if stack.endswith("-storage"):
                return
            self.steps.append(f"deploy Maintenance={parameters[names.PARAM_MAINTENANCE]}")
            if self.deploy_fails:
                raise deploy.SetupError("the update rolled back")
            self.parameters[names.PARAM_MAINTENANCE] = parameters[names.PARAM_MAINTENANCE]

        def set_maintenance(
            installation: object, state: object, note: str | None, report: object
        ) -> None:
            self.steps.append(f"maintenance {'on' if note is not None else 'off'}")
            self.parameters[names.PARAM_MAINTENANCE] = "true" if note is not None else "false"
            self.parameters[names.PARAM_MAINTENANCE_NOTE] = note or ""

        def managed_instances(installation: object, states: object = None) -> list[str]:
            return self.live.pop(0) if self.live else []

        def upload_package(*args: object, **kwargs: object) -> None:
            return None

        monkeypatch.setattr(deploy, "describe_stack", describe_stack)
        monkeypatch.setattr(deploy, "_deploy", fake_deploy)
        monkeypatch.setattr(deploy, "_set_maintenance", set_maintenance)
        monkeypatch.setattr(deploy, "managed_instances", managed_instances)
        monkeypatch.setattr(deploy, "_upload_package", upload_package)


def _setup(caller: str = INSTALLER, **options: Any) -> None:
    deploy.setup(
        _installation(_Session(caller)),
        deploy.SetupOptions(sleep=lambda _: None, **options),
        lambda _: None,
    )


def test_a_compatible_update_deploys_directly(monkeypatch: pytest.MonkeyPatch) -> None:
    account = _Account(live=[["i-running"]])
    account.install(monkeypatch)
    _setup()
    assert account.steps == ["deploy Maintenance=false"]


@pytest.mark.parametrize(
    "make_account, options",
    [
        (lambda: _Account(major=names.TEMPLATE_VERSION[0] - 1), {}),
        (lambda: _Account(ecr_endpoints="on"), {"ecr_endpoints": "off"}),
    ],
    ids=["new major version", "endpoints off"],
)
def test_an_incompatible_change_needs_stopped_drivers_and_runs_under_the_deny(
    monkeypatch: pytest.MonkeyPatch,
    make_account: Callable[[], _Account],
    options: dict[str, Any],
) -> None:
    account = make_account()
    account.install(monkeypatch)
    with pytest.raises(deploy.SetupError, match="--drivers-stopped"):
        _setup(**options)
    assert account.steps == []

    _setup(drivers_stopped=True, **options)
    assert account.steps == ["maintenance on", "deploy Maintenance=true", "maintenance off"]


def test_maintenance_is_refused_to_a_driver_session(monkeypatch: pytest.MonkeyPatch) -> None:
    account = _Account(major=names.TEMPLATE_VERSION[0] - 1)
    account.install(monkeypatch)
    with pytest.raises(deploy.SetupError, match="driver role"):
        _setup(caller=DRIVER_SESSION, drivers_stopped=True)
    assert account.steps == []


def test_maintenance_stops_if_anything_is_still_running(monkeypatch: pytest.MonkeyPatch) -> None:
    account = _Account(major=names.TEMPLATE_VERSION[0] - 1, live=[[], ["i-late"]])
    account.install(monkeypatch)
    with pytest.raises(deploy.SetupError, match="i-late"):
        _setup(drivers_stopped=True)
    assert account.steps == ["maintenance on", "maintenance off"]


def test_a_failed_maintenance_operation_leaves_maintenance_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _Account(major=names.TEMPLATE_VERSION[0] - 1, deploy_fails=True)
    account.install(monkeypatch)
    with pytest.raises(deploy.SetupError, match="still in maintenance"):
        _setup(drivers_stopped=True)
    assert account.steps == ["maintenance on", "deploy Maintenance=true"]
    assert account.parameters[names.PARAM_MAINTENANCE] == "true"


def test_existing_maintenance_is_kept_until_an_operation_finishes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _Account(maintenance=True)
    account.install(monkeypatch)
    with pytest.raises(deploy.SetupError, match="in maintenance"):
        _setup()  # an otherwise compatible update
    assert account.steps == []

    _setup(drivers_stopped=True)
    assert account.steps == ["deploy Maintenance=true", "maintenance off"]


def test_resumed_maintenance_checks_again_for_running_instances(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run interrupted after turning maintenance on, before its check for running instances,
    leaves maintenance on; the rerun must still refuse while an instance is running."""
    account = _Account(major=names.TEMPLATE_VERSION[0] - 1, maintenance=True, live=[["i-left"]])
    account.install(monkeypatch)
    with pytest.raises(deploy.SetupError, match="i-left"):
        _setup(drivers_stopped=True)
    assert account.steps == []
    assert account.parameters[names.PARAM_MAINTENANCE] == "true"


class _Waiter:
    def wait(self, **kwargs: Any) -> None:
        return None


class _CloudFormation:
    """Records the change set setup asks for."""

    def __init__(self) -> None:
        self.change_set_types: list[str] = []

    def create_change_set(self, **kwargs: Any) -> None:
        self.change_set_types.append(kwargs["ChangeSetType"])

    def get_waiter(self, name: str) -> _Waiter:
        return _Waiter()

    def execute_change_set(self, **kwargs: Any) -> None:
        return None

    def get_paginator(self, operation: str) -> Any:
        class _Paginator:
            def paginate(self, **kwargs: Any) -> list[dict[str, Any]]:
                return [{"StackResourceSummaries": []}]  # a rollback that left nothing behind

        return _Paginator()


@pytest.mark.parametrize(
    "status, expected",
    [
        (None, "CREATE"),
        ("REVIEW_IN_PROGRESS", "CREATE"),
        ("ROLLBACK_COMPLETE", "delete, CREATE"),
        ("UPDATE_COMPLETE", "UPDATE"),
    ],
)
def test_the_change_set_type_follows_the_stack_status(
    monkeypatch: pytest.MonkeyPatch, status: str | None, expected: str
) -> None:
    cloudformation = _CloudFormation()
    state = deploy.StackState(status, {}, {}) if status is not None else None

    def describe_stack(client: object, stack: str) -> deploy.StackState | None:
        return state

    def delete_stack(installation: object, stack: str, report: object) -> None:
        cloudformation.change_set_types.append("delete")

    monkeypatch.setattr(deploy, "describe_stack", describe_stack)
    monkeypatch.setattr(deploy, "_delete_stack", delete_stack)
    installation = _installation(_Session(clients={"cloudformation": cloudformation}))
    deploy._deploy(  # pyright: ignore[reportPrivateUsage]
        installation, "behaviors-ec2", "{}", {}, template_bucket=None, report=lambda _: None
    )
    assert ", ".join(cloudformation.change_set_types) == expected


class _Ec2:
    """Security groups whose deletion fails with scripted error codes, then succeeds."""

    def __init__(self, errors: Mapping[str, list[str]]) -> None:
        self.errors = {group: list(codes) for group, codes in errors.items()}
        self.deleted: list[str] = []

    def describe_security_groups(self, **kwargs: Any) -> dict[str, Any]:
        return {"SecurityGroups": [{"GroupId": group} for group in self.errors]}

    def delete_security_group(self, GroupId: str) -> None:
        codes = self.errors[GroupId]
        if codes:
            code = codes.pop(0)
            raise ClientError({"Error": {"Code": code, "Message": code}}, "DeleteSecurityGroup")
        self.deleted.append(GroupId)


def _delete_groups(ec2: _Ec2) -> list[float]:
    sleeps: list[float] = []
    installation = _installation(_Session(clients={"ec2": ec2}))
    deploy._delete_lease_security_groups(  # pyright: ignore[reportPrivateUsage]
        installation, lambda _: None, sleeps.append
    )
    return sleeps


def test_destroy_treats_a_missing_group_as_deleted_and_waits_out_attachments() -> None:
    ec2 = _Ec2(
        {
            "sg-gone": ["InvalidGroup.NotFound"],
            "sg-attached": ["DependencyViolation", "DependencyViolation"],
            "sg-free": [],
        }
    )
    assert len(_delete_groups(ec2)) == 2
    assert sorted(ec2.deleted) == ["sg-attached", "sg-free"]


def test_destroy_stops_on_an_unexpected_failure() -> None:
    with pytest.raises(deploy.SetupError, match="UnauthorizedOperation"):
        _delete_groups(_Ec2({"sg-1": ["UnauthorizedOperation"]}))


def test_a_driver_behind_several_addresses_is_flagged() -> None:
    addresses = iter(["198.51.100.1", "198.51.100.2", "198.51.100.1"])
    check = deploy._address_check(lambda: next(addresses))  # pyright: ignore[reportPrivateUsage]
    assert not check.ok and "several addresses" in check.detail
    assert deploy._address_check(lambda: "198.51.100.1").ok  # pyright: ignore[reportPrivateUsage]


def _stack_at(version: str) -> deploy.StackState:
    return deploy.StackState(
        "UPDATE_COMPLETE",
        {names.PARAM_MAINTENANCE: "false"},
        {names.OUTPUT_TEMPLATE_VERSION: version},
    )


def test_a_minimum_minor_version_is_enforced_when_asked_for() -> None:
    """Additive minor versions let older libraries use newer stacks; a feature added in a minor
    version still needs a stack that has it."""
    now = datetime.now(UTC)
    major, minor = names.IMAGE_LIFECYCLE_VERSION

    def blockers(version: str, minimum: tuple[int, int] | None) -> list[str]:
        return deploy.lease_blockers(
            "behaviors-ec2",
            _stack_at(version),
            now.isoformat(),
            now,
            needs_registry=False,
            minimum_version=minimum,
        )

    older = f"{major}.{minor - 1}"
    assert blockers(older, None) == []
    (blocker,) = blockers(older, names.IMAGE_LIFECYCLE_VERSION)
    assert "older than" in blocker
    assert blockers(f"{major}.{minor}", names.IMAGE_LIFECYCLE_VERSION) == []


class _Clock:
    """Time for destroy's cleanup loop: `sleep` advances it."""

    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def _image(ec2: FakeImages, bake: str, installation: str = "installation-1") -> str:
    return ec2.add_image({names.TAG_INSTALLATION: installation, names.TAG_BAKE: bake})


def _record(s3: FakeS3, bake: str, state: str, image_id: str) -> str:
    key = f"{names.IMAGE_RECORDS_PREFIX}{bake}.json"
    record = {
        "bake_id": bake,
        "state": state,
        "expires_at": "2099-01-01T00:00:00+00:00",
        "image_ids": [image_id],
        "snapshot_ids": [image_id.replace("ami-", "snap-")],
    }
    s3.put_object(Bucket="records", Key=key, Body=json.dumps(record).encode())
    return key


def _destroy_images(
    ec2: FakeImages,
    s3: FakeS3,
    clock: _Clock,
    *,
    keep_images: bool = False,
    installation_id: str = "installation-1",
) -> list[str]:
    reports: list[str] = []
    installation = _installation(_Session(clients={"ec2": ec2, "s3": s3}))
    deploy._clean_up_images(  # pyright: ignore[reportPrivateUsage]
        installation,
        deploy.image_cleanup("records", installation_id),
        keep_images=keep_images,
        report=reports.append,
        sleep=clock.sleep,
        clock=clock,
    )
    return reports


def _state(s3: FakeS3, key: str) -> str:
    return json.loads(s3.objects[key][0])["state"]


def test_destroy_reclaims_published_images_at_once_and_waits_for_drafts_to_settle() -> None:
    """A published record names everything it owns; a draft may have an image request still
    outstanding, so destroy stops (stack and janitor intact) and finishes when run again later."""
    ec2, s3, clock = FakeImages(), FakeS3(), _Clock(datetime.now(UTC))
    published = _record(s3, "p", names.IMAGE_PUBLISHED, _image(ec2, "p"))
    draft = _record(s3, "d", names.IMAGE_DRAFT, _image(ec2, "d"))
    with pytest.raises(deploy.SetupError, match="Run destroy again"):
        _destroy_images(ec2, s3, clock)
    assert ec2.images == {} and ec2.snapshots == {}
    assert _state(s3, published) == names.IMAGE_RECLAIMED
    assert _state(s3, draft) == names.IMAGE_RECLAIMING
    clock.sleep(timedelta(minutes=names.ORPHAN_GRACE_MINUTES).total_seconds())
    _destroy_images(ec2, s3, clock)
    assert _state(s3, draft) == names.IMAGE_RECLAIMED


def test_retained_images_survive_a_later_installation_with_the_same_name() -> None:
    ec2, s3, clock = FakeImages(), FakeS3(), _Clock(datetime.now(UTC))
    kept = _image(ec2, "p")
    key = _record(s3, "p", names.IMAGE_PUBLISHED, kept)
    reports = _destroy_images(ec2, s3, clock, keep_images=True)
    assert _state(s3, key) == names.IMAGE_RETAINED
    for resource in (kept, kept.replace("ami-", "snap-")):
        assert not set(names.OWNERSHIP_TAGS) & set(ec2.tags(resource)), "ownership handed over"
    assert any(kept in report for report in reports)
    # The stack is created again under the same name (a new installation, empty records), then
    # destroyed again, without --keep-host-images.
    _destroy_images(ec2, FakeS3(), clock, installation_id="installation-2")
    assert kept in ec2.images


def test_destroy_refuses_to_finish_with_unrecorded_resources_tagged_as_its_own() -> None:
    ec2, s3, clock = FakeImages(), FakeS3(), _Clock(datetime.now(UTC))
    stray = _image(ec2, "no-record")
    with pytest.raises(deploy.SetupError, match="no image record covers them"):
        _destroy_images(ec2, s3, clock)
    assert stray in ec2.images


def test_destroy_waits_out_an_image_still_being_made_then_stops() -> None:
    ec2, s3, clock = FakeImages(), FakeS3(), _Clock(datetime.now(UTC))
    pending = ec2.add_image(
        {names.TAG_INSTALLATION: "installation-1", names.TAG_BAKE: "p"}, state="pending"
    )
    _record(s3, "p", names.IMAGE_PUBLISHED, pending)
    with pytest.raises(deploy.SetupError, match="isn't finished"):
        _destroy_images(ec2, s3, clock)
    assert pending in ec2.images


# --- destroy, through its public entry point -------------------------------------------------

STACK_ARN_PREFIX = "arn:aws:cloudformation:us-west-2:111122223333:stack"
MAIN, STORAGE = "behaviors-ec2", "behaviors-ec2-storage"


class _Stacks:
    """CloudFormation as destroy sees it: the main stack (importing from storage, already in
    maintenance so destroy doesn't deploy) and the storage stack. A tag update can be made to
    fail (`tagging_fails`); deleting the main stack fails while `blocked`; the storage stack can't
    be deleted while the main stack imports from it. `calls` records the order of changes."""

    class exceptions:
        ClientError = ClientError

    def __init__(self, *, main: bool = True) -> None:
        self.storage_statuses: list[str] = []  # successive statuses the storage stack reports
        self.tagging_fails = False
        self.blocked = False
        self.calls: list[str] = []
        self.stacks: dict[str, dict[str, Any]] = {
            STORAGE: {
                "status": "CREATE_COMPLETE",
                "outputs": {
                    names.OUTPUT_RECORDS_BUCKET: "records",
                    names.OUTPUT_DEPLOYMENT_BUCKET: "deployment",
                    names.OUTPUT_INSTALLATION_ID: "installation-1",
                },
                "tags": {},
            }
        }
        if main:
            self.stacks[MAIN] = {
                "status": "UPDATE_COMPLETE",
                "parameters": {names.PARAM_MAINTENANCE: "true"},
                "outputs": {
                    names.OUTPUT_RECORDS_BUCKET: "records",
                    names.OUTPUT_INSTALLATION_ID: "installation-1",
                    names.OUTPUT_DRIVER_ROLE: DRIVER_ROLE,
                },
                "tags": {},
            }

    def describe_stacks(self, StackName: str) -> dict[str, Any]:
        stack = self.stacks.get(StackName)
        if stack is None:
            raise ClientError(
                {"Error": {"Code": "ValidationError", "Message": f"{StackName} does not exist"}},
                "DescribeStacks",
            )
        if StackName == STORAGE and self.storage_statuses:
            stack["status"] = self.storage_statuses.pop(0)
        return {
            "Stacks": [
                {
                    "StackStatus": stack["status"],
                    "StackId": f"{STACK_ARN_PREFIX}/{StackName}/uuid",
                    "Parameters": [
                        {"ParameterKey": k, "ParameterValue": v}
                        for k, v in stack.get("parameters", {}).items()
                    ],
                    "Outputs": [
                        {"OutputKey": k, "OutputValue": v} for k, v in stack["outputs"].items()
                    ],
                    "Tags": [{"Key": k, "Value": v} for k, v in stack["tags"].items()],
                }
            ]
        }

    def update_stack(self, StackName: str, **kwargs: Any) -> None:
        self.calls.append(f"tag {StackName}")
        assert kwargs["UsePreviousTemplate"] is True
        if self.tagging_fails:
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "UpdateStack")
        self.stacks[StackName]["tags"] = {t["Key"]: t["Value"] for t in kwargs["Tags"]}

    def delete_stack(self, StackName: str) -> None:
        self.calls.append(f"delete {StackName}")
        if StackName == STORAGE and MAIN in self.stacks:
            raise ClientError({"Error": {"Code": "ValidationError", "Message": "imported"}}, "")
        self.stacks[StackName]["status"] = "DELETE_FAILED" if self.blocked else "DELETE_COMPLETE"

    def get_waiter(self, name: str) -> Any:
        stacks = self

        class _Waiter:
            def wait(self, StackName: str, **kwargs: Any) -> None:
                if name == "stack_delete_complete":
                    if stacks.stacks[StackName]["status"] == "DELETE_FAILED":
                        raise RuntimeError("Waiter encountered a terminal failure state")
                    del stacks.stacks[StackName]

        return _Waiter()


class _TeardownAccount(FakeImages):
    """EC2 with no leases left (images as in `FakeImages`), and the records bucket."""

    def __init__(self) -> None:
        super().__init__()
        self.records = FakeS3()
        self.iam = FakeIam()
        self.terminated = False

    def describe_instances(self, **kwargs: Any) -> dict[str, Any]:
        return {"Reservations": []}

    def describe_security_groups(self, **kwargs: Any) -> dict[str, Any]:
        return {"SecurityGroups": []}

    def head_bucket(self, Bucket: str) -> None:
        if Bucket != "records":
            raise ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, "HeadBucket")


def _installation_with(stacks: _Stacks, account: _TeardownAccount) -> deploy.Installation:
    class _S3:
        """The records bucket (FakeS3) plus head_bucket."""

        def __getattr__(self, name: str) -> Any:
            return getattr(account.records, name)

        def head_bucket(self, Bucket: str) -> None:
            account.head_bucket(Bucket)

    clients = {"cloudformation": stacks, "ec2": account, "s3": _S3(), "iam": account.iam}
    return _installation(_Session(clients=clients))


def _destroy(installation: deploy.Installation, **options: bool) -> list[str]:
    reports: list[str] = []
    deploy.destroy(
        installation, drivers_stopped=True, report=reports.append, sleep=lambda _: None, **options
    )
    return reports


def _record_image(account: _TeardownAccount, bake: str, state: str, image_id: str) -> None:
    record = {
        "bake_id": bake,
        "state": state,
        "expires_at": "2099-01-01T00:00:00+00:00",
        "image_ids": [image_id],
        "snapshot_ids": [image_id.replace("ami-", "snap-")],
    }
    account.records.put_object(
        Bucket="records",
        Key=f"{names.IMAGE_RECORDS_PREFIX}{bake}.json",
        Body=json.dumps(record).encode(),
    )


def test_destroy_retires_storage_first_then_tears_down_operations_and_keeps_storage() -> None:
    stacks, account = _Stacks(), _TeardownAccount()
    image = account.add_image({names.TAG_INSTALLATION: "installation-1", names.TAG_BAKE: "p"})
    _record_image(account, "p", names.IMAGE_PUBLISHED, image)
    reports = _destroy(_installation_with(stacks, account))
    assert stacks.calls == [f"tag {STORAGE}", f"delete {MAIN}"], "retired before any teardown"
    assert names.TAG_RETIRED in stacks.stacks[STORAGE]["tags"]
    assert set(stacks.stacks) == {STORAGE}, "storage kept"
    assert account.images == {} and account.records.objects, "AMIs gone, records kept"
    report = "\n".join(reports)
    assert "records, deployment" in report and "storage charges continue" in report
    assert "every object version and delete marker" in report and "delete-bucket" in report


def test_a_failed_retirement_stops_destroy_before_anything_is_torn_down() -> None:
    stacks, account = _Stacks(), _TeardownAccount()
    image = account.add_image({names.TAG_INSTALLATION: "installation-1", names.TAG_BAKE: "p"})
    _record_image(account, "p", names.IMAGE_PUBLISHED, image)
    stacks.tagging_fails = True
    with pytest.raises(deploy.SetupError, match="nothing was torn down"):
        _destroy(_installation_with(stacks, account))
    assert stacks.calls == [f"tag {STORAGE}"] and image in account.images


def test_a_partial_teardown_is_finished_by_destroy_and_refused_by_setup() -> None:
    """The main stack fails to delete after retirement: setup refuses the installation even
    though its main stack still exists, and a second destroy carries on without re-tagging."""
    stacks, account = _Stacks(), _TeardownAccount()
    installation = _installation_with(stacks, account)
    stacks.blocked = True
    with pytest.raises(deploy.SetupError, match="events in the CloudFormation console"):
        _destroy(installation)
    with pytest.raises(deploy.SetupError, match="being torn down"):
        deploy.setup(installation, deploy.SetupOptions(sleep=lambda _: None), lambda _: None)
    stacks.blocked = False
    _destroy(installation)
    assert set(stacks.stacks) == {STORAGE}
    assert stacks.calls.count(f"tag {STORAGE}") == 1


def test_destroy_reports_the_storage_again_once_operations_are_gone() -> None:
    stacks, account = _Stacks(main=False), _TeardownAccount()
    stacks.stacks[STORAGE]["tags"] = {names.TAG_RETIRED: "destroy by someone"}
    reports = _destroy(_installation_with(stacks, account))
    assert stacks.calls == [] and any("kept behaviors-ec2-storage" in r for r in reports)


def test_images_kept_with_keep_host_images_are_listed_in_the_report() -> None:
    stacks, account = _Stacks(), _TeardownAccount()
    image = account.add_image({names.TAG_INSTALLATION: "installation-1", names.TAG_BAKE: "p"})
    _record_image(account, "p", names.IMAGE_PUBLISHED, image)
    reports = _destroy(_installation_with(stacks, account), keep_host_images=True)
    assert image in account.images
    assert any("--keep-host-images" in r and image in r for r in reports)


def test_owned_images_without_records_stop_destroy() -> None:
    """The records bucket is gone (deleted by hand, say) but an AMI still carries the
    installation's tag: missing records are no evidence that image cleanup finished."""
    stacks, account = _Stacks(), _TeardownAccount()
    stacks.stacks[STORAGE]["outputs"][names.OUTPUT_RECORDS_BUCKET] = "gone"
    image = account.add_image({names.TAG_INSTALLATION: "installation-1", names.TAG_BAKE: "b"})
    with pytest.raises(deploy.SetupError, match=f"{image}.*still carry this installation's tag"):
        _destroy(_installation_with(stacks, account))
    assert MAIN in stacks.stacks


def test_the_storage_stack_depends_on_nothing_in_the_main_stack() -> None:
    storage = template.storage_template()
    assert "Fn::ImportValue" not in json.dumps(storage)
    buckets = [r for r in storage["Resources"].values() if r["Type"] == "AWS::S3::Bucket"]
    assert len(buckets) == 2 and all(b["DeletionPolicy"] == "Retain" for b in buckets)
    assert all("Export" in output for output in storage["Outputs"].values())
    main = template.main_template()
    assert not [r for r in main["Resources"].values() if r["Type"] == "AWS::S3::Bucket"]
    assert main["Resources"]["JanitorFunction"]["Properties"]["LoggingConfig"] == {
        "LogGroup": {"Ref": "JanitorLogs"}
    }


def _retired_storage(stacks: _Stacks, *statuses: str) -> None:
    """The storage stack already carries the retirement tag, reporting `statuses` in turn (the
    last one from then on)."""
    stacks.stacks[STORAGE]["tags"] = {names.TAG_RETIRED: "destroy by someone"}
    stacks.storage_statuses = list(statuses)


def test_a_retirement_still_in_progress_is_waited_for_before_teardown() -> None:
    """An earlier destroy wrote the tag, but the update is still running: the tag alone doesn't
    count until the update finishes."""
    stacks, account = _Stacks(), _TeardownAccount()
    image = account.add_image({names.TAG_INSTALLATION: "installation-1", names.TAG_BAKE: "p"})
    _record_image(account, "p", names.IMAGE_PUBLISHED, image)
    _retired_storage(stacks, "UPDATE_IN_PROGRESS", "UPDATE_IN_PROGRESS", "UPDATE_COMPLETE")
    reports = _destroy(_installation_with(stacks, account))
    assert stacks.storage_statuses == [] and f"tag {STORAGE}" not in stacks.calls
    waiting = next(i for i, r in enumerate(reports) if "waiting for UPDATE_IN_PROGRESS" in r)
    deleting = next(i for i, r in enumerate(reports) if r == f"{MAIN}: deleting")
    assert waiting < deleting and image not in account.images


@pytest.mark.parametrize(
    "statuses",
    [("UPDATE_ROLLBACK_FAILED",), ("UPDATE_IN_PROGRESS",)],
    ids=["failed", "never-finishes"],
)
def test_an_unconfirmed_retirement_stops_destroy_before_anything_is_torn_down(
    statuses: tuple[str, ...],
) -> None:
    stacks, account = _Stacks(), _TeardownAccount()
    image = account.add_image({names.TAG_INSTALLATION: "installation-1", names.TAG_BAKE: "p"})
    _record_image(account, "p", names.IMAGE_PUBLISHED, image)
    _retired_storage(stacks, *statuses)
    with pytest.raises(deploy.SetupError, match="nothing was torn down"):
        _destroy(_installation_with(stacks, account))
    assert image in account.images and MAIN in stacks.stacks
    assert f"delete {MAIN}" not in stacks.calls


def test_destroy_deletes_the_installations_driver_users_and_only_those() -> None:
    stacks, account = _Stacks(), _TeardownAccount()
    for user, installation in (("bhv-1-laptop", "installation-1"), ("bhv-2-laptop", "other")):
        account.iam.create_user(
            UserName=user,
            Path="/behaviors/",
            Tags=[{"Key": names.TAG_INSTALLATION, "Value": installation}],
        )
        account.iam.create_access_key(UserName=user)
        account.iam.put_user_policy(UserName=user, PolicyName="p", PolicyDocument="{}")
    reports = _destroy(_installation_with(stacks, account))
    assert set(account.iam.users) == {"bhv-2-laptop"}
    assert any("deleted driver users bhv-1-laptop" in r for r in reports)


def test_machine_keys_can_be_removed_after_teardown(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After destroy the main stack is gone: removal finds the installation from the retained
    storage stack, and after both are gone from this machine's profile; adding still needs the
    main stack (and its driver role)."""
    from behaviors.rollouts.agents.ec2 import driver_credentials as dc

    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "config"))
    monkeypatch.setenv("BEHAVIORS_EC2_HOME", str(tmp_path / "home"))
    stacks, account = _Stacks(main=False), _TeardownAccount()
    installation = _installation_with(stacks, account)
    identity = deploy.Identity(account="111122223333", arn="installer", region="us-west-2")
    with pytest.raises(deploy.SetupError, match="run setup first"):
        deploy.credentials_installation(installation, identity, need_driver_role=True)
    found = deploy.credentials_installation(installation, identity, need_driver_role=False)
    assert found.installation_id == "installation-1" and found.driver_role == ""
    dc.write_profile(found, "laptop", "behaviors-ec2")
    del stacks.stacks[STORAGE]
    found = deploy.credentials_installation(installation, identity, need_driver_role=False)
    assert found.installation_id == "installation-1"


def test_remove_refuses_when_the_profile_belongs_to_an_earlier_installation_of_the_name(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The name was reused after a teardown: this machine's profile is the old installation's,
    the stacks the new one's. Removal must not pick one silently; told the old one, it clears
    only the old installation's credentials."""
    from behaviors.rollouts.agents.ec2 import driver_credentials as dc

    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "config"))
    monkeypatch.setenv("BEHAVIORS_EC2_HOME", str(tmp_path / "home"))
    stacks, account = _Stacks(main=False), _TeardownAccount()  # storage: installation-1
    installation = _installation_with(stacks, account)
    identity = deploy.Identity(account="111122223333", arn="installer", region="us-west-2")
    new_user = dc.user_name("installation-1", "laptop")
    account.iam.create_user(
        UserName=new_user,
        Path="/behaviors/",
        Tags=[{"Key": names.TAG_INSTALLATION, "Value": "installation-1"}],
    )
    old_id = "0d1e2f30-c000-11f1-0000-000000000000"  # installation IDs are UUIDs
    old = dc.Installation("behaviors-ec2", old_id, "", "111122223333", "us-west-2")
    dc.write_profile(old, "laptop", "behaviors-ec2")
    with pytest.raises(deploy.SetupError, match=f"--installation {old_id}"):
        deploy.credentials_installation(installation, identity, need_driver_role=False)
    target = deploy.credentials_installation(
        installation, identity, need_driver_role=False, installation_id=old_id
    )
    session: Any = _Session(clients={"iam": account.iam})
    dc.MachineKeys(session, target, store=dc.FileStore()).remove("laptop")
    assert dc.profile_owner("111122223333", "us-west-2", "behaviors-ec2") is None
    assert new_user in account.iam.users, "the new installation's user is untouched"


# --- where alarms go ---------------------------------------------------------------------------


class _AlarmAccount:
    """A new or existing installation, its alarm topic's subscriptions, and its alarms."""

    def __init__(
        self, *, exists: bool, email: str = "", subscription: str | list[str] = ""
    ) -> None:
        self.exists = exists
        self.parameters = {names.PARAM_ALARM_EMAIL: email}
        # The address's entries' SubscriptionArn values: an ARN, "PendingConfirmation", "Deleted".
        self.subscriptions: list[str] = (
            [subscription] if isinstance(subscription, str) and subscription else list(subscription)
        )
        self.deployed: list[str] = []
        self.firing: list[str] = []
        self.subscribed: list[str] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> deploy.Installation:
        storage = deploy.StackState(
            "CREATE_COMPLETE", {}, {names.OUTPUT_DEPLOYMENT_BUCKET: "deployment-bucket"}
        )
        account = self

        def describe_stack(cloudformation: object, stack: str) -> deploy.StackState | None:
            if stack.endswith("-storage"):
                return storage
            if not account.exists:
                return None
            return deploy.StackState(
                "UPDATE_COMPLETE",
                dict(account.parameters),
                {names.OUTPUT_TEMPLATE_VERSION: ".".join(map(str, names.TEMPLATE_VERSION))},
            )

        def fake_deploy(
            installation: object, stack: str, body: str, parameters: Mapping[str, str], **_: Any
        ) -> None:
            account.deployed.append(stack)
            if not stack.endswith("-storage"):
                account.exists = True
                account.parameters[names.PARAM_ALARM_EMAIL] = parameters[names.PARAM_ALARM_EMAIL]

        class _Pages:
            def __init__(self, pages: list[dict[str, Any]]) -> None:
                self.pages = pages

            def paginate(self, **kwargs: Any) -> list[dict[str, Any]]:
                return self.pages

        class _Cfn:
            def describe_stack_resource(self, **kwargs: Any) -> dict[str, Any]:
                return {"StackResourceDetail": {"PhysicalResourceId": "arn:topic"}}

            def get_paginator(self, operation: str) -> _Pages:
                alarms = [
                    {"ResourceType": "AWS::CloudWatch::Alarm", "PhysicalResourceId": name}
                    for name in ("dead-letters", "errors", "stalled", "silent")
                ]
                return _Pages([{"StackResourceSummaries": alarms}])

        class _Sns:
            def subscribe(self, TopicArn: str, Protocol: str, Endpoint: str) -> dict[str, str]:
                assert Protocol == "email"
                account.subscribed.append(Endpoint)
                account.subscriptions.append("PendingConfirmation")
                return {"SubscriptionArn": "pending confirmation"}

            def get_paginator(self, operation: str) -> _Pages:
                subscriptions = [
                    {
                        "Endpoint": account.parameters[names.PARAM_ALARM_EMAIL],
                        "SubscriptionArn": arn,
                    }
                    for arn in account.subscriptions
                ]
                return _Pages([{"Subscriptions": subscriptions}])

        class _CloudWatch:
            def describe_alarms(self, AlarmNames: list[str]) -> dict[str, Any]:
                return {
                    "MetricAlarms": [
                        {
                            "AlarmName": name,
                            "AlarmDescription": f"{name} description",
                            "StateValue": "ALARM" if name in account.firing else "OK",
                        }
                        for name in AlarmNames
                    ]
                }

        monkeypatch.setattr(deploy, "describe_stack", describe_stack)
        monkeypatch.setattr(deploy, "_deploy", fake_deploy)
        monkeypatch.setattr(deploy, "_upload_package", lambda *a, **k: None)
        session = _Session(clients={"sns": _Sns(), "cloudwatch": _CloudWatch()})
        installation = _installation(session)
        monkeypatch.setattr(deploy.Installation, "cloudformation", lambda self: _Cfn())
        return installation


def test_a_new_installation_needs_an_explicit_alarm_choice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _AlarmAccount(exists=False)
    installation = account.install(monkeypatch)
    with pytest.raises(deploy.SetupError, match="--alarm-email ADDRESS, or --no-alarm-email"):
        deploy.setup(installation, deploy.SetupOptions(sleep=lambda _: None), lambda _: None)
    assert account.deployed == [], "refused before deploying anything"
    deploy.setup(
        installation, deploy.SetupOptions(alarm_email="", sleep=lambda _: None), lambda _: None
    )
    assert account.deployed[-1] == "behaviors-ec2"


def test_an_update_keeps_the_deployed_alarm_choice(monkeypatch: pytest.MonkeyPatch) -> None:
    account = _AlarmAccount(exists=True, email="ops@example.com", subscription="arn:sub")
    installation = account.install(monkeypatch)
    deploy.setup(installation, deploy.SetupOptions(sleep=lambda _: None), lambda _: None)
    assert account.parameters[names.PARAM_ALARM_EMAIL] == "ops@example.com"


def test_setup_says_when_the_subscription_still_needs_confirming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _AlarmAccount(exists=False, subscription="PendingConfirmation")
    installation = account.install(monkeypatch)
    said: list[str] = []
    deploy.setup(
        installation,
        deploy.SetupOptions(alarm_email="ops@example.com", sleep=lambda _: None),
        said.append,
    )
    assert any("ops@example.com" in line and "confirmed" in line for line in said)


@pytest.mark.parametrize(
    ("email", "subscription", "ok", "warning", "says"),
    [
        ("", "", True, True, "none"),
        ("ops@example.com", "PendingConfirmation", False, False, "hasn't confirmed"),
        ("ops@example.com", "", False, False, "no live subscription"),
        ("ops@example.com", "arn:sub", True, False, "alarms go to ops@example.com"),
        ("ops@example.com", "Deleted", False, False, "no live subscription"),
        ("ops@example.com", "SomethingNew", False, False, "no live subscription"),
        (
            "ops@example.com",
            ["Deleted", "PendingConfirmation"],
            False,
            False,
            "Request confirmation",
        ),
        ("ops@example.com", ["Deleted", "arn:sub"], True, False, "alarms go to"),
    ],
)
def test_doctor_reports_where_alarms_go(
    monkeypatch: pytest.MonkeyPatch,
    email: str,
    subscription: str | list[str],
    ok: bool,
    warning: bool,
    says: str,
) -> None:
    account = _AlarmAccount(exists=True, email=email, subscription=subscription)
    installation = account.install(monkeypatch)
    state = deploy.describe_stack(installation.cloudformation(), installation.stack)
    assert state is not None
    check = deploy._alarm_email_check(installation, state)  # pyright: ignore[reportPrivateUsage]
    assert (check.ok, check.warning) == (ok, warning) and says in check.detail


def test_doctor_fails_while_an_alarm_is_firing(monkeypatch: pytest.MonkeyPatch) -> None:
    account = _AlarmAccount(exists=True)
    installation = account.install(monkeypatch)
    check = deploy._alarms_check(installation)  # pyright: ignore[reportPrivateUsage]
    assert check.ok and "none of 4" in check.detail
    account.firing = ["stalled"]
    check = deploy._alarms_check(installation)  # pyright: ignore[reportPrivateUsage]
    assert not check.ok and "stalled description" in check.detail


def test_the_cli_refuses_both_alarm_options() -> None:
    from typer.testing import CliRunner

    from behaviors.rollouts.agents.ec2 import cli

    result = CliRunner().invoke(
        cli.app, ["setup", "--alarm-email", "ops@example.com", "--no-alarm-email"]
    )
    assert result.exit_code == 1 and "not both" in result.output


def test_setup_recreates_an_alarm_subscription_that_was_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The recipient unsubscribed: the stack is unchanged, so only setup's own check restores
    delivery (CloudFormation doesn't put a deleted subscription back)."""
    account = _AlarmAccount(exists=True, email="ops@example.com", subscription="")
    installation = account.install(monkeypatch)
    said: list[str] = []
    deploy.setup(installation, deploy.SetupOptions(sleep=lambda _: None), said.append)
    assert account.subscribed == ["ops@example.com"]
    assert any("re-created" in line for line in said)
    assert any("once its subscription is confirmed" in line for line in said)
    deploy.setup(installation, deploy.SetupOptions(sleep=lambda _: None), said.append)
    assert account.subscribed == ["ops@example.com"], "a pending subscription isn't duplicated"


def test_setup_resubscribes_an_address_sns_still_lists_as_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _AlarmAccount(exists=True, email="ops@example.com", subscription="Deleted")
    installation = account.install(monkeypatch)
    deploy.setup(installation, deploy.SetupOptions(sleep=lambda _: None), lambda _: None)
    assert account.subscribed == ["ops@example.com"]
