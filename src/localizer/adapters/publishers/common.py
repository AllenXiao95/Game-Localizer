from __future__ import annotations

from hashlib import sha256
import mimetypes
from pathlib import Path
from typing import Mapping, Optional, Protocol, Tuple

from localizer.application.artifact import ReleaseBundle
from localizer.ports.publisher import PublishedObject, PublishReceipt


def verified_payloads(
    bundle: ReleaseBundle, *, include_internal_manifest: bool = False
) -> Tuple[Tuple[str, bytes, str], ...]:
    """Return the public release payloads.

    Legacy-compatible projects publish the archive plus ``metadata.json``.  The
    richer internal manifest remains local unless explicitly requested.  Generic
    projects without a public descriptor retain the previous archive + manifest
    behaviour.
    """
    bundle.verify()
    payloads = []
    paths = [bundle.artifact]
    if bundle.public_metadata is not None:
        paths.append(bundle.public_metadata)
    if bundle.public_metadata is None or include_internal_manifest:
        paths.append(bundle.manifest)
    for path in paths:
        content = Path(path).read_bytes()
        payloads.append((Path(path).name, content, sha256(content).hexdigest()))
    return tuple(payloads)


class _ObjectClient(Protocol):
    def head_object(self, bucket: str, key: str) -> Optional[Mapping[str, str]]:
        ...

    def put_object(
        self, bucket: str, key: str, content: bytes,
        metadata: Mapping[str, str], content_type: str,
    ) -> str:
        """Return the uploaded object locator."""

    def get_object(self, bucket: str, key: str) -> bytes:
        ...


def _publish_objects(
    bundle: ReleaseBundle, client: _ObjectClient, bucket: str, prefix: str,
    versioned_prefix: bool, *, target: str, service: str,
) -> PublishReceipt:
    """Never overwrite an object, and verify its bytes even on an idempotent skip."""
    if versioned_prefix:
        if not bundle.release_slug:
            raise ValueError(f"versioned {service} prefix requires release identity")
        prefix = "/".join(part for part in (prefix, bundle.release_slug) if part)

    objects = []
    for name, content, digest in verified_payloads(bundle):
        key = f"{prefix}/{name}" if prefix else name
        metadata = client.head_object(bucket, key)
        if metadata is None:
            content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
            locator = client.put_object(bucket, key, content, {"sha256": digest}, content_type)
        else:
            # Legacy v6 objects lack digest metadata. Check bytes before accepting a skip.
            existing = metadata.get("sha256") or sha256(client.get_object(bucket, key)).hexdigest()
            if existing != digest:
                raise FileExistsError(f"{service} object exists with a different digest: {bucket}/{key}")
            locator = f"{service.lower()}://{bucket}/{key}"
        if sha256(client.get_object(bucket, key)).hexdigest() != digest:
            raise IOError(f"{service} upload verification failed: {bucket}/{key}")
        objects.append(PublishedObject(name, locator, digest, len(content), metadata is not None))
    return PublishReceipt(target, tuple(objects))
