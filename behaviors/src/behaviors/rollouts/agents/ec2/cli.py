"""`behaviors-ec2`: set up, check and remove an AWS account's installation for EC2 host leases.

Run `setup` once per account and Region, with credentials allowed to create VPCs, IAM roles and
the rest of the stack. Drivers then run as the stack's driver role (its ARN is printed at the end
of setup); keep running setup, maintenance and destroy as the installing identity.
"""

import contextlib
import functools
import json
import shlex
import sys
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any

import anyio
import boto3
import typer

from behaviors.rollouts.agents.ec2 import ami, aws, deploy, driver_credentials, names
from behaviors.rollouts.agents.ec2.artifacts import Records
from behaviors.rollouts.agents.ec2.bootstrap import HostProfile
from behaviors.rollouts.agents.ec2.capacity import CapacityRegistry
from behaviors.rollouts.agents.ec2.janitor import error_code
from behaviors.rollouts.agents.ec2.lease import (
    HostConfig,
    LeaseError,
    StackInfo,
    ec2_inspector,
    instance_shape,
    lease_host,
)
from behaviors.rollouts.agents.ec2.pins import Pins
from behaviors.rollouts.agents.hosts.retention import PinState, pin_is_live

app = typer.Typer(pretty_exceptions_show_locals=False, help=__doc__, no_args_is_help=True)


class Switch(StrEnum):
    on = "on"
    off = "off"


Region = Annotated[str | None, typer.Option(help="AWS Region (default: the session's)")]
Profile = Annotated[str | None, typer.Option(help="AWS profile (default: the session's)")]
Stack = Annotated[str, typer.Option(help="Installation (stack) name")]
DriversStopped = Annotated[
    bool,
    typer.Option(
        "--drivers-stopped",
        help="Confirm that no driver is using this installation (required for maintenance)",
    ),
]


def _installation(region: str | None, profile: str | None, stack: str) -> deploy.Installation:
    session = boto3.Session(profile_name=profile, region_name=region)
    return deploy.Installation(session=session, stack=stack)


def _report(message: str) -> None:
    typer.echo(message)


def _preflight(
    installation: deploy.Installation, *, expect_account: str | None = None
) -> deploy.Identity:
    """Who and where we are, printed; and a warning about credentials that will expire unseen."""
    identity = deploy.preflight(installation, expect_account=expect_account)
    typer.echo(f"account {identity.account}, Region {identity.region}, as {identity.arn}")
    if identity.warning:
        typer.echo(f"warning: {identity.warning}", err=True)
    return identity


_EXPIRED = frozenset({"ExpiredToken", "ExpiredTokenException", "RequestExpired"})


def _expired_credentials(error: BaseException) -> bool:
    """Whether `error`, or anything that caused it, says the AWS credentials ran out."""
    from botocore.exceptions import (
        SSOTokenLoadError,
        TokenRetrievalError,
        UnauthorizedSSOTokenError,
    )

    current: BaseException | None = error
    while current is not None:
        if isinstance(current, (SSOTokenLoadError, TokenRetrievalError, UnauthorizedSSOTokenError)):
            return True
        if isinstance(current, Exception) and error_code(current) in _EXPIRED:
            return True
        current = current.__cause__ or current.__context__
    return False


@contextlib.contextmanager
def _failures() -> Iterator[None]:
    """Turn the errors a command expects into a message and exit status."""
    try:
        yield
    except Exception as exc:
        if _expired_credentials(exc):
            typer.echo(
                "error: the AWS credentials expired during the command (for an SSO profile, "
                "run `aws sso login --profile <profile>`). Anything a lease had started carries "
                "an expiry tag, and the janitor removes it after that.",
                err=True,
            )
            raise typer.Exit(1) from None
        if isinstance(exc, (deploy.SetupError, LeaseError, driver_credentials.CredentialsError)):
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(1) from None
        raise


