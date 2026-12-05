"""Deploying, checking and removing a behaviors-ec2 installation in an AWS account and Region.

`setup` ensures the storage stack, uploads the janitor package by content hash, and deploys the
main stack through a change set, choosing to create or update from the stack's actual status.
`destroy` removes the main stack and everything running, and leaves the storage stack: stored
data is never deleted by teardown (see `destroy`).

Two identities are involved: the installer, who runs this module, and the stack's driver role,
which drivers assume. A change a running driver couldn't cope with (a new major template version,
or turning the registry endpoints off) is a maintenance operation. It requires every driver to be
stopped, must be run by the installer, and runs with the maintenance deny on the driver role. IAM
is eventually consistent, so the deny is a safeguard, not an exact boundary; stopped drivers are.

Maintenance is a state of the deployed stack (its `Maintenance` and `MaintenanceNote`
parameters), not of this process. Only the operation that began it, completing successfully, or
an explicit `end_maintenance`, ends it; an ordinary setup keeps it and refuses to proceed. An
interrupted operation is recovered by running it again.

This module is synchronous (boto3); the CLI is its caller.
"""

import hashlib
import logging
import time
import urllib.request
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from behaviors.rollouts.agents.ec2 import aws, driver_credentials, names, template
from behaviors.rollouts.agents.ec2.janitor import (
    ImageCleanup,
    Outcome,
    change_record,
    cleanup_pass,
    deletion_outcome,
    error_code,
    read_record,
    reclaim,
    record_keys,
)
from behaviors.rollouts.agents.ec2.packaging import JanitorPackage, janitor_package

if TYPE_CHECKING:
    import boto3
    from mypy_boto3_cloudformation import CloudFormationClient
    from mypy_boto3_ec2 import EC2Client
    from mypy_boto3_iam import IAMClient
    from mypy_boto3_s3 import S3Client
    from mypy_boto3_service_quotas import ServiceQuotasClient
    from mypy_boto3_ssm import SSMClient
    from mypy_boto3_sts import STSClient

logger = logging.getLogger(__name__)

# How long to let the maintenance deny propagate through IAM, and how often and how many times
# in a row the managed-instance listing (itself eventually consistent) must come back empty.
_IAM_PROPAGATION_S = 30.0
_EMPTY_LISTINGS = 3
_LISTING_INTERVAL_S = 15.0
_HEARTBEAT_STALE = timedelta(minutes=15)
# Running On-Demand Standard (A, C, D, H, I, M, R, T, Z) instances, in vCPUs.
_STANDARD_VCPU_QUOTA = "L-1216C47A"


class SetupError(Exception):
    """A setup, maintenance or destroy step can't proceed; the message says what to do."""


@dataclass(frozen=True)
class Installation:
    """One installation: a stack name in an account and Region, reached with a boto3 session."""

    session: "boto3.Session"
    stack: str = names.DEFAULT_STACK

    @property
    def region(self) -> str:
        region = aws.region_of(self.session)
        if not region:
            raise SetupError("no AWS Region selected; pass --region or set AWS_REGION")
        return region

    @property
    def storage_stack(self) -> str:
        return names.storage_stack(self.stack)

    def cloudformation(self) -> "CloudFormationClient":
        return aws.client(self.session, "cloudformation")

    def ec2(self) -> "EC2Client":
        return aws.client(self.session, "ec2")

    def s3(self) -> "S3Client":
        return aws.client(self.session, "s3")


@dataclass(frozen=True)
class Identity:
    account: str
    arn: str
    region: str
    warning: str | None = None  # about the credentials themselves (see `aws.static_temporary...`)


def preflight(installation: Installation, *, expect_account: str | None) -> Identity:
    """Who and where we are, before touching anything; refuses an unexpected account."""
    sts: STSClient = aws.client(installation.session, "sts")
    caller = sts.get_caller_identity()
    identity = Identity(
        account=caller.get("Account", ""),
        arn=caller.get("Arn", ""),
        region=installation.region,
        warning=aws.static_temporary_credentials(installation.session),
    )
    if expect_account is not None and identity.account != expect_account:
        raise SetupError(
            f"these credentials are for account {identity.account}, not {expect_account}"
        )
    return identity


@dataclass(frozen=True)
class StackState:
    status: str
    parameters: Mapping[str, str]
    outputs: Mapping[str, str]
    stack_id: str = ""
    tags: Mapping[str, str] = field(default_factory=lambda: dict[str, str]())

    @property
    def installation_id(self) -> str:
        """Unique to this creation of the stack: the UUID that ends its stack ID."""
        return self.outputs.get(names.OUTPUT_INSTALLATION_ID) or self.stack_id.rsplit("/", 1)[-1]

    @property
    def template_version(self) -> tuple[int, int] | None:
        raw = self.outputs.get(names.OUTPUT_TEMPLATE_VERSION)
        if raw is None:
            return None
        major, _, minor = raw.partition(".")
        return int(major), int(minor or 0)


def describe_stack(cloudformation: "CloudFormationClient", stack: str) -> StackState | None:
    try:
        found = cloudformation.describe_stacks(StackName=stack)["Stacks"][0]
    except cloudformation.exceptions.ClientError as exc:
        if "does not exist" in str(exc):
            return None
        raise
    return StackState(
        status=found["StackStatus"],
        parameters={
            p.get("ParameterKey", ""): p.get("ParameterValue", "")
            for p in found.get("Parameters", [])
        },
        outputs={
            o.get("OutputKey", ""): o.get("OutputValue", "") for o in found.get("Outputs", [])
        },
        stack_id=found.get("StackId", ""),
        tags={t.get("Key", ""): t.get("Value", "") for t in found.get("Tags", [])},
    )


