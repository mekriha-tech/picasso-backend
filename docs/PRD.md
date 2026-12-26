# Picasso — Product Requirements & Backend Spec
**Stack:** FastAPI (Python 3.12) · PostgreSQL 16 · SQLAlchemy 2.0 + Alembic · Pydantic v2
**Front end:** Next.js (App Router), recreating `Picasso v2.dc.html`
**Currency:** INR only (v1). Store money as `NUMERIC(12,2)`, never float.

---

## 1. Product summary

Picasso is a curated art marketplace with a VR gallery layer. Two things make it different from a generic storefront:

1. **One account, optional artist upgrade.** There is no separate artist signup. Every user registers once as a buyer; any user can apply to become an artist (contact details and, optionally, up to two sample works), which a curator approves or rejects. Approval unlocks the Artist Studio.
2. **Three listing modes per artwork.** An artwork is either *for sale* at a fixed price, *up for bidding* in a timed auction against a reserve, or *on display* (portfolio or already sold, not purchasable). Listing type drives the entire UI and most business rules.

### Goals (v1)
- Collectors can browse, wishlist, buy at fixed price and bid in live auctions.
- Users can apply to be artists; curators can approve/reject.
- Approved artists can upload work, choose a listing type, run auctions and see orders.
- Artwork can be assigned to VR exhibitions.

### Explicit non-goals (v1)
Multi-currency, shipping/logistics integration, artist payouts and commission accounting, messaging between buyer and artist, mobile apps, proxy/automatic bidding.

### Roles
| Role | How it's stored | Capabilities |
| --- | --- | --- |
| Visitor | no session | Browse, view detail, view auctions |
| User | `users` row | Everything above + wishlist, bid, buy, apply to be artist |
| Artist | `users.artist_status = 'approved'` | Everything above + Artist Studio, upload, run auctions |
| Admin | `users.is_admin = true` | Review applications, moderate artworks, cancel bids/auctions |

---

## 2. Domain rules (implement these server-side; the UI only mirrors them)

**Artist application**
1. Sample works are optional: an application can be submitted with 0 to 2 works (`MAX_APPLICATION_WORKS = 2`); three or more is refused (422 `{"works": ["You can add up to 2 works."]}`). Applications filed under the earlier three-work rule stay valid.
2. Name and a phone number are required (phone: Indian mobile, with or without +91/91/0 prefix and spaces, stored as `+91XXXXXXXXXX`; copy `Enter a valid 10-digit mobile number` when invalid, `Tell us your phone number.` when missing at submit). `contact_email` is optional and defaults to the account email. Location and primary medium are optional; if no medium is given, approval creates the profile with `Mixed media` because `artist_profiles.primary_medium` is NOT NULL. Phone, contact email and location stay on the application (admin only) and are not copied to the public profile. Applications that predate these fields (no phone) can still be approved.
3. A user may have at most one application in `submitted` or `under_review` at a time.
4. On submit → `users.artist_status = 'pending'`.
5. On admin approve → `artist_status = 'approved'`, `artist_profiles` row created, and the submitted works (none, one or two) are created as `artworks` with `listing_type = 'display'` and `status = 'draft'` so the artist can list them.
6. On reject → `artist_status = 'rejected'` with a reason; the user may reapply after 30 days.

**Sessions**
24. Refresh tokens rotate on every use, single-use. Presenting an already-rotated token means replay — revoke the whole token family, not just that token.
25. Logout, password reset, email change and admin suspension all revoke server-side; a client-side cookie clear is not sufficient.
26. Authorisation for any write is re-read from `users`, never taken from the access token's claims alone.

**Artworks**
7. Only the owning artist (or an admin) may mutate an artwork.
8. `listing_type = 'sale'` requires `price > 0`. `listing_type = 'auction'` requires exactly one auction row in a non-terminal state. `listing_type = 'display'` must have no price and no open auction.
9. An artwork with an auction that has ≥1 bid cannot change `listing_type` or be deleted — it can only be cancelled by an admin.
10. Publishing (`status: draft → published`) requires a title, at least one image, a year and a medium.