@app.command()
def setup(
    region: Region = None,
    profile: Profile = None,
    stack: Stack = names.DEFAULT_STACK,
    expect_account: Annotated[
        str | None, typer.Option(help="Refuse to run unless the credentials are for this account")
    ] = None,
    ecr_endpoints: Annotated[
        Switch | None,
        typer.Option(help="Private ECR endpoints for runtime hosts (billed hourly while on)"),
    ] = None,
    alarm_email: Annotated[
        str | None,
        typer.Option(
            help="Where janitor alarms are emailed; a new installation needs this or "
            "--no-alarm-email"
        ),
    ] = None,
    no_alarm_email: Annotated[
        bool,
        typer.Option(
            "--no-alarm-email",
            help="Email no one: janitor failures and stalls show only in the CloudWatch console "
            "and `doctor`",
        ),
    ] = False,
    drivers_stopped: DriversStopped = False,
) -> None:
    """Deploy or update the installation."""
    if no_alarm_email and alarm_email:
        typer.echo("error: pass --alarm-email or --no-alarm-email, not both", err=True)
        raise typer.Exit(1)
    if no_alarm_email:
        alarm_email = ""
    installation = _installation(region, profile, stack)
    with _failures():
        _preflight(installation, expect_account=expect_account)
        deploy.setup(
            installation,
            deploy.SetupOptions(
                ecr_endpoints=ecr_endpoints.value if ecr_endpoints is not None else None,
                alarm_email=alarm_email,
                drivers_stopped=drivers_stopped,
            ),
            _report,
        )
        role = deploy.outputs(installation)[names.OUTPUT_DRIVER_ROLE]
    typer.echo(
        f"drivers run as this role ({role}); allow their identities sts:AssumeRole on it. Keep "
        "running setup, maintenance and destroy as an identity outside it."
    )


InstanceType = Annotated[str, typer.Option(help="EC2 instance type")]


def _stack_info(installation: deploy.Installation) -> StackInfo:
    return StackInfo.from_outputs(installation.stack, dict(deploy.outputs(installation)))


@app.command("bake-ami")
def bake_ami(
    region: Region = None,
    profile: Profile = None,
    stack: Stack = names.DEFAULT_STACK,
    instance_type: InstanceType = "m7i.large",
) -> None:
    """Bake the host image for `instance_type`'s architecture (as the installer)."""
    installation = _installation(region, profile, stack)
    with _failures():
        _preflight(installation)
        result = anyio.run(
            functools.partial(
                ami.bake_host_image,
                installation.session,
                _stack_info(installation),
                instance_type=instance_type,
                report=_report,
            )
        )
    typer.echo(result.image_id)


async def _lease_check(installation: deploy.Installation, instance_type: str) -> deploy.Check:
    """Lease a runtime host as the driver role, through every bootstrap check, and reach its
    Docker daemon."""
    stack_info = _stack_info(installation)
    session = aws.as_driver(installation.session, stack_info.driver_role)  # for image lookup
    image = await ami.latest_host_image(session, stack_info, instance_type)
    if image is None:
        return deploy.Check("runtime lease", False, "no host image yet; run bake-ami")
    config = HostConfig(
        HostProfile.RUNTIME, instance_type, image, deadline_s=1800.0, owner="doctor"
    )
    try:
        # One host, outside any sweep's budget.
        shape = await instance_shape(session, instance_type)
        capacity = CapacityRegistry(shape.vcpus, inspector=ec2_inspector(session))
        async with capacity.hold(shape) as allocation:
            async with lease_host(session, stack_info, config, allocation=allocation) as host:
                async with host.docker_connection() as connection:
                    version = await connection.check(["version", "--format", "{{.Server.Version}}"])
    except LeaseError as exc:
        return deploy.Check("runtime lease", False, str(exc))
    return deploy.Check(
        "runtime lease",
        True,
        f"{image} on {instance_type}: passed its checks as the driver role; "
        f"Docker {version.strip()}",
    )