def _deploy(
    installation: Installation,
    stack: str,
    body: str,
    parameters: Mapping[str, str],
    *,
    template_bucket: str | None,
    report: Callable[[str], None],
) -> None:
    """Create or update `stack` through a change set and wait for it; nothing to change is fine.

    A template larger than CloudFormation accepts inline is uploaded to `template_bucket`."""
    cloudformation = installation.cloudformation()
    existing = describe_stack(cloudformation, stack)
    if existing is not None and existing.status == "ROLLBACK_COMPLETE":
        # A stack whose creation rolled back can only be deleted, but buckets are retained even
        # then (only the storage stack has any): discarding it would lose track of them.
        left = _remaining_buckets(installation, stack)
        if left:
            raise SetupError(
                f"{stack}'s first creation rolled back and left {', '.join(left)} behind (buckets "
                "are retained). Delete them (see the AWS S3 console or `aws s3 rb`), then delete "
                f"{stack} and run setup again"
            )
        report(f"{stack}: its first creation rolled back; deleting it before creating it again")
        _delete_stack(installation, stack, report)
        existing = None
    # A stack whose first change set was never executed exists in REVIEW_IN_PROGRESS and can
    # still only be created.
    creating = existing is None or existing.status == "REVIEW_IN_PROGRESS"
    if existing is not None and not creating and existing.status.endswith("_IN_PROGRESS"):
        raise SetupError(f"{stack} is {existing.status}; wait for that to finish")
    change_set_type = "CREATE" if creating else "UPDATE"
    source: dict[str, Any] = {"TemplateBody": body}
    if template_bucket is not None:
        key = f"templates/{hashlib.sha256(body.encode()).hexdigest()}.json"
        installation.s3().put_object(Bucket=template_bucket, Key=key, Body=body.encode())
        source = {
            "TemplateURL": f"https://{template_bucket}.s3.{installation.region}.amazonaws.com/{key}"
        }
    name = f"behaviors-ec2-{int(time.time())}"
    cloudformation.create_change_set(
        StackName=stack,
        ChangeSetName=name,
        ChangeSetType=change_set_type,
        Parameters=[
            {"ParameterKey": key, "ParameterValue": value} for key, value in parameters.items()
        ],
        Capabilities=["CAPABILITY_IAM"],
        **source,
    )
    try:
        cloudformation.get_waiter("change_set_create_complete").wait(
            StackName=stack, ChangeSetName=name, WaiterConfig={"Delay": 5, "MaxAttempts": 120}
        )
    except Exception:
        described = cloudformation.describe_change_set(StackName=stack, ChangeSetName=name)
        reason = described.get("StatusReason", "")
        if "didn't contain changes" in reason or "No updates are to be performed" in reason:
            cloudformation.delete_change_set(StackName=stack, ChangeSetName=name)
            report(f"{stack}: no changes")
            return
        raise SetupError(f"change set for {stack} failed: {reason}") from None
    report(f"{stack}: {'creating' if change_set_type == 'CREATE' else 'updating'}")
    cloudformation.execute_change_set(StackName=stack, ChangeSetName=name)
    waiter = "stack_create_complete" if change_set_type == "CREATE" else "stack_update_complete"
    try:
        cloudformation.get_waiter(waiter).wait(
            StackName=stack, WaiterConfig={"Delay": 10, "MaxAttempts": 360}
        )
    except Exception as exc:
        raise SetupError(
            f"{stack} did not finish deploying ({exc}); "
            "see its events in the CloudFormation console"
        ) from None
    report(f"{stack}: done")


def _set_maintenance(
    installation: Installation,
    state: StackState,
    note: str | None,
    report: Callable[[str], None],
) -> None:
    """Turn maintenance on (with `note`) or off (`note=None`), changing only those parameters."""
    cloudformation = installation.cloudformation()
    changed = {
        names.PARAM_MAINTENANCE: "true" if note is not None else "false",
        names.PARAM_MAINTENANCE_NOTE: note or "",
    }
    parameters: list[Any] = [
        {"ParameterKey": key, "UsePreviousValue": True}
        for key in state.parameters
        if key not in changed
    ]
    parameters += [{"ParameterKey": key, "ParameterValue": value} for key, value in changed.items()]
    report(f"{installation.stack}: maintenance {'on' if note is not None else 'off'}")
    try:
        cloudformation.update_stack(
            StackName=installation.stack,
            UsePreviousTemplate=True,
            Parameters=parameters,
            Capabilities=["CAPABILITY_IAM"],
        )
    except cloudformation.exceptions.ClientError as exc:
        if "No updates are to be performed" in str(exc):
            return
        raise
    cloudformation.get_waiter("stack_update_complete").wait(
        StackName=installation.stack, WaiterConfig={"Delay": 10, "MaxAttempts": 180}
    )


def _in_maintenance(state: StackState | None) -> bool:
    return state is not None and state.parameters.get(names.PARAM_MAINTENANCE) == "true"


def _installer(installation: Installation, state: StackState | None) -> str:
    """The caller's ARN, refusing the driver role: maintenance denies it the very writes
    maintenance needs, and it is the identity whose activity maintenance must exclude."""
    sts: STSClient = aws.client(installation.session, "sts")
    caller = sts.get_caller_identity().get("Arn", "")
    role = state.outputs.get(names.OUTPUT_DRIVER_ROLE) if state is not None else None
    if role is not None and f":assumed-role/{role.rsplit('/', 1)[-1]}/" in caller:
        raise SetupError(
            f"these credentials are a session of the driver role ({caller}); run setup, "
            "maintenance and destroy as the identity that installed the stack"
        )
    return caller


ManagedState = tuple[str, ...]
_LIVE: ManagedState = ("pending", "running", "stopping", "stopped")
_TERMINATING: ManagedState = ("shutting-down",)


def managed_instances(installation: Installation, states: ManagedState = _LIVE) -> list[str]:
    """Instances this installation's leases launched, in `states` (by default, the live ones)."""
    ec2 = installation.ec2()
    found: list[str] = []
    for page in ec2.get_paginator("describe_instances").paginate(
        Filters=[
            {"Name": f"tag:{names.TAG_MANAGED}", "Values": ["true"]},
            {"Name": f"tag:{names.TAG_STACK}", "Values": [installation.stack]},
            {"Name": "instance-state-name", "Values": list(states)},
        ]
    ):
        for reservation in page.get("Reservations", []):
            found.extend(
                instance.get("InstanceId", "") for instance in reservation.get("Instances", [])
            )
    return found


def _drained(installation: Installation, sleep: Callable[[float], None]) -> list[str]:
    """Managed instances still listed after the maintenance deny has had time to propagate; an
    empty result means several consecutive listings were empty."""
    sleep(_IAM_PROPAGATION_S)
    empty = 0
    while empty < _EMPTY_LISTINGS:
        live = managed_instances(installation)
        if live:
            return live
        empty += 1
        if empty < _EMPTY_LISTINGS:
            sleep(_LISTING_INTERVAL_S)
    return []


@dataclass
class SetupOptions:
    ecr_endpoints: str | None = None  # None: keep the deployed value ("off" for a new stack)
    alarm_email: str | None = None  # None: keep the deployed value ("" for a new stack)
    reclamation: str | None = None
    drivers_stopped: bool = False
    sleep: Callable[[float], None] = field(default=time.sleep)


