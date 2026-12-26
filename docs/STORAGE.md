# Image storage and moving between providers

Artwork images live in an external object store behind one small interface
(`app/services/storage.py`). Three providers are implemented:

| Provider | `STORAGE_BACKEND` | Implementation |
| --- | --- | --- |
| Cloudinary | `cloudinary` | official `cloudinary` SDK |
| Cloudflare R2 | `r2` | boto3 S3 client, account endpoint, region `auto` |
| Any S3-compatible store (AWS S3, MinIO, ...) | `s3` | boto3 S3 client, optional endpoint/region |

## Configuration

| Variable | Meaning |
| --- | --- |
| `STORAGE_BACKEND` | `cloudinary`, `r2` or `s3`: where NEW uploads go. Unset = whichever provider is fully configured (if several are, `r2`, then `cloudinary`, then `s3`, with a warning in the log; set it explicitly). Any other value stops the app at startup. |
| `CLOUDINARY_CLOUD_NAME`, `CLOUDINARY_API_KEY`, `CLOUDINARY_API_SECRET` | All three required for Cloudinary. |
| `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET`, `R2_PUBLIC_BASE_URL` | All five required for R2. |
| `S3_BUCKET`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, `S3_PUBLIC_BASE_URL` | Required for generic S3. |
| `S3_ENDPOINT_URL`, `S3_REGION` | Optional for generic S3 (endpoint for non-AWS stores, region for AWS). |
| `ORIGINALS_STORAGE` | `r2`, `s3` or `cloudinary`: where new private originals go, independent of `STORAGE_BACKEND`. Unset = with the display images. See "Private originals". |
| `R2_PRIVATE_BUCKET`, `S3_PRIVATE_BUCKET` | Private bucket for originals on R2 / S3. |
| `ENVIRONMENT` | Becomes the key/folder prefix (`staging/...`, `production/...`). |

With nothing configured the app boots normally and every upload answers `503`
`Image storage is not configured.` If `STORAGE_BACKEND` names a provider whose variables are
incomplete, that is the same 503 (it does not fall back to another provider).

## How an image is stored