@app.command()
def doctor(
    region: Region = None,
    profile: Profile = None,
    stack: Stack = names.DEFAULT_STACK,
    lease: Annotated[
        bool, typer.Option("--lease", help="Also lease a runtime host (a few minutes, billed)")
    ] = False,
    instance_type: InstanceType = "m7i.large",
) -> None:
    """Check the installation and the account it lives in."""
    installation = _installation(region, profile, stack)
    with _failures():
        _preflight(installation)
        checks = deploy.doctor(installation)
        checks.append(_key_age_check(installation))
        if lease:
            checks.append(anyio.run(_lease_check, installation, instance_type))
    for check in checks:
        status = "FAIL" if not check.ok else ("warn" if check.warning else "ok  ")
        typer.echo(f"{status} {check.name}: {check.detail}")
    if not all(check.ok for check in checks):
        raise typer.Exit(1)


@app.command()
def destroy(
    region: Region = None,
    profile: Profile = None,
    stack: Stack = names.DEFAULT_STACK,
    drivers_stopped: DriversStopped = False,
    yes: Annotated[bool, typer.Option("--yes", help="Don't ask for confirmation")] = False,
    keep_host_images: Annotated[
        bool,
        typer.Option(
            "--keep-host-images",
            help=(
                "Keep published host AMIs (handed over to the account) instead of deregistering "
                "them"
            ),
        ),
    ] = False,
) -> None:
    """Tear down the installation's operations: lease instances, host AMIs and the main stack.
    Its storage (records, packages, later the registry's images) is always kept and reported, with
    how to remove it by hand; a new installation needs another --stack name."""
    installation = _installation(region, profile, stack)
    with _failures():
        identity = _preflight(installation)
        if not yes:
            amis = "keeping published host AMIs" if keep_host_images else "with its host AMIs"
            typer.confirm(
                f"Tear down {stack} in account {identity.account}, Region {identity.region}, "
                f"{amis} and any running lease instances? Its storage is kept.",
                abort=True,
            )
        deploy.destroy(
            installation,
            drivers_stopped=drivers_stopped,
            keep_host_images=keep_host_images,
            report=_report,
        )


maintenance = typer.Typer(
    pretty_exceptions_show_locals=False,
    help="Inspect or end a maintenance window",
    no_args_is_help=True,
)
app.add_typer(maintenance, name="maintenance")


@maintenance.command("end")
def end_maintenance(
    region: Region = None,
    profile: Profile = None,
    stack: Stack = names.DEFAULT_STACK,
    drivers_stopped: DriversStopped = False,
) -> None:
    """End maintenance an interrupted operation left on (after checking the stack is usable)."""
    installation = _installation(region, profile, stack)
    with _failures():
        deploy.end_maintenance(installation, drivers_stopped=drivers_stopped, report=_report)


def _key_age_check(installation: deploy.Installation) -> deploy.Check:
    state = deploy.describe_stack(installation.cloudformation(), installation.stack)
    if state is None:
        return deploy.Check("driver keys", False, "the installation isn't deployed")
    users = driver_credentials.driver_users(
        aws.client(installation.session, "iam"), state.installation_id
    )
    stale = driver_credentials.stale_keys(users)
    if stale:
        return deploy.Check(
            "driver keys",
            False,
            f"older than {driver_credentials.KEY_MAX_AGE_DAYS} days on {', '.join(stale)}; run "
            "`behaviors-ec2 driver-credentials rotate --name <machine>` on each",
        )
    return deploy.Check("driver keys", True, f"{len(users)} machine key(s), none stale")


credentials = typer.Typer(
    pretty_exceptions_show_locals=False,
    help="Per-machine driver keys, for drivers that must not depend on an interactive login. Run "
    "as the installer, on the machine itself: the key goes straight into its keychain (or a 0600 "
    "file), and a profile for drivers is written to its AWS config.",
    no_args_is_help=True,
)
app.add_typer(credentials, name="driver-credentials")
Machine = Annotated[str, typer.Option("--name", help="This machine's name (letters, digits, -)")]


def _machine_keys(
    installation: deploy.Installation, *, need_driver_role: bool = True
) -> driver_credentials.MachineKeys:
    identity = _preflight(installation)
    return driver_credentials.MachineKeys(
        installation.session,
        deploy.credentials_installation(installation, identity, need_driver_role=need_driver_role),
        report=_report,
    )