def _incompatible(state: StackState, parameters: Mapping[str, str]) -> list[str]:
    reasons: list[str] = []
    deployed = state.template_version
    if deployed is not None and deployed[0] != names.TEMPLATE_VERSION[0]:
        reasons.append(
            f"the deployed template is version {deployed[0]}.x and this library's is "
            f"{names.TEMPLATE_VERSION[0]}.x"
        )
    if (
        state.parameters.get(names.PARAM_ECR_ENDPOINTS) == "on"
        and parameters[names.PARAM_ECR_ENDPOINTS] == "off"
    ):
        reasons.append("turning the registry endpoints off")
    return reasons


def setup(installation: Installation, options: SetupOptions, report: Callable[[str], None]) -> None:
    """Deploy or update the installation (see the module docstring).

    A new installation needs an explicit choice of where janitor alarms go (`alarm_email`: an
    address, or "" for nowhere); an update keeps the deployed choice unless given one."""
    _setup(installation, options, report)
    subscription = alarm_subscription(installation)
    if subscription is not None and subscription[1] == "missing":
        # CloudFormation creates the subscription with the topic but doesn't put it back once
        # it is deleted (unsubscribed, or left unconfirmed until it expired), and an unchanged stack
        # isn't redeployed: so it is re-created here.
        _subscribe(installation, subscription[0])
        report(f"re-created the alarm subscription for {subscription[0]}")
        subscription = (subscription[0], "pending")
    if subscription is not None and subscription[1] != "confirmed":
        report(
            f"alarms go to {subscription[0]} once its subscription is confirmed: AWS sent it an "
            "email whose link must be clicked; until then nothing is delivered"
        )


def _setup(
    installation: Installation, options: SetupOptions, report: Callable[[str], None]
) -> None:
    # Before anything touches the storage stack: one being torn down is never set up again.
    storage = describe_stack(installation.cloudformation(), installation.storage_stack)
    if storage is not None and names.TAG_RETIRED in storage.tags:
        raise SetupError(
            f"{installation.storage_stack} belongs to an installation being torn down "
            f"({storage.tags[names.TAG_RETIRED]}). Its storage is kept, never reused: finish with "
            "`behaviors-ec2 destroy --drivers-stopped`, and set up a new installation under "
            "another --stack name (or remove the old storage by hand first; destroy prints how)"
        )
    if options.alarm_email is None and (
        describe_stack(installation.cloudformation(), installation.stack) is None
    ):
        raise SetupError(
            "choose where janitor alarms go: pass --alarm-email ADDRESS, or --no-alarm-email to "
            "see janitor failures and stalls only in the CloudWatch console and "
            "`behaviors-ec2 doctor`"
        )
    _deploy(
        installation,
        installation.storage_stack,
        template.render(template.storage_template()),
        {},
        template_bucket=None,
        report=report,
    )
    storage = describe_stack(installation.cloudformation(), installation.storage_stack)
    assert storage is not None
    bucket = storage.outputs[names.OUTPUT_DEPLOYMENT_BUCKET]
    package = janitor_package()
    _upload_package(installation, bucket, package, report)

    state = describe_stack(installation.cloudformation(), installation.stack)
    previous: Mapping[str, str] = state.parameters if state is not None else {}
    parameters = {
        names.PARAM_STORAGE_STACK: installation.storage_stack,
        names.PARAM_JANITOR_KEY: package.key,
        names.PARAM_ECR_ENDPOINTS: options.ecr_endpoints
        or previous.get(names.PARAM_ECR_ENDPOINTS, "off"),
        names.PARAM_ALARM_EMAIL: (
            options.alarm_email
            if options.alarm_email is not None
            else previous.get(names.PARAM_ALARM_EMAIL, "")
        ),
        names.PARAM_RECLAMATION: options.reclamation
        or previous.get(names.PARAM_RECLAMATION, "report"),
        names.PARAM_MAINTENANCE: "false",
        names.PARAM_MAINTENANCE_NOTE: "",
    }
    body = template.render(template.main_template())

    def deploy_main(parameters: Mapping[str, str]) -> None:
        _deploy(
            installation,
            installation.stack,
            body,
            parameters,
            template_bucket=bucket,
            report=report,
        )

    reasons = _incompatible(state, parameters) if state is not None else []
    if not _in_maintenance(state) and not reasons:
        deploy_main(parameters)
        return
    assert state is not None
    if not options.drivers_stopped:
        if _in_maintenance(state):
            raise SetupError(
                f"{installation.stack} is in maintenance "
                f"({previous.get(names.PARAM_MAINTENANCE_NOTE) or 'no note'}). Once every driver "
                "is stopped, finish it by running the interrupted operation again with "
                "--drivers-stopped, or end it with "
                "`behaviors-ec2 maintenance end --drivers-stopped`"
            )
        raise SetupError(
            "this change is a maintenance operation ("
            + "; ".join(reasons)
            + "): stop every driver using this installation, then run setup again with "
            "--drivers-stopped"
        )
    caller = _installer(installation, state)
    if _in_maintenance(state):
        # Maintenance being on records that drivers are blocked, not that the checks before an
        # update passed (an interrupted run may have stopped before them), so they run again.
        note = previous.get(names.PARAM_MAINTENANCE_NOTE, "")
        report(f"{installation.stack}: continuing maintenance ({note or 'no note'})")
        live = _drained(installation, options.sleep)
        if live:
            raise SetupError(
                f"{installation.stack} is in maintenance but managed instances are still running "
                f"({', '.join(live)}); wait for their leases to end, or terminate them, then run "
                "setup again with --drivers-stopped"
            )
    else:
        note = f"{caller} at {datetime.now(UTC).isoformat(timespec='seconds')}: " + "; ".join(
            reasons
        )
        _begin_maintenance(installation, state, note, options.sleep, report)
    try:
        deploy_main(
            {**parameters, names.PARAM_MAINTENANCE: "true", names.PARAM_MAINTENANCE_NOTE: note}
        )
    except Exception as exc:
        raise SetupError(
            f"{exc}. {installation.stack} is still in maintenance; fix the cause and run setup "
            "again with --drivers-stopped to finish, or end it with `behaviors-ec2 maintenance "
            "end --drivers-stopped`"
        ) from exc
    current = describe_stack(installation.cloudformation(), installation.stack)
    assert current is not None
    _set_maintenance(installation, current, None, report)


def _begin_maintenance(
    installation: Installation,
    state: StackState,
    note: str,
    sleep: Callable[[float], None],
    report: Callable[[str], None],
) -> None:
    """Turn maintenance on and check nothing is running. If something is, nothing else has
    changed yet, so the maintenance this began is ended again before refusing."""
    _set_maintenance(installation, state, note, report)
    live = _drained(installation, sleep)
    if live:
        current = describe_stack(installation.cloudformation(), installation.stack)
        if current is not None:
            _set_maintenance(installation, current, None, report)
        raise SetupError(
            f"managed instances are still running ({', '.join(live)}); stop every driver and "
            "wait for its leases to end, or terminate them, before maintenance"
        )


