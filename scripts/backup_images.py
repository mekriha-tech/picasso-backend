"""STEP 1 of the image-protection rollout (issue #108): copy every stored artwork image (full size,
preview and, where stored, the private original) to a PRIVATE location. Run this and check its report BEFORE scripts/reprocess_images.py.
Procedure: docs/STORAGE.md, "Image protection".

    # a private local folder (outside this repository)
    python scripts/backup_images.py --source cloudinary --to-dir ~/canvico-image-backup --dry-run
    python scripts/backup_images.py --source cloudinary --to-dir ~/canvico-image-backup

    # a private bucket that is NOT the public image bucket (credentials in BACKUP_S3_* variables)
    python scripts/backup_images.py --source cloudinary --to-s3 --dry-run
    python scripts/backup_images.py --source cloudinary --to-s3

What it does: reads the DATABASE_URL's artwork_images rows on --source, downloads each full-size and
preview object from its public URL, writes it to the backup under its own storage key, checks the
size, and writes _manifest.json (key, bytes, sha256). Prints counts and "VERIFIED: n of n".

Safety: it never deletes or changes anything in the source store or the database. Safe to
interrupt and re-run (it continues where it stopped). --dry-run downloads and writes nothing.
Only objects under this environment's prefix (ENVIRONMENT) are touched.

Private bucket variables (read here, never by the web app): BACKUP_S3_BUCKET,
BACKUP_S3_ACCESS_KEY_ID, BACKUP_S3_SECRET_ACCESS_KEY; optional BACKUP_S3_ENDPOINT_URL,
BACKUP_S3_REGION, BACKUP_S3_PREFIX (default "image-backup"). The bucket must not be the public
image bucket and must not be publicly served.

Restore: copy objects back from the backup under the same key (the local folder layout and the
bucket prefix mirror the storage keys), e.g. `aws s3 cp --recursive s3://<private>/image-backup/
s3://<public>/` or copy the files into the public bucket. The database rows are only changed by
reprocess_images.py, which records the old keys; see docs/STORAGE.md for the full restore.
"""
import argparse
import asyncio
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app.services.image_backup import (  # noqa: E402
    BackupRefused,
    BackupTarget,
    LocalDirTarget,
    S3BackupTarget,
    backup_images,
)

PROVIDER_CHOICES = ("cloudinary", "r2", "s3")


def check_private_bucket(bucket: str, public_buckets) -> None:
    if bucket in {b for b in public_buckets if b}:
        raise BackupRefused(
            f"Refusing: backup bucket {bucket!r} is the public image bucket. Use a separate, "
            "private bucket."
        )


def check_local_dir(path: Path) -> None:
    resolved = Path(path).expanduser().resolve()
    if resolved == REPO_ROOT or REPO_ROOT in resolved.parents:
        raise BackupRefused(
            f"Refusing: {resolved} is inside the repository. Images must never be committed; "
            "choose a folder outside it."
        )


def parse_args(argv):
    p = argparse.ArgumentParser(
        description="Back up every stored artwork image to a private location (read-only on the "
        "source; never deletes)."
    )
    p.add_argument("--source", required=True, choices=PROVIDER_CHOICES, help="provider the images are on now")
    where = p.add_mutually_exclusive_group(required=True)
    where.add_argument("--to-dir", type=Path, help="private local folder (outside the repository)")
    where.add_argument("--to-s3", action="store_true", help="private bucket from the BACKUP_S3_* variables")
    p.add_argument("--dry-run", action="store_true", help="report counts only; download and write nothing")
    return p.parse_args(argv)


def build_target(args, env, public_buckets) -> BackupTarget:
    if args.to_dir:
        check_local_dir(args.to_dir)
        return LocalDirTarget(Path(args.to_dir).expanduser())
    missing = [
        v for v in ("BACKUP_S3_BUCKET", "BACKUP_S3_ACCESS_KEY_ID", "BACKUP_S3_SECRET_ACCESS_KEY")
        if not env.get(v)
    ]
    if missing:
        raise BackupRefused("Set " + ", ".join(missing) + " to use --to-s3.")
    check_private_bucket(env["BACKUP_S3_BUCKET"], public_buckets)
    return S3BackupTarget(
        bucket=env["BACKUP_S3_BUCKET"], prefix=env.get("BACKUP_S3_PREFIX") or "image-backup",
        endpoint_url=env.get("BACKUP_S3_ENDPOINT_URL"), region=env.get("BACKUP_S3_REGION"),
        access_key_id=env["BACKUP_S3_ACCESS_KEY_ID"], secret_access_key=env["BACKUP_S3_SECRET_ACCESS_KEY"],
    )


async def run(db, *, source, target, dry_run, fetch=None) -> int:
    from app.services.image_migration import default_fetcher

    report = await backup_images(db, source, target, dry_run=dry_run, fetch=fetch or default_fetcher)
    print("\n".join(report.lines()))
    if dry_run:
        return 0
    return 0 if report.complete else 1


def main(argv=None) -> int:
    args = parse_args(argv)
    from app.core.config import settings
    from app.db.session import AsyncSessionLocal
    from app.services.storage import build_storage

    try:
        target = build_target(args, os.environ, {settings.R2_BUCKET, settings.S3_BUCKET})
    except BackupRefused as exc:
        print(str(exc), file=sys.stderr)
        return 2
    source = build_storage(args.source)
    if not source.configured:
        print(f"Source provider {args.source!r} is not configured in this environment.", file=sys.stderr)
        return 2
    print(f"ENVIRONMENT={settings.ENVIRONMENT!r} (only keys under this prefix are touched)")

    async def go() -> int:
        async with AsyncSessionLocal() as db:
            return await run(db, source=source, target=target, dry_run=args.dry_run)

    try:
        return asyncio.run(go())
    except BackupRefused as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