def _this_command() -> str:
    """This executable, by absolute path: the profile runs it from wherever the SDK runs, whose
    PATH may not include this environment."""
    path = Path(sys.argv[0]).resolve()
    return shlex.quote(str(path)) if path.is_file() else "behaviors-ec2"


@credentials.command("add")
def credentials_add(
    machine: Machine,
    region: Region = None,
    profile: Profile = None,
    stack: Stack = names.DEFAULT_STACK,
) -> None:
    """Create this machine's driver key and profile."""
    with _failures():
        _machine_keys(_installation(region, profile, stack)).add(machine, command=_this_command())


@credentials.command("rotate")
def credentials_rotate(
    machine: Machine,
    region: Region = None,
    profile: Profile = None,
    stack: Stack = names.DEFAULT_STACK,
) -> None:
    """Replace this machine's driver key (finishing an interrupted rotation first)."""
    with _failures():
        _machine_keys(_installation(region, profile, stack)).rotate(machine)


@credentials.command("remove")
def credentials_remove(
    machine: Machine,
    region: Region = None,
    profile: Profile = None,
    stack: Stack = names.DEFAULT_STACK,
    installation_id: Annotated[
        str | None,
        typer.Option(
            "--installation",
            help="The installation whose key to remove, when this machine's profile and the "
            "stacks under --stack disagree (the name was reused)",
        ),
    ] = None,
) -> None:
    """Delete this machine's driver user, key and profile."""
    with _failures():
        installation = _installation(region, profile, stack)
        identity = _preflight(installation)
        target = deploy.credentials_installation(
            installation, identity, need_driver_role=False, installation_id=installation_id
        )
        driver_credentials.MachineKeys(installation.session, target, report=_report).remove(machine)


pins_app = typer.Typer(
    pretty_exceptions_show_locals=False,
    help="Pins: what keeps stored artifacts from reclamation.",
    no_args_is_help=True,
)
app.add_typer(pins_app, name="pins")


def _pins(installation: deploy.Installation) -> Pins:
    stack_info = _stack_info(installation)
    session = aws.as_driver(installation.session, stack_info.driver_role)
    return Pins(Records(aws.client(session, "s3"), stack_info.records_bucket))


@pins_app.command("list")
def pins_list(
    region: Region = None, profile: Profile = None, stack: Stack = names.DEFAULT_STACK
) -> None:
    """List pins: id, state, purpose, owner, expiry, and how many artifacts each keeps."""
    installation = _installation(region, profile, stack)
    with _failures():
        found = anyio.run(_pins(installation).list)
    now = datetime.now(UTC)
    for pin in found:
        expires = f"{pin.expires_at:%Y-%m-%d %H:%M} UTC" if pin.expires_at else "never"
        state = (
            "expired" if pin.state is PinState.ACTIVE and not pin_is_live(pin, now) else pin.state
        )
        typer.echo(
            f"{pin.pin_id}  {state:9}  {pin.purpose:8}  {pin.owner}  expires {expires}  "
            f"{len(pin.artifacts)} artifact(s)"
        )
    if not found:
        typer.echo("no pins")


@pins_app.command("release")
def pins_release(
    pin_id: Annotated[str, typer.Argument(help="The pin to release")],
    region: Region = None,
    profile: Profile = None,
    stack: Stack = names.DEFAULT_STACK,
) -> None:
    """Release an active pin (its artifacts become eligible for reclamation once unused)."""
    installation = _installation(region, profile, stack)
    with _failures():
        released = anyio.run(_pins(installation).release, pin_id)
    if not released:
        typer.echo(f"error: {pin_id} is not an active or released pin", err=True)
        raise typer.Exit(1)
    typer.echo(f"released {pin_id}")


# A report older than this wasn't rewritten by the last passes: the janitor is failing, or S3 is
# unavailable to it, and the report no longer describes the present.
REPORT_STALE_AFTER = timedelta(minutes=3 * names.JANITOR_RATE_MINUTES)


