"""STEP 4 of the image-protection rollout (issue #108): re-process the artwork images that exist
today into the protected form (1600px cap, watermark, copyright tag).

THIS HAS NOT BEEN RUN AGAINST PRODUCTION AND MUST NOT BE until the owner says so, and only AFTER
scripts/backup_images.py finished and its "VERIFIED: n of n" line was checked. Procedure and
restore: docs/STORAGE.md, "Image protection".

DRY RUN BY DEFAULT. Without --confirm it downloads and processes images in memory to report
counts and a sample of 3 before/after file sizes, and writes, changes and deletes nothing.

    python scripts/reprocess_images.py --source cloudinary --backup-dir ~/canvico-image-backup
    ALLOW_REPROCESS=1 python scripts/reprocess_images.py --source cloudinary --backup-dir ... --confirm
    ALLOW_REPROCESS=1 python scripts/reprocess_images.py --source cloudinary --backup-dir ... --confirm --delete-old

FINGERPRINT-ONLY (issue #111): add --fingerprint-only to only record the perceptual hash of each
stored image in image_fingerprints. No stored file and no image row is changed, but everything
else is the same: backup first, dry run by default, --confirm and ALLOW_REPROCESS=1. NOT TO BE RUN
AGAINST PRODUCTION OR REAL STORAGE until the owner says so. Normal re-processing also adds the
invisible mark and records mark id and hash.

--confirm needs ALLOW_REPROCESS=1 in the environment (a second, deliberate step). Each image is
only changed if its full and preview objects are in the backup with the exact same size; otherwise
it is reported as BLOCKED and left alone. New objects are written under new random keys and the
row (url, preview_url, keys, width/height, protected_at) is updated afterwards; old objects are
kept unless --delete-old is also given. Resumable: finished rows are skipped on re-run. Every
change is appended to --log (JSON lines: old and new keys and URLs).

Backup location: --backup-dir (the folder used by backup_images.py --to-dir) or --backup-s3 (the
BACKUP_S3_* variables, same as backup_images.py --to-s3).
"""
import argparse
import asyncio
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app.services.image_backup import BackupRefused  # noqa: E402
from app.services.image_reprocess import (  # noqa: E402
    ReprocessRefused,
    backfill_fingerprints,
    reprocess_images,
)

PROVIDER_CHOICES = ("cloudinary", "r2", "s3")


def parse_args(argv):
    p = argparse.ArgumentParser(
        description="Re-process existing artwork images (watermark, 1600px). DRY RUN unless "
        "--confirm. Not to be run in production until the owner says so."
    )
    p.add_argument("--source", required=True, choices=PROVIDER_CHOICES, help="provider the images are on")
    where = p.add_mutually_exclusive_group(required=True)
    where.add_argument("--backup-dir", type=Path, help="folder holding the verified backup")
    where.add_argument("--backup-s3", action="store_true", help="backup bucket from BACKUP_S3_* variables")
    p.add_argument("--confirm", action="store_true", help="actually apply (also needs ALLOW_REPROCESS=1)")
    p.add_argument("--delete-old", action="store_true", help="also delete the old public objects (needs --confirm)")
    p.add_argument("--limit", type=int, default=None, help="process at most N images this run")
    p.add_argument("--fingerprint-only", action="store_true",
                   help="only record perceptual hashes; changes no stored file (same guards)")
    p.add_argument("--log", type=Path, default=Path("reprocess-log.jsonl"), help="JSON-lines log of changes")
    args = p.parse_args(argv)
    if args.delete_old and not args.confirm:
        p.error("--delete-old only works together with --confirm")
    if args.delete_old and args.fingerprint_only:
        p.error("--delete-old does not apply to --fingerprint-only (no file is replaced)")
    if args.limit is not None and args.limit < 1:
        p.error("--limit must be at least 1")
    return args


def check_guard(args, env) -> None:
    if args.confirm and env.get("ALLOW_REPROCESS") != "1":
        raise ReprocessRefused(
            "Refusing to apply: set ALLOW_REPROCESS=1 to confirm you are pointed at the intended "
            "database and storage and that the backup finished and was verified."
        )


def main(argv=None) -> int:
    args = parse_args(argv)
    try:
        check_guard(args, os.environ)
    except ReprocessRefused as exc:
        print(str(exc), file=sys.stderr)
        return 2

    from app.core.config import settings
    from app.db.session import AsyncSessionLocal
    from app.services.storage import build_storage
    from backup_images import build_target  # same folder: python puts it on sys.path

    try:
        bargs = argparse.Namespace(to_dir=args.backup_dir, to_s3=args.backup_s3)
        backup = build_target(bargs, os.environ, {settings.R2_BUCKET, settings.S3_BUCKET})
    except BackupRefused as exc:
        print(str(exc), file=sys.stderr)
        return 2
    storage = build_storage(args.source)
    if not storage.configured:
        print(f"Source provider {args.source!r} is not configured in this environment.", file=sys.stderr)
        return 2
    print(f"ENVIRONMENT={settings.ENVIRONMENT!r} (only keys under this prefix are touched)")
    print("APPLYING CHANGES" if args.confirm else "DRY RUN (no changes)")

    async def go() -> int:
        async with AsyncSessionLocal() as db:
            if args.fingerprint_only:
                report = await backfill_fingerprints(
                    db, storage, backup, confirm=args.confirm, limit=args.limit
                )
                print("\n".join(report.lines()))
                return 1 if report.errors else 0
            report = await reprocess_images(
                db, storage, backup, confirm=args.confirm, delete_old=args.delete_old,
                limit=args.limit, log_path=args.log if args.confirm else None,
            )
        print("\n".join(report.lines()))
        return 1 if report.errors else 0

    try:
        return asyncio.run(go())
    except (ReprocessRefused, BackupRefused) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