def end_maintenance(
    installation: Installation, *, drivers_stopped: bool, report: Callable[[str], None]
) -> None:
    """End maintenance left on by an operation that did not finish."""
    state = describe_stack(installation.cloudformation(), installation.stack)
    if not _in_maintenance(state):
        report(f"{installation.stack} is not in maintenance")
        return
    assert state is not None
    if not drivers_stopped:
        raise SetupError(
            "ending maintenance re-enables drivers on a stack an operation may have left half "
            "changed; confirm with --drivers-stopped that you have checked it"
        )
    _installer(installation, state)
    _set_maintenance(installation, state, None, report)


def _upload_package(
    installation: Installation, bucket: str, package: JanitorPackage, report: Callable[[str], None]
) -> None:
    s3 = installation.s3()
    try:
        s3.head_object(Bucket=bucket, Key=package.key)
        return
    except s3.exceptions.ClientError:
        pass
    s3.put_object(Bucket=bucket, Key=package.key, Body=package.data)
    report(f"uploaded {package.key}")


def destroy(
    installation: Installation,
    *,
    drivers_stopped: bool,
    report: Callable[[str], None],
    keep_host_images: bool = False,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Tear down the installation's operations and leave its storage. Requires every driver (and
    bake) to be stopped.

    First the storage stack is tagged retired, and the update waited for: from then on setup
    refuses this installation, even if teardown stops partway. Then lease instances are
    terminated, lease security groups and host AMIs cleaned up (`keep_host_images` keeps
    published ones, handed over to the account), and the main stack deleted by CloudFormation.
    The storage stack, its buckets and their contents (and the registry's repositories, once
    they exist) are left in place, and reported with how to remove them by hand. Running destroy
    again carries on from wherever an earlier run stopped, and reports the storage again."""
    if not drivers_stopped:
        raise SetupError(
            "destroy is a maintenance operation: stop every driver using this installation, then "
            "run it again with --drivers-stopped"
        )
    cloudformation = installation.cloudformation()
    state = describe_stack(cloudformation, installation.stack)
    storage = describe_stack(cloudformation, installation.storage_stack)
    if state is None and storage is None:
        report(f"{installation.stack} is not deployed; nothing to destroy")
        return
    caller = _installer(installation, state)
    now = datetime.now(UTC).isoformat(timespec="seconds")
    if storage is not None:
        storage = _ensure_retired(installation, f"destroy by {caller} at {now}", report, sleep)
    if state is not None:
        deployable = state.status.endswith("_COMPLETE") and state.status != "ROLLBACK_COMPLETE"
        if deployable and not _in_maintenance(state):
            _set_maintenance(installation, state, f"{caller} at {now}: destroy", report)
            sleep(_IAM_PROPAGATION_S)
        _terminate_all(installation, report)
        _delete_lease_security_groups(installation, report, sleep)
        records = storage.outputs.get(names.OUTPUT_RECORDS_BUCKET) if storage else None
        installation_id = (
            storage.outputs.get(names.OUTPUT_INSTALLATION_ID) if storage else None
        ) or state.installation_id
        if records and _bucket_exists(installation, records):
            _clean_up_images(
                installation,
                image_cleanup(records, installation_id),
                keep_images=keep_host_images,
                report=report,
                sleep=sleep,
            )
        else:
            # No records to follow: what EC2 says is still ours decides.
            _check_no_owned_images(installation, installation_id)
        _delete_driver_users(installation, installation_id, report)
        _delete_stack(installation, installation.stack, report)
    if storage is not None:
        _report_storage(installation, storage, report)


# Storage-stack states in which no update is running and retirement (if tagged) has taken effect.
_SETTLED = frozenset({"CREATE_COMPLETE", "UPDATE_COMPLETE", "UPDATE_ROLLBACK_COMPLETE"})
_SETTLE_WAIT_S = 1800.0
_SETTLE_POLL_S = 10.0


def _ensure_retired(
    installation: Installation,
    note: str,
    report: Callable[[str], None],
    sleep: Callable[[float], None],
) -> StackState:
    """Make sure the storage stack's retirement has completed, on every run: a tag alone isn't
    enough, since the update writing it may still be running (or have failed). Waits out an
    update in progress, tags the stack if it isn't yet, and returns its settled state; raises
    before anything is torn down if retirement can't be confirmed."""
    stack = installation.storage_stack
    storage = _settled(installation, report, sleep)
    if names.TAG_RETIRED not in storage.tags:
        _retire_storage(installation, note, report)
        storage = _settled(installation, report, sleep)
    if names.TAG_RETIRED not in storage.tags or storage.status not in _SETTLED:
        raise SetupError(
            f"{stack}'s retirement didn't complete (it is {storage.status}); nothing was torn "
            "down. See its events in the CloudFormation console, then run destroy again"
        )
    return storage


def _settled(
    installation: Installation, report: Callable[[str], None], sleep: Callable[[float], None]
) -> StackState:
    """The storage stack's state once no operation is running on it."""
    cloudformation = installation.cloudformation()
    stack = installation.storage_stack
    waited = 0.0
    while True:
        storage = describe_stack(cloudformation, stack)
        if storage is None:
            raise SetupError(f"{stack} disappeared while destroy was retiring it")
        if not storage.status.endswith("_IN_PROGRESS"):
            return storage
        if waited >= _SETTLE_WAIT_S:
            raise SetupError(
                f"{stack} is still {storage.status} after {int(waited)}s; nothing was torn down. "
                "Run destroy again once it finishes"
            )
        if waited == 0:
            report(f"{stack}: waiting for {storage.status} to finish")
        sleep(_SETTLE_POLL_S)
        waited += _SETTLE_POLL_S


