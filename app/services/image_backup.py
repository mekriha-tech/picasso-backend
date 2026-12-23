"""Private backup of every stored artwork image (issue #108, step 1). See docs/STORAGE.md.
Includes the private originals of artwork images (issue #120), read through the storage layer
from whichever provider holds them. Originals of undecided applications are not included.

This runs BEFORE any image is re-processed, so the original (2400px, unmarked) objects can always
be restored.

Safety properties:
- The source is only read (over its public URL, like the provider migration). Nothing in this
  module can delete or overwrite a source object, and the backup targets have no delete at all.
- The target is private: a local directory outside the repository, or a bucket that is not the
  public image bucket and has no public URL. Objects are written without any ACL.
- Each object is verified by size after it is written. Re-running continues where it stopped: an
  object already present with the right size is left alone, a missing or wrong-size one is
  (re)written.
- Rows with no storage_provider (external URLs) and objects that are not this environment's own
  are skipped and counted, exactly as in the provider migration.
- `_manifest.json` (key, bytes, sha256 of every backed-up object) is written next to the objects.
"""
import asyncio
import hashlib
import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Protocol

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.artwork_image import ArtworkImage
from app.services.image_migration import Fetched, Fetcher, _object_refs, default_fetcher
from app.services import originals
from app.services.storage import ImageStorage, storage_for_provider

logger = logging.getLogger(__name__)

MANIFEST_NAME = "_manifest.json"


class BackupRefused(Exception):
    pass


class BackupTarget(Protocol):
    location: str

    def size(self, key: str) -> int | None:
        """Size in bytes of the backed-up object, or None if it is not there."""

    def put(self, key: str, data: bytes, content_type: str) -> None: ...

    # Optional: `digest(key) -> str | None` returns the sha256 hex of the stored object. When a
    # target has it, verify_backed_up compares content as well as size.


def _safe_key(key: str) -> PurePosixPath:
    p = PurePosixPath(key)
    if p.is_absolute() or ".." in p.parts or not p.parts:
        raise BackupRefused(f"Refusing unsafe key: {key!r}")
    return p


