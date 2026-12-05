"""Image records, from the library's side: the async face of the record store and cleanup pass
that the janitor module defines (it documents the states and the rules), so bakes, readers and
`destroy` follow exactly what the janitor does.

S3 reads and listings are strongly consistent, unlike EC2's, so a writer whose reply was lost
learns what happened by reading the record again. Readers look images up through records, never
through tags.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from behaviors.rollouts.agents.ec2 import aws, deploy, janitor, names
from behaviors.rollouts.agents.ec2.janitor import ImageCleanup, PassResult
from behaviors.rollouts.agents.ec2.lease import LeaseError, StackInfo

if TYPE_CHECKING:
    from mypy_boto3_ec2 import EC2Client
    from mypy_boto3_s3 import S3Client


def image_cleanup(stack: StackInfo) -> ImageCleanup:
    return deploy.image_cleanup(stack.records_bucket, stack.installation_id)


@dataclass(frozen=True)
class PublishedImage:
    bake_id: str
    image_id: str
    architecture: str
    inputs: str
    published_at: str
    features: frozenset[str] = frozenset()


class ImageRecords:
    """One installation's image records."""

    def __init__(self, s3: "S3Client", cleanup: ImageCleanup) -> None:
        self._s3 = s3
        self.cleanup = cleanup

    async def create(
        self,
        bake_id: str,
        *,
        architecture: str,
        inputs: str,
        expires_at: datetime,
        features: frozenset[str] = frozenset(),
    ) -> None:
        """Write a bake's draft record; only for a bake ID nobody has used. A lost reply is
        resolved by reading the record back: it is this write's only if it holds this record."""
        record = {
            "bake_id": bake_id,
            "state": names.IMAGE_DRAFT,
            "installation": self.cleanup.installation,
            "architecture": architecture,
            "inputs": inputs,
            "features": sorted(features),
            "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "expires_at": expires_at.isoformat(timespec="seconds"),
            "image_ids": [],
            "snapshot_ids": [],
        }
        key = self.cleanup.key(bake_id)
        if not await aws.call_settled(janitor.create_record, self._s3, self.cleanup, key, record):
            raise LeaseError(f"image record {key} already exists: bake id {bake_id} was used")

    async def change(
        self, bake_id: str, sources: set[str], changes: dict[str, Any]
    ) -> dict[str, Any] | None:
        """See `janitor.change_record`."""
        return await aws.call_settled(
            janitor.change_record,
            self._s3,
            self.cleanup,
            self.cleanup.key(bake_id),
            sources,
            changes,
        )

    async def reclaim(self, bake_id: str) -> dict[str, Any] | None:
        """Decide, irreversibly, to reclaim a draft; None if publication won."""
        return await aws.call(
            janitor.reclaim,
            self._s3,
            self.cleanup,
            self.cleanup.key(bake_id),
            names.IMAGE_DRAFT,
            datetime.now(UTC),
        )

    async def cleanup_pass(self, ec2: "EC2Client", bake_id: str) -> PassResult:
        return await aws.call(
            janitor.cleanup_pass,
            ec2,
            self._s3,
            self.cleanup,
            self.cleanup.key(bake_id),
            datetime.now(UTC),
        )

    async def published(self) -> list[PublishedImage]:
        """Every published image, newest first."""
        keys = await aws.call(janitor.record_keys, self._s3, self.cleanup)
        images: list[PublishedImage] = []
        for key in keys:
            record = await aws.call(janitor.read_record, self._s3, self.cleanup, key)
            if record is None or record.data.get("state") != names.IMAGE_PUBLISHED:
                continue
            data = record.data
            images.append(
                PublishedImage(
                    bake_id=data["bake_id"],
                    image_id=data["image_ids"][0],
                    architecture=data["architecture"],
                    inputs=data["inputs"],
                    published_at=data.get("published_at", ""),
                    features=frozenset(str(f) for f in data.get("features", [])),
                )
            )
        return sorted(images, key=lambda image: image.published_at, reverse=True)
