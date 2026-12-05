"""A stand-in for IAM users and their access keys, and for STS assuming a role with one of them."""

import itertools
from datetime import UTC, datetime
from typing import Any

from botocore.exceptions import ClientError


def _error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, "Operation")


class FakeIam:
    """Users with tags, inline policies and at most two access keys (IAM's limit). `max_keys`
    records the most keys any user held at once."""

    class exceptions:
        class NoSuchEntityException(ClientError):
            def __init__(self) -> None:
                super().__init__({"Error": {"Code": "NoSuchEntity", "Message": "x"}}, "IAM")

    def __init__(self) -> None:
        self.users: dict[str, dict[str, Any]] = {}
        self.max_keys = 0
        self._ids = itertools.count(1)

    def _user(self, name: str) -> dict[str, Any]:
        if name not in self.users:
            raise self.exceptions.NoSuchEntityException()
        return self.users[name]

    def create_user(self, UserName: str, Path: str, Tags: list[dict[str, str]]) -> None:
        if UserName in self.users:
            raise _error("EntityAlreadyExists")
        self.users[UserName] = {
            "path": Path,
            "tags": {t["Key"]: t["Value"] for t in Tags},
            "keys": {},
            "policies": {},
        }

    def list_user_tags(self, UserName: str) -> dict[str, Any]:
        tags = self._user(UserName)["tags"]
        return {"Tags": [{"Key": k, "Value": v} for k, v in tags.items()]}

    def put_user_policy(self, UserName: str, PolicyName: str, PolicyDocument: str) -> None:
        self._user(UserName)["policies"][PolicyName] = PolicyDocument

    def list_user_policies(self, UserName: str) -> dict[str, Any]:
        return {"PolicyNames": list(self._user(UserName)["policies"])}

    def delete_user_policy(self, UserName: str, PolicyName: str) -> None:
        self._user(UserName)["policies"].pop(PolicyName, None)

    def create_access_key(self, UserName: str) -> dict[str, Any]:
        keys = self._user(UserName)["keys"]
        if len(keys) >= 2:
            raise _error("LimitExceeded")
        number = next(self._ids)
        key_id, secret = f"AKIA{number:04d}", f"secret-{number}"
        keys[key_id] = {"secret": secret, "created": datetime.now(UTC), "checks": 0}
        self.max_keys = max(self.max_keys, len(keys))
        return {"AccessKey": {"AccessKeyId": key_id, "SecretAccessKey": secret}}

    def _key_metadata(self, UserName: str) -> list[dict[str, Any]]:
        keys = self._user(UserName)["keys"]
        return [{"AccessKeyId": k, "CreateDate": key["created"]} for k, key in keys.items()]

    def list_access_keys(self, UserName: str) -> dict[str, Any]:
        """One page only, as IAM may return: callers must paginate."""
        metadata = self._key_metadata(UserName)
        return {"AccessKeyMetadata": metadata[:1], "IsTruncated": len(metadata) > 1}

    def delete_access_key(self, UserName: str, AccessKeyId: str) -> None:
        keys = self._user(UserName)["keys"]
        if AccessKeyId not in keys:
            raise self.exceptions.NoSuchEntityException()
        del keys[AccessKeyId]

    def delete_user(self, UserName: str) -> None:
        user = self._user(UserName)
        if user["keys"] or user["policies"]:
            raise _error("DeleteConflict")
        del self.users[UserName]

    def get_paginator(self, operation: str) -> Any:
        """Paginators returning one item per page, so callers that don't paginate fall short."""
        iam = self

        def pages(field: str, items: list[Any]) -> list[dict[str, Any]]:
            return [{field: [item]} for item in items] or [{field: []}]

        class _Paginator:
            def paginate(self, **kwargs: Any) -> list[dict[str, Any]]:
                if operation == "list_users":
                    return pages(
                        "Users",
                        [
                            {"UserName": name}
                            for name, user in iam.users.items()
                            if user["path"].startswith(kwargs["PathPrefix"])
                        ],
                    )
                user = iam._user(kwargs["UserName"])
                if operation == "list_access_keys":
                    return pages("AccessKeyMetadata", iam._key_metadata(kwargs["UserName"]))
                if operation == "list_user_tags":
                    return pages("Tags", [{"Key": k, "Value": v} for k, v in user["tags"].items()])
                assert operation == "list_user_policies"
                return pages("PolicyNames", list(user["policies"]))

        return _Paginator()

    def key_owner(self, key_id: str, secret: str) -> str | None:
        for name, user in self.users.items():
            key = user["keys"].get(key_id)
            if key is not None and key["secret"] == secret:
                return name
        return None


class FakeSts:
    """STS for keys of a `FakeIam`: assuming a role works with a live key once it has propagated
    (after `propagation` failed attempts)."""

    def __init__(self, iam: FakeIam, propagation: int = 0) -> None:
        self.iam = iam
        self.propagation = propagation
        self.used: list[str] = []
        self._sessions = itertools.count(1)

    def __call__(self, key: Any, region: str) -> Any:
        sts = self

        class _Client:
            def assume_role(self, **kwargs: Any) -> dict[str, Any]:
                sts.used.append(key.key_id)
                owner = sts.iam.key_owner(key.key_id, key.secret)
                if owner is None:
                    raise _error("InvalidClientTokenId")
                record = sts.iam.users[owner]["keys"][key.key_id]
                if record["checks"] < sts.propagation:
                    record["checks"] += 1
                    raise _error("InvalidClientTokenId")
                number = next(sts._sessions)
                return {
                    "Credentials": {
                        "AccessKeyId": f"ASIA{number:04d}",
                        "SecretAccessKey": "role-secret",
                        "SessionToken": f"token-{number}",
                        "Expiration": datetime(2026, 10, 14, 17, 0, tzinfo=UTC),
                    }
                }

        return _Client()
