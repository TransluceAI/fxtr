"""A stand-in for EC2's images and snapshots, eventual consistency included, for bakes, the
janitor's image cleanup and `destroy`."""

import itertools
import threading
from typing import Any

from botocore.exceptions import ClientError, ReadTimeoutError


def _error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, "Operation")


class _Waiter:
    def __init__(self, ec2: "FakeImages") -> None:
        self.ec2 = ec2

    def wait(self, ImageIds: list[str], **kwargs: Any) -> None:
        for image_id in ImageIds:
            self.ec2.images[image_id]["State"] = "available"


class FakeImages:
    """Images (each with one snapshot) and their tags.

    Eventual consistency, scripted: `unlisted` images and snapshots are missing from filtered
    listings and `unknown` images are unknown by ID, until removed from those sets. With
    `lose_reply`, CreateImage creates the image but its reply is lost. With `hold_tagging`,
    CreateTags blocks until `released` is set. With `acting_for`, writes are allowed only on
    resources tagged with that installation, as the janitor's IAM policy allows them."""

    def __init__(self, *, lose_reply: bool = False, acting_for: str | None = None) -> None:
        self.images: dict[str, dict[str, Any]] = {}
        self.snapshots: dict[str, dict[str, str]] = {}
        self.unlisted: set[str] = set()
        self.unknown: set[str] = set()
        self.lose_reply = lose_reply
        self.hold_tagging = False
        self.acting_for = acting_for
        self.denied: list[str] = []  # writes the IAM condition refused
        self.released = threading.Event()
        self.calls: list[str] = []
        self._ids = itertools.count(1)

    def add_image(self, tags: dict[str, str], state: str = "available") -> str:
        number = next(self._ids)
        image_id, snapshot = f"ami-{number}", f"snap-{number}"
        self.snapshots[snapshot] = dict(tags)
        self.images[image_id] = {
            "ImageId": image_id,
            "State": state,
            "Tags": [{"Key": k, "Value": v} for k, v in tags.items()],
            "BlockDeviceMappings": [{"Ebs": {"SnapshotId": snapshot}}],
        }
        return image_id

    def tags(self, resource: str) -> dict[str, str]:
        if resource in self.snapshots:
            return dict(self.snapshots[resource])
        return {t["Key"]: t["Value"] for t in self.images[resource]["Tags"]}

    def _set_tags(self, resource: str, tags: dict[str, str]) -> None:
        if resource in self.snapshots:
            self.snapshots[resource] = tags
        else:
            self.images[resource]["Tags"] = [{"Key": k, "Value": v} for k, v in tags.items()]

    @staticmethod
    def _matches(tags: dict[str, str], filters: list[dict[str, Any]]) -> bool:
        return all(
            tags.get(f["Name"][4:]) in f["Values"] for f in filters if f["Name"].startswith("tag:")
        )

    # used by bakes
    def describe_instance_types(self, **kwargs: Any) -> dict[str, Any]:
        return {"InstanceTypes": [{"ProcessorInfo": {"SupportedArchitectures": ["x86_64"]}}]}

    def get_parameter(self, **kwargs: Any) -> dict[str, Any]:
        return {"Parameter": {"Value": "ami-canonical"}}

    def create_image(self, **kwargs: Any) -> dict[str, Any]:
        (spec, _) = kwargs["TagSpecifications"]
        image_id = self.add_image({t["Key"]: t["Value"] for t in spec["Tags"]}, state="pending")
        self.images[image_id]["Name"] = kwargs["Name"]
        if self.lose_reply:
            raise ReadTimeoutError(endpoint_url="https://ec2.us-west-2.amazonaws.com")
        return {"ImageId": image_id}

    def get_waiter(self, name: str) -> _Waiter:
        return _Waiter(self)

    def _authorize(self, resource: str) -> None:
        """The janitor's IAM condition: the resource must carry its installation's tag."""
        if self.acting_for is None or resource not in {*self.images, *self.snapshots}:
            return
        if self.tags(resource).get("behaviors:installation") != self.acting_for:
            self.denied.append(resource)
            raise _error("UnauthorizedOperation")

    # read
    def describe_images(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append("describe_images")
        if "ImageIds" in kwargs:
            missing = [i for i in kwargs["ImageIds"] if i not in self.images or i in self.unknown]
            if missing:
                raise _error("InvalidAMIID.NotFound")
            return {"Images": [self.images[i] for i in kwargs["ImageIds"]]}
        filters = kwargs.get("Filters", [])
        return {
            "Images": [
                image
                for image_id, image in self.images.items()
                if image_id not in self.unlisted and self._matches(self.tags(image_id), filters)
            ]
        }

    def describe_snapshots(self, **kwargs: Any) -> dict[str, Any]:
        def described(snapshot: str) -> dict[str, Any]:
            tags = self.snapshots[snapshot]
            return {
                "SnapshotId": snapshot,
                "Tags": [{"Key": k, "Value": v} for k, v in tags.items()],
            }

        if "SnapshotIds" in kwargs:
            if any(s not in self.snapshots for s in kwargs["SnapshotIds"]):
                raise _error("InvalidSnapshot.NotFound")
            return {"Snapshots": [described(s) for s in kwargs["SnapshotIds"]]}
        filters = kwargs.get("Filters", [])
        return {
            "Snapshots": [
                described(snapshot)
                for snapshot, tags in self.snapshots.items()
                if snapshot not in self.unlisted and self._matches(tags, filters)
            ]
        }

    def get_paginator(self, operation: str) -> Any:
        fake = self

        class _Paginator:
            def paginate(self, **kwargs: Any) -> list[dict[str, Any]]:
                return [getattr(fake, operation)(**kwargs)]

        return _Paginator()

    # write
    def create_tags(self, Resources: list[str], Tags: list[dict[str, str]]) -> None:
        if self.hold_tagging:
            self.released.wait(timeout=10)
        for resource in Resources:
            if resource in self.images or resource in self.snapshots:
                self._set_tags(resource, self.tags(resource) | {t["Key"]: t["Value"] for t in Tags})

    def delete_tags(self, Resources: list[str], Tags: list[dict[str, str]]) -> None:
        doomed = {t["Key"] for t in Tags}
        for resource in Resources:
            if resource not in self.images and resource not in self.snapshots:
                raise _error("InvalidAMIID.NotFound")
            self._authorize(resource)
            self._set_tags(
                resource, {k: v for k, v in self.tags(resource).items() if k not in doomed}
            )

    def deregister_image(self, ImageId: str) -> None:
        self.calls.append(f"deregister {ImageId}")
        if ImageId not in self.images:
            raise _error("InvalidAMIID.NotFound")
        self._authorize(ImageId)
        del self.images[ImageId]

    def delete_snapshot(self, SnapshotId: str) -> None:
        self.calls.append(f"delete {SnapshotId}")
        if any(SnapshotId == i.replace("ami-", "snap-") for i in self.images):
            raise _error("InvalidSnapshot.InUse")
        if SnapshotId not in self.snapshots:
            raise _error("InvalidSnapshot.NotFound")
        self._authorize(SnapshotId)
        del self.snapshots[SnapshotId]
