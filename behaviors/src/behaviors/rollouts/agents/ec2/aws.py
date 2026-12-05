"""boto3 plumbing shared by leases and the CLI: typed client creation, the driver role's session,
and running blocking calls off the event loop."""

import functools
import os
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

import anyio.to_thread

if TYPE_CHECKING:
    import boto3


def client(session: "boto3.Session", service: str, *, sdk_retries: bool = True) -> Any:
    """A boto3 client; boto3's factory is untyped, so callers annotate the type they get.

    `sdk_retries=False` makes each call one HTTP attempt, for a caller whose own retry loop must
    see every attempt's outcome (a launch whose first reply was lost, then a retry refused,
    would otherwise look like one refusal)."""
    # Looked up dynamically: how typed `Session.client` is depends on which stubs are installed,
    # and its callers annotate the client they get anyway.
    factory: Any = getattr(session, "client")
    if sdk_retries:
        return factory(service)
    from botocore.config import Config

    return factory(service, config=Config(retries={"total_max_attempts": 1}))


def region_of(session: "boto3.Session") -> str | None:
    return cast(str | None, getattr(session, "region_name"))  # untyped in the stubs


async def call[T](function: Callable[..., T], /, *args: Any, **kwargs: Any) -> T:
    """Run a blocking boto3 call in a worker thread. A cancelled caller stops waiting at once;
    the call itself runs to completion in the background, which is why every resource a lease
    requests is owned (and findable by tag or name) before the request is sent."""
    return await anyio.to_thread.run_sync(
        functools.partial(function, *args, **kwargs), abandon_on_cancel=True
    )


def as_driver(session: "boto3.Session", role_arn: str) -> "boto3.Session":
    """`session`, acting as the installation's driver role: as it is if it is already a session
    of that role, otherwise by assuming the role from its credentials.

    Every driver entry point goes through this, so the identity is enforced in code rather than
    by profile configuration: credentials that boto3 finds ahead of a profile (admin keys
    exported in the environment, say) still act as the driver role, under the maintenance
    deny."""
    sts: Any = client(session, "sts")
    caller = str(sts.get_caller_identity().get("Arn", ""))
    # arn:aws:sts::<account>:assumed-role/<role name>/<session>, against
    # arn:aws:iam::<account>:role[/<path>]/<role name>: same account, same role.
    caller_parts, role_parts = caller.split(":"), role_arn.split(":")
    same_account = len(caller_parts) > 5 and caller_parts[4] == role_parts[4]
    role_name = role_arn.rsplit("/", 1)[-1]
    if same_account and caller_parts[5].startswith(f"assumed-role/{role_name}/"):
        return session
    return driver_session(session, role_arn)


# Credential sources whose temporary credentials no SDK can refresh: the session token was pasted
# in, and expires at a time nothing here can know.
_STATIC_SOURCES = frozenset({"env", "shared-credentials-file", "config-file"})


def static_temporary_credentials(session: "boto3.Session") -> str | None:
    """A warning if `session` uses temporary credentials that can't be refreshed, else None."""
    credentials: Any = getattr(session, "get_credentials")()
    if credentials is None:
        return None
    method = getattr(credentials, "method", "")
    if method in _STATIC_SOURCES and getattr(credentials, "token", None):
        return (
            f"these are temporary credentials from {method} that can't be refreshed: they will "
            "expire at a time this command can't know, possibly partway through. Prefer a profile "
            "using an `sso-session` (see `aws configure sso`), which the SDK refreshes"
        )
    return None


async def call_settled[T](function: Callable[..., T], /, *args: Any, **kwargs: Any) -> T:
    """`call`, except that a cancelled caller waits for the call to finish: for a write whose
    outcome must be known before anything else happens (whoever cleans up after it must not
    look before it has landed)."""
    return await anyio.to_thread.run_sync(
        functools.partial(function, *args, **kwargs), abandon_on_cancel=False
    )


def driver_session(installer: "boto3.Session", role_arn: str) -> "boto3.Session":
    """A session as the stack's driver role, assumed from `installer`'s credentials and
    refreshed before it expires, so a lease can outlive one role session."""
    import boto3
    import botocore.session
    from botocore.credentials import AssumeRoleCredentialFetcher, DeferredRefreshableCredentials

    source: Any = getattr(installer, "get_credentials")()
    base: Any = getattr(installer, "_session")  # the botocore session underneath
    fetcher = AssumeRoleCredentialFetcher(
        client_creator=base.create_client,
        source_credentials=source,
        role_arn=role_arn,
        extra_args={"RoleSessionName": f"behaviors-driver-{os.getpid()}"},
    )
    credentials = DeferredRefreshableCredentials(
        method="assume-role", refresh_using=fetcher.fetch_credentials
    )
    core: Any = botocore.session.Session()
    core._credentials = credentials  # pyright: ignore[reportPrivateUsage]
    return boto3.Session(botocore_session=core, region_name=region_of(installer))