def credentials_installation(
    installation: Installation,
    identity: Identity,
    *,
    need_driver_role: bool,
    installation_id: str | None = None,
) -> driver_credentials.Installation:
    """The installation that machine keys belong to.

    Adding or rotating needs the driver role, so the main stack. Removing doesn't, and works after
    teardown: the installation's ID comes from the main stack, else the retained storage stack,
    else this machine's profile. If this machine's profile belongs to a different installation
    than the stacks now under the name (an earlier one, torn down, its storage cleared, and the
    name reused), removal refuses rather than guess: `installation_id` says which to clean up."""
    cloudformation = installation.cloudformation()
    main = describe_stack(cloudformation, installation.stack)

    def target(found_id: str, driver_role: str = "") -> driver_credentials.Installation:
        return driver_credentials.Installation(
            stack=installation.stack,
            installation_id=found_id,
            driver_role=driver_role,
            account=identity.account,
            region=identity.region,
        )

    if need_driver_role:
        if main is None:
            raise SetupError(f"{installation.stack} is not deployed; run setup first")
        return target(main.installation_id, main.outputs[names.OUTPUT_DRIVER_ROLE])
    if installation_id is not None:
        return target(installation_id)
    storage = describe_stack(cloudformation, installation.storage_stack)
    deployed = (main.installation_id if main is not None else None) or (
        storage.outputs.get(names.OUTPUT_INSTALLATION_ID) if storage is not None else None
    )
    owner = driver_credentials.profile_owner(identity.account, identity.region, installation.stack)
    if deployed and owner is not None and owner.installation_id != deployed:
        raise SetupError(
            f"this machine's profile for {installation.stack} belongs to installation "
            f"{owner.installation_id} (machine {owner.machine}), but {installation.stack} is now "
            f"installation {deployed}. Run remove again with --installation "
            f"{owner.installation_id} to clear the old credentials, or --installation {deployed} "
            "for the current one's"
        )
    found = deployed or (owner.installation_id if owner is not None else None)
    if not found:
        raise SetupError(
            f"found neither {installation.stack}'s stacks nor a profile for it on this machine"
        )
    return target(found)


def _delete_driver_users(
    installation: Installation, installation_id: str, report: Callable[[str], None]
) -> None:
    """Delete the machine users `driver-credentials add` created (CloudFormation doesn't own
    them). Their profiles and stored keys on each machine stay, and stop working; `remove` on a
    machine clears them."""
    iam: IAMClient = aws.client(installation.session, "iam")
    users = driver_credentials.driver_users(iam, installation_id)
    for user in users:
        driver_credentials.delete_user(iam, user.user)
    if users:
        report(
            f"deleted driver users {', '.join(u.user for u in users)}; their profiles on each "
            "machine no longer work (`driver-credentials remove` there clears them)"
        )


def _retire_storage(installation: Installation, note: str, report: Callable[[str], None]) -> None:
    """Tag the storage stack retired and wait for the update to finish. Tags are a stack update
    (and propagate to its resources), so this can fail; then destroy stops before tearing down
    anything."""
    cloudformation = installation.cloudformation()
    stack = installation.storage_stack
    found = cloudformation.describe_stacks(StackName=stack)["Stacks"][0]
    tags: list[Any] = [t for t in found.get("Tags", []) if t.get("Key") != names.TAG_RETIRED]
    tags.append({"Key": names.TAG_RETIRED, "Value": note[:256]})
    report(f"{stack}: marking it retired before tearing anything down")
    try:
        cloudformation.update_stack(
            StackName=stack,
            UsePreviousTemplate=True,
            Parameters=[
                {"ParameterKey": p.get("ParameterKey", ""), "UsePreviousValue": True}
                for p in found.get("Parameters", [])
            ],
            Tags=tags,
        )
        cloudformation.get_waiter("stack_update_complete").wait(
            StackName=stack, WaiterConfig={"Delay": 10, "MaxAttempts": 180}
        )
    except Exception as exc:
        raise SetupError(
            f"could not mark {stack} retired ({exc}); nothing was torn down. See its events in the "
            "CloudFormation console, then run destroy again"
        ) from None


def _report_storage(
    installation: Installation, storage: StackState, report: Callable[[str], None]
) -> None:
    """What teardown left in place, and how to remove it by hand. Storage charges continue."""
    stack = installation.storage_stack
    buckets = [
        bucket
        for output in (names.OUTPUT_RECORDS_BUCKET, names.OUTPUT_DEPLOYMENT_BUCKET)
        if (bucket := storage.outputs.get(output))
    ]
    records = storage.outputs.get(names.OUTPUT_RECORDS_BUCKET)
    kept_images = _retained_images(installation, records) if records else []
    installation_id = storage.outputs.get(names.OUTPUT_INSTALLATION_ID, "")
    repositories = _installation_repositories(installation, installation_id)
    lines = [
        f"kept {stack} (installation {storage.outputs.get(names.OUTPUT_INSTALLATION_ID)}) and "
        f"its buckets {', '.join(buckets)} with their contents; storage charges continue.",
        "A new setup under this --stack name refuses this storage; it is for manual access or "
        "recovery. To remove it by hand:",
        f"  1. Its registry repositories ({_repository_summary(repositories)}) are recorded in "
        f"{records} under {names.ARTIFACT_RECORDS_PREFIX}: inspect or export those records, and "
        "delete the repositories you want gone (`aws ecr delete-repository --force`), before "
        "deleting the records that identify them.",
        "  2. Empty each bucket, every object version and delete marker included (the S3 "
        "console's Empty, or `aws s3api list-object-versions` and `aws s3api delete-objects`), "
        "then delete the bucket (`aws s3api delete-bucket`). The stack retains its buckets, so "
        "deleting the stack alone would leave them behind.",
        f"  3. Delete the stack: `aws cloudformation delete-stack --stack-name {stack}`.",
    ]
    if kept_images:
        lines.append(
            f"Host images kept with --keep-host-images, now the account's: "
            f"{', '.join(kept_images)}; deregister them and delete their snapshots when done."
        )
    for line in lines:
        report(line)


def _installation_repositories(installation: Installation, installation_id: str) -> list[str]:
    """The registry repositories tagged with the installation (they outlive teardown)."""
    ecr: Any = aws.client(installation.session, "ecr")
    prefix = f"{names.ARTIFACT_REPOSITORY_PREFIX}/"
    found: list[str] = []
    try:
        for page in ecr.get_paginator("describe_repositories").paginate():
            for repository in page.get("repositories", []):
                name = repository.get("repositoryName", "")
                if not name.startswith(prefix):
                    continue
                tags = ecr.list_tags_for_resource(resourceArn=repository["repositoryArn"])
                owner = {t["Key"]: t["Value"] for t in tags.get("tags", [])}
                if owner.get(names.TAG_INSTALLATION) == installation_id:
                    found.append(name)
    except Exception as exc:  # the report is advice; a failure to list isn't a failed destroy
        logger.warning("could not list registry repositories: %s", exc)
    return sorted(found)


def _repository_summary(repositories: list[str]) -> str:
    if not repositories:
        return "none"
    shown = ", ".join(repositories[:5])
    more = f", and {len(repositories) - 5} more" if len(repositories) > 5 else ""
    return f"{len(repositories)}: {shown}{more}"