def describe_report(report: Mapping[str, Any], now: datetime) -> tuple[bool, list[str]]:
    """Whether the report is a complete, current inventory, and lines saying why and what it
    contains.

    It is advisory either way: it is a snapshot, and a driver may pin or use an artifact right
    after it was taken, so nothing is deleted on its word (deletion decides per artifact, at the
    time). Complete means fresh, and its own `inventory_complete` is exactly true: its scan
    covered everything, nothing was uncertain, and that pass's maintenance completed."""
    generated = datetime.fromisoformat(str(report.get("generated_at")))
    if generated.tzinfo is None:
        generated = generated.replace(tzinfo=UTC)
    age = now - generated
    reasons: list[str] = []
    if age > REPORT_STALE_AFTER:
        reasons.append(
            f"STALE: generated {_ago(age)} ago and not rewritten since; the janitor is failing "
            "or can't reach S3, so this no longer describes the present"
        )
    if "inventory_complete" not in report:
        reasons.append("written by an older janitor that didn't record whether it is complete")
    reasons += [str(r) for r in report.get("incomplete_because", [])]
    if (
        report.get("inventory_complete") is not True
        and "inventory_complete" in report
        and not reasons
    ):
        reasons.append("the report says it is incomplete")
    # Fail closed: only an explicit `true` from a fresh report counts.
    complete = report.get("inventory_complete") is True and not reasons
    lines = [
        "reclamation inventory: "
        + ("complete and current" if complete else "INCOMPLETE OR OUT OF DATE"),
        *[f"  - {reason}" for reason in reasons],
        "  (advisory: a snapshot; deletion, when enabled, decides per artifact at the time)",
        f"generated {generated:%Y-%m-%d %H:%M} UTC ({_ago(age)} ago); mode: {report.get('mode')}",
    ]
    for scan in report.get("maintenance", []):
        status = (
            "failed"
            if scan.get("failures")
            else ("complete" if scan.get("complete") else "incomplete")
        )
        lines.append(f"  maintenance {scan.get('name')}: {status}")
    for title in ("eligible", "uncertain", "failed"):
        entries = list(report.get(title, []))
        lines.append(f"{title}: {len(entries)}")
        for entry in entries:
            if title == "uncertain":
                lines.append(f"  {entry.get('key')}  {entry.get('error')}")
                continue
            size = entry.get("estimated_image_bytes")
            shown = f"{size / 1e9:.2f} GB" if isinstance(size, int) else "size unknown"
            lines.append(
                f"  {entry.get('artifact_id')}  {entry.get('origin')}  "
                f"{entry.get('repository')}  {shown}"
            )
    if report.get("note"):
        lines.append(f"note: {report['note']}")
    return complete, lines


def _ago(age: timedelta) -> str:
    minutes = int(age.total_seconds() // 60)
    return f"{minutes // 60}h{minutes % 60:02d}m" if minutes >= 60 else f"{minutes}m"


@app.command()
def reclamation(
    region: Region = None, profile: Profile = None, stack: Stack = names.DEFAULT_STACK
) -> None:
    """Print the janitor's latest reclamation report: what reclamation allows deleting, and
    whether it is complete and current. Where the installation deletes (template 1.10 or later),
    the janitor has already deleted what it could, so the report lists what is still eligible."""
    installation = _installation(region, profile, stack)
    with _failures():
        pins = _pins(installation)
        body = anyio.run(pins.records.get_bytes, names.RECLAMATION_REPORT_KEY)
    if body is None:
        typer.echo("no report yet; the janitor writes one on each pass of template 1.6 or later")
        return
    _, lines = describe_report(json.loads(body), datetime.now(UTC))
    for line in lines:
        typer.echo(line)


@app.command("credential-process", hidden=True)
def credential_process(
    installation_id: Annotated[str, typer.Option("--installation")],
    machine: Machine,
) -> None:
    """For the AWS SDK's `credential_process`: print the driver role's credentials as JSON."""
    try:
        typer.echo(driver_credentials.credential_process(installation_id, machine))
    except Exception as exc:
        typer.echo(f"behaviors-ec2 credential-process: {exc}", err=True)
        raise typer.Exit(1) from None