class LocalDirTarget:
    """A directory on this machine. Writes are atomic (temp file then rename). No delete."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.location = str(self.root)

    def _path(self, key: str) -> Path:
        return self.root.joinpath(*_safe_key(key).parts)

    def size(self, key: str) -> int | None:
        path = self._path(key)
        return path.stat().st_size if path.is_file() else None

    def put(self, key: str, data: bytes, content_type: str) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".part")
        tmp.write_bytes(data)
        os.replace(tmp, path)

    def digest(self, key: str) -> str | None:
        path = self._path(key)
        return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


class S3BackupTarget:
    """A PRIVATE S3-compatible bucket (R2, S3, ...). Objects go under `<prefix>/<key>` with no
    ACL and no public URL. Deliberately has no delete method."""

    def __init__(self, *, bucket: str, prefix: str = "image-backup", endpoint_url: str | None = None,
                 region: str | None = None, access_key_id: str | None = None,
                 secret_access_key: str | None = None, client=None):
        self.bucket, self.prefix = bucket, prefix.strip("/")
        self.location = f"s3://{bucket}/{self.prefix}/"
        if client is None:
            import boto3
            from botocore.config import Config

            client = boto3.client(
                "s3", endpoint_url=endpoint_url or None, aws_access_key_id=access_key_id,
                aws_secret_access_key=secret_access_key, region_name=region or None,
                config=Config(
                    signature_version="s3v4", retries={"max_attempts": 3, "mode": "standard"},
                    connect_timeout=5, read_timeout=60,
                    request_checksum_calculation="when_required",
                    response_checksum_validation="when_required",
                ),
            )
        self._client = client

    def _key(self, key: str) -> str:
        return f"{self.prefix}/{_safe_key(key).as_posix()}"

    def size(self, key: str) -> int | None:
        from botocore.exceptions import ClientError

        try:
            return int(self._client.head_object(Bucket=self.bucket, Key=self._key(key))["ContentLength"])
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                return None
            raise

    def put(self, key: str, data: bytes, content_type: str) -> None:
        self._client.put_object(
            Bucket=self.bucket, Key=self._key(key), Body=data, ContentType=content_type
        )

    def digest(self, key: str) -> str | None:
        from botocore.exceptions import ClientError

        try:
            body = self._client.get_object(Bucket=self.bucket, Key=self._key(key))["Body"].read()
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                return None
            raise
        return hashlib.sha256(body).hexdigest()


def verify_backed_up(target: BackupTarget, key: str, data: bytes) -> bool:
    """True when the backup holds `key` with exactly the size of `data` and, when the target can
    read it back (`digest`), exactly its sha256 too."""
    if target.size(key) != len(data):
        return False
    digest = getattr(target, "digest", None)
    return digest is None or digest(key) == hashlib.sha256(data).hexdigest()


@dataclass
class BackupReport:
    dry_run: bool = False
    location: str = ""
    images_scanned: int = 0
    objects_expected: int = 0
    objects_copied: int = 0
    already_present: int = 0
    bytes_total: int = 0  # bytes of every object that is (or would be) in the backup
    skipped_external: int = 0
    skipped_not_owned: int = 0
    errors: list[str] = field(default_factory=list)
    manifest: list[dict] = field(default_factory=list)

    def lines(self) -> list[str]:
        tag = "DRY RUN - nothing was downloaded or written. " if self.dry_run else ""
        out = [
            f"{tag}backup target:                     {self.location}",
            f"images on this provider:              {self.images_scanned}",
            f"objects to back up (incl. originals): {self.objects_expected}",
            f"objects copied now:                   {self.objects_copied}",
            f"already in the backup (size/hash ok): {self.already_present}",
            f"bytes in the backup:                  {self.bytes_total}",
            f"skipped (external URL, no provider):  {self.skipped_external}",
            f"skipped (not owned by this env):      {self.skipped_not_owned}",
            f"errors:                               {len(self.errors)}",
        ]
        out += [f"  ! {e}" for e in self.errors]
        if not self.dry_run:
            done = self.objects_copied + self.already_present
            if self.objects_expected == 0:
                out.append(
                    "NOTHING TO BACK UP: no stored images matched. Check --source (the provider "
                    "the images are on now) and ENVIRONMENT."
                )
            else:
                out.append(
                    f"VERIFIED: {done} of {self.objects_expected} objects are in the backup."
                    if not self.errors and done == self.objects_expected
                    else "NOT COMPLETE: fix the errors above and run the same command again."
                )
        return out

    @property
    def complete(self) -> bool:
        return (
            not self.dry_run and not self.errors and self.objects_expected > 0
            and self.objects_copied + self.already_present == self.objects_expected
        )


async def backup_images(
    db: AsyncSession,
    source: ImageStorage,
    target: BackupTarget,
    *,
    dry_run: bool = False,
    fetch: Fetcher = default_fetcher,
    resolve_storage=storage_for_provider,
) -> BackupReport:
    if not source.configured:
        raise BackupRefused("The source storage provider is not configured.")
    report = BackupReport(dry_run=dry_run, location=target.location)
    report.skipped_external = (
        await db.execute(
            select(func.count()).select_from(ArtworkImage).where(ArtworkImage.storage_provider.is_(None))
        )
    ).scalar_one()
    ids = (
        await db.execute(
            select(ArtworkImage.id)
            .where(ArtworkImage.storage_provider == source.provider)
            .order_by(ArtworkImage.id)
        )
    ).scalars().all()
    report.images_scanned = len(ids)

    for image_id in ids:
        image = await db.get(ArtworkImage, image_id)
        refs = _object_refs(image)
        private = image and image.original_storage_key
        provider = image.original_storage_provider
        await db.rollback()  # read-only loop: release the transaction between rows
        if not refs or not all(source.owns(key, url) for key, url in refs):
            report.skipped_not_owned += 1
            continue
        if private:
            refs.append((private, None))
        report.objects_expected += len(refs)
        if dry_run:
            continue
        for key, url in refs:
            try:
                if url is None:  # the private original: no public URL to fetch
                    owner = source if source.provider == provider else resolve_storage(provider)
                    data = await asyncio.to_thread(lambda: b"".join(owner.open_private(key)))
                    fetched = Fetched(data, originals.content_type_for_key(key))
                else:
                    fetched = await asyncio.to_thread(fetch, url)
                data = fetched.data
                if verify_backed_up(target, key, data):
                    report.already_present += 1
                else:
                    await asyncio.to_thread(target.put, key, data, fetched.content_type or "image/webp")
                    if not verify_backed_up(target, key, data):
                        raise BackupRefused("size check after writing failed")
                    report.objects_copied += 1
                report.bytes_total += len(data)
                report.manifest.append(
                    {"image_id": str(image_id), "key": key, "bytes": len(data),
                     "sha256": hashlib.sha256(data).hexdigest()}
                )
            except Exception as exc:
                report.errors.append(f"image {image_id}: {key} ({type(exc).__name__}: {exc})")

    if not dry_run and report.manifest:
        body = json.dumps({"objects": sorted(report.manifest, key=lambda o: o["key"])}, indent=1)
        await asyncio.to_thread(target.put, MANIFEST_NAME, body.encode(), "application/json")
    return report