def _retained_images(installation: Installation, records: str) -> list[str]:
    """Images and snapshots that host-image retention handed over to the account."""
    cleanup = image_cleanup(records, "")
    s3 = installation.s3()
    kept: list[str] = []
    try:
        for key in record_keys(s3, cleanup):
            record = read_record(s3, cleanup, key)
            if record is not None and record.data.get("state") == names.IMAGE_RETAINED:
                kept += [*record.data.get("image_ids", []), *record.data.get("snapshot_ids", [])]
    except Exception as exc:  # the report is advice; a failure to read it isn't a failed destroy
        logger.warning("could not read image records in %s: %s", records, exc)
    return kept


def _terminate_all(installation: Installation, report: Callable[[str], None]) -> None:
    """Terminate live lease instances and wait for those and any already terminating."""
    live = managed_instances(installation)
    ec2 = installation.ec2()
    if live:
        report(f"terminating {len(live)} managed instance(s)")
        ec2.terminate_instances(InstanceIds=live)
    waiting = live + managed_instances(installation, _TERMINATING)
    if waiting:
        ec2.get_waiter("instance_terminated").wait(
            InstanceIds=sorted(set(waiting)), WaiterConfig={"Delay": 10, "MaxAttempts": 90}
        )


_DELETE_ATTEMPTS = 40
_DELETE_RETRY_S = 15.0


def _delete_lease_security_groups(
    installation: Installation, report: Callable[[str], None], sleep: Callable[[float], None]
) -> None:
    """Delete every lease security group. One already gone (the janitor runs meanwhile) counts
    as deleted; one still attached (an instance just terminated) is retried for about ten
    minutes; anything else fails."""
    ec2 = installation.ec2()
    remaining = [
        group.get("GroupId", "")
        for group in ec2.describe_security_groups(
            Filters=[
                {"Name": f"tag:{names.TAG_MANAGED}", "Values": ["true"]},
                {"Name": f"tag:{names.TAG_STACK}", "Values": [installation.stack]},
            ]
        )["SecurityGroups"]
    ]
    total = len(remaining)
    for attempt in range(_DELETE_ATTEMPTS):
        blocked: list[str] = []
        for group_id in remaining:
            try:
                ec2.delete_security_group(GroupId=group_id)
            except Exception as exc:
                outcome = deletion_outcome(exc)
                if outcome is Outcome.BLOCKED:
                    blocked.append(group_id)
                elif outcome is Outcome.FAILED:
                    raise SetupError(f"could not delete security group {group_id}: {exc}") from exc
        remaining = blocked
        if not remaining:
            break
        if attempt + 1 < _DELETE_ATTEMPTS:
            sleep(_DELETE_RETRY_S)
    if remaining:
        raise SetupError(f"security groups still in use after waiting: {', '.join(remaining)}")
    if total:
        report(f"deleted {total} lease security group(s)")


def image_cleanup(bucket: str, installation_id: str) -> ImageCleanup:
    """An installation's image-cleanup settings, as the janitor gets them from its template."""
    return ImageCleanup(
        bucket=bucket,
        prefix=names.IMAGE_RECORDS_PREFIX,
        installation=installation_id,
        tag_installation=names.TAG_INSTALLATION,
        tag_bake=names.TAG_BAKE,
        ownership_tags=names.OWNERSHIP_TAGS,
        grace=timedelta(minutes=names.ORPHAN_GRACE_MINUTES),
        revisit=timedelta(hours=names.RECLAIMED_REVISIT_HOURS),
    )


_IMAGE_CLEANUP_WAIT_S = 600.0


