"""A stand-in S3 bucket with S3's conditional-write semantics, for image records."""

import hashlib
import io
import itertools
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

from botocore.exceptions import ClientError, ReadTimeoutError


def _error(code: str, operation: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, operation)


class FakeS3:
    """One bucket's objects with ETags and modification times. `before_put(key, body)` runs
    before each write is applied, to interleave a competing writer; `lose_put_reply` makes the
    next write succeed but raise as if its reply was lost; `refuse_own_retry` makes the next
    write succeed and then answer `PreconditionFailed`, as botocore does when it retries a write
    whose first attempt landed and its own record refuses the retry; `put_errors` are raised by
    the next writes without applying them. Listings come a page (`page_size` keys) at a time,
    lazily, as real paginators fetch them; `fail_listing[prefix] = n` fails the n-th page (from
    0) of listings under `prefix`. `on_call(operation, key_or_prefix)` runs at the start of
    every call, to charge time to S3 work."""

    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, str, datetime]] = {}
        self.before_put: Callable[[str, bytes], None] | None = None
        self.lose_put_reply = False
        self.refuse_own_retry = False
        self.put_errors: list[Exception] = []
        self.page_size = 1000
        self.fail_listing: dict[str, int] = {}
        self.on_call: Callable[[str, str], None] | None = None
        self._versions = itertools.count(1)

    def _call(self, operation: str, target: str = "") -> None:
        if self.on_call is not None:
            self.on_call(operation, target)

    def put_object(self, Bucket: str, Key: str, Body: bytes, **kwargs: Any) -> dict[str, str]:
        self._call("PutObject", Key)
        if self.before_put is not None:
            self.before_put(Key, Body)
        if self.put_errors:
            raise self.put_errors.pop(0)
        current = self.objects.get(Key)
        if kwargs.get("IfNoneMatch") == "*" and current is not None:
            raise _error("PreconditionFailed", "PutObject")
        if "IfMatch" in kwargs and (current is None or current[1] != kwargs["IfMatch"]):
            raise _error("PreconditionFailed", "PutObject")
        etag = f'"{hashlib.md5(Body + str(next(self._versions)).encode()).hexdigest()}"'
        self.objects[Key] = (Body, etag, datetime.now(UTC))
        if self.lose_put_reply:
            self.lose_put_reply = False
            raise ReadTimeoutError(endpoint_url="https://s3.us-west-2.amazonaws.com")
        if self.refuse_own_retry:
            self.refuse_own_retry = False
            raise _error("PreconditionFailed", "PutObject")
        return {"ETag": etag}

    def get_object(self, Bucket: str, Key: str, **kwargs: Any) -> dict[str, Any]:
        self._call("GetObject", Key)
        if Key not in self.objects:
            raise _error("NoSuchKey", "GetObject")
        body, etag, modified = self.objects[Key]
        if "IfMatch" in kwargs and kwargs["IfMatch"] != etag:
            raise _error("PreconditionFailed", "GetObject")
        return {"Body": io.BytesIO(body), "ETag": etag, "LastModified": modified}

    def delete_object(self, Bucket: str, Key: str, **kwargs: Any) -> None:
        self._call("DeleteObject", Key)
        if "IfMatch" in kwargs:
            current = self.objects.get(Key)
            if current is None:
                raise _error("NoSuchKey", "DeleteObject")
            if current[1] != kwargs["IfMatch"]:
                raise _error("PreconditionFailed", "DeleteObject")
        self.objects.pop(Key, None)

    def list_objects_v2(self, Bucket: str, Prefix: str = "", **kwargs: Any) -> dict[str, Any]:
        return {
            "Contents": [
                {"Key": key, "LastModified": self.objects[key][2]}
                for key in sorted(self.objects)
                if key.startswith(Prefix)
            ]
        }

    def get_paginator(self, operation: str) -> Any:
        assert operation == "list_objects_v2"
        s3 = self

        class _Paginator:
            def paginate(self, Bucket: str, Prefix: str = "", **kwargs: Any) -> Iterator[Any]:
                index = 0
                start = 0
                while True:
                    s3._call("ListObjectsV2", Prefix)
                    if s3.fail_listing.get(Prefix) == index:
                        raise _error("InternalError", "ListObjectsV2")
                    keys = sorted(k for k in s3.objects if k.startswith(Prefix))
                    page = keys[start : start + s3.page_size]
                    yield {
                        "Contents": [
                            {"Key": key, "LastModified": s3.objects[key][2]}
                            for key in page
                            if key in s3.objects
                        ]
                    }
                    start += s3.page_size
                    index += 1
                    if start >= len(keys):
                        return

        return _Paginator()