**Artwork approval** (issue #59; numbered 10a-10e so later rule numbers do not move)

- **10a.** An artist cannot publish a work for the first time. She submits a draft (`pending_review`; same requirements as rule 10) and may withdraw it. An admin approves it (sets listing type and price under rule 8, which publishes it) or sends it back to `draft` with a note.
- **10b.** Price and listing type are set by admins only.
- **10c.** While `pending_review`, the artist cannot edit the work or its photos. She can withdraw or delete it.
- **10d.** *Approved* means ever published, and unlisting does not undo it. The artist cannot delete an approved work or add, delete, reorder or re-pick its photos, and can edit only the description. She can unlist and republish it.
- **10e.** Admins keep full control, including publishing directly (bulk add, edit page, status change).
- **10f.** An artist is public only while their account is active and at least one of their artworks is `published`, `reserved` or `sold` (owner decision, issue #86). Approving the application creates the profile but does not publish it; the first approved artwork publishes the work and the artist together, and unlisting or removing the last public work hides the artist again. Until then the artist is absent from the directory and `/artists/{slug}` is `404`. Derived from artworks on each request, not stored. The artist's own `/me` and Studio views are unaffected. The rule applies to every artist, however the profile was created.
- **10h.** Artist tiers (owner decision, issue #104). Canvico stays a place for high-value work: veteran artists carry a Master badge and emerging artists have their own section with accessible prices; every artist and every work is still reviewed and approved by the owner. Effective tier = `artist_profiles.tier_override` (`master` / `emerging`, admin only, audit logged) if set, else `master` when `years_practising >= 15`, else `emerging` (unknown years = `emerging`). Computed in `app/services/artist_tier.py` on every read, never stored; artists cannot change it. Existing artists start on automatic (NULL override), so no data backfill. `tier` is on artist objects and on the artist block of artwork cards; `GET /artworks` and `GET /artists` take `tier=master|emerging`, `GET /artworks` also `max_price`. The guest teaser sample takes the newest 6 works of each tier (topped up to 12 with the newest overall).
- **10i.** Display priority (owner decision, issue #114). `artworks.display_priority` (SMALLINT, -100..100, default 0) is set by an admin only (artwork edit form; the admin list shows it and can filter to pinned works or sort by it). Higher shows earlier, negative goes last, 0 is normal; within equal priority the order is newest first (`published_at` desc, then id desc). It leads the default newest-first order everywhere it is used: `GET /artworks` with `sort=newest` or `ending_soon`, the homepage featured rows, an artist's works, and the guest teaser sample (which stays in step with the featured rows). It does not affect `price_asc` / `price_desc`. The pagination cursor carries the priority so pages stay stable. Not exposed in any public response; no frontend change.
- **10i.** Artist licence (owner decision, issue #108). The artist confirms once: "These works are my own and I give Canvico permission to display and promote them." Stored as `licence_accepted_at` + `licence_terms_version` on the application (copied to the profile on approval), read-only in the admin artist edit page. Asked at application submit and artwork submit through the optional boolean `licence_accepted`; enforced (`422`, fixed copy) only when `LICENCE_ACCEPTANCE_REQUIRED` is on, so the frontend checkbox can ship first. A new `LICENCE_TERMS_VERSION` (app/services/licence.py) asks everyone again. Open choice: when to turn enforcement on (`needs-decision`; default off).
- **10k.** Proof of origin (owner decision, issue #111). The metadata of 10j disappears on "Save as", so every protected image also carries an **invisible mark** in its pixels (full and preview) and is entered in a **fingerprint registry**. The mark is an opaque random 48-bit id plus a version byte, error corrected; it holds no name, no email and nothing readable, and it maps (through `image_fingerprints`) to the artwork image. It is built to survive JPEG/PNG/WebP re-save (quality 70 and up), resizing to 50-100% and light crops; it can still be lost to heavy edits, so a missing mark proves nothing. The registry also stores a 64-bit perceptual hash of each stored full image (similarity hint only). **Verification is admin only**: `scripts/verify_image.py` and the admin page `GET/POST /admin/verify-image`, with a signed evidence download (JSON and text) for takedown requests. There is no public or JSON-API route that reveals, checks or looks up the mark. The mark key is `FORENSIC_MARK_KEY` (falls back to a key derived from `SECRET_KEY`); it must be kept and never rotated. Per-buyer marks for purchased downloads are a later feature. See `docs/STORAGE.md`.
- **10l.** Private originals (owner decision, issue #120). The admin can see every version of an artwork image: the original, the 1600px copy and the preview. The file uploaded for an artwork image or an application photo is stored privately (Cloudinary authenticated asset; a separate private bucket on R2/S3), with GPS location values blanked and otherwise byte for byte. `artwork_images` and `application_works` carry `original_storage_provider`, `original_storage_key`, `original_width_px`, `original_height_px`, `original_size_bytes`. It never appears in a public or artist response, has no public URL, and is served only through the admin panel to a signed-in admin; every download is written to `admin_audit_log`. If it cannot be stored, the whole upload fails. Deleting an image, artwork or application photo deletes it. Images uploaded earlier have none. This narrows rule 10j for the admin only: the public still never gets more than the 1600px watermarked copy. Where the provider has a per-file limit below the 15 MB upload limit (Cloudinary Free: 10 MB), a larger original is re-encoded to fit (issue #123): it is then not byte for byte, the uploaded file is not kept, `original_compressed_from_bytes` records the uploaded size and the admin panel marks it. See `docs/STORAGE.md`.
- **10j.** Image protection (owner decision, issue #108). Nobody should get a print-quality, unmarked copy from the site; screenshots are not preventable, so every copy is marked and impractical. Public full derivative: long edge 1600px (`FULL_MAX_EDGE`), preview 800px, never upscaled. New artwork and application photos get a baked-in watermark ("(c) <Artist display name> . Canvico": faint diagonal repeat on the full image, small corner mark on the preview) and a minimal copyright tag (EXIF Copyright, XMP rights and web statement URL; no GPS, no camera data). `artwork_images.protected_at` marks images that carry it. Existing images are converted by `scripts/reprocess_images.py` (dry run by default, only after the private backup from `scripts/backup_images.py`; see `docs/STORAGE.md`). Avatars are not watermarked. VR flipbook galleries are vendor content and out of scope.
- **10g.** Guests may open the first VR gallery only (owner decision, issue #96). "First" is the first published exhibition in the public list order (`sort_order`, then `created_at`, then id), so reordering rotates it. A logged-out visitor sees everything hung in that one (this replaces the 2026-11-22 teaser limit for it alone); every other gallery is `locked`: title, description and cover, but no tour URL and no artworks. Signed-in users see all. Non-public works and artists (rule 10f, deactivation) stay hidden in every gallery. Enforced on the server.

- **10m.** Subject and series (owner request, issue #126). `artworks.subject` is optional, one of a fixed list (Landscape, Nature, Portrait, Figurative, Abstract, Still life, Cityscape, Spiritual, Other), separate from `category`; the catalogue filters by it (login needed, like `category`) and `/artworks/subjects` counts public works per value. `artworks.series` is optional free text (max 100), one spelling per artist, matched case-insensitively; the artwork page shows up to 12 other public works of the same artist and series in the default order (guests only teaser works). The artist sets both like `category` (locked in review and once approved); an admin sets them any time. No re-review.

**Auctions**
11. `starts_at < ends_at`. `reserve_price > 0`.
12. Minimum next bid = `max(current_highest, starting_price) + bid_increment`. Default increment ₹500, per-auction override.
13. Bids are rejected if `now < starts_at`, `now >= ends_at`, the auction is not `live`, or the bidder is the artwork's owner.
14. Bids are **immutable**. A retraction is an admin action that writes a new row with `is_retracted = true` on the original; the highest bid is always recomputed, never edited.
15. Placing a bid must be transactional: `SELECT ... FOR UPDATE` on the auction row, re-check the minimum, insert, then update the denormalised `current_bid`/`bid_count`. Two simultaneous bids at the same amount must not both win.
16. At `ends_at`: if the highest bid ≥ `reserve_price` → auction `closed_won`, create an `orders` row for the winner with `source = 'auction'`. Otherwise → `closed_reserve_not_met`, no order. Run this from a scheduled worker (APScheduler or a Celery beat task), not from a request.
17. Anti-sniping is out of scope for v1 (no auto-extension) — note it as a follow-up.

**Orders**
18. An order is created either by a fixed-price purchase (`source = 'direct'`) or by a won auction (`source = 'auction'`).
19. A fixed-price purchase locks the artwork: `artworks.status = 'reserved'` until payment succeeds (→ `sold`) or the payment window expires (→ back to `published`). A deactivated artist's works cannot be bought: checkout (including resuming a pending order) answers as for an unknown artwork, and a late payment is not revived but needs a refund. A payment captured on a still-pending order is recorded as paid.
20. When an artwork is `sold`, it flips to `listing_type = 'display'` with `sold = true` and `sold_price` set, which is exactly how the "Sold" card in the design renders. `sold_at` is recorded and `price` cleared; `sold_price` defaults to the listed price (an admin may enter the amount paid; it stays empty for a work that never had a price). Moving a work out of `sold` corrects a mistaken sale: the earlier listing type and price are restored and the sale fields cleared (issue #63).

---

## 3. PostgreSQL schema

Conventions: `id UUID PRIMARY KEY DEFAULT gen_random_uuid()` (pgcrypto), `created_at`/`updated_at TIMESTAMPTZ NOT NULL DEFAULT now()`, soft delete via `deleted_at` only where noted, all money `NUMERIC(12,2)`, all enums as native Postgres `ENUM` types.

### 3.1 Enums

```sql
CREATE TYPE artist_status   AS ENUM ('none','pending','approved','rejected');
CREATE TYPE application_status AS ENUM ('draft','submitted','under_review','approved','rejected');
CREATE TYPE listing_type    AS ENUM ('sale','auction','display');
CREATE TYPE artwork_status  AS ENUM ('draft','pending_review','published','reserved','sold','unlisted','removed');
CREATE TYPE auction_status  AS ENUM ('scheduled','live','closed_won','closed_reserve_not_met','cancelled');
CREATE TYPE order_status    AS ENUM ('pending_payment','paid','cancelled','refunded','fulfilled');
CREATE TYPE order_source    AS ENUM ('direct','auction');
CREATE TYPE payment_status  AS ENUM ('created','authorized','captured','failed','refunded');
```

### 3.2 users

```sql
CREATE TABLE users (
  id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  email           CITEXT NOT NULL UNIQUE,
  password_hash   TEXT,                          -- NULL for OAuth-only accounts
  must_change_password BOOLEAN NOT NULL DEFAULT false, -- admin-issued temp password
  full_name       TEXT NOT NULL,
  avatar_url      TEXT,
  location        TEXT,
  phone           TEXT,
  is_admin        BOOLEAN NOT NULL DEFAULT false,
  artist_status   artist_status NOT NULL DEFAULT 'none',
  email_verified_at TIMESTAMPTZ,
  last_login_at   TIMESTAMPTZ,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX users_artist_status_idx ON users(artist_status);
```

### 3.3 artist_profiles — created on approval, 1:1 with users

```sql
CREATE TABLE artist_profiles (
  id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id         UUID NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
  display_name    TEXT NOT NULL,
  slug            TEXT NOT NULL UNIQUE,
  primary_medium  TEXT NOT NULL,
  years_practising SMALLINT,
  statement       TEXT,
  website_url     TEXT,
  instagram       TEXT,
  cover_image_url TEXT,
  licence_accepted_at   TIMESTAMPTZ,   -- rule 10i: licence statement confirmed (NULL until then)
  licence_terms_version TEXT,
  tier_override   TEXT CHECK (tier_override IN ('master', 'emerging')),  -- NULL = automatic
  is_featured     BOOLEAN NOT NULL DEFAULT false,
  approved_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
```

The artist tier (rule 10h) is derived from `years_practising` and `tier_override`, never stored.

### 3.4 artist_applications + application_works

```sql
CREATE TABLE artist_applications (
  id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id         UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  status          application_status NOT NULL DEFAULT 'draft',
  full_name       TEXT NOT NULL,
  location        TEXT NOT NULL,
  primary_medium  TEXT NOT NULL,
  years_practising SMALLINT,
  website_url     TEXT,
  instagram       TEXT,
  statement       TEXT,
  submitted_at    TIMESTAMPTZ,
  reviewed_at     TIMESTAMPTZ,
  reviewed_by     UUID REFERENCES users(id),
  rejection_reason TEXT,
  licence_accepted_at   TIMESTAMPTZ,   -- copied to artist_profiles on approval (rule 10i)
  licence_terms_version TEXT,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- rule 3: only one open application per user
CREATE UNIQUE INDEX one_open_application_per_user
  ON artist_applications(user_id)
  WHERE status IN ('draft','submitted','under_review');

CREATE TABLE application_works (
  id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  application_id  UUID NOT NULL REFERENCES artist_applications(id) ON DELETE CASCADE,
  slot_index      SMALLINT NOT NULL CHECK (slot_index BETWEEN 0 AND 2),
  title           TEXT NOT NULL,
  year            SMALLINT,
  medium          TEXT,
  dimensions      TEXT,
  image_url       TEXT NOT NULL,   -- external link, or the full-size URL of an uploaded photo
  preview_url         TEXT,        -- uploaded photos only (800px WebP); storage_* mirror artwork_images
  storage_provider    TEXT,
  storage_key         TEXT,
  preview_storage_key TEXT,
  protected_at        TIMESTAMPTZ, -- watermarked (see artwork_images.protected_at)
  original_storage_provider TEXT,   -- private original (rule 10l); mirrors artwork_images
  original_storage_key      TEXT,
  original_width_px         INTEGER,
  original_height_px        INTEGER,
  original_size_bytes       INTEGER,
  UNIQUE (application_id, slot_index)
);
```

### 3.5 artworks + artwork_images

```sql
CREATE TABLE artworks (
  id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  artist_id       UUID NOT NULL REFERENCES artist_profiles(id) ON DELETE RESTRICT,
  title           TEXT NOT NULL,
  slug            TEXT NOT NULL UNIQUE,
  description     TEXT,                    -- the "Story" tab
  year            SMALLINT,
  medium          TEXT,                    -- "Acrylic on canvas"
  dimensions      TEXT,                    -- "36 x 34 inches" (free text; see note)
  width_cm        NUMERIC(8,2),            -- optional structured form, for filtering
  height_cm       NUMERIC(8,2),
  category        TEXT,                    -- painting / drawing / mixed media / photography
  subject         TEXT,                    -- what it depicts, fixed list (rule 10m)
  series          TEXT,                    -- artist's series name, max 100 (rule 10m)
  listing_type    listing_type NOT NULL DEFAULT 'display',
  status          artwork_status NOT NULL DEFAULT 'draft',
  price           NUMERIC(12,2),           -- required when listing_type='sale'
  sold            BOOLEAN NOT NULL DEFAULT false,
  sold_price      NUMERIC(12,2),
  sold_at         TIMESTAMPTZ,
  listing_type_before_sale listing_type,   -- what the sale replaced (rule 20), to undo a mistake
  price_before_sale NUMERIC(12,2),
  primary_image_url TEXT,                  -- denormalised for card grids
  view_count      INTEGER NOT NULL DEFAULT 0,
  published_at    TIMESTAMPTZ,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  deleted_at      TIMESTAMPTZ,
  original_filename TEXT,                  -- bulk-uploaded photo's name, for CSV matching only
  review_note     TEXT,                    -- why it was sent back; only on a draft
  submitted_at    TIMESTAMPTZ,             -- when it entered the review queue
  display_priority SMALLINT NOT NULL DEFAULT 0, -- admin display order, -100..100 (rule 10i)
  CONSTRAINT artworks_display_priority_range CHECK (display_priority BETWEEN -100 AND 100),
  CONSTRAINT artworks_subject_values CHECK (subject IN ('Landscape','Nature','Portrait','Figurative',
    'Abstract','Still life','Cityscape','Spiritual','Other')),
  CONSTRAINT sale_needs_price CHECK (listing_type <> 'sale' OR price IS NOT NULL),
  CONSTRAINT display_has_no_price CHECK (listing_type <> 'display' OR price IS NULL)
);
CREATE INDEX artworks_browse_idx ON artworks(status, listing_type, published_at DESC)
  WHERE deleted_at IS NULL;
CREATE INDEX artworks_artist_idx ON artworks(artist_id, status);

CREATE TABLE artwork_images (
  id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  artwork_id      UUID NOT NULL REFERENCES artworks(id) ON DELETE CASCADE,
  url             TEXT NOT NULL,
  alt_text        TEXT,
  sort_order      SMALLINT NOT NULL DEFAULT 0,
  is_primary      BOOLEAN NOT NULL DEFAULT false,
  width_px        INTEGER,
  height_px       INTEGER,
  protected_at    TIMESTAMPTZ      -- watermark + copyright tag baked in; NULL = legacy image
);
CREATE UNIQUE INDEX one_primary_image_per_artwork
  ON artwork_images(artwork_id) WHERE is_primary;

-- Proof-of-origin registry (rule 10k, issue #111). Admin-only data; never in a public response.
-- The rows outlive the image they describe (ON DELETE SET NULL; artwork_id and artist_profile_id
-- are plain copies without a foreign key), so a takedown can still name the artist.
CREATE TABLE image_fingerprints (
  id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  artwork_image_id    UUID REFERENCES artwork_images(id) ON DELETE SET NULL,
  application_work_id UUID REFERENCES application_works(id) ON DELETE SET NULL, -- until approval links the artwork image
  artwork_id          UUID,
  artist_profile_id   UUID,
  algorithm           TEXT NOT NULL CHECK (algorithm IN ('mark-v1', 'phash64-v1')),
  hash                TEXT NOT NULL,   -- mark-v1: 12 hex chars (id in the pixels); phash64-v1: 16 hex chars
  source              TEXT NOT NULL DEFAULT 'upload' CHECK (source IN ('upload', 'reprocess', 'backfill')),
  created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (artwork_image_id, algorithm, hash)
  -- plus the length CHECK per algorithm, and:
);
CREATE UNIQUE INDEX uq_image_fingerprints_mark ON image_fingerprints(hash) WHERE algorithm = 'mark-v1';
```
`source = 'backfill'` rows were computed later from a stored file, so their `created_at` is not the upload date.

**Slugs (decided, issue #55):** an artwork's `slug` is regenerated when its title changes only while
it has never been published. `published_at` is set at first publish and never cleared; once set,
the slug never changes, including after unlist and republish. Every title edit goes through one
service function, so the rule holds for admin, bulk, CSV and studio edits.

### 3.6 auctions + bids

```sql
CREATE TABLE auctions (
  id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  artwork_id      UUID NOT NULL REFERENCES artworks(id) ON DELETE CASCADE,
  status          auction_status NOT NULL DEFAULT 'scheduled',
  starting_price  NUMERIC(12,2) NOT NULL,
  reserve_price   NUMERIC(12,2) NOT NULL,
  bid_increment   NUMERIC(12,2) NOT NULL DEFAULT 500,
  starts_at       TIMESTAMPTZ NOT NULL,
  ends_at         TIMESTAMPTZ NOT NULL,
  current_bid     NUMERIC(12,2),           -- denormalised highest bid
  bid_count       INTEGER NOT NULL DEFAULT 0,
  winning_bid_id  UUID,                    -- FK added after bids table
  closed_at       TIMESTAMPTZ,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT auction_window CHECK (starts_at < ends_at)
);
-- rule 8: at most one non-terminal auction per artwork
CREATE UNIQUE INDEX one_open_auction_per_artwork
  ON auctions(artwork_id) WHERE status IN ('scheduled','live');
CREATE INDEX auctions_closing_idx ON auctions(status, ends_at);

CREATE TABLE bids (
  id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  auction_id      UUID NOT NULL REFERENCES auctions(id) ON DELETE CASCADE,
  bidder_id       UUID NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
  amount          NUMERIC(12,2) NOT NULL CHECK (amount > 0),
  is_retracted    BOOLEAN NOT NULL DEFAULT false,
  retracted_by    UUID REFERENCES users(id),
  retracted_at    TIMESTAMPTZ,
  placed_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX bids_auction_idx ON bids(auction_id, amount DESC, placed_at ASC);
CREATE UNIQUE INDEX bids_no_duplicate_amount
  ON bids(auction_id, amount) WHERE NOT is_retracted;

ALTER TABLE auctions
  ADD CONSTRAINT auctions_winning_bid_fk
  FOREIGN KEY (winning_bid_id) REFERENCES bids(id);
```

### 3.7 orders + payments

```sql
CREATE TABLE orders (
  id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  order_number    TEXT NOT NULL UNIQUE,    -- e.g. CNV-2026-7K3QX9HM (random, unambiguous characters)
  buyer_id        UUID NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
  artwork_id      UUID NOT NULL REFERENCES artworks(id) ON DELETE RESTRICT,
  artist_id       UUID NOT NULL REFERENCES artist_profiles(id) ON DELETE RESTRICT,
  source          order_source NOT NULL,
  auction_id      UUID REFERENCES auctions(id),
  status          order_status NOT NULL DEFAULT 'pending_payment',
  amount          NUMERIC(12,2) NOT NULL,
  platform_fee    NUMERIC(12,2) NOT NULL DEFAULT 0,
  artist_payout   NUMERIC(12,2) NOT NULL DEFAULT 0,
  shipping_name   TEXT,
  shipping_phone  TEXT,                    -- added (issue #72): the owner ships and may need to call
  shipping_address JSONB,                  -- {line1, line2?, city, state, pincode, country 'IN'}
  payment_due_at  TIMESTAMPTZ,             -- rule 19 expiry window
  paid_at         TIMESTAMPTZ,
  fulfilled_at    TIMESTAMPTZ,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT auction_order_has_auction
    CHECK (source <> 'auction' OR auction_id IS NOT NULL)
);
CREATE UNIQUE INDEX one_live_order_per_artwork
  ON orders(artwork_id) WHERE status IN ('pending_payment','paid','fulfilled');
CREATE INDEX orders_buyer_idx ON orders(buyer_id, created_at DESC);
CREATE INDEX orders_artist_idx ON orders(artist_id, created_at DESC);

CREATE TABLE payments (
  id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  order_id        UUID NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
  provider        TEXT NOT NULL,           -- 'razorpay' | 'stripe' (TBD)
  provider_ref    TEXT,                    -- the Razorpay order id (unique per provider)
  provider_payment_id TEXT,                -- added (issue #72): the Razorpay payment id, set on capture
  status          payment_status NOT NULL DEFAULT 'created',
  amount          NUMERIC(12,2) NOT NULL,
  raw_payload     JSONB,                   -- webhook body, for reconciliation
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX payments_provider_ref_idx ON payments(provider, provider_ref);

-- added (issue #72): one payment row per order, and the ledger of processed webhook events
-- (the replay guard; an `outcome` starting `anomaly_` is something the admin should look at).
CREATE UNIQUE INDEX payments_order_id_key ON payments(order_id);
CREATE TABLE payment_events (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(), provider TEXT NOT NULL, event_id TEXT NOT NULL,
  event_type TEXT NOT NULL, order_id UUID REFERENCES orders(id) ON DELETE SET NULL,
  outcome TEXT NOT NULL, detail JSONB, created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (provider, event_id)
);
```

**Checkout (decided, issue #72).** Provider: Razorpay. Orders are charged to the owner's Razorpay account; there is no commission, no Razorpay Route or split, and no shipping integration. The owner ships manually and pays each artist manually after Razorpay settles, so `platform_fee` and `artist_payout` stay 0 and nothing reads them in v1. `orders.auction_id` has no foreign key until the auctions table exists.

- **Payment window: 30 minutes** (`PAYMENT_WINDOW`, rule 19). `expire_unpaid_orders` runs every 5 minutes in-process (Postgres advisory lock; the job is idempotent under row locks), and expiry also happens lazily when an artwork or the buyer's orders are read or purchased.
- **State machine:** `pending_payment` -> `paid` (capture confirmed, artwork `sold` through rule 20 with `sold_price` = amount charged) -> `fulfilled` (admin). `pending_payment` -> `cancelled` (expiry or admin). `paid`/`fulfilled` -> `refunded` (full `refund.processed`; the artwork stays `sold`, the admin decides whether to relist it).
- **Late payment:** a capture on an order already cancelled by expiry revives it (re-reserved, paid, sold) if the artwork is still `published` for sale, its artist is active and there is no live order. Otherwise the order stays `cancelled` and the captured payment is the "paid, needs refund" case: `orders.status = 'cancelled' AND payments.status = 'captured'`. The owner refunds in the Razorpay dashboard; `refund.processed` then sets the payment `refunded` and the order leaves the list.
- **Capture:** the Razorpay account must have payment capture set to **automatic**. The backend never captures; an `authorized` payment is treated as not paid yet.

**Overseas orders and shipping quotes (decided, issue #102).** Buyers outside India cannot use the
domestic checkout. They request a quote per order (`shipping_quotes`), the owner prices the shipping
in INR in the admin panel (or declines with a reason), and the buyer pays through the same checkout.
`orders` gains `shipping_amount NUMERIC(12,2) NOT NULL DEFAULT 0`, `shipping_country TEXT NOT NULL
DEFAULT 'IN'` and `quote_id` (FK, RESTRICT), with `CHECK (shipping_amount >= 0 AND shipping_amount <
amount)`. **`orders.amount` is the total charged**; the artwork's `sold_price` is `amount -
shipping_amount`.

```sql
CREATE TABLE shipping_quotes (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  buyer_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  artwork_id UUID NOT NULL REFERENCES artworks(id) ON DELETE RESTRICT,
  status TEXT NOT NULL DEFAULT 'requested',   -- requested | quoted | declined | expired | closed | cancelled | paid
  shipping_name TEXT NOT NULL, shipping_phone TEXT NOT NULL,   -- phone with country code
  shipping_address JSONB NOT NULL,            -- {line1, line2, city, state, postal_code, country}
  country TEXT NOT NULL,                      -- ISO alpha-2, CHECK <> 'IN'
  artwork_price NUMERIC(12,2), shipping_amount NUMERIC(12,2),   -- fixed when quoted; > 0
  owner_note TEXT, decline_reason TEXT,
  quoted_at TIMESTAMPTZ, expires_at TIMESTAMPTZ, quoted_by UUID REFERENCES users(id) ON DELETE SET NULL,
  duties_accepted_at TIMESTAMPTZ, created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);  -- CHECK: quoted/paid rows have both amounts and expires_at
CREATE UNIQUE INDEX one_open_quote_per_buyer_artwork ON shipping_quotes(buyer_id, artwork_id)
  WHERE status IN ('requested','quoted');
```

- **State machine:** `requested` -> `quoted` (owner; fixes price + shipping, valid 7 days) -> `paid`
  (its order is paid, including a late payment that revives the order). `requested`/`quoted` ->
  `declined` (owner, with a reason; refused while the quote's order awaits payment), `cancelled`
  (the buyer, `POST /me/shipping-quotes/{id}/cancel`; refused while the quote's order awaits
  payment, idempotent, frees the open-quote slot), `expired` (7 days after quoting, not while its
  order awaits payment; or an unanswered `requested` quote after 14 days, which notifies the
  buyer), `closed` (the artwork is sold,
  unlisted, removed, no longer a fixed-price sale, its artist or the buyer is deactivated; the buyer
  is notified). A quote does not reserve the artwork. At most one open quote per buyer and artwork,
  at most 5 open per buyer.
- **Amounts:** the server computes everything. Artwork price (read from the artwork under its row
  lock) and shipping (owner's form) are stored on the quote when it is sent; the order total is
  their sum. `purchase`/`order` requests carry no price; the Razorpay order is created for the stored
  total; `settle_captured_payment` checks the captured amount and currency against `orders.amount`
  exactly in paise, so a payment of the artwork price alone is an `anomaly_amount_mismatch` (order
  not paid, shown under "Paid, needs refund").
- **Locks:** buyer row (NO KEY UPDATE, open-quote limit) -> artwork -> order -> quote. Quote changes
  always hold the artwork lock. A sale (any order paid) closes the other open quotes in the same
  transaction; other withdrawals are caught by `set_artwork_status`/`delete_artwork` immediately and
  otherwise by the 5-minute job and by reads of quotes.
- **Late payment on a declined quote** is `needs_refund`, not revived.
- Duties and local taxes are the buyer's (ticked via `accept_duties` before paying; recorded in
  `duties_accepted_at`). Currency is INR.

### 3.8 wishlists, exhibitions, testimonials, notifications

```sql
CREATE TABLE wishlist_items (
  user_id         UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  artwork_id      UUID NOT NULL REFERENCES artworks(id) ON DELETE CASCADE,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (user_id, artwork_id)
);
-- Built (migration e3c7a9b1d5f2) plus: CREATE INDEX wishlist_items_user_recent
--   ON wishlist_items (user_id, created_at DESC, artwork_id DESC);

CREATE TABLE exhibitions (
  id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  title           TEXT NOT NULL,
  slug            TEXT NOT NULL UNIQUE,
  description     TEXT,
  cover_image_url TEXT,
  vr_tour_url     TEXT,                    -- Artsteps URL used by the VR block (vendor_embed galleries)
  viewer_kind     TEXT NOT NULL DEFAULT 'vendor_embed'
                  CHECK (viewer_kind IN ('vendor_embed', 'first_party')),
  sort_order      SMALLINT NOT NULL DEFAULT 0,   -- button order on the galleries page
  curator_id      UUID REFERENCES users(id),
  starts_on       DATE,
  ends_on         DATE,
  is_published    BOOLEAN NOT NULL DEFAULT false,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  CHECK (viewer_kind <> 'vendor_embed' OR vr_tour_url IS NOT NULL)
);
-- A first_party exhibition cannot be published with zero artworks (service-layer rule).

CREATE TABLE exhibition_artworks (
  exhibition_id   UUID NOT NULL REFERENCES exhibitions(id) ON DELETE CASCADE,
  artwork_id      UUID NOT NULL REFERENCES artworks(id) ON DELETE CASCADE,
  wall_position   SMALLINT,
  PRIMARY KEY (exhibition_id, artwork_id)
);

CREATE TABLE testimonials (
  id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  author_name     TEXT NOT NULL,
  author_role     TEXT,
  avatar_url      TEXT,
  quote           TEXT NOT NULL,
  sort_order      SMALLINT NOT NULL DEFAULT 0,
  is_published    BOOLEAN NOT NULL DEFAULT true
);

CREATE TABLE notifications (
  id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id         UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  kind            TEXT NOT NULL,           -- outbid | auction_won | application_approved | order_paid …
  dedupe_key      TEXT,                    -- names the causing event (issue #88)
  title           TEXT NOT NULL,
  body            TEXT,
  link_url        TEXT,
  read_at         TIMESTAMPTZ,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX notifications_unread_idx ON notifications(user_id, created_at DESC)
  WHERE read_at IS NULL;
-- Built (migration a9c4e1f7b3d2) plus:
--   CREATE INDEX notifications_user_recent ON notifications (user_id, created_at DESC, id DESC);
--   CREATE UNIQUE INDEX notifications_dedupe ON notifications (user_id, dedupe_key)
--     WHERE dedupe_key IS NOT NULL;

CREATE TABLE admin_messages (              -- issue #100 (migration d8f1b3a5c7e9)
  id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),  -- the send token: sends once
  sender_id       UUID REFERENCES users(id) ON DELETE SET NULL,
  sender_email    TEXT NOT NULL,
  title           TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 100),
  body            TEXT NOT NULL CHECK (length(body) BETWEEN 1 AND 500),
  link_url        TEXT,                    -- internal app path only
  audience        TEXT NOT NULL CHECK (audience IN ('everyone','artists','collectors','selected')),
  recipient_count INTEGER NOT NULL CHECK (recipient_count > 0),
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX admin_messages_recent ON admin_messages (created_at DESC, id DESC);

CREATE TABLE questions (                   -- issue #89 (migration b5d8f2a6c9e3)
  id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id         UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  artwork_id      UUID REFERENCES artworks(id) ON DELETE SET NULL,
  message         TEXT NOT NULL CHECK (length(message) BETWEEN 1 AND 2000),
  status          TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','answered','closed')),
  answer          TEXT,
  answered_at     TIMESTAMPTZ,
  answered_by     UUID REFERENCES users(id) ON DELETE SET NULL,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  CHECK (status <> 'answered' OR (answer IS NOT NULL AND answered_at IS NOT NULL))
);
CREATE INDEX questions_user_recent ON questions (user_id, created_at DESC, id DESC);
CREATE INDEX questions_status_recent ON questions (status, created_at DESC);

CREATE TABLE audit_log (
  id              BIGSERIAL PRIMARY KEY,
  actor_id        UUID REFERENCES users(id),
  action          TEXT NOT NULL,           -- 'auction.cancel', 'application.approve', …
  entity_type     TEXT NOT NULL,
  entity_id       UUID,
  metadata        JSONB,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
```

**Note on `dimensions`:** the design shows free text ("36 x 34 inches"). Keep the display string, but also store `width_cm`/`height_cm` so size filtering is possible later without a migration and backfill.

### 3.9 refresh_tokens — server-side session state

Access tokens stay stateless JWTs (15 min, no DB hit). Refresh tokens are **opaque random strings with a database record**, because §4.1 requires rotation and revocation and a stateless JWT can do neither: minting a replacement does not stop the old one validating until its own `exp`, and there is no record to flag on logout. For a platform where a session can place binding bids and start payments, a logged-out or stolen token must stop working immediately.

```sql
CREATE TABLE refresh_tokens (
  id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id         UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  token_hash      TEXT NOT NULL UNIQUE,    -- SHA-256 of the opaque token; never store the token
  family_id       UUID NOT NULL,           -- constant across a rotation chain (one login = one family)
  parent_id       UUID REFERENCES refresh_tokens(id) ON DELETE SET NULL,
  expires_at      TIMESTAMPTZ NOT NULL,
  revoked_at      TIMESTAMPTZ,
  revoked_reason  TEXT,                    -- rotated | logout | reuse_detected | password_reset | admin
  user_agent      TEXT,
  ip_address      INET,
  created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  last_used_at    TIMESTAMPTZ
);
CREATE INDEX refresh_tokens_user_idx ON refresh_tokens(user_id)
  WHERE revoked_at IS NULL;
CREATE INDEX refresh_tokens_family_idx ON refresh_tokens(family_id);
CREATE INDEX refresh_tokens_expiry_idx ON refresh_tokens(expires_at)
  WHERE revoked_at IS NULL;
```

**Token format.** 32 bytes from `secrets.token_urlsafe`, not a JWT. Store only `sha256(token)`; compare with a constant-time digest match. Lifetime 7 days, sliding via rotation. Sent as an httpOnly, Secure, `SameSite=Lax` cookie scoped to `/api/v1/auth`.

**Rotation with reuse detection** (rule 24 below):
1. Look up `sha256(incoming)`. Not found, expired, or `revoked_at` set with reason `rotated` → the token was replayed. Revoke **the entire family** (`family_id`) and return 401 `session_revoked`; the client must log in again.
2. Otherwise mark the row `revoked_at = now(), revoked_reason = 'rotated'`, insert a child row with the same `family_id` and `parent_id` pointing at it, and return a new access token plus the new cookie.
3. Wrap steps 1–2 in one transaction with `SELECT ... FOR UPDATE` on the row — two parallel refreshes from the same client must not both succeed and mutually revoke the session.

**Revocation triggers.** Every one of these writes `revoked_at`:

| Event | Scope |
| --- | --- |
| `POST /auth/logout` | the presented token |
| `POST /auth/logout-all` | every unrevoked token for the user |
| Password reset completed | every token for the user |
| Password changed (`/auth/password/change`) | every token for the user, then one new session for the caller (reason `password_change`) |
| Password set (`/auth/password/set`) | same as a password change (reason `password_change`) |
| Google sign-in on an account with a temporary password | every earlier token for the user (reason `google_link`) |
| Google sign-in links a non-admin password account with `email_verified_at` NULL | password cleared; every earlier token for the user (reason `google_link`) |
| Reuse detected | the whole `family_id` |
| Admin suspends a user | every token for the user |
| Email changed | every token for the user |

**Cleanup.** A daily job deletes rows where `expires_at < now() - interval '30 days'`; keep the recent revoked ones so reuse detection and the session list still work.

**Access-token staleness.** Because access tokens carry `artist_status` and `is_admin` as claims, a privilege change (artist approval, admin grant, suspension) does not take effect until the next refresh — at most 15 minutes. Acceptable for approval; **not** acceptable for suspension, so any endpoint that mutates money or listings re-reads the user row rather than trusting the claim. Simplest correct rule: **treat claims as a display hint, re-check authorisation from the database on every write.**

---

## 4. API — FastAPI routes

Base path `/api/v1`. JSON only. Auth via a stateless JWT access token (15 min, `Authorization: Bearer`) plus an opaque single-use refresh token backed by the `refresh_tokens` table (§3.9) in an httpOnly cookie. All list endpoints are cursor-paginated: `?limit=24&cursor=<opaque>` → `{ "items": [...], "next_cursor": "..." }`. Errors are RFC 7807 problem+json: `{ "type", "title", "status", "detail", "errors": {field: [msg]} }`.

### 4.1 Auth
The `user` object returned by register, login, google and password change/set, and `/auth/me`, carries `has_password: bool` (true iff `password_hash` is set; the hash is never exposed). The UI uses it to offer "Set a password" or "Change password".

**Fixed user-facing copy for checkout** (issue #72; reuse verbatim): `This artwork is no longer available`, `You can't buy your own artwork`, `This artwork is not for sale at a fixed price`, `Payments are not available yet`, `Payments are temporarily unavailable. Please try again in a moment.`, `The payment could not be started. Please try again.`, `Payment verification failed`, `The payment details do not match this order`, `The payment was not completed`, `Your payment was received, but this order had expired and the artwork is no longer available. We will refund you.`

**Fixed user-facing copy for auth** (§4.6 holds only the artist-application copy, so the auth strings are listed here; reuse verbatim): `Invalid email or password`, `Google sign-in failed`, `Google sign-in is not configured`, `Google sign-in is temporarily unavailable`, `Current password is incorrect`, `This account has no password because it signs in with Google. Use Google sign-in instead.`, `This account already has a password. Use change password instead.`, `New password must be different from your current password`, `Password must not be empty`, `Password must be at least 8 characters`, `Password must be at most 128 characters`.

| Method | Path | Notes |
| --- | --- | --- |
| POST | `/auth/register` | `{email, password, full_name}` → user + tokens. Password policy: 8 to 128 characters (shared with `/auth/password/change`); violations answer 422 with a string `detail` |
| POST | `/auth/login` | `{email, password}` |
| POST | `/auth/google` | `{id_token}` (Google Identity Services ID token) → like login. Verifies signature, audience (`GOOGLE_CLIENT_ID`), issuer, expiry and `email_verified`; 401 otherwise. New email: user with no password. Existing email: link, never duplicate. An unused temporary password is removed on linking. So is the password of a non-admin account whose `email_verified_at` is NULL, with all earlier sessions revoked (admins exempt). Linking sets `email_verified_at`. Never grants admin. 503 while `GOOGLE_CLIENT_ID` is unset |
| POST | `/auth/refresh` | Reads the httpOnly cookie. Rotates single-use per §3.9: revokes the presented token, issues a child in the same family. 401 `session_revoked` on replay (whole family revoked) or expiry |
| POST | `/auth/logout` | Revokes the presented refresh token server-side and clears the cookie |
| POST | `/auth/logout-all` | **Auth.** Revokes every unrevoked refresh token for the user |
| GET | `/auth/sessions` | **Auth.** Active sessions from `refresh_tokens` (created, last used, user agent, IP) for the account Profile tab |
| DELETE | `/auth/sessions/{id}` | **Auth.** Revoke one session |
| POST | `/auth/password/set` | **Auth.** `{google_credential, new_password}` for an account with no password (Google-only, or password cleared by Google linking). `google_credential` is a Google ID token, verified like `/auth/google`; its email must match the caller's (case-insensitive) and its `iat` must be at most 5 minutes old (and not in the future beyond 10 s of clock skew), else 401 `Google sign-in failed` (bad, expired, stale and other-account tokens are not told apart). Check order: Bearer 401, 503 if `GOOGLE_CLIENT_ID` unset, credential 401, deactivated 401, account already has a password 400 `This account already has a password. Use change password instead.`, password policy 422 (shared with `/auth/password/change`). Success: like login; sets `email_verified_at` if empty (so a later Google sign-in does not clear the new password), revokes every refresh token (reason `password_change`), starts a fresh session. Row-locked. Not in the `must_change_password` allow-list (such accounts have a password and use `/auth/password/change`) |
| POST | `/auth/password/change` | **Auth.** `{current_password, new_password}` → like login. Clears `users.must_change_password`, revokes all refresh tokens (reason `password_change`) and starts a fresh session. While `must_change_password` is true every other authenticated endpoint except `/auth/me`, `/auth/logout`, `/auth/refresh` answers 403 `password_change_required` |
| POST | `/auth/password/forgot` · `/auth/password/reset` | Emailed single-use token; a completed reset revokes all refresh tokens |
| GET | `/auth/me` | Current user incl. `artist_status`, `is_admin`, `has_password`, `artist_profile_id` — the front end gates `/studio` on this |

### 4.2 Public catalogue
| Method | Path | Notes |
| --- | --- | --- |
| GET | `/artworks` | Filters: `listing_type`, `category`, `subject` (rule 10m), `artist_id`, `min_price`, `max_price`, `tier=master\|emerging`, `q`, `sort=newest\|price_asc\|price_desc\|ending_soon`. Only `status IN ('published','reserved','sold')` |
| GET | `/artworks/{slug}` | Full detail incl. images, artist summary, and embedded auction (current bid, bid count, `ends_at`); `subject`, `series`, `series_artworks` (rule 10m) |
| GET | `/artworks/subjects` | All subjects with public work counts (rule 10m) |
| GET | `/artworks/featured` | Powers the home page: returns `{sale: [...3], auction: [...3], display: [...3]}` in one call |
| GET | `/artists` · `/artists/{slug}` | Artist directory and profile with their published works. Only publicly visible artists (rule 10f); others are absent / `404`. Both include the artist's nullable `avatar_url` and effective `tier` (rule 10h); `/artists` takes `tier=master\|emerging` |
| GET | `/exhibitions` · `/exhibitions/{slug}` | VR gallery listings. Each gallery has a `viewer_kind` (`vendor_embed` returns `vr_tour_url`; `first_party` returns `artworks[]` ordered by `wall_position`, and the frontend builds buy links from artwork `slug`). Ordered by `sort_order`. Guests may open only the first published gallery, in full; the others are returned `locked` (rule 10g). Detail in `docs/API_REFERENCE.md` |
| GET | `/testimonials` | Home page |

### 4.3 Auctions & bidding
| Method | Path | Notes |
| --- | --- | --- |
| GET | `/auctions?tab=live\|upcoming\|closed` | Powers the Bidding screen |
| GET | `/auctions/{id}` | Includes `min_next_bid` — the front end should display the server's number, not compute it |
| GET | `/auctions/{id}/bids` | Bid history; bidder names masked to initials (`A. Reyes`) unless it's you (`You`) |
| POST | `/auctions/{id}/bids` | **Auth.** `{amount}`. Requires `Idempotency-Key` header. 201 on success; 409 `bid_too_low` with `min_next_bid`, 409 `auction_closed`, 403 `own_artwork` |
| WS | `/ws/auctions/{id}` | Pushes `bid_placed`, `auction_closing`, `auction_closed`. Front end falls back to 5s polling |

The prototype's countdown is client-side from `ends_at`; keep that, but treat the server's `status` as authoritative.

### 4.4 Buyer account
| Method | Path | Notes |
| --- | --- | --- |
| GET | `/me/bids?tab=active\|won\|lost` | The account "Biddings" tab |
| GET | `/me/orders` · `/me/orders/{id}` | Orders tab |
| POST/GET | `/me/shipping-quotes` · POST `/me/shipping-quotes/{id}/cancel` · POST `/me/shipping-quotes/{id}/order` | Overseas shipping quotes (issue #102, see 3.7 and `docs/API_REFERENCE.md`): request (`201`, same request again `200`), own list, cancel (`200`), and pay a quoted one (`{accept_duties: true}`, returns the same `{order, razorpay}` as purchase) |
| GET/POST/DELETE | `/me/wishlist` · `/me/wishlist/{artwork_id}` | Wishlist toggle. Built: POST idempotent `200 {artwork_id, in_wishlist}`, DELETE idempotent `204`, GET cursor-paginated newest-added first; 500 items per user (`409 Your wishlist is full`); only publicly visible works can be added (`404 Artwork not found`). `in_wishlist` on every card reflects the signed-in caller. |
| GET/PATCH | `/me/profile` | Profile tab |
| GET | `/me/notifications` · POST `/me/notifications/read` | In-app notifications (issue #88). GET cursor-paginated newest first, `{items: [{id, kind, title, body, link_url, read_at, created_at}], next_cursor, unread_count}`. POST `{ids?: [...]}` marks the caller's own rows read (no `ids` = all), `204` |
| GET/POST | `/me/questions` | Ask a question (issue #89). POST `{message, artwork_id?}` (1 to 2000 characters) `201`; `409` at 5 unanswered questions; `404` for a work that is not public. GET cursor-paginated, own only: `{items: [{id, message, artwork: {slug, title} or null, status: open, answered or closed, answer, answered_at, created_at}], next_cursor}` |

One answer per question; a follow-up is a new question.

**Notification events** (issue #88). In-app only; email and WhatsApp are issue #90. One service function creates them, in the same transaction as the event, and a retried request or webhook never creates a second one.

| Who | When | `link_url` |
| --- | --- | --- |
| Applicant | application approved; rejected (with the reason) | `/studio`; `/become-an-artist` |
| Artist | a submitted work approved and published, or sent back | `/studio/artworks/{id}` |
| Artist | her work sold (paid order). No buyer details | `/studio/orders` |
| Buyer | order paid, fulfilled, cancelled (admin or unpaid expiry), refunded (full) | `/orders/{id}` |
| Buyer | shipping quote ready, declined, closed, or a request expired unanswered (issue #102) | `/quotes` |
| User | her question was answered | `/questions` |

### 4.5 Checkout
| Method | Path | Notes |
| --- | --- | --- |
| POST | `/artworks/{id}/purchase` | Fixed price only. Creates order (`pending_payment`), reserves the artwork, returns a payment intent. Idempotent per artwork+user |
| POST | `/orders/{id}/pay` | `{razorpay_payment_id, razorpay_order_id, razorpay_signature}`. Verifies the Checkout signature, then fetches the payment from Razorpay and checks status, amount, currency and order id before marking paid. `200` paid; `202` still pending (Razorpay unreachable or payment not captured yet; the webhook finishes it) |
| POST | `/webhooks/payments/{provider}` | Signature-verified. Drives `payments.status` → `orders.status`. Must be idempotent on `provider_ref` |

### 4.6 Artist application
| Method | Path | Notes |
| --- | --- | --- |
| GET | `/me/artist-application` | Current application + its three slots (the `apply` screen reads this) |
| POST | `/me/artist-application` | Creates/updates the draft |
| PUT | `/me/artist-application/works/{slot}` | Sets slot 0–2 `{title, year, medium, dimensions, image_url}` |
| DELETE | `/me/artist-application/works/{slot}` | Clears a slot (and deletes its uploaded files) |
| POST | `/me/artist-application/works/{slot}/image` | Multipart field `file` (JPEG/PNG/WebP, 15 MB, 40 MP; same pipeline and error copy as artwork images). Slot 0–1, draft only; creates a title-less slot if empty, replaces and cleans up an existing photo. `DELETE` on the same path clears the slot. On approval the uploaded images are shared with the draft artworks (same storage objects); on rejection the files are deleted and `image_url` blanked |
| POST | `/me/artist-application/submit` | Validates rules 1–3, sets `pending`. 422 with `{"works": ["You can add up to 2 works."]}` / `{"phone": ["Tell us your phone number."]}` / `{"full_name": ["Tell us your name."]}`. Admin panel: `GET /admin/applications/count` (session-gated JSON `{"count": n}`, submitted + under_review) feeds the waiting badge on the Applications nav link |

### 4.6a Artist profile (requires `artist_status = 'approved'`)
| Method | Path | Notes |
| --- | --- | --- |
| GET | `/me/artist-profile` | Own profile: display name, slug, primary medium, years practising, statement, website, instagram, location, `avatar_url`, `cover_image_url`. 403 `Artist access required` if not approved; 404 if no profile |
| PATCH | `/me/artist-profile` | Display name (slug never changes), primary medium, years practising, statement, website (https only), instagram, location. 422 `{field: [message]}`, 4.6 copy where it applies |
| PUT | `/me/artist-profile/photo` | Multipart, one `file`. Replaces `users.avatar_url`; the old object is deleted only if under this environment's own prefix |

### 4.7 Artist Studio (requires `artist_status = 'approved'`)
| Method | Path | Notes |
| --- | --- | --- |
| GET | `/studio/overview` | Stat cards + recent activity in one call |
| GET | `/studio/artworks?listing_type=` | My Artworks, with filter chips |
| GET | `/studio/series` | The artist's own series names (rule 10m) |
| POST | `/studio/artworks` | Create (draft, `display`, no price) |
| GET | `/studio/artworks/{id}` | One of my artworks with all editable fields (edit form), plus `approved` and `review_note` |
| PATCH | `/studio/artworks/{id}` | Edit. `price` and `listing_type` are admin-only (422, rule 10b). 409 while in review (10c); approved works: description only (10d) |
| POST | `/studio/artworks/{id}/submit` · `/withdraw` | Into and out of the review queue (rule 10a) |
| POST | `/studio/artworks/{id}/publish` · `/unlist` | `publish` only republishes an approved, unlisted work; `unlist` from `published` |
| DELETE | `/studio/artworks/{id}` | Soft delete; blocked (409) once approved (which includes reserved and sold), and once bids exist |
| POST | `/studio/artworks/{id}/images` | Multipart, several files, processed server-side (EXIF strip, WebP full at 1600px and preview at 800px, watermark and copyright tag baked in (rule 10j); 15 MB, 40 MP, 12 per artwork). **Changed from presigned direct-to-S3** (issue #42): a presigned PUT would bypass processing |
| GET / PUT / POST / DELETE | `/studio/artworks/{id}/images` · `/images/order` · `/images/{image_id}/primary` · `/images/{image_id}` | List, reorder, set primary, delete. All photo changes are 409 while in review or once approved |
| POST | `/studio/artworks/{id}/auction` | Create auction `{starting_price, reserve_price, bid_increment, starts_at, ends_at}` |
| PATCH | `/studio/auctions/{id}` | Editable only while `bid_count = 0` |
| GET | `/studio/auctions` · `/studio/orders` · `/studio/exhibitions` | The remaining studio tabs |

### 4.8 Admin
| Method | Path | Notes |
| --- | --- | --- |
| GET | `/admin/applications?status=` | Review queue |
| POST | `/admin/applications/{id}/claim` | → `under_review` |
| POST | `/admin/applications/{id}/approve` | Runs rule 5 in one transaction |
| POST | `/admin/applications/{id}/reject` | `{reason}` — emailed to the user |
| GET/PATCH | `/admin/artworks` | Moderation |
| HTML panel | `/admin/notifications*` | Send notification (issue #100): title (100), message (500), optional internal link; to everyone, artists (have an artist profile), collectors (no artist profile) or picked users; active accounts only. Preview with recipient count, then send once. History and audit row. Each active artist on `/admin/artists` has a shortcut that opens the form with them picked. Kind `admin_message`, through the notification service; in-app only (email/WhatsApp: #90). Not part of the JSON API |
| HTML panel | `/admin/quotes*` | Shipping quotes (issue #102): requests with artwork, size, destination and buyer contact (nav badge = waiting), enter shipping in INR and an optional note (preview shows artwork + shipping = total, then send) or decline with a reason. Audit logged. Not part of the JSON API |
| HTML panel | `/admin/questions*` | User questions (issue #89): list filtered by status, detail (name, email, phone if known, artwork), reply once (notifies the user) or close without a reply. Nav badge with the open count. Not part of the JSON API |
| HTML panel | `/admin/reviews*` | Artwork review queue: approve with listing type and price, or send back with a note (rule 10a). Both are audit logged. Not part of the JSON API |
| HTML panel | `/admin/orders*` | Orders list with status filter and a "paid, needs refund" view, detail, mark fulfilled, cancel a pending order (both audit logged), CSV export. A reserved work with a pending order cannot be status-changed by hand. Not part of the JSON API; see `docs/API_REFERENCE.md` |
| POST | `/admin/auctions/{id}/cancel` · `/admin/bids/{id}/retract` | Rules 14, 9 |
| HTML panel | `/admin/artists*` | Admin-created artists (account + profile + photo + one-time temporary password), attach a profile to an existing buyer, reissue a temporary password. Not part of the JSON API; see `docs/API_REFERENCE.md` |
| HTML panel | `/admin/artists/{artist_profile_id}/edit` | Edit an existing artist's display name, primary medium, years practising, statement, location, tier (rule 10h) and photo (rules as `PATCH /me/artist-profile`). Slug, account email, website and Instagram are not touched. Refuses a stale form; audit logged. Not part of the JSON API |
| HTML panel | `/admin/artists/{artist_profile_id}/bulk-artworks*` | Bulk-add drafts from photos (12 per batch), review grid with per-row publish (rules 8, 10), CSV details import with preview. Not part of the JSON API; see `docs/API_REFERENCE.md` |
| HTML panel | `/admin/verify-image` | "Check an image" (rule 10k): upload a suspect image, read its hidden mark, match it against the fingerprint registry, download signed evidence (JSON or text). Session admin only, rate limited (10 per 10 minutes per admin), one check at a time, 15 MB. Not part of the JSON API, deliberately: nothing public can probe the mark |
| CRUD | `/admin/exhibitions` · `/admin/testimonials` | Content. **Not built as JSON:** galleries are managed through the HTML admin panel (`/admin/exhibitions*`, see `docs/API_REFERENCE.md`); testimonials have no admin yet |

### 4.9 Background jobs
| Job | Schedule | Does |
| --- | --- | --- |
| `open_scheduled_auctions` | every minute | `scheduled → live` at `starts_at` |
| `close_due_auctions` | every minute | Rule 16: settle, create order, notify |
| `expire_unpaid_orders` | every 5 min | Rule 19: release the artwork. Also expires old shipping quotes and closes those whose artwork was withdrawn (issue #102) |
| `send_outbid_notifications` | on bid (queue) | Notify the previous highest bidder |
| `auction_ending_soon` | every 15 min | 24h and 1h reminders to watchers |

---

## 5. Response shapes the front end needs

The design's artwork card needs exactly these fields, so return them from every list endpoint and avoid N+1 follow-ups:

```json
{
  "id": "…", "slug": "abstract-painting", "title": "Abstract Painting",
  "artist": { "slug": "elena-d-frost", "display_name": "Elena D' Frost" },
  "primary_image_url": "…", "primary_preview_url": "…", "medium": "Acrylic Painting", "dimensions": "36 x 34 inches",
  "year": 2025, "listing_type": "auction", "status": "published",
  "badge": "Live Auction",
  "price": null, "sold": false, "sold_price": null,
  "auction": { "id": "…", "current_bid": "16000.00", "bid_count": 14,
               "reserve_price": "12000.00", "min_next_bid": "16500.00",
               "ends_at": "2026-09-02T18:30:00Z", "status": "live" },
  "in_wishlist": true
}
```

`primary_preview_url` is the primary image's 800px preview, or `null` when none exists (external-URL images). `primary_image_url` stays the full-size URL. Every artwork card or list response carries both (issue #28), including the Studio and admin lists.

`badge` is derived server-side so the label/colour mapping lives in one place: `auction → "Live Auction"` (red `#C60000`), `sale → "For Sale"` (blue `#1E377B`), `sold → "Sold"` (`#444`, whatever the listing type), `display → "On Display"` (`#6A6A6A`).

Formatting stays on the client: INR `en-IN` with a `₹ ` prefix; countdown `Dd HH:MM:SS`. Send raw decimals and ISO 8601 UTC timestamps.

---

## 6. Non-functional requirements

- **Security:** Argon2id password hashing, refresh-token rotation with reuse detection (§3.9), rate limits on `/auth/*` (10/min/IP) and bidding (30/min/user), signed webhook verification, presigned uploads restricted to `image/jpeg|png|webp` ≤ 15 MB, EXIF stripped. Never expose bidder emails.
- **Concurrency:** bidding and fixed-price purchase both use row locks + unique partial indexes as the safety net (`one_live_order_per_artwork`, `bids_no_duplicate_amount`).
- **Performance:** catalogue list p95 < 300 ms; bid placement p95 < 200 ms. Cache `/artworks/featured` and `/testimonials` for 60 s; never cache auction state.
- **Images:** originals kept privately (rule 10l), display copies served through a CDN with derived sizes (card 640w, detail 1600w) in AVIF/WebP.
- **Observability:** structured JSON logs with request ids, Sentry, and an alert if `close_due_auctions` misses a cycle.
- **Testing:** pytest + factory fixtures; required cases — concurrent equal bids (one wins), bid at exactly `min_next_bid` (accepted), bid 1 rupee under (rejected), auction closing under reserve (no order), double purchase of one artwork (second gets 409), webhook replay (idempotent), approval creating three draft artworks, replaying a rotated refresh token (whole family revoked), refresh after logout (401), two parallel refreshes (one wins, session survives).

---

## 7. Suggested build order

1. Migrations for `users`, `artist_profiles`, `artworks`, `artwork_images`; auth + `/auth/me`.
2. Public catalogue endpoints; wire home, explore and artwork detail against real data.
3. Artist application + admin approval; the `artist_status` gate on `/studio`.
4. Studio artwork CRUD + image upload.
5. Auctions, bids, the closing worker, WebSocket updates; the Bidding screen.
6. Fixed-price checkout, payments webhook, orders on both sides.
7. Exhibitions, wishlist, notifications, testimonials.

---

## 8. Decisions still needed
1. ~~Payment provider.~~ **Resolved: Razorpay** (test mode first). Webhook: `POST /webhooks/payments/razorpay`.
2. ~~Platform commission rate and whether payouts are in v1 scope.~~ **Resolved: no commission and no payout accounting in v1.** The owner pays artists manually after Razorpay settles.
3. Auction payment window after winning (48h assumed) and the consequence of non-payment.
4. Whether display-only works from non-approved users are allowed at all (currently no — `artworks.artist_id` requires an `artist_profiles` row).
5. Anti-sniping extension: adopt now or later.
6. ~~VR: stay on Artsteps embeds, or build first-party rooms.~~ **Resolved: per-gallery kind, `vendor_embed` or `first_party`, mixed freely** (see `docs/superpowers/specs/2026-11-22-vr-galleries-design.md`).