def _clean_up_images(
    installation: Installation,
    cleanup: ImageCleanup,
    *,
    keep_images: bool,
    report: Callable[[str], None],
    sleep: Callable[[float], None],
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    """Reclaim every host image the installation owns (published ones are retained instead with
    `keep_images`, which destroy's --keep-host-images sets), through the same records and passes
    as the janitor, until every record is reclaimed or retained and nothing tagged with the
    installation is left.

    What can't finish now (a draft whose image request may still be outstanding settles only a
    grace period after reclamation) raises `SetupError` with the stack, records and janitor
    intact, so the janitor carries on and `destroy` can simply be run again."""
    ec2, s3 = installation.ec2(), installation.s3()
    keys = record_keys(s3, cleanup)
    for key in keys:
        record = read_record(s3, cleanup, key)
        state = record.data.get("state") if record is not None else None
        if state == names.IMAGE_DRAFT:
            reclaim(s3, cleanup, key, names.IMAGE_DRAFT, clock())
        elif state == names.IMAGE_PUBLISHED and keep_images:
            change_record(
                s3,
                cleanup,
                key,
                {names.IMAGE_PUBLISHED},
                {"state": names.IMAGE_RETAINING, "retain_started_at": clock().isoformat()},
            )
        elif state == names.IMAGE_PUBLISHED:
            reclaim(s3, cleanup, key, names.IMAGE_PUBLISHED, clock())
    started = clock()
    deleted = 0
    while True:
        results = {key: cleanup_pass(ec2, s3, cleanup, key, clock()) for key in keys}
        failures = [f"{key}: {f}" for key, result in results.items() for f in result.failures]
        if failures:
            raise SetupError("host-image cleanup failed: " + "; ".join(failures))
        deleted += sum(len(result.deleted) for result in results.values())
        waiting = {key: result for key, result in results.items() if not result.finished}
        if not waiting:
            break
        wait_until = started + timedelta(seconds=_IMAGE_CLEANUP_WAIT_S)
        if clock() >= wait_until or all(
            not r.blocked and r.settles_at is not None and r.settles_at > wait_until
            for r in waiting.values()
        ):
            settle = max(r.settles_at or clock() for r in waiting.values())
            raise SetupError(
                f"host-image cleanup isn't finished for {', '.join(sorted(waiting))} (an image "
                f"request may still be outstanding until {settle:%H:%M} UTC); the janitor carries "
                "on meanwhile. Run destroy again after that."
            )
        sleep(_DELETE_RETRY_S)
    retained = {
        resource
        for key in keys
        if (record := read_record(s3, cleanup, key)) is not None
        and record.data.get("state") == names.IMAGE_RETAINED
        for resource in [*record.data.get("image_ids", []), *record.data.get("snapshot_ids", [])]
    }
    _check_no_owned_images(installation, cleanup.installation, retained)
    if deleted:
        report(f"deleted {deleted} host image(s) and snapshot(s)")
    if retained:
        report(
            f"kept {', '.join(sorted(retained))}, untagged from this installation; they now "
            "belong to the account, so deregister or delete them yourself when done"
        )


def _check_no_owned_images(
    installation: Installation, installation_id: str, retained: Collection[str] = ()
) -> None:
    """Raise if any AMI or snapshot still carries the installation's tag (apart from `retained`
    ones, untagged already but perhaps still listed with it). Checked from EC2 itself, whether or
    not image records exist: missing records are not evidence that cleanup finished."""
    ec2 = installation.ec2()
    owned: list[Any] = [{"Name": f"tag:{names.TAG_INSTALLATION}", "Values": [installation_id]}]
    leftovers = {
        image.get("ImageId", "")
        for image in ec2.describe_images(Owners=["self"], Filters=owned).get("Images", [])
    } | {
        snapshot.get("SnapshotId", "")
        for snapshot in ec2.describe_snapshots(OwnerIds=["self"], Filters=owned).get(
            "Snapshots", []
        )
    }
    leftovers -= set(retained) | {""}
    if leftovers:
        raise SetupError(
            f"{', '.join(sorted(leftovers))} still carry this installation's tag but no image "
            "record covers them (or the records bucket is gone); deregister or delete them, then "
            "run destroy again"
        )


def _bucket_exists(installation: Installation, bucket: str) -> bool:
    try:
        installation.s3().head_bucket(Bucket=bucket)
    except Exception as exc:
        if error_code(exc) in ("404", "NoSuchBucket", "NotFound"):
            return False
        raise
    return True


def _remaining_buckets(installation: Installation, stack: str) -> list[str]:
    """Buckets `stack` created that still exist (from its resource inventory: a stack whose
    creation failed may have no outputs)."""
    cloudformation = installation.cloudformation()
    return [
        resource.get("PhysicalResourceId", "")
        for page in cloudformation.get_paginator("list_stack_resources").paginate(StackName=stack)
        for resource in page.get("StackResourceSummaries", [])
        if resource.get("ResourceType") == "AWS::S3::Bucket"
        and resource.get("PhysicalResourceId")
        and _bucket_exists(installation, resource.get("PhysicalResourceId", ""))
    ]


def _delete_stack(installation: Installation, stack: str, report: Callable[[str], None]) -> None:
    cloudformation = installation.cloudformation()
    report(f"{stack}: deleting")
    cloudformation.delete_stack(StackName=stack)
    try:
        cloudformation.get_waiter("stack_delete_complete").wait(
            StackName=stack, WaiterConfig={"Delay": 10, "MaxAttempts": 360}
        )
    except Exception as exc:
        raise SetupError(
            f"{stack} did not delete ({exc}). Its events in the CloudFormation console say which "
            "resource failed and why (a permission, or something outside the stack still using "
            "it); fix that, then run destroy again"
        ) from None
    report(f"{stack}: deleted")


# --- doctor ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str
    warning: bool = False  # ok, but worth reading (a deliberate choice with consequences)


def doctor(installation: Installation, *, now: datetime | None = None) -> list[Check]:
    """Account-level checks. Checks that need a real lease come with host leases."""
    checks: list[Check] = []
    now = now or datetime.now(UTC)
    cloudformation = installation.cloudformation()
    state = describe_stack(cloudformation, installation.stack)
    if state is None:
        return [Check("stack", False, f"{installation.stack} is not deployed; run setup")]
    version = state.template_version
    checks.append(
        Check(
            "stack",
            state.status.endswith("_COMPLETE") and "ROLLBACK" not in state.status,
            f"{installation.stack} is {state.status}",
        )
    )
    checks.append(
        Check(
            "template version",
            version is not None and version[0] == names.TEMPLATE_VERSION[0],
            f"deployed {version}, library {names.TEMPLATE_VERSION}",
        )
    )
    checks.append(
        Check(
            "maintenance",
            not _in_maintenance(state),
            (
                f"in maintenance: {state.parameters.get(names.PARAM_MAINTENANCE_NOTE) or 'no note'}"
                if _in_maintenance(state)
                else "not in maintenance"
            ),
        )
    )
    checks.append(_heartbeat_check(installation, state, now))
    checks.append(_alarm_email_check(installation, state))
    checks.append(_alarms_check(installation))
    checks.append(_quota_check(installation))
    checks.append(_address_check(_public_address))
    return checks


def alarm_subscription(installation: Installation) -> tuple[str, str] | None:
    """The alarm email address and its subscription's status, or None when the installation has
    no alarm email.

    `confirmed` only for a real subscription ARN; `pending` for `PendingConfirmation`; anything
    else is `missing`, including `Deleted`, which SNS lists for a while after an address
    unsubscribes. Of several entries for the address (a deleted one beside a new pending one),
    the best counts."""
    state = describe_stack(installation.cloudformation(), installation.stack)
    address = state.parameters.get(names.PARAM_ALARM_EMAIL, "") if state is not None else ""
    if not address:
        return None
    topic = _alarm_topic(installation)
    sns: Any = aws.client(installation.session, "sns")
    rank = {"missing": 0, "pending": 1, "confirmed": 2}
    status = "missing"
    for page in sns.get_paginator("list_subscriptions_by_topic").paginate(TopicArn=topic):
        for subscription in page.get("Subscriptions", []):
            if subscription.get("Endpoint") != address:
                continue
            arn = str(subscription.get("SubscriptionArn", ""))
            found = (
                "confirmed"
                if arn.startswith("arn:")
                else ("pending" if arn == "PendingConfirmation" else "missing")
            )
            status = max(status, found, key=rank.__getitem__)
    return address, status


def _alarm_topic(installation: Installation) -> str:
    cloudformation: Any = installation.cloudformation()
    return cloudformation.describe_stack_resource(
        StackName=installation.stack, LogicalResourceId="AlarmTopic"
    )["StackResourceDetail"]["PhysicalResourceId"]


def _subscribe(installation: Installation, address: str) -> None:
    sns: Any = aws.client(installation.session, "sns")
    sns.subscribe(TopicArn=_alarm_topic(installation), Protocol="email", Endpoint=address)


def _alarm_email_check(installation: Installation, state: StackState) -> Check:
    if not state.parameters.get(names.PARAM_ALARM_EMAIL):
        return Check(
            "alarm email",
            True,
            "none: janitor failures and stalls show only in the CloudWatch console and here; "
            "set one with `behaviors-ec2 setup --alarm-email ADDRESS`",
            warning=True,
        )
    subscription = alarm_subscription(installation)
    assert subscription is not None
    address, status = subscription
    if status == "confirmed":
        return Check("alarm email", True, f"alarms go to {address}")
    if status == "pending":
        return Check(
            "alarm email",
            False,
            f"{address} hasn't confirmed its subscription: nothing is delivered until the link in "
            'AWS\'s email "AWS Notification - Subscription Confirmation" is clicked. For a new '
            "link, open the topic in the Amazon SNS console "
            f"({_alarm_topic(installation)}), select the pending subscription and choose "
            "Request confirmation",
        )
    return Check(
        "alarm email",
        False,
        f"{address} has no live subscription (unsubscribed, deleted, or expired unconfirmed): "
        "nothing is delivered. `behaviors-ec2 setup` subscribes it again, and AWS emails a new "
        "confirmation link",
    )


def _alarms_check(installation: Installation) -> Check:
    """Whether any of the installation's alarms is firing (the janitor failing, silent, or a
    maintenance phase starved)."""
    cloudformation: Any = installation.cloudformation()
    alarm_names: list[str] = []
    for page in cloudformation.get_paginator("list_stack_resources").paginate(
        StackName=installation.stack
    ):
        for resource in page.get("StackResourceSummaries", []):
            if resource.get("ResourceType") == "AWS::CloudWatch::Alarm":
                alarm_names.append(resource["PhysicalResourceId"])
    if not alarm_names:
        return Check("alarms", False, "the stack has no alarms")
    cloudwatch: Any = aws.client(installation.session, "cloudwatch")
    firing = [
        f"{alarm['AlarmName']}: {alarm.get('AlarmDescription', '')}"
        for alarm in cloudwatch.describe_alarms(AlarmNames=alarm_names).get("MetricAlarms", [])
        if alarm.get("StateValue") == "ALARM"
    ]
    if firing:
        return Check("alarms", False, "firing: " + "; ".join(firing))
    return Check("alarms", True, f"none of {len(alarm_names)} firing")


def read_heartbeat(ssm: "SSMClient", state: StackState) -> str | None:
    """The janitor's heartbeat parameter's value, or None if the stack has none."""
    parameter = state.outputs.get(names.OUTPUT_HEARTBEAT_PARAMETER)
    if parameter is None:
        return None
    return ssm.get_parameter(Name=parameter)["Parameter"].get("Value", "")


def _heartbeat_problem(heartbeat: str | None, now: datetime) -> str | None:
    """Why the janitor can't be counted on, or None if its last clean pass is recent."""
    if heartbeat is None:
        return "the stack has no janitor heartbeat parameter"
    try:
        age = now - datetime.fromisoformat(heartbeat)
    except ValueError:
        return f"the janitor has not completed a pass yet ({heartbeat!r})"
    if age > _HEARTBEAT_STALE:
        return (
            f"the janitor's last clean pass was {int(age.total_seconds())}s ago (stale after "
            f"{int(_HEARTBEAT_STALE.total_seconds())}s); check its alarms and dead-letter queue"
        )
    return None


def _heartbeat_check(installation: Installation, state: StackState, now: datetime) -> Check:
    ssm: SSMClient = aws.client(installation.session, "ssm")
    heartbeat = read_heartbeat(ssm, state)
    problem = _heartbeat_problem(heartbeat, now)
    if problem is not None:
        return Check("janitor", False, problem)
    age = now - datetime.fromisoformat(heartbeat or "")
    return Check("janitor", True, f"last pass {int(age.total_seconds())}s ago")


def lease_blockers(
    stack: str,
    state: StackState | None,
    heartbeat: str | None,
    now: datetime,
    *,
    needs_registry: bool,
    minimum_version: tuple[int, int] | None = None,
) -> list[str]:
    """Why a lease must not start in this installation now; empty if it may.

    A lease relies on the janitor as its backstop, on the template it was written against, and
    on drivers being allowed to run; a runtime host also needs the registry endpoints, its only
    way to get images."""
    if state is None:
        return [f"{stack} is not deployed; run `behaviors-ec2 setup`"]
    blockers: list[str] = []
    if not state.status.endswith("_COMPLETE") or "ROLLBACK" in state.status:
        blockers.append(f"{stack} is {state.status}")
    version = state.template_version
    if version is None or version[0] != names.TEMPLATE_VERSION[0]:
        blockers.append(
            f"{stack} runs template {version}, but this library needs "
            f"{names.TEMPLATE_VERSION[0]}.x; run `behaviors-ec2 setup`"
        )
    elif minimum_version is not None and version < minimum_version:
        blockers.append(
            f"{stack} runs template {version[0]}.{version[1]}, older than the "
            f"{minimum_version[0]}.{minimum_version[1]} this needs; run `behaviors-ec2 setup`"
        )
    if _in_maintenance(state):
        note = state.parameters.get(names.PARAM_MAINTENANCE_NOTE) or "no note"
        blockers.append(f"{stack} is in maintenance ({note})")
    problem = _heartbeat_problem(heartbeat, now)
    if problem is not None:
        blockers.append(problem)
    if needs_registry and state.parameters.get(names.PARAM_ECR_ENDPOINTS) != "on":
        blockers.append(
            "runtime hosts get images only through the private registry endpoints, which are "
            "off; turn them on with `behaviors-ec2 setup --ecr-endpoints on`"
        )
    return blockers


def _quota_check(installation: Installation) -> Check:
    quotas: ServiceQuotasClient = aws.client(installation.session, "service-quotas")
    quota = quotas.get_service_quota(ServiceCode="ec2", QuotaCode=_STANDARD_VCPU_QUOTA)["Quota"]
    value = int(quota.get("Value", 0))
    return Check(
        "vCPU quota",
        value >= 32,
        f"{value} on-demand standard vCPUs"
        + (
            ""
            if value >= 32
            else "; request an increase of 'Running On-Demand Standard instances' in Service Quotas"
        ),
    )


def _public_address() -> str:
    with urllib.request.urlopen("https://checkip.amazonaws.com", timeout=10) as response:
        return response.read().decode().strip()


def _address_check(lookup: Callable[[], str], *, lookups: int = 3) -> Check:
    seen = {lookup() for _ in range(lookups)}
    return Check(
        "driver address",
        len(seen) == 1,
        (
            f"{next(iter(seen))} (stable)"
            if len(seen) == 1
            else f"traffic leaves through several addresses ({', '.join(sorted(seen))}), which a "
            "per-lease /32 rule can't follow; run drivers from a host with one address"
        ),
    )


def outputs(installation: Installation) -> Mapping[str, str]:
    state = describe_stack(installation.cloudformation(), installation.stack)
    if state is None:
        raise SetupError(f"{installation.stack} is not deployed; run behaviors-ec2 setup")
    return state.outputs
