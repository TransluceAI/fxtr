"""The janitor's Lambda package: the janitor module alone, zipped reproducibly, keyed by content.

Identical code yields identical bytes (fixed timestamps and permissions), so the key
`janitor/<sha256>.zip` changes exactly when the code does. CloudFormation updates the function
only when the key changes; it doesn't notice an object overwritten under the same key.
"""

import hashlib
import io
import zipfile
from dataclasses import dataclass
from pathlib import Path

_SOURCE = Path(__file__).with_name("janitor.py")
_ZIP_TIMESTAMP = (1980, 1, 1, 0, 0, 0)


@dataclass(frozen=True)
class JanitorPackage:
    data: bytes
    sha256: str

    @property
    def key(self) -> str:
        return f"janitor/{self.sha256}.zip"


def janitor_package() -> JanitorPackage:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        entry = zipfile.ZipInfo("janitor.py", date_time=_ZIP_TIMESTAMP)
        entry.external_attr = 0o644 << 16
        entry.compress_type = zipfile.ZIP_DEFLATED
        archive.writestr(entry, _SOURCE.read_bytes())
    data = buffer.getvalue()
    return JanitorPackage(data=data, sha256=hashlib.sha256(data).hexdigest())