- Uploads go through our own validation and processing first (`image_processing.py`: decode,
  strip EXIF/GPS, cap at 1600px, watermark, re-encode WebP, add the copyright tag; see "Image
  protection" below). Only the processed bytes are ever publicly stored; the uploaded file is kept
  separately and privately (next section).
- Two assets per image, uploaded as separate objects: the full size (`url`, `storage_key`) and the
  800px preview (`preview_url`, `preview_storage_key`). **Why two assets and not one asset plus a
  Cloudinary derivation:** the preview already exists after processing and the schema already
  has a column pair for it; two plain objects behave identically on Cloudinary, R2 and S3, so the
  migration is a straight copy and no provider-specific URL transformation (which would not exist
  on R2/S3, would have to be rebuilt on a move, and consumes Cloudinary transformation credits)
  leaks into the data. The price is a second stored object per image.
- Keys are `<environment>/artworks/<random>.webp` on every provider. On Cloudinary the public_id
  is the key without `.webp` (so the folder and environment prefix are kept) and the delivery URL
  is `https://res.cloudinary.com/<cloud>/image/upload/<key>`. URLs are built from provider + key
  when the image is written and stored on the row; nothing builds URLs at read time.
- Each `artwork_images` row records its own `storage_provider` (`r2`, `cloudinary`, `s3`, or
  NULL for external URLs such as the seeded Wikimedia images). Deleting an image uses the row's
  provider, so images uploaded before a switch of `STORAGE_BACKEND` still delete correctly, as
  long as that provider's variables are still set. If they are not, the delete answers 503 and the
  row is kept. External URLs and other environments' objects are never deleted.

## Private originals (issue #120)

Every new artwork image and application photo (admin, studio, bulk) also keeps the uploaded file,
so the admin can see the original, the 1600px copy and the preview. Artist avatars do not.

- **Key:** `<environment>/originals/<32 random hex>.<jpg|png|webp>`, unrelated to the public
  keys. No URL is stored on the row, only provider, key, pixel size and byte size.
- **Where:** `ORIGINALS_STORAGE`, which only decides where originals go; display images never
  move because of it. Unset: the same provider as the display images (today Cloudinary).
  The chosen setup (issue #121) is originals on **private Cloudflare R2**, display copies on
  Cloudinary.
- **R2 / S3:** a **private bucket** (`R2_PRIVATE_BUCKET` / `S3_PRIVATE_BUCKET`): no custom
  domain, no `r2.dev`, no public-read policy. Needs only the account keys and that bucket; no
  public bucket or base URL. A "private key" inside a public bucket would not be private, so
  naming the public bucket is refused.
- **Cloudinary:** a `raw` asset with delivery type `authenticated` (no transformations, no
  megapixel limit, delivered only with a signature made from the API secret).
- **No fallback.** If the original cannot be stored where configured (variables missing, storage
  unreachable), the whole upload fails and nothing is saved anywhere. The admin panel says which
  variables are needed; the API answers 503 or 502.
- **Each row records its provider** (`original_storage_provider`). Downloads, deletes and the
  backup use it, so changing the setting orphans nothing: originals already on Cloudinary stay
  there and keep working while the Cloudinary variables are set, and R2 originals keep working
  while the R2 variables are set, even with `ORIGINALS_STORAGE` unset again. Existing originals
  are not moved.
- **Size limit and compression (issue #123).** Cloudinary Free accepts at most **10 MB per file**
  (images and raw; https://cloudinary.com/pricing/compare-plans), while the app accepts 15 MB. An
  original over 10 MB is therefore **re-encoded before it is stored**. Such an original is **not
  byte for byte, and the uploaded file is not kept anywhere**.
  - The limit belongs to the provider that stores the original
    (`CloudinaryStorage.private_max_bytes`; R2 and S3 have none), so with `ORIGINALS_STORAGE=r2`
    or `s3` only the app's 15 MB limit applies and nothing is compressed. Switching does not
    restore originals compressed earlier; their marker stays. The number is fixed in the code: after a Cloudinary plan upgrade,
    raise it there.
  - The result is at most 9.5 MB. Opaque pictures become JPEG: quality 95, 92, 88, 84, 80 at full
    pixel size, then quality 85 at 85%, 70%, 60% of each side (then ever smaller). Pictures with
    transparency become WebP: quality 92, 85 at full size, then 85 at 85%, 70%, 60%; they are also
    limited to 16 megapixels to bound memory.
  - The colour profile is kept and the EXIF orientation is applied to the pixels. All other
    metadata (camera data, XMP, GPS) is dropped. CMYK and greyscale stay so; 16-bit becomes 8-bit.
  - The row records `original_compressed_from_bytes` (the uploaded size). The admin image card and
    application photo show "Original compressed (was 12.4 MB)" and the download is named
    `compressed-original-...`. No public or artist response mentions it.
  - The 1600px copy, preview, watermark, invisible mark and fingerprint are made from the uploaded
    file, not from the compressed one.
- **Location data.** GPS values in EXIF and uncompressed XMP are overwritten in place (same file
  length, pixels and all other metadata untouched), so the file is "untouched" except for that.
  Not covered: compressed PNG text chunks, camera maker notes, place names typed into captions,
  and the video appended to phone "motion photos". The file is private in any case.
- **Access:** admin panel only, artwork page > image card > **Original**
  (`GET /admin/artworks/{id}/images/{image_id}/original`, admin session). The server reads the
  object and streams it; the browser never receives a storage URL. Each download adds an
  `admin_audit_log` row (`download_original:<image id>`, admin, artwork, time).
- **Deleting:** image delete, artwork delete (admin or Studio; the display copies of a deleted
  artwork are still kept), application photo replace, clear and rejection all delete it. An
  approved application photo and its artwork image share one object. If storage fails during an
  artwork delete, the deletion still happens, the row keeps the key and a warning is logged.
- **Old images** have no original and show "Original not stored, re-upload to add it".

## Watermark strength per image (issue #128)

Uploads are marked at **0.05**; artists see no control. The admin can change one image (or all
images of one artwork) from the image card on the artwork page or the review page: presets 0.05,
0.12, 0.18, 0.24, or a custom value from 0.02 to 0.30. Code: `app/services/watermark_strength.py`.

- **Preview** renders the full image from the original and sends it to the signed-in admin only
  (`no-store`). Nothing is written anywhere. It has no invisible mark, so nothing is registered.
- **Apply** renders both copies again **from the private original**, through the upload pipeline
  (1600px cap, copyright tag, new invisible mark, perceptual hash), stores them under new keys on
  the provider the row already uses, then updates the row, `artworks.primary_image_url` and any
  `application_works` row sharing the objects, in one commit.
- **The preview copy (800px) looks the same at every strength**: its small corner mark has a fixed
  opacity (`PREVIEW_MARK_OPACITY`). Only the full image changes visibly.
- **Replaced copies** are deleted after the commit, unless a row still points at them by key or URL
  (artwork images, application works, artwork primary image, exhibition cover, artist cover, user
  avatar, notification link); those are kept, and the admin is told. A delete that fails is
  reported and logged, and the object stays public at its old URL. A URL pasted inside free text
  is not detected. Orders, wishlists and galleries read the current URL, so they follow. A page the
  frontend cached before the change may show a broken image until it revalidates, and CDN caches
  may keep serving the old file for a while.
- **Traceability:** old fingerprint rows are never removed, so "Check an image" still recognises a
  copy downloaded before the change.
- **Failure:** if the original cannot be read or a new copy cannot be stored, nothing changes.
- **Source quality:** a compressed original (over 10 MB on Cloudinary, above) is a valid source. It
  is already oriented and has no metadata beyond the colour profile; the render has one extra lossy
  generation, and one with transparency was limited to 16 MP, well above the 1600px output.
- The name in the mark is the artist's display name **at the time of the change**.
- **No original** (uploaded before originals were kept, or external URL): the control is disabled,
  "Re-upload this image to change its watermark".
- Stored in `artwork_images.watermark_strength` (NULL = never recorded; with an original that
  means 0.05). `scripts/reprocess_images.py` uses it. Every change adds an `admin_audit_log` row
  `watermark_strength:<image id>:<old>-><new>`.
- **Memory:** one render at a time per process. Measured peak process memory on Windows with a 45 MB
  baseline: 80 to 83 MB for a 1600px original, 263 MB for 24 MP, 416 MB for 40 MP (the same
  decode cost as an upload); add up to about 30 MB for a 15 MB original held while reading.
- **Invisible mark** (4 synthetic images, "read correctly / 4", full 1600px then 800px preview):
  full image 3/4 for every one of: as stored, JPEG q70, resize 50%, resize 50% then JPEG q70,
  resize 75% then JPEG q70, crop 75% then JPEG q70, identically at 0.05 and 0.24. The fourth
  picture (large flat colour areas) could not be read at any strength, including the default, so
  the perceptual hash is the only trace for pictures like it. The preview copy read 3/4 except
  after resize 50% (1/4 to 3/4) and resize 50% plus JPEG q70 (0/4 to 2/4); those vary from run to
  run with the random mark id, not with the strength.

### Owner setup: originals on R2

Do not paste any key into GitHub or chat; type them only into Railway.

1. Cloudflare dashboard > **R2 object storage**. If R2 is not active yet, activate it (it asks
   for a payment method, also for the free tier).
2. **Create bucket**, for example `canvico-originals-production`. Location **Automatic** (do not
   choose a jurisdiction such as EU: those need a different endpoint, which the app does not
   use), storage class **Standard**.
3. Bucket > **Settings**: **Public Development URL (r2.dev) disabled**, **no Custom Domains**.
   Both are off on a new bucket; leave them off.
4. R2 **Overview** > Account Details > **Manage** next to API Tokens > **Create Account API
   token**. Permission **Object Read & Write**, applied to **that bucket only**. Copy the
   **Access Key ID** and **Secret Access Key** (the secret is shown once). The **Account ID** is
   on the R2 overview page.
5. Railway > backend service > **Variables**:

   | Name | Value |
   | --- | --- |
   | `ORIGINALS_STORAGE` | `r2` |
   | `R2_ACCOUNT_ID` | the account ID |
   | `R2_ACCESS_KEY_ID` | from step 4 |
   | `R2_SECRET_ACCESS_KEY` | from step 4 |
   | `R2_PRIVATE_BUCKET` | the bucket name |
   | `STORAGE_BACKEND` | `cloudinary` (keeps display images where they are) |

   Do **not** add `R2_BUCKET` or `R2_PUBLIC_BASE_URL`. Keep the `CLOUDINARY_*` variables.
6. Deploy, then check: upload a test image; **Original** on its admin card opens it; the object is
   in the bucket under `production/originals/`; upload a file between 10 and 15 MB; delete the
   test images and confirm the objects are gone.

To go back, remove `ORIGINALS_STORAGE` (keep the R2 variables, or the originals already there
cannot be read).

### Cost (estimates)

A display pair is roughly 0.3 MB; a phone or camera original is typically 2 to 10 MB.

- **R2** (https://developers.cloudflare.com/r2/pricing/, checked 2026-12-26): **10 GB-month
  free** (Standard class), **egress free**. Above that, Standard storage is $0.015 per GB-month,
  rising to **$0.0185 from 2027-01-01** for new subscriptions; subscriptions started before then
  keep $0.015 until 2027-03-15. At a 4 MB average, about 2,500 originals fit in the free tier,
  and each further 1,000 cost about $0.07 a month. Admin downloads and backup runs cost no
  bandwidth.
- **Cloudinary** (originals already there, or while unset): Free has 25 credits a month shared by
  storage, bandwidth and transformations (1 credit = 1 GB of storage or of bandwidth). 1,000
  originals of 4 MB take about 4 credits, and **each backup run** downloads them again.

## Moving all images to another provider

`scripts/migrate_images.py` copies images from one provider to another. Rows only change after both
of their objects were copied; it is safe to interrupt and re-run; the old objects stay until you
explicitly ask for them to be removed. Keys do not change, only `storage_provider`, `url` and
`preview_url`. **Private originals are not moved**: they stay on the provider recorded in
`original_storage_provider`, so keep that provider's variables set, including after
`--delete-source` (which does not touch them). (Also updated: `artworks.primary_image_url` where it mirrors the primary image.)

Procedure, per environment (staging first):

1. **Back up the database** (the script changes URLs). Note the row counts you expect.
2. Set the variables of BOTH providers on the machine running the script (the usual
   `R2_*` / `CLOUDINARY_*` / `S3_*`), the target environment's `DATABASE_URL`, and the right
   `ENVIRONMENT` (only keys under that prefix are touched).
3. Dry run, which reports and changes nothing (no downloads either):
   ```
   ALLOW_MIGRATE=1 python scripts/migrate_images.py --from r2 --to cloudinary --dry-run
   ```
   Check `images on source provider`, how many are `skipped` (external URLs are expected) and that
   `errors` is 0.
4. Run it for real: `ALLOW_MIGRATE=1 python scripts/migrate_images.py --from r2 --to cloudinary`.
   Exit code 0 means no errors; if something failed it lists the image ids; fix the cause and run
   the same command again, it picks up only what is left.
5. Open a few artworks in the site and the admin panel and confirm the images load from the new
   host. Note: the frontend must allow the new image host (e.g. Next.js `remotePatterns`/CSP).
6. Switch new uploads: set `STORAGE_BACKEND=<new provider>` on the service and redeploy. (Doing this
   before step 4 is also fine: old rows keep working and delete via their own provider.)
7. Later, when you are sure and the old provider's CDN caches no longer matter, reclaim the space:
   ```
   ALLOW_MIGRATE=1 python scripts/migrate_images.py --from r2 --to cloudinary --delete-source
   ```
   For every row now on the destination, this fetches the copy back from the destination's public
   URL and only then deletes the source object (missing objects are fine). Run with `--dry-run`
   first to see the count. Do not remove the old provider's credentials until this is done.

Safeguards: refuses without `ALLOW_MIGRATE=1`; refuses if source and destination are the same
store (including R2 and `s3` pointing at the same bucket); rows with no provider (external URLs)
are skipped; objects not under this environment's prefix or whose URL is not the source's own
public URL are skipped and counted.

Moving to S3/R2 from Cloudinary is the same command with `--from cloudinary --to r2` (or `s3`).
Cloudinary images are downloaded from their public delivery URL.

## Image protection (issue #108)

**Live provider: Cloudinary** (images are served from `res.cloudinary.com`). Every command below
uses `--source cloudinary`; use `r2` or `s3` only if the images have been moved there. A backup
that reports "NOTHING TO BACK UP" means `--source` does not match where the images are.

Goal: nobody can download a print-quality, unmarked copy from the site. Screenshots cannot be
stopped; every copy is marked and impractical. What the code does for NEW uploads
(`app/services/image_processing.py`):

- Full image long edge capped at **1600px** (`FULL_MAX_EDGE`, was 2400), preview 800px, never
  upscaled, WebP quality unchanged.
- **Watermark** baked into the pixels: on the full image a faint "(c) <Artist display name> . Canvico"
  in **three** places (`FULL_MARK_PLACEMENTS`: top left, bottom left, bottom right; never the middle
  of the picture, and any half of the image still holds at least one), at 30 degrees. Default strength is
  `FULL_MARK_OPACITY` (**0.05**, changeable per image, see "Watermark strength per image", was 0.12 with a dense pattern over the whole image
  and a black outline). It has no outline: under each letter the pixels are shifted by
  `FULL_MARK_OPACITY x 128` grey levels (about 6 at 0.05), towards white where the picture is dark
  around it and towards black where it is light (decided from the blurred local brightness), so it
  is equally faint on dark, grey and light art. On the preview a small corner mark.
  Names the bundled font cannot draw are dropped (blank name: "Artist"), at most 60 characters.
- **Copyright tag only**: EXIF `Copyright` (plain ASCII, "(c) Name - Canvico", because EXIF cannot
  hold the (c) sign) and an XMP block with the exact "(c) Name . Canvico" text and a web statement
  URL (`COPYRIGHT_URL`, default `https://canvico.com`). No GPS, no camera data. Avatars get neither
  a watermark nor a tag.
- **Font:** DejaVu Sans 2.37 bundled at `app/assets/fonts/DejaVuSans.ttf`. Licence: Bitstream Vera
  licence plus public-domain DejaVu changes; it allows use, copying and redistribution with the
  font (including embedded in software) provided the licence text travels with it
  (`app/assets/fonts/DEJAVU-LICENSE.txt`) and the font is not sold on its own.
- `artwork_images.protected_at` (and `application_works.protected_at`) records that the stored
  objects carry the mark, so nothing is ever marked twice.

### Rollout order (do not skip or reorder)

**Step 1. Private backup (before anything is changed).** Everything in the public store today is
copied to a PRIVATE place that is not served publicly. Recommended: a separate **private R2 or S3
bucket** (no public domain, no `r2.dev` access), because it is cheap, keeps the same keys, and a
folder on one laptop is a single point of failure. A local folder outside the repository works for
a first copy.

```
# 1a. dry run: counts only, downloads and writes nothing
python scripts/backup_images.py --source cloudinary --to-s3 --dry-run
# 1b. real run (re-runnable; continues where it stopped)
python scripts/backup_images.py --source cloudinary --to-s3
```
Inputs: `DATABASE_URL` and the normal storage variables (to read the rows and the public URLs),
`ENVIRONMENT` (only that prefix is backed up), and either `--to-dir <folder>` (refused inside the
repository) or `--to-s3` with `BACKUP_S3_BUCKET`, `BACKUP_S3_ACCESS_KEY_ID`,
`BACKUP_S3_SECRET_ACCESS_KEY` and optionally `BACKUP_S3_ENDPOINT_URL`, `BACKUP_S3_REGION`,
`BACKUP_S3_PREFIX` (default `image-backup`). These are only for the script; never set them on the
web service. The script refuses a backup bucket that is the public bucket. Output: every full-size
and preview object at `<target>/<same storage key>` plus `_manifest.json` (key, bytes, sha256),
and a report: images, objects expected, copied, already present, bytes, skipped (external URLs
are not ours), errors, and `VERIFIED: n of n objects are in the backup.` Safety: it only reads the
source, has no delete code at all, writes without any ACL, checks every object's size after
writing and exits non-zero while anything is missing. The owner must see `VERIFIED` before step 4.
Private originals of artwork images are included (read through the storage layer from the
provider that holds them, stored under their `<env>/originals/...` key), so the backup location
must stay private. Not covered: application photos (and their originals) not yet attached to an
artwork, and artist avatars. Re-processing never touches originals (it only handles images from
before protection existed, which have none). It uses a row's recorded watermark strength. Restoring an original is manual: upload the file
again as a `raw`, `authenticated` asset with the same public_id (R2/S3: copy it into the private
bucket, never the public one). Not tested against real storage.

**Restore (if ever needed), S3/R2:** copy the objects back from the backup to the public bucket under
the same key (`aws s3 cp --recursive s3://<private>/image-backup/ s3://<public>/` with the
right endpoint, or copy the folder), then point the rows back at them: step 4's log
(`reprocess-log.jsonl`, one JSON line per changed image with old and new keys and URLs) has the
old values for each `artwork_images` row; set `url`, `preview_url`, `storage_key`,
`preview_storage_key` back and clear `protected_at`. Restoring is manual by design; the old keys
exist in the backup even if the old public objects were deleted.

**Restore on Cloudinary:** copying files back does not work there. Re-upload each backed-up file
(the backup folder or bucket mirrors the storage keys; the key is the Cloudinary `public_id`,
without the `.webp`) to Cloudinary under that same `public_id` (Media Library upload, or the
Upload API with `public_id` set and `overwrite=false`), then point the rows back using
`reprocess-log.jsonl` as above. This path has NOT been tested against a real Cloudinary account.
Do not run `--delete-old` on Cloudinary until you have restored one test image this way.

**Step 2 and 3 (code, ships with this change):** the 1600px cap and the watermark apply to every
upload from the deploy onwards. Existing images are unchanged until step 4.

**Step 4. Re-process existing images. NOT RUN until the owner says so.**
```
# dry run (the default): reports counts and a sample of 3 before/after sizes; changes nothing
python scripts/reprocess_images.py --source cloudinary --backup-dir <the backup> 
# apply (needs both the flag and the environment variable)
ALLOW_REPROCESS=1 python scripts/reprocess_images.py --source cloudinary --backup-dir <the backup> --confirm
# later, when happy, remove the old unmarked public objects
ALLOW_REPROCESS=1 python scripts/reprocess_images.py --source cloudinary --backup-dir <the backup> --confirm --delete-old
```
For each image still without `protected_at`: the full and preview objects must be in the backup
with the identical size, otherwise the image is reported BLOCKED and untouched. It then builds the
1600px watermarked full image and the watermarked preview from the stored 2400px full image,
writes them under NEW random keys (`<env>/artworks/<random>.webp`, same rule as uploads, so
immutable CDN caches cannot serve the old file under the new URL), and only then updates the row
(`url`, `preview_url`, both keys, `width_px`/`height_px`, `protected_at`), the artwork's
`primary_image_url` and any `application_works` row sharing the objects, one commit per image.
`--limit N` does a small first batch. Re-running skips finished images. The old public objects
stay (still reachable by their old URL) until you run with `--delete-old`; do that only after
checking a few artworks on the site. Cloudinary and CDN caches can keep serving the old files for
a while after deletion. Quality note: the new files are re-encoded from the stored 2400px WebP,
so they lose a little more detail than a fresh upload would; originals are in the backup.

### Images that are not in the backup yet (run both scripts again)

The backup and re-process cover what is stored when they run. Photos attached to applications
that are still pending, and anything uploaded between the backup and the re-process, are not in
the first backup. New uploads from the deploy onwards are already marked, but a pending
application photo uploaded BEFORE the deploy is approved later with `protected_at` NULL and an
unmarked 2400px file. So: after the deploy, once pending applications are decided (or after a
few weeks), run `backup_images.py` again and then `reprocess_images.py`; both skip finished rows.
Application photos need the applicant's name to be set first (the upload answers 422 otherwise),
so the mark carries their name.

### Names the watermark font cannot draw

The bundled DejaVu Sans has no Devanagari, Bengali/Assamese or CJK glyphs; those characters are
dropped from the mark and a name made only of them reads "Artist". Fixing that means bundling an
extra font (for example Noto Sans Bengali / Devanagari) with its licence; it is not done here.

### Hotlink and bucket settings the owner must do (we cannot change the consoles)

Cloudinary (the live provider; do these first; the console labels may differ, verify in the console):
1. Settings > Security > **Strict transformations**: on, so only transformations we allow can be
   requested.
2. Settings > Security > **Restricted media types**: tick "Resource list" (and leave "Original"
   restricted if the option exists) so assets cannot be listed or fetched as originals by anyone.
3. Originals must only ever be `authenticated` assets (the app does this); never upload one by
   hand as an ordinary public asset.
4. A referrer allow-list is not a Cloudinary feature on the free tiers; put the host behind
   Cloudflare with the rule described below, or accept that hotlinking is possible and rely on
   the watermark.

Cloudflare R2 (only if images are moved to R2):
1. R2 > the bucket > Settings: leave **Public Development URL (r2.dev) disabled**; serve only
   through the custom domain used in `R2_PUBLIC_BASE_URL`.
2. Cloudflare dashboard for that domain > Security > WAF > Custom rules: a rule that blocks (or
   challenges) requests to the images host when the `Referer` header is present and is NOT
   `canvico.com` or `www.canvico.com` (allow empty Referer so direct opens and link previews
   keep working). Alternative: Rules > Hotlink Protection (toggle on, free plans included).
3. Bucket listing: R2 does not list publicly; make sure no API token with "list" permission is
   shared and that the S3 API credentials are only on the backend.
4. Originals go only to `R2_PRIVATE_BUCKET`, which has no custom domain and no public access
   (setup: "Private originals").
5. Create the private backup bucket (step 1) WITHOUT a custom domain and without public access,
   and give its token Object Read and Write on that bucket only.

Generic S3: block all public access on the backup bucket; on the image bucket allow public `GET`
of objects only (no `ListBucket`), and add a bucket policy condition on `aws:Referer` for
`https://canvico.com/*` and `https://www.canvico.com/*` if hotlink blocking is wanted (referrer
checks are advisory, not security).

A referrer allow-list stops casual hotlinking only; anyone can forge a header. It is a deterrent,
like the rest of this section.

## Invisible watermark and fingerprint registry (issue #111)

The visible watermark and the copyright tag (above) do not survive a determined "Save as"/edit:
the tag is only metadata, and the visible mark can be cropped or painted over. So every protected
image (new uploads and re-processed images; not avatars) also carries:

1. **An invisible mark in the pixels** (`app/services/forensic_mark.py`), in both the full image
   and the preview. It is an opaque payload only: a version byte and a random 48-bit id, with
   Reed-Solomon error correction (13 bytes, repairs 3 wrong bytes). No artist name, no email, no
   buyer, nothing readable. The id means something only through our database: the
   `image_fingerprints` row that holds it points at the artwork image.
2. **A perceptual hash** (64-bit pHash, `app/services/perceptual_hash.py`) of the stored full
   image, kept in the same table. It still matches after resizing and re-saving, and is the way to
   find a copy whose mark was destroyed. It is a hint to compare by eye, never proof.

**Admin only, by design.** The mark can be read and the registry searched only with
`scripts/verify_image.py` (needs the database and the key, so only whoever runs the server) and the
admin page **Check an image** (`/admin/verify-image`, admin session, CSRF, 10 checks per 10 minutes
per admin, one at a time, 15 MB / 40 MP like an upload, nothing stored, the image bytes are never
logged). No public or JSON-API route can read, test or look up a mark; do not add one, because it
would let anyone probe what survives and learn to strip it.

### How the mark works (and its secret)

The mark is a pattern of tiny brightness changes (about 2 grey levels, weaker on flat areas where
it would show, stronger on texture), repeated every 127 pixels and added equally to R, G and B (no
colour change). Each of the 104 payload bits and one sync pattern has its own band-limited pattern
(wavelengths of about 5 to 20 px), derived from a **secret key** with SHAKE-256. Reading it
"folds" the image onto one 127px tile, which averages the artwork away and keeps the mark; crops
only shift the tile (found with the sync pattern), resizing is found from the repeat distance and
refined, and mirrored copies are tried too. Unreliable bits are repaired by trying flips of the
weakest ones, always checked against the error-correcting code.

- **Key: `FORENSIC_MARK_KEY`** (Railway variable). Set it once, before the first re-process run,
  keep a copy in the password manager, never rotate it: marks already published can only be read
  with the key that made them. If unset, a key derived from `SECRET_KEY` is used, and verification
  tries both keys, so setting the dedicated key later does not orphan earlier images. Anyone with
  the key can strip marks. Never commit it (see issue 115 for the decision).
- The pattern generation is our own code (SHAKE-256, Gram-Schmidt), not a numpy random
  generator, so a numpy upgrade cannot change what is already published. A test pins it.
- Dependency added: **numpy 2.1.3** (BSD-3-Clause), pinned in `requirements.txt`. Everything else
  (Reed-Solomon, hash, detector) is our own small code; no watermarking library is used.

### What it survives and what it does not (measured)

Test set: 2 photographs (scikit-learn sample photos enlarged to 1600px) and 2 synthetic painted
textures, each processed by `process_image` (so: visible watermark, WebP q85 / q80), then edited,
then read. Counts are "mark id read correctly / 4 images". Real artworks have not been tested
(none are available here); expect similar but not identical numbers, and look at issue 115.

| Edit applied to the stored file | full image (1600px) | preview (800px) |
| --- | --- | --- |
| Re-save JPEG quality 90 / 80 / 70 | 4/4 each | 4/4 each |
| Re-save JPEG quality 50 / 30 | 4/4 / 4/4 | 4/4 / 4/4 |
| Re-save WebP quality 70 / 40 | 4/4 / 4/4 | 3/4 / 2/4 |
| Re-save PNG | 4/4 | 4/4 |
| Resize to 90% / 75% / 62.5% | 3/4 / 4/4 / 4/4 | 4/4 each |
| Resize to 50% | 4/4 | 2/4 |
| Resize to 40% | 4/4 | 0/4 |
| Resize to 30% | 0/4 | 0/4 |
| Resize 50% then JPEG q70 | 4/4 | 1/4 |
| Resize 75% then JPEG q70 | 4/4 | 4/4 |
| Enlarge 125% / 200% | 3/4 / 2/4 | 4/4 / 3/4 |
| Crop to 90% / 75% / 50% of the picture | 4/4 each | 4/4 / 3/4 / 2/4 |
| Crop to 33% | 2/4 | 0/4 |
| Crop 75% then JPEG q70 | 4/4 | 3/4 |
| Crop 60%, resize 75%, WebP q80 | 3/4 | 0/4 |
| Screenshot-style copy (crop 85%, scale 70%, PNG) | 4/4 | 4/4 |
| Brightness +15% and contrast +10% / grayscale | 4/4 / 4/4 | 4/4 / 4/4 |
| Blur radius 1 / 2 | 4/4 / 4/4 | 4/4 / 2/4 |
| Added noise sigma 4 / 8 | 4/4 / 4/4 | 4/4 / 4/4 |
| Mirrored | 4/4 | 4/4 |
| **Not survived:** rotation by 1 degree or 90 degrees, stretching one axis only | 0/4 | 0/4 |

Reading the table: the supported promise (JPEG/PNG/WebP re-save at quality 70 and up, resize to
50-100%, light crops) holds on the 1600px full image in all 4 test images except one miss at
exactly 90% (3/4) in this run. The 800px preview is a smaller picture with a quarter of the
signal: it survives re-saves and screenshots but not a further halving. The mark is lost to rotation, one-axis
stretching, enlarging well beyond 125%, very small crops (under about a third of the picture, or
under about 256px on a side, which is also the smallest image that can be read at all), shrinking
below about 40%, and to a deliberate attack (averaging many images, re-painting, AI upscaling or
re-synthesis, strong noise or blur). Screenshots of the site at a smaller scale often keep it, but
that is not guaranteed. **A missing mark proves nothing; only a found, registered mark is proof.**
The perceptual hash is the second line: it matches resized and re-saved copies (distance 0 to 2 of
64 bits for resize to 50 or 75%, JPEG q70, WebP q70; 10 for an 8% crop, which reads "possible"; 22 for a
20% crop and 28 for a 40% crop, which read "no match"), and unrelated pictures differ by about 32. It
is weak against crops, which is what the invisible mark is for.

False positives: 43 unmarked images (24 synthetic textures, photographs at several sizes, JPEG
copies, a crop, random noise, a flat colour) were read; none produced a mark. A mark is only
reported when the error-correcting code checks out, and the admin result additionally says whether
the id exists in our registry (a decoded id that is not registered is shown as "do not rely on it").

### Visible quality and cost (measured)

Against the same image without the invisible mark (visible watermark and WebP q85 included), full
1600px, 4 test images: PSNR 36.6 to 40.4 dB, SSIM 0.95 to 0.97, mean change 1.5 to 2.5 grey levels,
files 4 to 14% larger (the added texture costs bytes). Before WebP encoding the mark alone is
about 41 dB. Whether that is invisible on real artwork, especially flat colour fields, needs the
owner's eyes on staging (strength: `BIT_AMPLITUDE` in `forensic_mark.py`, one constant).
Peak process memory of `process_image` (measured as peak working set, one image at a time):
1600x1066 input 89 MB without the mark, 95 MB with it; 3000x2000 118 vs 119 MB; 6000x4000 283 vs
283 MB. The mark is added in bands of 64 rows, so it holds about one extra copy of the pixels;
the decode of a large upload dominates, as before. A check in the admin tool uses about 50 MB
above the process baseline for a 1600px image and about 210 MB for a 24 megapixel one (decode
dominated), takes 0.2 to 0.5 seconds for most images and up to about 8 seconds for a picture with strong
repeating texture (measured on tiled test images; it tries every repeat distance it finds), and runs one at a time.
Embedding takes about 0.1 seconds per 1600px image.

### Verify an image (owner)

1. Admin panel > **Check an image** > choose the suspect file > **Check**. Or on a machine with the
   production `DATABASE_URL` and the same `FORENSIC_MARK_KEY`/`SECRET_KEY`:
   `python scripts/verify_image.py suspect.jpg` (also takes an https URL; it refuses private
   addresses). The script only reads: nothing is written, uploaded or changed.
2. The answer is one of: **PROOF OF ORIGIN** (the hidden mark was read and its id is registered:
   it names the artwork, artist and when it was recorded), **SIMILAR PICTURE** (no mark, but the
   picture matches a registered one: compare by eye), **POSSIBLE SIMILARITY** (weak) or **NOTHING
   FOUND** (which does not prove the image is not ours).
3. For a takedown request use **Check and download evidence** (JSON, signed, or text) or
   `python scripts/verify_image.py suspect.jpg --evidence-json e.json --evidence-text e.txt`. The file has
   the suspect file's sha256, size and format, the mark id and how clean the read was, the
   registered artwork/artist/dates, the similar pictures, the limits, and an HMAC-SHA256 signature.
   `python scripts/verify_image.py --check-evidence e.json` tells you if it was edited afterwards.
   Keep the downloaded suspect file itself, untouched, next to the evidence (the sha256 ties them
   together), and a dated screenshot of the page where you found it. The evidence names the artist:
   share it only with the host's takedown process and your lawyer. The signature can only be
   checked with the server key, so it is tamper evidence for you, not something a third party can
   verify; the proof a third party can follow is the mark id, which you can re-read on request.
   (The takedown process itself and the legal wording are owner-side; this section is only the
   technical part.)
4. "Upload date" in the result is exact only for rows marked `upload`. Rows marked `backfill`
   were computed later from a stored file, so the real upload date is no later than the artwork's
   "created" date shown beside it.

### The registry and existing images

- Table `image_fingerprints` (migration `c8e2a5d7f1b3`, additive): one row per image per
  algorithm: `mark-v1` (the 12-hex-character id in the pixels) and `phash64-v1` (16 hex
  characters), with `source` (`upload`, `reprocess`, `backfill`). Rows are written in the same
  transaction as the image; a failed upload leaves none. They are kept when the image, artwork or
  artist is deleted (ids only; issue 115), so a takedown can still name the artist.
- Application photos get their rows when uploaded and are linked to the artwork image on approval.
- **Re-process (step 4) now also adds the invisible mark and records mark id and hash.** The guards
  are unchanged: verified backup first, dry run by default, `--confirm`, `ALLOW_REPROCESS=1`; a dry
  run records nothing.
- **Fingerprint-only backfill** (records the perceptual hash of what is stored today, changes no
  stored file and no image row; the old unmarked files get no mark, so only the hash is
  recorded): the same script, same guards (backup location is mandatory and every image must be
  in it, dry run by default, `--confirm` plus `ALLOW_REPROCESS=1`):
  ```
  python scripts/reprocess_images.py --source cloudinary --backup-dir <the backup> --fingerprint-only
  ALLOW_REPROCESS=1 python scripts/reprocess_images.py --source cloudinary --backup-dir <the backup> --fingerprint-only --confirm
  ```
  Resumable and idempotent (images that already have a hash are skipped). **NOT RUN against
  production or real storage; the owner decides when.** Running it before step 4 is optional: it
  also records the hash of the old, unmarked public file, which helps against copies of the old
  files that are already out there; step 4 then adds the new hash and the mark, and both hashes
  are kept.
- **Only new uploads get the subtler mark (issue 118).** Images uploaded before it keep the old
  12% dense mark baked into their pixels; no unmarked original was stored for them, so it cannot be
  redone: the artist has to upload the artwork again. `scripts/reprocess_images.py` does not touch
  them: it only selects images with `protected_at` empty (never watermarked, uploaded before PR 110)
  and it never lays a second visible mark over an image that already has `protected_at`.
- Images that PR 110 already watermarked before this change carry no invisible mark (issue 115);
  images shorter than about 256px on a side can be hashed but not marked-read.

## Not verified against real services

Private originals (the R2 private bucket with a bucket-scoped token, the authenticated raw upload
and signed download on Cloudinary, delete, compression of files over 10 MB, the provider's own size
refusal) have only been exercised with fakes. The R2 dashboard steps are taken from Cloudflare's
documentation and have not been clicked through. After deploy: upload a test
image, open **Original** in the admin, check that the same asset's unsigned
`https://res.cloudinary.com/<cloud>/raw/authenticated/<key>` URL is refused, then delete the image
and confirm the asset is gone from the Media Library.

The Cloudinary calls, the R2/S3 calls, the migration, the backup, the re-process and the fingerprint registry have been exercised with fakes only (in-memory stores, a temp folder, SQLite; the `image_fingerprints` migration was only generated as SQL offline, never run on Postgres). The invisible mark was measured on 4 synthetic/sample images, never on real artwork or on real storage, and the Railway memory limit was not checked. The Cloudinary console wording above is from memory and may differ. Do
the first real run on staging, with a dry run first.
