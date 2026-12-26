# Canvico Backend — API Reference (for frontend integration)

**Last verified against:** `main` @ PR #14 (2026-09-06) — cross-checked against the live
deployment via a full smoke test (register → login → apply → submit → admin approve/reject →
artwork status change → publish → browse via the new public catalogue endpoints → paginate →
error cases), not just read off the code.
**Live environment:** https://picasso-backend-production.up.railway.app
**Base path:** `/api/v1` (health check is the one exception, at root `/health`)
**Full spec of record:** [`docs/PRD.md`](./PRD.md) — this document is a snapshot of *what's actually
deployed right now* vs. what PRD §4 still calls for. When the two disagree, PRD.md is the target;
this file tracks progress toward it.

Status legend: ✅ implemented & deployed · 🚧 not built yet · ⚠️ implemented but diverges from PRD

---

## 1. What's live right now

Auth (including login), the artist-application submission flow, the admin approval flow
(JSON + an HTML admin panel), and the public catalogue (artworks + artists browsing) all exist
and are deployed, as are the public VR galleries (`/exhibitions`). Fixed-price checkout (orders, Razorpay) is built (see "Checkout and orders" in section 3). The wishlist (heart) is built (`/me/wishlist*`, see "Wishlist" in section 3). In-app notifications are built (`/me/notifications`, see "Notifications" in section 3). Ask a question is built (`/me/questions`, see "Questions" in section 3). There is still
no auction or notification model/endpoint in the codebase.

| Method | Path | Status |
| --- | --- | --- |
| POST | `/api/v1/auth/register` | ✅ |
| POST | `/api/v1/auth/login` | ✅ |
| POST | `/api/v1/auth/google` | ✅ (see §3; `503` until `GOOGLE_CLIENT_ID` is set) |
| GET | `/api/v1/auth/me` | ✅ |
| POST | `/api/v1/auth/refresh` | ✅ |
| POST | `/api/v1/auth/logout` | ✅ |
| POST | `/api/v1/auth/password/change` | ✅ (temporary-password flow, see §3) |
| POST | `/api/v1/auth/password/set` | ✅ (Google-only accounts set a first password, see §3) |
| POST | `/api/v1/auth/logout-all` | ✅ |
| GET | `/api/v1/auth/sessions` | ✅ |
| DELETE | `/api/v1/auth/sessions/{id}` | ✅ |
| POST | `/api/v1/auth/check-email` | ✅ (not in PRD — added for frontend form validation) |
| GET | `/health` | ✅ |
| POST | `/api/v1/auth/password/forgot` · `/reset` | 🚧 not built — needs an email-provider decision first |
| GET / PATCH | `/api/v1/me/artist-profile` | ✅ (approved artists, see §3) |
| PUT | `/api/v1/me/artist-profile/photo` | ✅ (see §3) |
| GET | `/api/v1/studio/overview` | ✅ (approved artists, see §3) |
| GET / POST | `/api/v1/studio/artworks` | ✅ (see §3) |
| GET / PATCH / DELETE | `/api/v1/studio/artworks/{id}` | ✅ (see §3) |
| POST | `/api/v1/studio/artworks/{id}/submit` · `/withdraw` | ✅ (see §3, artwork approval) |
| POST | `/api/v1/studio/artworks/{id}/publish` · `/unlist` | ✅ (see §3) |
| GET / POST / PUT / DELETE | `/api/v1/studio/artworks/{id}/images*` | ⚠️ multipart upload instead of PRD's original presigned PUT (see §3) |
| GET / POST | `/api/v1/me/artist-application` | ✅ (see §3) |
| PUT / DELETE | `/api/v1/me/artist-application/works/{slot}` | ✅ (see §3) |
| POST / DELETE | `/api/v1/me/artist-application/works/{slot}/image` | ✅ (see §3) |
| POST | `/api/v1/me/artist-application/submit` | ✅ (see §3) |
| GET | `/api/v1/admin/applications` | ✅ (see §3) |
| POST | `/api/v1/admin/applications/{id}/claim` · `/approve` · `/reject` | ✅ (see §3) |
| GET | `/api/v1/admin/artworks` | ✅ (see §3) |
| PATCH | `/api/v1/admin/artworks/{id}` | ✅ (see §3, now enforces PRD rule 10 when publishing) |
| GET/POST | `/admin/*` (HTML admin panel, not part of the JSON API; includes `/admin/exhibitions*` for VR galleries) | ✅ (see §3) |
| GET | `/api/v1/artworks` | ✅ (see §3 — filtered, sorted, cursor-paginated) |
| GET | `/api/v1/artworks/{slug}` | ✅ (see §3) |
| GET | `/api/v1/artworks/featured` | ✅ (see §3) |
| GET | `/api/v1/artworks/subjects` | ✅ (see "Subject and series" in §3) |
| GET | `/api/v1/studio/series` | ✅ (see "Subject and series" in §3) |
| GET | `/api/v1/artists` | ✅ (see §3) |
| GET | `/api/v1/artists/{slug}` | ✅ (see §3) |
| GET | `/api/v1/exhibitions` | ✅ (see §3) |
| GET | `/api/v1/exhibitions/{slug}` | ✅ (see §3) |
| *JSON `/api/v1/admin/exhibitions` CRUD* | galleries are managed in the HTML panel only | 🚧 not built |
| GET | `/api/v1/me/wishlist` | ✅ (see "Wishlist" in §3) |
| POST/DELETE | `/api/v1/me/wishlist/{artwork_id}` | ✅ (see "Wishlist" in §3) |
| GET | `/api/v1/me/notifications` | ✅ (see "Notifications" in §3) |
| POST | `/api/v1/me/notifications/read` | ✅ (see "Notifications" in §3) |
| GET / POST | `/api/v1/me/questions` | ✅ (see "Questions" in §3) |
| *everything else in PRD §4.3–§4.9* | auctions, studio auctions/orders/exhibitions tabs | 🚧 not built |

Login is real now: `POST /auth/login` with `{email, password}` returns the same shape as
`/register` (user + access token + refresh cookie). `GET /auth/me` returns the current user
including `artist_status`, `is_admin`, and `artist_profile_id` (the caller's artist profile UUID,
or `null`).

---

## 2. Auth model (as actually implemented)

- **Access token**: JWT, `Authorization: Bearer <token>`, 15 min lifetime, returned in the JSON
  body of `/register` and `/refresh`. Claims: `sub` (user id), `exp`, `type: "access"`.
- **Refresh token**: opaque random string, **not** a JWT. Returned only via an `httpOnly`,
  `SameSite=Lax` cookie named `refresh_token`, scoped to path `/api/v1/auth` (so it's only ever
  sent back on auth routes — don't expect it on other requests, and don't try to read it from
  JS). `Secure` is on in production, off in local dev.
- **Rotation**: every `/auth/refresh` call invalidates the presented token and issues a new one
  (7-day sliding window). Reusing an old, already-rotated token revokes the whole session
  family and returns `401 {"detail": "session_revoked"}` — the client must send the user back to
  login. **Two refresh calls fired back-to-back with the same cookie is fine** — the server
  detects that specific race and just re-issues a fresh access token instead of killing the
  session.
- **Bearer-token verification is wired up** via `get_current_user` (`app/api/deps.py`) — decodes
  the JWT and re-reads the user row from the DB on every request (PRD rule 26: never trust a
  cached claim). `get_current_admin_user` builds on it, additionally requiring `is_admin = true`,
  and gates every `/admin/*` JSON route. `GET /auth/sessions` and `POST /auth/logout-all` both use
  it now (a change from an earlier draft of this doc, back when they still read the refresh-token
  cookie) — `/sessions` also reads the cookie, but only best-effort, to flag which row is *this*
  browser's own session (`is_current`).

### Error shape ⚠️

PRD §4 specifies RFC 7807 `problem+json` errors:
`{ "type", "title", "status", "detail", "errors": {field: [msg]} }`.

**What's actually returned today is plain FastAPI default:** `{"detail": "<message>"}`. There is
no `type`/`title`/`errors` field yet, and validation errors (422) come back in FastAPI's own
`{"detail": [{"loc": [...], "msg": ..., "type": ...}]}` shape, not the PRD's
`{"field": ["message"]}` shape. **Frontend should not build against the RFC 7807 envelope yet —
build against what's below, and expect this to change.** Worth raising with backend before the
frontend error-handling layer gets too invested in one shape or the other.

---

## 3. Implemented endpoints — request/response detail

### `POST /api/v1/auth/register`

```jsonc
// Request
{ "email": "a@b.com", "password": "string", "full_name": "string" }
```
- `201` →
  ```jsonc
  {
    "user": { "id": "uuid", "email": "a@b.com", "full_name": "string", "is_admin": false,
              "must_change_password": false, "has_password": true },
    "access_token": "eyJ...",
    "token_type": "bearer"
  }
  ```
  Also sets the `refresh_token` cookie.
- `400` → `{"detail": "Email already registered"}` (checked both pre-flight and via a DB
  constraint, so this is race-safe under concurrent identical registrations)
- `422` → string `detail` (not FastAPI's list shape), checked before the email lookup:
  `{"detail": "Password must not be empty"}`,
  `{"detail": "Password must be at least 8 characters"}` or
  `{"detail": "Password must be at most 128 characters"}`.
  **Behaviour change (decision on issue #46):** registration used to accept any non-empty password;
  it now enforces 8 to 128 characters, the same rule as `/auth/password/change`. The signup form
  should show the 8-character minimum.
- ⚠️ No email format validation beyond Pydantic's `str` (not `EmailStr`).

### `POST /api/v1/auth/login`

```jsonc
// Request
{ "email": "a@b.com", "password": "string" }
```
- `200` → same shape as `/register`'s `201` (user + `access_token` + `token_type`), sets the
  `refresh_token` cookie.
- `401` → `{"detail": "Invalid email or password"}` — deliberately identical whether the email is
  unknown, the password is wrong, the account has no password at all (OAuth-only), or the account
  has been deactivated by an admin. None of those cases are distinguishable from the response, on
  purpose.

### `POST /api/v1/auth/google`

Sign up or log in with Google. The frontend gets an **ID token** from Google Identity Services
("Sign in with Google" button) and posts it here. No client secret or redirect is involved.

```jsonc
// Request
{ "id_token": "eyJhbGciOiJSUzI1NiIs..." }
```
- `200` → same shape as `/login` (`user`, `access_token`, `token_type`), sets the `refresh_token`
  cookie. New and returning users get the same `200`; there is no "created" flag.
- `401` → `{"detail": "Google sign-in failed"}` - bad signature, wrong audience or issuer, expired
  or malformed token, or Google has not verified the email.
- `401` → `{"detail": "Invalid email or password"}` - the account is deactivated (deliberately the
  same copy as `/login`; show a generic "could not sign you in").
- `422` → FastAPI's list shape: `id_token` missing, empty or longer than 8192 characters.
- `503` → `{"detail": "Google sign-in is not configured"}` (the server has no `GOOGLE_CLIENT_ID`)
  or `{"detail": "Google sign-in is temporarily unavailable"}` (Google's public keys could not be
  fetched; safe to retry).

Account rules:
- **New email:** creates a non-admin account with no password, the email marked verified, and name
  and avatar from Google.
- **Existing email** (case-insensitive): signs in to that account, never a duplicate. Name is not
  changed; `avatar_url` is filled only if empty. The email is marked verified. An admin's password,
  or one on an already verified account, keeps working and sessions survive.
- **Existing non-admin password account whose email was never verified** (this includes every
  account made with `/register`, which does not verify email): on the first Google sign-in the
  password is removed and all earlier refresh sessions are revoked; the session returned by this
  call works. Afterwards `/login` answers the generic `401` and `/auth/password/change` the "signs
  in with Google" `400`. There is no forgot-password flow, so the user keeps using Google. Nothing
  in the response says this happened.
- **Account with an admin-issued temporary password** (`must_change_password: true`): the
  temporary password is removed, the flag cleared, and earlier refresh sessions revoked. Password
  login then fails with the generic error until an admin reissues a temporary password.
- Admins can use it for their existing account; it never grants admin. The HTML admin panel still
  requires a password.
- A Google-only account gets the generic `401` from `/login` and the "signs in with Google" `400`
  from `/auth/password/change`.

### `GET /api/v1/auth/me`

Requires `Authorization: Bearer <access_token>`.
- `200` →
  ```jsonc
  { "id": "uuid", "email": "a@b.com", "full_name": "string", "avatar_url": null,
    "is_admin": false, "artist_status": "none", "must_change_password": false,
    "has_password": true, "artist_profile_id": null }   // UUID string once the user has an artist profile
  ```
  `artist_status` is one of `none` / `pending` / `approved` / `rejected` (see the artist
  application flow below). `artist_profile_id` is the caller's artist profile UUID, or `null` when
  they have none. Gate artist screens on `artist_status == "approved"` and `artist_profile_id != null`.
  Both are read from the database on every call, so after an admin approves an application the very
  next `GET /auth/me` returns `approved` and the new profile id with the same access token: no
  re-login or refresh needed. Re-fetch `/auth/me` (e.g. on app focus or a "check status" action).
- `401` → `{"detail": "Not authenticated"}` (missing/invalid/expired token)

### `POST /api/v1/auth/refresh`

No body. Reads the `refresh_token` cookie.
- `200` → `{ "access_token": "eyJ..." }`, rotates the cookie
- `401` → `{"detail": "No refresh token"}` / `{"detail": "Invalid token"}` /
  `{"detail": "Token expired"}` / `{"detail": "session_revoked"}` (reuse detected — force
  re-login). A deactivated account gets `{"detail": "Invalid token"}` (its refresh tokens are also
  revoked at deactivation time), and its existing access token gets the usual `401
  {"detail": "Not authenticated"}` on every authenticated route.

### `POST /api/v1/auth/logout`

No body. Reads the `refresh_token` cookie (no-op if absent).
- `200` → `{"detail": "Logged out successfully"}`, clears the cookie

### `POST /api/v1/auth/password/change`

Temporary-password flow. Requires `Authorization: Bearer <access_token>`. Works for any signed-in
password account, flagged or not.

```jsonc
// Request
{ "current_password": "string", "new_password": "string" }
```
- `200` → same shape as `/login` (`user` incl. `must_change_password: false`, `access_token`,
  `token_type`) and sets a fresh `refresh_token` cookie. The flag is cleared, **every** refresh
  token of the user (this browser's old one included) is revoked and replaced by the new cookie's
  session. Other devices must log in again; their already-issued access tokens stay valid for at
  most the 15-minute access-token lifetime.
- `400` → `{"detail": "Current password is incorrect"}`
- `400` → `{"detail": "This account has no password because it signs in with Google. Use Google sign-in instead."}`
  (account has no `password_hash`)
- `422` → `{"detail": "New password must be different from your current password"}`,
  `{"detail": "Password must not be empty"}`,
  `{"detail": "Password must be at least 8 characters"}` or
  `{"detail": "Password must be at most 128 characters"}`. Note these are string `detail`s, not FastAPI's
  list-shaped validation errors. A body missing a field gives the usual list-shaped 422.
  Password policy: 8 to 128 characters, the same shared rule as `/auth/register`.
- `401` → `{"detail": "Not authenticated"}` (missing/invalid token, or deactivated account)
- Concurrent requests are serialised on the user row; the loser gets the `400` incorrect-password
  response.

### `POST /api/v1/auth/password/set`

Lets an account **without a password** (created by Google sign-in, or whose password Google
linking removed) set one. Requires `Authorization: Bearer <access_token>`. There is no current
password to prove ownership, so the request carries a **fresh Google ID token**: the frontend runs
Google Identity Services again right when the user submits the form (do not reuse the token from
the original sign-in) and sends the credential.

```jsonc
// Request
{ "google_credential": "eyJhbGciOiJSUzI1NiIs...", "new_password": "string" }
```
- `200` → same shape as `/login` (`user` with `has_password: true`, `access_token`, `token_type`)
  and a fresh `refresh_token` cookie. Every earlier refresh token of the user is revoked (as in
  `/password/change`), the email is marked verified, and a later Google sign-in keeps the password.
- `400` → `{"detail": "This account already has a password. Use change password instead."}`
  (use `/auth/password/change`; the UI should check `user.has_password` first).
- `401` → `{"detail": "Google sign-in failed"}` - credential invalid, expired, issued more than 5
  minutes ago, future-dated, unverified email, or for a different email than the signed-in account
  (deliberately not told apart; ask the user to try Google again).
- `401` → `{"detail": "Not authenticated"}` (missing/invalid access token, or deactivated account)
- `403` → `{"detail": "password_change_required"}` for a `must_change_password` account (it has a
  password; use `/auth/password/change`).
- `422` → string `detail` for the password policy, same copy as `/auth/password/change`
  (`Password must not be empty` / `at least 8 characters` / `at most 128 characters`); list-shaped
  422 for a missing or empty `google_credential` or `new_password`.
- `503` → `{"detail": "Google sign-in is not configured"}` or
  `{"detail": "Google sign-in is temporarily unavailable"}` (retry).

Order of checks: access token, Google configured, credential (verified, same email, fresh),
deactivated, already has a password, password policy. The credential is verified before the
password state is revealed. Concurrent calls are serialised on the user row; the loser gets the
`400`. No rate limiting (neither does `/login`); the endpoint does nothing without a fresh Google
token for the account's own email.

### Forced password change (`must_change_password`)

`has_password: bool` (additive) is on every `user` object (register, login, google, password
change/set) and on `GET /auth/me`; it is true iff the account has a password.

`must_change_password: bool` is now on the `user` object of `/register` and `/login` and on
`GET /auth/me` (additive; `false` for all existing accounts). While it is `true`, **every**
authenticated JSON endpoint except `GET /auth/me`, `POST /auth/password/change`,
`POST /auth/logout` and `POST /auth/refresh` answers

- `403` → `{"detail": "password_change_required"}`

This includes the `/admin/*` JSON endpoints and the optional-auth public catalogue routes when a
flagged user's Bearer token is sent. Anonymous requests are unaffected. It is enforced in
`app/api/deps.py::get_current_user` through an allow-list of (method, path), so new endpoints are
covered automatically. The HTML admin panel uses its own session cookie and is not covered by this.
Login with a temporary password behaves exactly like any other login (same errors).

### `POST /api/v1/auth/logout-all`

Requires `Authorization: Bearer <access_token>`. Revokes every refresh-token session for the
current user.
- `200` → `{"detail": "Logged out of all devices successfully"}`
- `401` → `{"detail": "Not authenticated"}`

### `GET /api/v1/auth/sessions`

Requires `Authorization: Bearer <access_token>`. Also reads the `refresh_token` cookie, if
present, purely to flag which row is *this* browser's own session — the cookie is not what
authenticates the request.
- `200` →
  ```jsonc
  { "items": [
    { "id": "uuid", "created_at": "2026-...Z", "last_used_at": "2026-...Z",
      "user_agent": "...", "ip_address": "1.2.3.4", "is_current": true }
  ] }
  ```
- `401` → `{"detail": "Not authenticated"}`

### `DELETE /api/v1/auth/sessions/{id}`

Requires `Authorization: Bearer <access_token>`. Revokes one of the caller's own sessions by its
`id` (from the list above).
- `200` → `{"detail": "Session revoked"}`
- `404` → `{"detail": "Session not found"}` (wrong id, already revoked, or belongs to someone
  else — all three look identical on purpose, so this can't be used to probe other users' session
  ids)

### `POST /api/v1/auth/check-email`

```jsonc
// Request
{ "email": "a@b.com" }
```
- `200` → `{ "exists": true }` — for inline "email already taken" hints on the signup form.
  Note this is an unauthenticated user-enumeration surface (anyone can probe whether an email is
  registered); acceptable for v1 per how it's being used, flagging so it's a conscious choice.

---

### Checkout and orders (issue #72, Razorpay)

Fixed-price purchase of a published `sale` artwork. Payment is Razorpay Checkout; the owner ships
and pays artists by hand (no commission, no splits). Errors are `{"detail": "<message>"}` and every
`detail` below is plain user-facing copy, safe to show verbatim.

**Order statuses** (PRD 3.7 names): `pending_payment` (awaiting payment, artwork reserved for 30
minutes), `paid`, `fulfilled` (shipped), `cancelled` (expired or cancelled by an admin; the artwork
is released), `refunded`. Payment status (`payment_status`): `created`, `authorized`, `captured`,
`failed`, `refunded`.

#### `POST /api/v1/artworks/{id}/purchase` (Bearer)

```json
{ "shipping_name": "Asha Rao", "shipping_phone": "98765 43210",
  "shipping_address": { "line1": "12 MG Road", "line2": "Flat 4", "city": "Pune",
                        "state": "Maharashtra", "pincode": "411001", "country": "IN" } }
```
`line2` and `country` optional (country is `IN` only). `shipping_phone`: an Indian mobile, with or
without `+91`/`91`/`0`, spaces or dashes; stored and returned as `+91XXXXXXXXXX`. `pincode`: 6 digits.
Invalid input: `422` (FastAPI shape).

`201` (new order) or `200` (this buyer already has a pending order for the work: the same order and
the same Razorpay order come back, the address is updated):
```json
{ "order": { "id": "...", "order_number": "CNV-2026-7K3QX9HM", "status": "pending_payment",
    "source": "direct", "amount": "16000.10", "currency": "INR",
    "artwork": { "id": "...", "slug": "niyantran", "title": "Niyantran",
                 "primary_image_url": "...", "artist_name": "Elena Frost",
                 "artist": { "display_name": "Elena Frost" } },
    "shipping_name": "Asha Rao", "shipping_phone": "+919876543210",
    "shipping_address": { "line1": "12 MG Road", "line2": "Flat 4", "city": "Pune",
                          "state": "Maharashtra", "pincode": "411001", "country": "IN" },
    "payment_status": "created", "payment_due_at": "2026-12-09T10:30:00Z",
    "paid_at": null, "fulfilled_at": null, "created_at": "2026-12-09T10:00:00Z" },
  "razorpay": { "key_id": "rzp_test_xxx", "order_id": "order_abc", "amount": 1600010, "currency": "INR" } }
```
`razorpay.amount` is an **integer in paise**, as Razorpay Checkout takes it (`order.amount` is the
rupee string). Open Checkout with `key`, `order_id`, `amount`, `currency`; on success send the three
values it returns to `/orders/{id}/pay`.

Errors: `401`; `403` `password_change_required`; `403` `You can't buy your own artwork`; `404`
`Artwork not found` (draft, unlisted, removed, deleted, unknown, or the artist's account is
deactivated, also when resuming your own pending order); `409` `This artwork is no longer
available` (reserved by someone else, sold, or lost a race); `409` `This artwork is not for sale at a
fixed price` (display or auction); `503` `Payments are not available yet` (Razorpay keys not set; nothing
is reserved); `503` `Payments are temporarily unavailable. Please try again in a moment.` and `502`
`The payment could not be started. Please try again.` (Razorpay down or refused; the reservation is
released, nothing is left held).

#### `POST /api/v1/orders/{id}/pay` (Bearer, the buyer only)

```json
{ "razorpay_payment_id": "pay_abc", "razorpay_order_id": "order_abc", "razorpay_signature": "<hex>" }
```
`200 {"order": {...}, "state": "paid"}`: done (also when called again). `202 {"order": {...}, "state":
"pending"}`: Razorpay could not be asked, or the payment is authorized but not captured yet; the
order stays `pending_payment` and the webhook finishes it, so show "payment processing" and poll
`GET /me/orders/{id}`. Errors: `404` `Order not found` (also another user's order); `400` `The payment
details do not match this order`, `400` `Payment verification failed` (bad signature), `400` `The payment
was not completed`; `409` `Your payment was received, but this order had expired and the artwork is no
longer available. We will refund you.`; `503` `Payments are not available yet`.

#### `GET /api/v1/me/orders?limit=&cursor=` and `GET /api/v1/me/orders/{id}` (Bearer)

`{"items": [Order...], "next_cursor": null}` (newest first) and one `Order` (shape above, including
shipping details and `payment_status`; never provider ids or secrets). Another user's order is `404`.
Reading orders also releases any of the caller's expired pending orders.

#### `GET /api/v1/studio/orders?limit=&cursor=` (approved artists)

Completed sales of the artist's works only (`paid`, `fulfilled`, `refunded`; not unpaid or cancelled).
**No buyer name, phone, email or address** (the owner ships):
```json
{ "items": [ { "order_number": "CNV-2026-7K3QX9HM", "status": "paid", "amount": "16000.10",
    "currency": "INR", "artwork": { "id": "...", "slug": "niyantran", "title": "Niyantran",
    "primary_image_url": "..." }, "created_at": "...", "paid_at": "...", "fulfilled_at": null } ],
  "next_cursor": null }
```

#### Artwork page additions (`GET /api/v1/artworks/{slug}`)

Two additive fields: `reserved_by_me` (bool) and `pending_order_id` (uuid or null). They are true / set
only for a signed-in buyer who has a pending order for this `reserved` work; always `false` / `null`
for anonymous callers and everyone else. Use them to show "Complete your payment" instead of
"Reserved". A reservation past its 30-minute window is released when the page is read.

#### `POST /api/v1/webhooks/payments/razorpay` (Razorpay calls this, not the frontend)

Full URL: `https://<backend>/api/v1/webhooks/payments/razorpay`. Subscribe to: `payment.captured`,
`order.paid`, `payment.failed`, `refund.processed` (other events are acknowledged and ignored).
Headers: `X-Razorpay-Signature` (HMAC-SHA256 hex of the raw body with `RAZORPAY_WEBHOOK_SECRET`),
`X-Razorpay-Event-Id` (replay guard). Answers `200 {"status": "processed"|"duplicate"|"ignored",
"outcome": "..."}` for everything valid, including replays and unknown orders; `401` bad or missing
signature (checked before the body is parsed); `400` signed but unreadable; `503` while
`RAZORPAY_WEBHOOK_SECRET` is unset. An amount or currency that differs from the order is recorded as
an anomaly (`payment_events.outcome`) and the order is **not** marked paid.

**Late payment.** If money is captured after the 30-minute window already cancelled the order: the
order is revived (paid, artwork sold) when the artwork is still on sale, its artist is active and
there is no other live order; otherwise it stays `cancelled` with a `captured` payment
("paid, needs refund") for the owner to refund in the Razorpay dashboard. `refund.processed` for the full amount sets the order `refunded` (an
artwork already `sold` is not relisted).

**Deactivated artists.** No new checkout can be started or resumed. A payment captured on an order
that is still `pending_payment` (Razorpay Checkout was already open) is recorded as `paid` as usual,
through `/pay` or the webhook; the owner refunds it in Razorpay if the sale should not go ahead.

Config: `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET`. The account must have
payment capture set to **automatic**.

### My artist profile (`/me/artist-profile*`)

`Authorization: Bearer <access_token>`. Always the caller's own profile; there is no id parameter.
Errors common to all three, checked in this order:
- `401` `{"detail": "Not authenticated"}` (missing/invalid token, or deactivated account)
- `403` `{"detail": "password_change_required"}` (temporary password not yet changed)
- `403` `{"detail": "Artist access required"}` (`artist_status` is not `approved`)
- `404` `{"detail": "Artist profile not found"}` (approved, but no profile row)

#### `GET /api/v1/me/artist-profile`

- `200` ->
  ```jsonc
  { "display_name": "Elena Frost", "slug": "elena-frost", "primary_medium": "Oil",
    "years_practising": 5, "statement": null, "website_url": "https://example.com",
    "instagram": null, "location": "Pune", "avatar_url": null, "cover_image_url": null,
    "tier": "emerging" }
  ```
  `tier` is read-only (`master` or `emerging`, see "Artist tiers"); `PATCH` ignores it.
  `years_practising`, `statement`, `website_url`, `instagram`, `location`, `avatar_url` and
  `cover_image_url` are nullable.

#### `PATCH /api/v1/me/artist-profile`

JSON body, all keys optional, only the keys sent change: `display_name`, `primary_medium`,
`years_practising`, `statement`, `website_url`, `instagram`, `location`. Strings are trimmed;
`null` or blank clears an optional field. `slug` never changes; it and any other unknown key
(including `avatar_url`, `cover_image_url`) are ignored.
- `200` -> same shape as `GET`
- `422` field errors, nothing saved: `{"detail": {"<field>": ["<message>"]}}`

  | Field | Rule | Message |
  | --- | --- | --- |
  | `display_name` | required, 200 max | `Tell us your display name.` / `The display name can be at most 200 characters.` |
  | `primary_medium` | required, 200 max | `Tell us your primary medium.` / `The primary medium can be at most 200 characters.` |
  | `years_practising` | 0 to 100 | `Enter a whole number from 0 to 100.` |
  | `website_url` | `https://` with a host, 500 max | `Enter a full web address starting with https://.` |
  | `statement` / `instagram` / `location` | 5000 / 100 / 200 max | `This can be at most N characters.` |

  A wrong JSON type (e.g. `"years_practising": "abc"`) gets FastAPI's list-shaped `422` instead.

#### `PUT /api/v1/me/artist-profile/photo`

`multipart/form-data` with one part, `file` (JPEG, PNG or WebP, 15 MB max). Re-encoded to an 800px
WebP with metadata stripped. Replaces `avatar_url`; the previous object is deleted only after the
new one is saved, and only if it is one of this environment's own uploads. On any error the old
photo is untouched.
- `200` -> `{"avatar_url": "https://..."}`
- `413` `{"detail": "Image is too large. The maximum size is 15 MB."}` (or the megapixel message)
- `422` `{"detail": "That file is not a valid JPEG, PNG or WebP image."}` (missing `file` part: FastAPI's list-shaped `422`)
- `502` `{"detail": "Could not store the image."}`
- `503` `{"detail": "Image storage is not configured."}`

### Artist Studio (`/studio/*`, Bearer auth, approved artists only)

An artist manages her own artworks. The artist is always the caller (from the token); no request
field can name another one. Auctions are not built (Phase 4).

**Errors on every studio route:** `401` `Not authenticated` (also deactivated accounts),
`403` `password_change_required`, `403` `Artist access required` (buyer, pending or rejected),
`404` `Artist profile not found`. On routes with an artwork id: `404` `Artwork not found` for an
unknown, soft-deleted **or another artist's** id (never 403).

An artwork whose status is `removed` (set by a moderator) can be read, but every change to it or
its images answers `409` `This artwork has been removed and can't be changed.`

#### Artwork approval (issue #59)

Statuses: `draft`, **`pending_review`**, `published`, `reserved`, `sold`, `unlisted`, `removed`.
`pending_review` is never visible on any public endpoint.

`draft` -> `submit` -> `pending_review` -> (admin) approve = `published`, or send back = `draft`
with a `review_note`. `withdraw` returns `pending_review` to `draft`. Admins set price and listing
type; artists only read them.

Two fields on both the card and the full artwork:

- `approved` (boolean): the work has been published at least once. Never goes back to `false`.
  Use it, not `status`, to decide what is locked.
- `review_note` (string or null): what the admin asked her to change. Set only on a `draft` that was
  sent back; cleared when she submits again or the work is published by any route.

What the artist may do:

| | not approved, `draft` / `unlisted` | `pending_review` | approved |
| --- | --- | --- | --- |
| Edit `description` | yes | no | yes |
| Edit other fields | yes | no | no |
| Add / delete / reorder / set primary photo | yes | no | no |
| Delete the artwork | yes | yes (not if approved) | no |
| Submit | `draft` only | - | `draft` only |
| Withdraw | no | yes | - |
| Publish | no | no | `unlisted` only |
| Unlist | `published` only | - | `published` only |

A work can be both (an approved work an admin moved back to `draft` and she resubmitted): both sets
of locks apply. Locked actions answer `409` `{"detail": "<message>"}`:

- In review, any edit or photo change (when the work is also approved, photo changes give the
  approved message): `This artwork is waiting for review, so it can't be changed. Withdraw it first
  to make changes.`
- Approved, editing anything but the description: `This artwork has been approved, so only its
  description can be changed. Contact us to change anything else.`
- Approved, photo change: `This artwork has been approved, so its photos can't be changed. Contact
  us to change them.`
- Approved, delete: `This artwork has been approved, so you can't delete it. Contact us to have it
  removed.`

(Messages are single lines; they are wrapped here.) On multi-file upload the same `409` is returned
because no file is stored. Sending a field with its current value is not an edit.

#### Shapes

Card (`StudioArtworkCard`):

```json
{"id": "uuid", "title": "Blue Hour", "slug": "blue-hour", "listing_type": "display",
 "status": "draft", "primary_image_url": null, "primary_preview_url": null,
 "created_at": "2026-11-30T10:00:00Z", "review_note": null, "approved": false}
```

Full artwork (`StudioArtworkOut`; money and centimetres are strings or null):

```json
{"id": "uuid", "slug": "blue-hour", "title": "Blue Hour", "description": null, "year": 2024,
 "medium": "Oil on canvas", "dimensions": "60 x 90 cm", "width_cm": "60.00",
 "height_cm": "90.00", "category": "painting", "subject": "Landscape", "series": "Monsoon",
 "listing_type": "sale", "price": "16000.00",
 "status": "published", "sold": false, "primary_image_url": null, "primary_preview_url": null,
 "created_at": "2026-11-30T10:00:00Z", "updated_at": "2026-11-30T10:00:00Z",
 "review_note": null, "approved": true}
```

`primary_preview_url` (on the card, and so on the full artwork too) is the primary image's 800px
preview; see "Artwork card shape" under Public catalogue.

#### Licence acceptance (issue #108)

The artist confirms once: "These works are my own and I give Canvico permission to display and
promote them." Where: the optional boolean `licence_accepted` in the body of
`POST /me/artist-application/submit` and `POST /studio/artworks/{id}/submit`. Not asked on artwork
create, image upload, bulk import or the admin API (those only make drafts; an admin cannot
attest for an artist). It must be a JSON boolean (a string or number is `422`). The server stores
the time and the terms version (`licence_accepted_at`, `licence_terms_version`) on the application,
copied to the artist profile on approval; admins see it read-only on the artist edit page.

Enforcement is a server switch (`LICENCE_ACCEPTANCE_REQUIRED`, off by default). Off: a tick is
recorded when sent and never demanded. On: a submit without a tick answers `422` with the fixed
copy above unless the artist already accepted the current terms version. Once accepted, later
submits need nothing (sending `true` again does not overwrite the date). A new terms version
(`licence_current_terms_version` changes) asks again.

#### Overview and list

- `GET /api/v1/studio/overview` -> `200`
  `{"total": 6, "by_status": {"draft": 5, "pending_review": 0, "published": 1, "reserved": 0,
  "sold": 0, "unlisted": 0, "removed": 0}, "by_listing_type": {"sale": 1, "auction": 0, "display": 5}, "recent": [card, ...]}`.
  `recent` is the 5 newest. Soft-deleted artworks are never counted.
  It also carries the artist's licence state (issue #108; additive): `licence_accepted` (bool, true
  when they accepted the CURRENT terms version), `licence_accepted_at` (ISO 8601 UTC or `null`),
  `licence_terms_version` (the version they accepted, or `null`) and
  `licence_current_terms_version` (a date string such as `"2026-12-19"`). Show the licence checkbox
  while `licence_accepted` is `false`. See "Licence acceptance" below.
- `GET /api/v1/studio/artworks?listing_type=&limit=&cursor=` -> `200`
  `{"items": [card, ...], "next_cursor": "..." | null}`. Newest first, every status except
  soft-deleted. `listing_type` is `sale`, `auction` or `display`; `limit` 1 to 100 (default 24).
  `400` `Invalid cursor`; `422` for a bad `listing_type` or `limit`.

#### Create, read, edit, delete

Body of create and PATCH, all optional except `title` on create:
`title` (max 200), `description` (max 10000), `year` (integer), `medium` (max 200),
`dimensions` (max 200), `width_cm`, `height_cm`, `category` (max 100), `subject`, `series` (max 100;
see "Subject and series"), `listing_type`, `price`.
`width_cm`, `height_cm` and `price` are **strings** (`"60.00"`, at most 2 decimals, greater than
0); a JSON number is rejected. Unknown keys, including `status`, `sold`, `sold_price`,
`is_featured`, `artist_id` and `slug`, are ignored.

**`listing_type` and `price` are set by an admin.** Omit them. For compatibility, `null` or blank,
`listing_type: "display"`, and the artwork's current value are accepted and **change nothing** (so
`display` sent for a work that is for sale leaves it for sale with its price). Anything else is
`422`: `{"detail": {"price": ["Canvico sets the price. Leave it empty."], "listing_type":
["Canvico decides whether a work is for sale. Choose \"On display\"."]}}`.

- `POST /api/v1/studio/artworks` -> `201` full artwork, always `status: "draft"`,
  `listing_type: "display"`, `price: null`.
- `GET /api/v1/studio/artworks/{id}` -> `200` full artwork (any status except soft-deleted).
  Images come from `.../images`.
- `PATCH /api/v1/studio/artworks/{id}` -> `200` full artwork. Only the keys sent change; null or
  blank clears an optional field. See the approval table above for what is locked.
  - **The response `slug` can differ from the one you had** (see "Artwork slugs" below). Take it
    from the response; do not keep a cached slug after a title change. `id` never changes.
  - `409` as listed under "Artwork approval". Reserved and sold works count as approved.
- `DELETE /api/v1/studio/artworks/{id}` -> `204` (soft delete). `409` once approved.

Validation errors on create and PATCH are `422` `{"detail": {"<field>": ["<message>"]}}`, for
example `{"detail": {"title": ["Give the artwork a title."]}}`. Messages:
`Give the artwork a title.`, the two admin-only messages above,
`Width must be a number.`, `Width must be greater than 0.`,
`Width can have at most 2 decimal places.` (likewise `Height`),
`Year must be between 1000 and <next year>.` and length limits. A wrong JSON type (such as a
numeric `price`) gets FastAPI's list-shaped `422`.

#### Artwork slugs

While an artwork has **never been published**, changing its title regenerates its `slug` (with
`-2`, `-3`... if taken). From the first publish on, the slug is fixed for good, including after
unlisting, returning to draft and republishing. A title change that only affects case or
punctuation keeps the slug. The same rule applies to edits made in the admin panel, review grid
and CSV import.

#### Submit, withdraw, publish and unlist (no body)

All answer `200` with the full artwork. `404` as for every artwork route; a `removed` work answers
the `409` above.

- `POST /api/v1/studio/artworks/{id}/submit` - `draft` -> `pending_review`; clears `review_note`.
  Optional JSON body `{"licence_accepted": true}` (see "Licence acceptance"; sending no body still
  works). `422` `{"detail": {"licence_accepted": ["Confirm that these works are your own and that
  you give Canvico permission to display and promote them."]}}` when the server requires the
  licence and the artist has not accepted the current terms version.
  `409`: `Artwork needs a title, year, and medium before it can be published.`,
  `Artwork needs at least one image before it can be published.`,
  `This artwork is already waiting for review.`, or
  `Only draft artworks can be submitted for review.`
- `POST /api/v1/studio/artworks/{id}/withdraw` - `pending_review` -> `draft`.
  `409` `Only artworks waiting for review can be withdrawn.`
- `POST /api/v1/studio/artworks/{id}/publish` - republishes an **approved**, `unlisted` work. `409`:
  - draft: `This artwork needs approval before it can be published. Submit it for review.`
  - in review: `This artwork is already waiting for review. It will be published once it is approved.`
  - unlisted but never approved: `This artwork hasn't been approved yet. Contact us to publish it.`
  - published, reserved or sold: `Only draft or unlisted artworks can be published.`
  - the two rule 10 messages above
- `POST /api/v1/studio/artworks/{id}/unlist` - from `published` only
  (`409` `Only published artworks can be unlisted.`).

#### Studio images

Same processing, limits, `ArtworkImageOut` shape and error copy as the admin image routes below.
**Deviation from PRD 4.7:** upload is multipart through the API, not a presigned direct-to-storage
PUT, because every image must pass server-side processing (EXIF strip, WebP full and preview).

- `GET /api/v1/studio/artworks/{id}/images` -> `200` `list[ArtworkImageOut]`.
- `POST /api/v1/studio/artworks/{id}/images` -> `201`. `multipart/form-data` with one or more
  parts named **`files`** (up to 12) and an optional `alt_text` applied to all of them. Files are
  processed in order and one bad file does not block the others:

  ```json
  {"uploaded": ["ArtworkImageOut, ..."],
   "failed": [{"index": 1, "filename": "p1.jpg", "status": 422,
               "detail": "That file is not a valid JPEG, PNG or WebP image."}]}
  ```

  If **no** file was stored, the response is the first file's error status with
  `{"detail": "..."}`: `413` (over 15 MB or 40 megapixels), `422` (not a valid image),
  `409` `An artwork can have at most 12 images.`, `502` `Could not store the image.`
  Also `422` `Upload at most 12 images at a time.` and `503` `Image storage is not configured.`
- `PUT /api/v1/studio/artworks/{id}/images/order` body `{"image_ids": ["uuid", ...]}` -> `200`
  list; `422` unless every image is listed exactly once.
- `POST /api/v1/studio/artworks/{id}/images/{image_id}/primary` -> `200` list.
- `DELETE /api/v1/studio/artworks/{id}/images/{image_id}` -> `204`. `409`
  `502` (retry is safe).
- `404` `Image not found` for an image id that is not on that artwork.
- Every upload, reorder, set-primary and delete answers `409` while the work is in review or once it
  is approved (see "Artwork approval").

### Artist applications (`/me/artist-application*`)

All routes below require `Authorization: Bearer <access_token>` (`get_current_user`).

#### `GET /api/v1/me/artist-application`

Returns the caller's current *open* application (draft, submitted, or under_review) with its
works.
- `200` → `ArtistApplicationOut`:
  ```jsonc
  {
    "id": "uuid", "status": "draft",
    "full_name": "string", "phone": "+919876543210",
    "contact_email": "collector@example.com",
    "location": null, "primary_medium": null,
    "years_practising": 5, "website_url": null, "instagram": null, "statement": null,
    "submitted_at": null, "reviewed_at": null, "rejection_reason": null,
    "licence_accepted_at": null, "licence_terms_version": null,
    "works": [
      { "slot_index": 0, "title": "string", "year": 2024, "medium": "string",
        "dimensions": "string", "image_url": "https://...", "preview_url": "https://..." }
    ]
  }
  ```
- `404` → `{"detail": "No application yet"}`

`image_url` is always the final, renderable URL (an uploaded photo's 1600px WebP, or the external
link the applicant gave). `preview_url` is the 800px WebP for uploaded photos and `null` for an
external link. After a rejection, an uploaded photo's files are deleted and its `image_url` becomes
`""` (only visible to admins; the applicant no longer sees a rejected application).

`phone` is `null` only on applications filed before it existed. `contact_email` is the address
given, or the account email when none was given. `location` and `primary_medium` are `null` when
the applicant left them out (previously always strings). `works` holds 0 to 2 items (older
applications may hold 3).

⚠️ **Deliberate PRD deviation:** the PRD reads as though every user should have an implicit draft
application from day one. This implementation does **not** auto-create an empty draft row on
first `GET` — `full_name` is a `NOT NULL` column on
`artist_applications`, so an empty draft can't exist without dummy placeholder values. Instead,
`GET /me/artist-application` 404s until the applicant's first successful `POST`, which creates
the row with real data. Frontend should treat 404 here as "show the empty application form", not
as an error state.

#### `POST /api/v1/me/artist-application`

Upserts the caller's draft (create-or-update). Body is `ArtistApplicationIn`:
```jsonc
{ "full_name": "string", "phone": "98765 43210", "contact_email": null,
  "location": null, "primary_medium": null,
  "years_practising": null, "website_url": null, "instagram": null, "statement": null }
```
Only `full_name` is required to save a draft; `phone` is required to **submit**. `phone` accepts an
Indian mobile with or without `+91` / `91` / `0` prefix, spaces, dashes or brackets and is stored
and returned as `+91XXXXXXXXXX`. `contact_email` is optional (defaults to the account email).
Blank strings count as not given. Invalid values return FastAPI's standard `422`
(`{"detail": [{"loc": ["body", "phone"], "msg": "Value error, Enter a valid 10-digit mobile number", ...}]}`;
`msg` for email: `Value error, Enter a valid email address`).
- `200` → `ArtistApplicationOut` (see shape above)
- `409` → `{"detail": "Cannot edit an application after it's been submitted."}` — only a `draft`
  can be upserted.

#### `PUT /api/v1/me/artist-application/works/{slot}`

`slot` must be `0` or `1` (at most two works, `MAX_APPLICATION_WORKS`). Body is `ApplicationWorkIn`:
```jsonc
{ "title": "string", "image_url": "https://...", "year": 2024, "medium": "string",
  "dimensions": "string" }
```
`image_url` is now **optional**: omit it (or send the slot's current `image_url`) to keep the photo
already uploaded to this slot. Sending a different URL replaces an uploaded photo (its files are
deleted). Omitting it for a slot with no image yet returns `422 {"detail": "Add a photo or an
image_url for this work."}`.
- `200` → `ApplicationWorkOut`
- `422` → `{"detail": "slot must be 0 or 1"}`
- `404` → `{"detail": "No application yet"}` (no open application to attach the work to)
- `409` → `{"detail": "Cannot edit an application after it's been submitted."}`

#### `DELETE /api/v1/me/artist-application/works/{slot}`

Clears one work slot on the draft. Accepts `0`, `1` or `2` (`2` only so an old three-work draft can be trimmed; otherwise `422 {"detail": "slot must be 0, 1 or 2"}`).
- `204` → no body
- `422` / `404` / `409` → same conditions as `PUT`, above.

#### `POST /api/v1/me/artist-application/works/{slot}/image`

Uploads a photo for a work. `multipart/form-data` with one file field named **`file`** (JPEG, PNG or
WebP, up to 15 MB and 40 megapixels). The filename and declared content type are ignored; the bytes
must decode as a real image. The server stores a WebP full image (long edge <= 1600px, watermarked with the applicant's name) and an 800px
watermarked preview. The uploaded file is also kept privately for the admin (GPS location removed);
it is never returned by any endpoint. `slot` must be `0` or `1`.
```
curl -X POST .../api/v1/me/artist-application/works/0/image \
  -H "Authorization: Bearer <token>" -F "file=@painting.jpg"
```
If the slot has no work yet one is created with an empty `title`; fill title and details with
`PUT` (without `image_url`). Uploading to a slot that already has a photo replaces it and deletes
the old files. Only the caller's own application, and only while it is a `draft`.
- `200` → `ApplicationWorkOut`:
  ```jsonc
  { "slot_index": 0, "title": "", "year": null, "medium": null, "dimensions": null,
    "image_url": "https://cdn.example.com/production/artworks/<hex>.webp",
    "preview_url": "https://cdn.example.com/production/artworks/<hex>.webp" }
  ```
- `401` not signed in; `403 password_change_required` while the temporary password is unchanged
- `404` → `{"detail": "No application yet"}`
- `409` → `{"detail": "Cannot edit an application after it's been submitted."}`
- `413` → `{"detail": "Image is too large. The maximum size is 15 MB."}` or
  `{"detail": "Image dimensions are too large. The maximum is 40 megapixels."}`
- `422` → `{"detail": "That file is not a valid JPEG, PNG or WebP image."}` or
  `{"detail": "slot must be 0 or 1"}`, or
  `{"detail": "Add your name before uploading photos, so your name can be on the watermark."}`
  when the application has no `full_name` yet (also FastAPI's standard `422` when `file` is missing)
- `502` → `{"detail": "Could not store the image."}`; `503` → `{"detail": "Image storage is not configured."}`

#### `DELETE /api/v1/me/artist-application/works/{slot}/image`

Removes the slot's photo and its stored files. A work cannot exist without an image, so this clears
the whole slot, the same as `DELETE .../works/{slot}` (which also deletes stored files). Accepts `0`,
`1` or `2`. Idempotent.
- `204` → no body
- `401` / `403` / `404` / `409` / `422` → as above.

File cleanup is best effort and never fails the request. Files are also deleted when an admin
rejects the application, and are never deleted while an artwork still uses them.

#### `POST /api/v1/me/artist-application/submit`

Submits the open application for admin review. Works are optional (0 to 2); `full_name` and
`phone` must be present. Optional JSON body `{"licence_accepted": true}` (omit the body entirely
if not ticked; see "Licence acceptance").
- `200` → `ArtistApplicationOut` with `status: "submitted"`
- `404` → `{"detail": "No application yet"}`
- `409` → `{"detail": "This application has already been submitted."}`
- `422` → field-keyed validation errors, e.g.
  ```jsonc
  { "detail": {
      "works": ["You can add up to 2 works."],
      "phone": ["Tell us your phone number."]
  } }
  ```
  When the server requires the licence and the box was not ticked, the same shape carries
  `"licence_accepted": ["Confirm that these works are your own and that you give Canvico permission
  to display and promote them."]` (together with any other errors).
  A work created by upload but never given a title returns `"works": ["Give each work a title."]`.
  Two whole-application (not field-specific) errors use the `non_field_errors` key instead of a
  field name:
  - Reapply cooldown after a rejection: `{"detail": {"non_field_errors": ["You can reapply on
    2026-10-05."]}}`
  - Already an approved artist: `{"detail": {"non_field_errors": ["You're already an approved
    artist."]}}`

---

### Admin review queue (`/admin/applications*`, `/admin/artworks*` — JSON API)

All routes below require `Authorization: Bearer <access_token>` for a user with `is_admin = true`
(`get_current_admin_user`); non-admins get `403`. This is a **separate auth mechanism** from the
HTML admin panel described below — the JSON API always uses the Bearer/JWT scheme like the rest
of `/api/v1`, never the session cookie.

#### `GET /api/v1/admin/applications?status=<status>`

`status` is optional; when given it must be one of `draft`, `submitted`, `under_review`,
`approved`, `rejected` — an invalid value is rejected by FastAPI/Pydantic before it reaches the
database.
- `200` → `list[ArtistApplicationAdminOut]` (same shape as `ArtistApplicationOut`, including `phone` and `contact_email`, plus `user_id`
  and `applicant_email` (the account email))
- `422` → FastAPI's standard query-validation error body if `status` isn't a recognised value.

#### `POST /api/v1/admin/applications/{id}/claim`

Moves a `submitted` application to `under_review` and records the claiming admin.
- `200` → `ArtistApplicationAdminOut`
- `404` → `{"detail": "Application not found"}`
- `409` → `{"detail": "Only a submitted application can be claimed."}`

#### `POST /api/v1/admin/applications/{id}/approve`

Approves a `submitted` or `under_review` application: creates the `artist_profiles` row and one
`draft` `artworks` row per attached work (none, one or two; three for an old application), and flips the user's `artist_status` to
`approved`.
- `200` → `ArtistApplicationAdminOut` with `status: "approved"`
- `404` → `{"detail": "Application not found"}`
- `409` → one of:
  - `{"detail": "Only a submitted or under-review application can be approved."}`
  - `{"detail": "This application (or applicant) was already approved."}` — guards the race where
    two admins approve the same application (or the applicant is otherwise already an approved
    artist) concurrently; the second commit hits a DB conflict and is turned into this 409 instead
    of a raw 500.

#### `POST /api/v1/admin/applications/{id}/reject`

Body: `{"reason": "string"}`. Rejects a `submitted` or `under_review` application.
- `200` → `ArtistApplicationAdminOut` with `status: "rejected"`
- `404` → `{"detail": "Application not found"}`
- `409` → `{"detail": "Only a submitted or under-review application can be rejected."}`

#### `GET /api/v1/admin/artworks?status=<status>`

`status` is optional; when given it must be one of `draft`, `pending_review`, `published`,
`reserved`, `sold`, `unlisted`, `removed` — same 422-on-invalid-value behaviour as the applications endpoint above.
- `200` → `list[ArtworkOut]` (`id`, `artist_id`, `title`, `slug`, `listing_type`, `status`,
  `primary_image_url`, `primary_preview_url`, `created_at`)

#### `PATCH /api/v1/admin/artworks/{id}`

Body: `{"status": "published"}` (or any other `ArtworkStatus` value, as a plain string here — this
endpoint's payload is validated in the service layer, not via a Pydantic enum, so an invalid value
returns a clean `422` rather than a query-param-style FastAPI error).
- `200` → `ArtworkOut`
- `404` → `{"detail": "Artwork not found"}`
- `422` → `{"detail": "'<value>' is not a valid artwork status."}`
- `409` → `{"detail": "Artwork needs a title, year, and medium before it can be published."}` or
  `{"detail": "Artwork needs at least one image before it can be published."}` — **PRD rule 10**:
  enforced when the target status is `published`, `reserved`, or `sold` (any status the public
  catalogue below can show), not just `published` specifically. A draft's missing fields can be fixed in the HTML admin panel (edit page) and images added via the image endpoints above.
- `status: "sold"` also applies the sale (see "Sold artworks" below). This endpoint takes no sale
  price: it records the listed price. The admin panel can record a different one.

#### Sold artworks (PRD rule 20, issue #63)

Every status change goes through one service function, under the artwork's row lock.
- **Into `sold`:** `sold: true`, `sold_price` (the listed price unless the admin types the amount
  paid; `null` if the work had no price), `sold_at`, `listing_type: "display"`, `price: null`,
  badge "Sold". The replaced listing type and price are stored internally, never returned.
- **`sold` again:** the sale is kept. A newly typed sale price replaces `sold_price` only.
- **Out of `sold`** (correcting a mistake): the earlier listing type and price come back and the
  sale fields are cleared. With nothing recorded the work stays on display with no price.
- While sold, listing type and price cannot be changed anywhere (`Sold artworks can't change
  listing type or price.`).
- Marking sold, changing the sale price and undoing a sale are audit logged.
- A sold work is not returned by `listing_type=sale`, price filters, price sorts or the featured
  sale row. It is listed under `listing_type=display` (including the featured display row).
- Old data only: an unlisted or other hidden work may carry `sold: true`. Publishing it keeps the
  sale, so it shows as "Sold".

**Reserved** (open, issue #64): a reserved work still returns its `listing_type`, `price` and badge
"For Sale". Offer purchase only when `status` is `published` and `sold` is `false`.

#### Artwork images (admin, Bearer auth)

Images are stored in an external object store (Cloudinary, Cloudflare R2 or any S3-compatible
bucket, chosen by the server's `STORAGE_BACKEND`; see `docs/STORAGE.md`) and served from its public
URL, never through the API. The URL host therefore depends on the provider and can change when the
store is migrated (the old URLs are updated in the database), so never hard-code it; use the `url`
and `preview_url` values as returned. Each
upload produces two WebP files (full size, long edge at most 1600px, watermarked; preview, at most 800px), with
EXIF/GPS removed, stored under random keys prefixed with the deployment's `ENVIRONMENT`
(`production/artworks/<random>.webp`; on Cloudinary the delivery URL is the same path under
`https://res.cloudinary.com/<cloud>/image/upload/`). `artworks.primary_image_url` always equals the primary
image's full-size `url`. Every image response item has this shape (`ArtworkImageOut`):

```json
{"id": "uuid", "artwork_id": "uuid", "url": "https://.../production/artworks/<random>.webp",
 "preview_url": "https://.../production/artworks/<random>.webp", "alt_text": null,
 "sort_order": 0, "is_primary": true, "width_px": 1600, "height_px": 1067}
```

`preview_url` is `null` for older rows that use an external URL. Common errors on all routes:
`401`/`403` (not an admin), `404` `{"detail": "Artwork not found"}` (also for soft-deleted artworks).

- `GET /api/v1/admin/artworks/{id}/images` -> `200` `list[ArtworkImageOut]` ordered by `sort_order`.
- `POST /api/v1/admin/artworks/{id}/images` -> `201` `ArtworkImageOut`. `multipart/form-data` with
  one `file` (JPEG, PNG or WebP; at most 15 MB; at most 40 megapixels) and optional `alt_text`.
  The first image of an artwork becomes primary. The client's filename and Content-Type are
  ignored; the bytes must decode as a real image.
  - `413` `{"detail": "Image is too large. The maximum size is 15 MB."}` (or the megapixel message)
  - `422` `{"detail": "That file is not a valid JPEG, PNG or WebP image."}`
  - `409` `{"detail": "An artwork can have at most 12 images."}`
  - `503` `{"detail": "Image storage is not configured."}` (no storage provider configured)
  - `502` `{"detail": "Could not store the image."}` (the storage provider rejected the write; nothing is saved)

**Private originals (issue #120), all artwork and application photo uploads** (admin, studio,
application works): the uploaded file is also stored privately. No JSON request or response field
exposes it; only the admin panel serves it. If it cannot be stored the whole upload fails with the
errors above and nothing is saved. A file over the storage plan's per-file limit (Cloudinary Free:
10 MB) is accepted up to the usual 15 MB and its stored original is compressed to fit (issue #123;
see `docs/STORAGE.md`), so it no longer answers `413`. A `413` "Image is too large to store..."
remains possible only if the provider refuses a file; show the `detail` text as is. Deleting an image, artwork or application photo also deletes its original.

- `PUT /api/v1/admin/artworks/{id}/images/order` body `{"image_ids": ["uuid", ...]}` -> `200`
  `list[ArtworkImageOut]`. The list must contain every image of the artwork exactly once, else
  `422`. `sort_order` becomes the list position.
- `POST /api/v1/admin/artworks/{id}/images/{image_id}/primary` -> `200` `list[ArtworkImageOut]`;
  `404` `{"detail": "Image not found"}`.
- `DELETE /api/v1/admin/artworks/{id}/images/{image_id}` -> `204`. Removes both stored objects from
  the provider that holds them (recorded per image, so images uploaded before a provider switch
  still delete correctly), but only ones under this environment's own prefix whose URL is that
  provider's public URL; external URLs are left alone. If the deleted image was primary, the next image becomes primary.
  - `409` `{"detail": "Artwork needs at least one image while it is published, reserved or sold."}`
    (PRD rule 10)
  - `404` `{"detail": "Image not found"}`; `502` if the provider fails (the image is kept; retry is safe).

---

### HTML admin panel (`/admin/*`)

A server-rendered HTML panel for reviewing applications and managing artwork status, separate
from the JSON API above:

- **Prefix:** `/admin` (note: no `/api/v1` — this is not part of the JSON API surface, and
  `include_in_schema=False` keeps it out of the `/api/v1/docs` Swagger UI).
- **Auth:** session-cookie based (`admin_session` cookie via Starlette's `SessionMiddleware`,
  scoped to path `/admin`), entirely separate from the Bearer/JWT scheme used everywhere else.
  Log in at `GET/POST /admin/login` with an admin user's email + password; log out at
  `POST /admin/logout`. Visiting any `/admin/*` page without a valid session redirects to
  `/admin/login`.
- **Granting admin access is still a direct DB operation** — there is no self-service "become an
  admin" flow anywhere in the product. An operator sets `users.is_admin = true` by hand (e.g. via
  a one-off SQL statement) for whichever account should have panel access.
- **Pages:**
  - `GET /admin` → redirects to `/admin/applications` (session-gated, same as every other page).
  - `GET /admin/applications` (optional `?status=`) — list view; an unrecognised `status` value
    is treated as "no filter" rather than erroring, since this is a human-editable URL bar, not a
    JSON API.
  - `GET /admin/applications/{id}` — detail view with phone, contact email, account email, location, medium, note and the attached images, with approve/reject actions. A profile created without a medium gets `Mixed media`.
  - `GET /admin/applications/count` — `{"count": n}` (submitted + under_review); the nav script uses it for the waiting badge.
  - `POST /admin/applications/{id}/approve` / `/reject` — same underlying service calls as the
    JSON routes; on a conflict (e.g. another admin already approved/rejected it), redirects back
    to the page with `?error=<message>` instead of silently succeeding.
  - `GET /admin/artworks` (optional `?status=`, same invalid-value-is-no-filter behaviour) — list
    view showing title, artist, listing type, and status, with an inline status-change form per
    row.
  - **Review queue** (linked from every page and, with the waiting count, from `/admin/artworks`):
    - `GET /admin/reviews` - works in `pending_review`, longest waiting first, with the count.
    - `GET /admin/reviews/{id}` - photos and details, an approve form and a send-back form.
    - `POST /admin/reviews/{id}/approve` (`listing_type` = `sale` | `display`, `price`) - sets both
      and publishes in one transaction. Rules 8 and 10 apply with the usual messages (`422`, nothing
      changes).
    - `POST /admin/reviews/{id}/send-back` (`note`, required, max 1000) - back to `draft`; the artist
      reads it as `review_note`.
    - Both need CSRF, write `admin_audit_log` (`artwork_approved` / `artwork_sent_back`, with the
      artwork id), and are refused if the work was withdrawn or resubmitted since the page was opened.
    - Admins may also publish a `pending_review` work with the ordinary status change (keeps its
      current listing type and price; not audit logged). Bulk review and CSV import list drafts only.
  - `POST /admin/artworks/{id}/tags` (`subject`, `series`; each row of the list) - tag an existing
    work without touching anything else. The new/edit forms, the bulk review grid and the CSV
    import (columns `subject`, `series`; a blank cell keeps the value) set them too. A form that
    does not send them leaves them as they are.
  - `GET /admin/artworks/new`, `POST /admin/artworks/new` - create a draft (artist, title, year,
    medium, dimensions, width/height cm, category, listing type, price, description). Validation
    errors re-render the form with `422`. Listing type is `sale` or `display`; `auction` is not
    offered until auctions exist (PRD rule 8). `sale` needs a price; `display` must have none. The
    slug is generated from the title. It follows title edits only while the artwork has never been
    published (see "Artwork slugs"); a retitle ticked for publishing in the same review-grid save
    gets its slug from the new title.
  - `GET/POST /admin/artworks/{id}/edit` - edit details, change status, manage images. Published,
    reserved or sold artworks must keep title, year and medium (rule 10). Sold artworks cannot
    change listing type or price.
  - `POST /admin/artworks/{id}/status` (`new_status`, optional `sold_price`; list and edit pages) -
    `sold_price` (labelled "Amount paid (INR)") is read only with `new_status=sold`: a positive
    amount with at most 2 decimals, otherwise nothing changes and the error is shown. A non-empty
    `sold_price` with any other status is refused the same way (nothing changes; the flash says to
    open the artwork and set listing type sale plus a price). It never sets a sale price. The
    edit form shows a hint under Price for display listings. See "Sold artworks".
  - **Questions** (issue #89; nav badge with the number of open questions): `/admin/questions`
    lists by status (default open, longest waiting first); the detail page shows name, email,
    phone (profile, else latest artist application) and the artwork, with a reply box and "Close
    without reply". A question can be answered or closed once. POSTs need the CSRF token.
  - **Shipping quotes** (issue #102; nav badge = requests waiting for a price): `GET /admin/quotes`
    (`?status=requested|quoted|paid|declined|expired|closed|cancelled|all`, default `requested`, `?page=`),
    `GET /admin/quotes/{id}` (artwork, size, destination, buyer name/email/phone, form),
    `POST /admin/quotes/{id}/preview` (shows artwork + shipping = total, changes nothing),
    `POST /admin/quotes/{id}/send` (`shipping`, `note`, `seen_price`; fixes the artwork's current
    price and the shipping for 7 days, notifies the buyer; refused if the price changed since the
    page was opened), `POST /admin/quotes/{id}/decline` (`reason`, required; also withdraws a sent
    quote unless its order is awaiting payment). CSRF required (`403` without); sending and
    declining write `admin_audit_log` (`shipping_quote_sent` / `shipping_quote_declined`, target =
    the buyer, with the artwork id). A sent quote's page warns when the artwork's price has changed
    since (the buyer still pays the quoted price). Not part of the JSON API.
  - **Orders** (issue #73; linked from every page, the nav shows a badge with the number of orders
    needing attention: paid and not yet shipped, plus those needing a refund):
    - `GET /admin/orders` (`?status=all|pending_payment|paid|fulfilled|cancelled|refunded|needs_refund`,
      `?page=`; an unknown status is no filter) - newest first, 25 per page: order number, date,
      artwork (link), artist name and email (to pay), ship-to name, phone and full address, buyer
      account name and email, amount, status, Razorpay payment id. `needs_refund` also lists payment
      events that matched no order.
    - Orders from a shipping quote show artwork price + shipping = total, the country and a link to
      the quote; the CSV gains two trailing columns, `Shipping amount` and `Country`.
    - `GET /admin/orders/{id}` - buyer, full address, artwork and artist, amount, payment status
      and Razorpay ids, a timeline, the order's `payment_events` (anomalies highlighted) and the
      admin actions taken. Unknown id redirects to the list with an error.
    - `GET /admin/orders/export.csv` (`?status=` as above, all pages) - `text/csv`, UTF-8 with a BOM,
      `attachment; filename="orders-<status>-<yyyymmdd>.csv"`. Columns: Order number, Date (ISO 8601
      UTC), Artwork, Artist, Buyer name (the ship-to name), Buyer email (account), Phone, Shipping
      address (one line), Amount (plain string, two decimals), Currency, Status, Razorpay payment
      id. Text cells starting with `=` `+` `-` `@` tab CR or LF get a leading `'` (formula
      injection); a plain `+digits` phone is left as is.
    - `GET /admin/orders/{id}/confirm/fulfil|cancel` then `POST /admin/orders/{id}/fulfil` (paid ->
      fulfilled) and `POST /admin/orders/{id}/cancel` (pending_payment -> cancelled, artwork back to
      `published`). CSRF required (`403` without). Both call `services.orders.fulfil_order` /
      `cancel_pending_order`, and write `admin_audit_log` (`order_fulfilled` / `order_cancelled`,
      with the artwork id; the target is the artist). A wrong state redirects back to the order with
      the error (`Only a paid order can be marked fulfilled`, `Only an order awaiting payment can be
      cancelled`); nothing changes.
    - **Paid, needs refund:** an order is flagged when it is `cancelled` with a `captured` payment, or
      has a `payment_events` anomaly (amount or currency mismatch, duplicate capture) and is not
      refunded. Refund it in the Razorpay dashboard; the `refund.processed` webhook then sets it
      refunded and it leaves the `needs_refund` view. There is no refund button and no way to dismiss
      an anomaly.
    - A reserved artwork whose order is still awaiting payment cannot have its status changed by
      hand (panel or `PATCH /api/v1/admin/artworks/{id}`, which answers `409`): cancel the order
      first.
  - `POST /admin/artworks/{id}/images` (multi-file `files`), `POST .../images/{image_id}/delete`,
    `.../primary`, `.../move` (`direction=up|down`) - same service as the JSON image endpoints.
    Deleting the last image of a published/reserved/sold artwork is refused.
  - `GET/POST /admin/artworks/{id}/delete` - confirmation page, then soft delete (`deleted_at` set,
    status `removed`; images stay in storage). Sold and reserved artworks are refused.
  - `GET /admin/users?q=&role=&page=` - paginated (25/page) user list; `q` searches email and
    name, `role` is `all` | `admins` | `artists` (approved artists).
  - `GET /admin/users/{id}` - profile fields, artist status + latest application link, artwork
    count, active session count, recent admin actions. Never shows the password hash or tokens.
  - `GET /admin/users/{id}/confirm/{action}` then `POST /admin/users/{id}/{action}` with
    `action` = `deactivate` | `reactivate` | `promote_admin` | `demote_admin`. Deactivating blocks
    login/refresh/access tokens and revokes all refresh tokens. Guard rails: you can't deactivate
    or demote yourself, and the last active admin can't be demoted or deactivated (an error is
    shown on the detail page). Every change is recorded in `admin_audit_log`.
  - `GET /admin/artists` - artist profiles with account email, artwork count, and links to
    `/admin/artworks/new?artist_id=<profile id>` (preselects the artist) and to the bulk-upload page
    `/admin/artists/{artist_profile_id}/bulk-artworks`.
  - `GET/POST /admin/artists/{artist_profile_id}/edit` (`multipart/form-data`) - edit an existing artist's
    profile; linked from the artists list and the artist's user detail page. Fields: `display_name`,
    `primary_medium`, `years_practising`, `statement`, `location`, with the same rules and messages as
    `PATCH /me/artist-profile`; `tier` (empty = "Automatic (Master at 15+ years)", `master` or `emerging`; admin only, audit row
    `artist_tier_changed: <from> -> <to>`; omitted = unchanged; anything else 422 `Choose Automatic, Master or Emerging.`); `photo` (replace/add, same pipeline and errors as "Add artist") or
    `remove_photo` (not both: `Choose a new photo or remove the current one, not both.`). The replaced or
    removed object is deleted after the save, only if it is one of this environment's own uploads. Never
    changed here: `slug` (even when the display name changes), account email and full name, `website_url`,
    `instagram`, `cover_image_url`. The email is shown read-only. The form carries `seen` (a hash of the
    values it can overwrite): if the artist or another admin changed one meanwhile, `409`, nothing saved.
    `422` field errors and `502`/`503` photo errors re-show the form with the typed text; nothing is saved.
    Success redirects with `Profile saved.` (or `Nothing to change.`) and writes one audit row,
    `artist_profile_edited: <changed field names>` (names only, never values; `photo` / `photo_removed`).
    An artist who signs in with Google and has no photo gets their Google picture again at the next
    Google sign-in, so removing a photo does not stick for them.
  - **Bulk artworks** (all under `/admin/artists/{artist_profile_id}/bulk-artworks`; also linked from
    `/admin/artworks`). Unknown artist redirects to `/admin/artists?error=`. POSTs need CSRF, are
    `multipart/form-data`, need `Content-Length` (`411`) and are size-limited (`413`) before parsing.
    - `GET/POST` (base path) - drag-and-drop or picker, field `files`, **at most 12 per request** (more:
      `422`, nothing processed; send the rest as the next batch). Each file is validated and re-encoded
      like any artwork image and becomes one `draft`, `display` artwork with that image as primary; the
      title is the filename without extension, with `_`/`-` as spaces. The result page lists every file
      with success or its exact error; a bad file never stops the others, and a failed file leaves no
      draft and no image. A file whose title matches an existing draft of the artist (its current title,
      or the one its original filename gave) is skipped with a warning unless `allow_duplicates` is
      ticked. `503` if storage is not configured. Request limit 182 MB.
    - `GET/POST .../review` - every draft of the artist with inline title, year, medium, dimensions,
      width/height cm, category, listing type, price, description and a publish checkbox. Each row is
      validated (same rules and messages as the edit form) and saved on its own; invalid rows are shown
      with their errors (`422`) and keep what was typed. Publish runs after the row is saved and
      enforces rules 8 and 10 with the usual publish messages; if it is refused the row stays a saved
      draft.
    - `GET .../csv`, `POST .../csv/preview` (field `file`), `POST .../csv/apply` - columns
      `filename,title,year,medium,dimensions,width_cm,height_cm,category,listing_type,price,description`.
      Only `filename` is required (header row required; unknown or repeated columns are refused).
      UTF-8 with or without BOM, LF or CRLF, comma-separated, at most 512 KB and 500 rows. Rows match
      **drafts** by original upload filename, case-insensitively. A blank cell keeps the current value
      (`listing_type=display` with a blank price clears the price). Preview writes nothing and shows
      changes and per-row problems (unknown filename, filename repeated in the file, several drafts with
      that filename, extra cells, invalid values). Apply re-reads and re-validates the CSV and writes
      only the clean rows; if the result no longer matches the preview it writes nothing and shows a new
      preview (`409`). The import never publishes. Money is parsed as an exact decimal, never a float.
    - Drafts keep their original filename (`artworks.original_filename`, admin-only: not a storage key,
      not in any JSON response). Drafts not created by bulk upload have none and cannot be matched.
      Slugs come from the first title (the filename) and do not change when the title is edited.
  - `GET/POST /admin/artists/new` (`multipart/form-data`) - add an artist. Fields: `email`, `full_name`,
    `display_name`, `primary_medium` (required); `years_practising` (0-100), `statement`, `website_url`
    (`https://` only), `instagram`, `location`, `photo` (one JPEG/PNG/WebP). In one transaction it creates a
    `User` (`artist_status=approved`, active, random password hash, `must_change_password=true`), an
    `ArtistProfile` (slug from `display_name`, `-2`, `-3`... on collision, `approved_at` set) and an audit row
    `artist_created`. The photo is validated and re-encoded like artwork images (same error copy), stored as one
    800px WebP at `<environment>/artists/<random>.webp`, and becomes `users.avatar_url`. If the DB write fails
    after the upload, the uploaded object is deleted. Errors re-render the form: `422` validation / bad or
    oversize image / email already has a profile, `503` photo given but storage not configured, `502` storage
    failure; nothing is created in any of these cases.
    The success response (`200`, `Cache-Control: no-store`) shows the **temporary password once**: 16 random
    characters from `secrets`, no look-alikes (no `0 O o 1 l I i`). It is never logged, never stored in
    plaintext, never in the audit log and cannot be shown again; the admin hands it to the artist personally
    (no email delivery yet). Email matching is case-insensitive.
  - Existing email that belongs to an account **without** a profile: the same POST returns a confirmation
    page (nothing created) which posts to `POST /admin/artists/attach` (same fields; the photo must be chosen
    again). Attaching adds an approved profile and sets `artist_status=approved`; it does **not** change the
    password or `must_change_password`, keeps their name/location/photo (a photo is replaced only if supplied),
    and writes audit `artist_profile_attached`. Refused with `422` if the account already has a profile, is
    deactivated, or has an open artist application (review it under Applications instead).
  - `POST /admin/users/{id}/reissue-password` - button on the user detail page for artist accounts (not for
    yourself or deactivated accounts). Issues a new temporary password, sets `must_change_password=true`,
    revokes every refresh token (`revoked_reason=password_reissued`), audit `temp_password_reissued`, and shows
    the password once (`200`, `Cache-Control: no-store`). This is the recovery path until forgot-password exists.
  - `GET /admin/exhibitions` - all galleries (published or not) with kind, published state and
    count of publicly visible artworks (draft and deleted artworks are not counted); ordered by
    `sort_order`, then `created_at`, then id.
  - `GET/POST /admin/exhibitions/new` - create an unpublished gallery (title, `viewer_kind`
    `vendor_embed` | `first_party`, vendor `https://` URL, sort order, dates, description, cover).
    `GET/POST /admin/exhibitions/{id}/edit` - edit details (the slug never changes).
  - `POST /admin/exhibitions/{id}/artworks` - replace a first-party gallery's artwork assignment
    and optional wall positions (drafts may be assigned while curating).
  - `POST /admin/exhibitions/{id}/publish` / `/unpublish`. A first-party gallery needs at least one
    published, reserved or sold artwork to be published.
  - `GET/POST /admin/exhibitions/{id}/delete` - confirmation page, then hard delete (artworks are
    untouched).
  - **Send notification** (issue #100), an admin message to chosen users, in-app only:
    - `GET /admin/notifications` (optional `?page=`) - the compose form and the history of sent
      messages (time, sender, title, message, link, recipient group and count), 25 per page.
      `?to={user_id}` (the "Send notification" link on each row of `GET /admin/artists`) pre-picks
      that one active user; a deactivated, unknown or malformed id picks nobody and shows `That
      account is deactivated or does not exist, so nobody was picked.` It sends nothing. A
      deactivated artist's row has no link.
    - `POST /admin/notifications/compose` - searches active users by name or email (first 25) and
      keeps what was typed and ticked. Sends nothing.
    - `POST /admin/notifications/preview` - validates and shows the text, the recipient count (and
      the names when picked individually) and a send token. Sends nothing.
    - `POST /admin/notifications/send` - revalidates, then `303` back to the page with a notice.
      One token sends at most once, so a double submit or a refresh is refused. In one transaction:
      a history row (`admin_messages`), one notification per recipient and an audit row
      `notification_sent`.
    - Fields: `title` (1 to 100 characters), `message` (1 to 500, plain text), `link` (optional,
      at most 500), `audience` = `everyone` | `artists` (has an artist profile) | `collectors` (no
      artist profile, so admins without one are included) | `selected` (`user_ids`, at most 500).
      Only active accounts receive it; groups are resolved at send time, so the sent count can
      differ from the previewed one.
    - `link` must be a path on canvico.com: it starts with a single `/` and has only URL characters
      (no spaces, backslashes or non-ASCII), no `//`, `.` or `..` segments and no encoded slash or
      backslash in the path. External and protocol-relative URLs are refused, as is `/` alone
      (the notifications page does not follow it).
    - Refusals are `422` with fixed copy: `Enter a title.`, `The title can be at most 100
      characters.`, `Enter a message.`, `The message can be at most 500 characters.`, `The link
      must be a page on canvico.com that starts with a single "/", for example /explore. Leave it
      empty for no link.`, `The link can be at most 500 characters.`, `Choose who to send to.`,
      `Pick at least one user.`, `Pick at most 500 users, or send to a group.`, `There are no
      active users in that selection.`, `Preview the message again before sending.` A reused token
      redirects with `This message was already sent. Nothing was sent again.`
  - **CSRF:** every POST form in the panel (except login) carries a `csrf_token` hidden field tied
    to the session cookie; a missing or wrong token gets `403`.
  - **`GET /admin/verify-image`, `POST /admin/verify-image` (issue #111, "Check an image").**
    Admin session only (an unauthenticated or non-admin request is redirected to `/admin/login`);
    deliberately NOT in the JSON API or `openapi.json`, and no public, Bearer or API-key route
    reveals, checks or looks up the hidden mark or the fingerprint registry. The POST takes a
    multipart form: `csrf_token`, `file` (JPEG, PNG or WebP, up to 15 MB, 40 MP, validated like an
    upload) and `output` (`html` default, `json`, `text`). `html` shows the result;
    `json` and `text` download an evidence file (`Content-Disposition: attachment`, `Cache-Control:
    no-store`); the JSON carries an HMAC-SHA256 signature so later edits are detectable
    (`python scripts/verify_image.py --check-evidence <file>`). The suspect file is never stored or
    logged (only its sha256 and the admin id are). Statuses: `200`; `403` bad or missing CSRF;
    `411` no Content-Length; `413` larger than 15 MB (`Image is too large. The maximum size is 15
    MB.`); `422` no file, or not a valid image (`That file is not a valid JPEG, PNG or WebP
    image.` / `Image dimensions are too large. The maximum is 40 megapixels.`); `429` more than 10
    checks in 10 minutes for this admin (`Too many checks in a short time. Wait a few minutes and
    try again.`) or another check is still running (`Another check is still running. Try again in
    a moment.`). A check normally takes under a second and at most about ten seconds.
  - No other JSON or HTML response changed. Uploads and re-processing now also add the invisible
    mark and write `image_fingerprints` rows internally; nothing about that appears in any
    response.

---

### Public catalogue (`/artworks*`, `/artists*`)

Auth is **optional** on these. Every query filters to `status IN ('published', 'reserved',
'sold')`; `draft`/`unlisted`/`removed` artworks never appear here regardless of other filters, no
exceptions.

**Logged-out visitors get a teaser, enforced by the server** (product decision, deliberately
stricter than PRD §4.2's "public"; VR galleries have their own rule, see `/exhibitions`): a UI-only limit could be bypassed by calling the API directly
and downloading every work. Send `Authorization: Bearer <access_token>` whenever the user is
logged in and you get the full catalogue; omit it and you get:
- **The teaser set only**: the 12 newest works plus the homepage "featured" ones (3 per listing
  type). Everything shown anonymously - the list, featured, an artist's `works` - is drawn from
  that one set, so a card is never a dead end.
- `GET /artworks`: only the default listing (newest first), optionally with `listing_type`.
  `limit` is capped at 12, `next_cursor` is always `null`, and the response has `"teaser": true`.
  Using **`cursor`, `q`, `category`, `subject`, `artist_id`, `min_price`, `max_price`, or any `sort` other than
  `newest`** → `401 {"detail": "Log in to see more of the gallery."}`.
- `GET /artworks/{slug}`: a work outside the teaser → the same `401` (a slug that does not exist is
  still a plain `404`).
- `GET /artists`: `limit` capped at 12, no paging (`cursor` → `401`), `"teaser": true`.
- `GET /artists/{slug}`: `works` only contains teaser works; `"teaser": true`.
- A **present but invalid or expired** token is a `401 {"detail": "Not authenticated"}`, never a
  silent downgrade to the teaser - refresh the token and retry.
- Image resolution is **not** limited yet: there is no image pipeline (that needs the CDN/upload
  work), so anonymous visitors currently get the same image URLs. The limit today is *which works*
  and *how many*, not *how sharp*.
- `GET /artworks/featured` is unchanged and needs no login (it is already a fixed small set).

Branch on the `teaser` flag and on a `401` carrying the message above to show "Log in to see more".

#### `GET /api/v1/artworks?listing_type=&category=&subject=&artist_id=&min_price=&max_price=&tier=&q=&sort=&limit=&cursor=`

All params optional.
- `listing_type`: `sale` / `auction` / `display` — invalid value → `422`
- `sort`: `newest` (default) / `price_asc` / `price_desc` / `ending_soon` — invalid value → `422`.
  ⚠️ `ending_soon` currently behaves identically to `newest` (no `auctions` table exists yet, so
  there's no real "time until close" to sort by). ⚠️ `price_asc`/`price_desc` exclude
  NULL-priced artworks entirely (sorting "by price" for something with no price is meaningless) —
  today that means these two sorts return **no results at all**, since every artwork so far is
  `listing_type='display'`, which per the `display_has_no_price` CHECK constraint always has
  `price = NULL`. This isn't a bug; it'll start returning real results once `sale`-listing
  artworks exist (an admin sets the price when approving or editing).
  **Order (issue #114):** `newest` (and `ending_soon`) put admin-pinned works first
  (`display_priority` high to low, negative last), then newest first. Price sorts ignore it. No
  response field exposes the priority, and `next_cursor` stays an opaque string. The same order
  applies to the homepage featured rows, an artist's `works`, and the guest teaser.
- `min_price`/`max_price`: numeric strings; non-numeric or non-finite (`NaN`/`Infinity`) → `400`
- `tier`: `master` / `emerging` - only works whose artist has that effective tier (see "Artist tiers");
  any other value -> `422`. Combines with every other filter and with `cursor` paging, e.g.
  `GET /artworks?tier=emerging&max_price=25000` ("Under 25,000": `price <= max_price`, inclusive).
  Allowed for logged-out callers (it only narrows the teaser sample); `max_price` and `cursor` still
  answer `401` for them.
- `subject`: one of the values under "Subject and series" (exact, case-sensitive) — any other value,
  including empty, → `422` (the usual `detail` list, `loc: ["query", "subject"]`). Combines with every
  filter, sort and `cursor`. Logged-out callers get `401`, as for `category`.
- `q`: plain `ILIKE '%...%'` on `title`, nothing fancier
- `limit`: default 24, max 100
- `cursor`: opaque, from a previous response's `next_cursor` — malformed/garbage → `400`
  (`{"detail": "Invalid cursor"}`), never a 500
- `200` →
  ```jsonc
  { "items": [ /* artwork cards, see shape below */ ],
    "next_cursor": "opaque-string-or-null", "teaser": false }
  ```

**Artwork card shape** (used here, in `/artworks/featured`, and embedded in `/artists/{slug}`'s
`works`):
```jsonc
{
  "id": "uuid", "slug": "sunset", "title": "Sunset",
  "artist": { "slug": "elena-frost", "display_name": "Elena Frost", "tier": "master" },
  "primary_image_url": "https://...", "primary_preview_url": "https://...",
  "medium": "Oil", "dimensions": null,
  "year": 2024, "listing_type": "display", "status": "published",
  "badge": "On Display",
  "price": null, "sold": false, "sold_price": null,
  "auction": null, "in_wishlist": false
}
```
`primary_preview_url` is the primary image's preview (WebP, long edge at most 800px): use it for
grids and thumbnails. `primary_image_url` is unchanged (full size, at most 1600px). The preview is
`null` when there is none (external-URL images such as seeded rows, or no image at all); the
server does not substitute the full URL, so render
`primary_preview_url ?? primary_image_url`.

`badge` is "Sold" for any sold work, whatever its listing type. A sold work has `price: null`;
`sold_price` is the amount to show, and can itself be `null`.

`price`/`sold_price` are **strings**, not JSON numbers, to avoid float precision loss — parse them
client-side if you need to do math. `auction` is always `null` (no auctions table yet), kept
present-but-inert so the frontend can build its card component once against the final shape.

`in_wishlist` is `true` when the caller sent a valid `Authorization: Bearer` token and has hearted
that work, otherwise `false` (always `false` for anonymous callers). It is computed on every card:
`/artworks`, `/artworks/featured`, `/artworks/{slug}`, an artist's `works`, the artworks of a
`first_party` exhibition, and `/me/wishlist`. Because the body now depends on who asks, these
responses carry `Vary: Authorization`, and a response to a request that sent a token also carries
`Cache-Control: private, no-store`; do not cache them across users. Token handling is unchanged:
on `/artworks`, `/artworks/{slug}`, `/artists`, `/artists/{slug}`, `/exhibitions`, `/exhibitions/{slug}` a present
but invalid or expired token is still `401 {"detail": "Not authenticated"}` (refresh and retry);
`/artworks/featured` has always ignored the header and still answers `200` for any token, with
`in_wishlist: false` when the token is bad.

**Deactivated users are not public.** A work or artist profile whose user account an admin has
deactivated is hidden everywhere: `/artists`, `/artworks` (including `q` and `artist_id`),
`/artworks/featured`, `/artworks/{slug}` (404), `/artists/{slug}` (404), exhibition walls, and
wishlists. Reactivating the user brings them back.

**When an artist is public** (issue #86): the account is active **and** at least one of the
artist's artworks is `published`, `reserved` or `sold`. Approving an application (or an admin
creating the artist) does not make them public; the first approved artwork does, and unlisting or
removing the last public work hides them again. A hidden artist is absent from `/artists` and
`/artists/{slug}` answers `404`. Nothing is stored and there is no field for it: an artist's client
can tell from `GET /studio/overview`, where the artist is public when
`by_status.published + by_status.reserved + by_status.sold > 0`. `/me/*` and `/studio/*` are
unaffected, so `slug` from `/me/artist-profile` may point at a page that is not public yet.

#### `GET /api/v1/artworks/{slug}`

Card shape plus `subject`, `series` (string or `null`), `series_artworks` (see "Subject and series"),
`description`, `width_cm`, `height_cm` (also strings), `category`, `view_count`,
and the full `images` array (`url`, `alt_text`, `sort_order`, `is_primary`). Items in `images`
carry no preview URL; only the card-level `primary_preview_url` does.
- `200` → detail shape above
- `401` → `{"detail": "Log in to see more of the gallery."}` when the caller is logged out and the
  work is outside the teaser set (see above)
- `404` → `{"detail": "Artwork not found"}` (includes non-public statuses — a `draft` artwork's
  slug 404s here even though `GET /admin/artworks` can see it)

#### Subject and series (issue #126)

`subject` is what the work depicts: optional, one per work, value = label. The values, in order:
`Landscape`, `Nature`, `Portrait`, `Figurative`, `Abstract`, `Still life`, `Cityscape`,
`Spiritual`, `Other`. `category` is unchanged and separate.

`series` is the artist's own name for a set of works: optional free text, trimmed, at most 100
characters, blank means `null`. It is matched case-insensitively per artist: a new work gets the
spelling another of that artist's works already uses. Two artists' series never mix.

- `GET /api/v1/artworks/subjects` -> `200`, public, no login:
  `{"items": [{"value": "Landscape", "count": 3}, ...]}`. Always all nine, in the order above,
  zeros included. `count` is the publicly visible works (`published`, `reserved`, `sold`, active
  artist). It is the same for guests, although a guest cannot filter by subject.
- `GET /api/v1/artworks/{slug}` also returns `subject`, `series` and `series_artworks`: up to 12
  other publicly visible works by the same artist in the same series, in the default list order
  (`display_priority`, then newest), in the artwork card shape (with `in_wishlist`). Never the
  current work; `[]` when there is no series or nothing else in it. A logged-out caller only gets
  those inside the teaser set, so it can be `[]` for a guest and not for a signed-in user.
- Studio: `POST` and `PATCH /api/v1/studio/artworks[/{id}]` take `subject` (a value or `null`) and
  `series` (string or `null`); the full studio artwork returns both. Errors are `422`
  `{"detail": {"subject": ["Choose a subject from the list."]}}` and
  `{"detail": {"series": ["This can be at most 100 characters."]}}`. They are locked like
  `category`: `409` while in review and once approved (only `description` changes then; sending the
  current value is not an edit). Editing them never sends a work back to review. An admin can
  change them at any time.
- `GET /api/v1/studio/series` -> `200` `{"items": ["Monsoon", ...]}`: the signed-in artist's series
  names (all her live works, any status), alphabetical. Same errors as other studio routes.
- A work can no longer get the slug `subjects` or `featured`.

#### `GET /api/v1/artworks/featured`

No params. Powers the homepage.
- `200` → `{ "sale": [...up to 3 cards], "auction": [...up to 3], "display": [...up to 3] }`,
  each ordered newest-first. `sale`/`auction` stay empty until admins approve works as `sale` or
  auctions are built — that's correct, not a bug.

#### `GET /api/v1/artists?tier=&limit=&cursor=`

`tier=master|emerging` (optional, other values -> `422`) lists only artists of that effective tier; cursor paging works as usual. Logged-out callers may use it.

Only artists with **at least one publicly-visible artwork** appear here (a deliberate default —
no reason to show an empty directory entry for someone with nothing published yet).
- `200` →
  ```jsonc
  { "items": [
    { "slug": "elena-frost", "display_name": "Elena Frost", "tier": "master",
      "primary_medium": "Oil painting", "cover_image_url": null, "avatar_url": null, "is_featured": false }
  ], "next_cursor": "opaque-string-or-null", "teaser": false }
  ```

#### `GET /api/v1/artists/{slug}`

Card shape (including the nullable `avatar_url`, the artist's profile photo) plus `statement`, `years_practising`, `website_url`, `instagram`, `approved_at`, and
`works` (their published artworks, using the artwork card shape above, unpaginated — a
reasonable list size for one artist's page). The artist visibility rule applies (see "When an
artist is public"): `404` until the artist has a publicly visible artwork, even by direct link and
with the artist's own token. A logged-out caller can still get `200` with an empty `works` array,
when the artist is public but none of their works is in the teaser set.
- `200` → detail shape above
- `404` → `{"detail": "Artist not found"}` (unknown slug, deactivated, or no publicly visible
  artwork)

#### Artist tiers (issue #104)

Every artist is `master` or `emerging`; the API returns the effective value as `tier` (never null)
on `GET /artists` items, `GET /artists/{slug}`, the `artist` block of every artwork card/detail
(including wishlist and VR gallery works) and `GET /me/artist-profile`. Rule: the admin's override if
one is set, else `master` when `years_practising >= 15`, else `emerging` (no years = `emerging`).
It is derived on every read, so it follows a change of years or override at once. Artists cannot
change it: `PATCH /me/artist-profile` ignores `tier`. Existing artists need no migration of data (the
override is empty, i.e. automatic). Both tiers go through the same review and visibility rules.

The logged-out sample (teaser) is built from both tiers: the newest 6 works of each tier, topped
up with the newest overall to 12, plus the 3 featured per listing type. The list itself stays
newest-first and is not grouped; request `?tier=master` and `?tier=emerging` separately for
sections.

#### `GET /api/v1/testimonials`

Homepage testimonials block. **Public, no auth needed, and not subject to the logged-out teaser**
(testimonials are marketing copy, not catalogue content). Returns only `is_published = true` rows,
ordered by `sort_order` ascending (ties broken by id). No params, no paging. Sent with
`Cache-Control: public, max-age=60`. There is no admin CRUD yet; rows are seeded by hand.
- `200` →
  ```jsonc
  { "items": [
    { "id": "uuid", "author_name": "Priya Nair", "author_role": "Collector, Bengaluru",
      "avatar_url": null, "quote": "..." }
  ] }
  ```
  `author_role` and `avatar_url` may be `null`. An empty table is `200 {"items": []}`, so hide the
  block when `items` is empty.

#### `GET /api/v1/exhibitions`

The VR galleries ("exhibitions" in the API). Each gallery is one of two kinds, `viewer_kind`:
`vendor_embed` (an external iframe, e.g. Artsteps) or `first_party` (Picasso's own 3D room,
rendered by the frontend from artwork data). Kinds are mixed freely in one list. **Public, auth
optional** (see "Guests and locked galleries" below). Returns only `is_published = true` galleries, ordered by `sort_order` ascending
(ties broken by `created_at`, then id; the admin panel uses the same order): render one button per item, in this order. No params, no paging.

**Guests and locked galleries** (issue #96). A logged-out caller may open the **first** published
gallery in that order, and only that one; the owner rotates it by changing `sort_order`
(unpublished galleries never count). Every other gallery is `locked: true` for a guest. For a
signed-in caller every gallery is `locked: false`.
- Both routes send `Vary: Authorization` (plus `Cache-Control: private, no-store` when a token is
  sent). Send `Authorization: Bearer <access_token>` whenever the user is logged in: without it
  every gallery but the first is locked.
- A present but invalid or expired token is `401 {"detail": "Not authenticated"}` on both routes
  (refresh and retry), never a silent downgrade to the guest view. A `must_change_password`
  account gets `403 {"detail": "password_change_required"}`, as elsewhere.
- `200` →
  ```jsonc
  { "items": [
    { "id": "uuid", "title": "Monsoon Light", "slug": "monsoon-light",
      "cover_image_url": "https://...", "viewer_kind": "vendor_embed",
      "description": "...", "locked": false },
    { "id": "uuid", "title": "The Open Room", "slug": "the-open-room",
      "cover_image_url": null, "viewer_kind": "first_party",
      "description": null, "locked": true }
  ] }
  ```
  `cover_image_url` and `description` may be `null`. The list never contains `vr_tour_url` or
  artworks. An empty table is `200 {"items": []}`. Treat `viewer_kind` as an
  open set: unknown values must render a safe fallback, not crash.

#### `GET /api/v1/exhibitions/{slug}`

One published gallery. The card fields above (including `description` and `locked`) plus
`starts_on` and `ends_on` (`YYYY-MM-DD` or `null`) and `teaser` (always `false`, see below). When
`locked` is `false` there is also **exactly one** of `vr_tour_url` or `artworks` depending on
`viewer_kind` (the other key is absent, not `null`). When `locked` is `true` **both are absent**.
- `200`, `viewer_kind: "vendor_embed"` -> put `vr_tour_url` in an iframe:
  ```jsonc
  { "id": "uuid", "title": "Monsoon Light", "slug": "monsoon-light",
    "cover_image_url": "https://...", "viewer_kind": "vendor_embed",
    "description": "...", "starts_on": "2026-12-01", "ends_on": null,
    "locked": false, "vr_tour_url": "https://www.artsteps.com/embed/...", "teaser": false }
  ```
- `200`, `viewer_kind: "first_party"` -> build the 3D room from `artworks`:
  ```jsonc
  { "id": "uuid", "title": "The Open Room", "slug": "the-open-room",
    "cover_image_url": null, "viewer_kind": "first_party",
    "description": null, "starts_on": null, "ends_on": null, "locked": false,
    "artworks": [
      { "id": "uuid", "slug": "monsoon-over-marina", "title": "Monsoon Over Marina",
        "artist": { "slug": "meera-iyer", "display_name": "Meera Iyer" },
        "primary_image_url": "https://...", "primary_preview_url": "https://...",
        "medium": "Oil on canvas",
        "dimensions": "36 x 24 inches", "year": 2023, "listing_type": "sale",
        "status": "published", "badge": "For Sale", "price": "185000.00", "sold": false,
        "sold_price": null, "auction": null, "in_wishlist": false,
        "wall_position": 1, "width_cm": "91.44", "height_cm": "60.96",
        "texture_url": "https://...", "image_width_px": 1000, "image_height_px": 667 }
    ],
    "teaser": false }
  ```
  - `artworks` use the artwork card shape (§3 Public catalogue) plus `wall_position`, `width_cm`,
    `height_cm` (strings or `null`), `texture_url` and `image_width_px` / `image_height_px`
    (integers or `null`, for aspect ratio).
  - **`wall_position` orders the artworks**: ascending, `null` last, hang them along the walls in
    this order. It is an ordering key, not a coordinate or a unique slot.
  - `texture_url` is the image to load as the painting texture (a lighter preview when one exists,
    otherwise the full image, otherwise `primary_image_url`); it may be `null`.
  - Only artworks with `status` in `published`, `reserved`, `sold` are included.
  - **There is no buy-link field.** Build the buy page URL from the artwork `slug` using your own
    routes (e.g. `/artworks/{slug}`). Show `price` (string, never a float; format it yourself),
    `status`, `badge` and `sold` in the click-a-painting panel.
- `200`, **locked** (guest, not the first gallery). Show the title, description and cover with a
  "Log in to enter" prompt:
  ```jsonc
  { "id": "uuid", "title": "The Open Room", "slug": "the-open-room",
    "cover_image_url": null, "viewer_kind": "first_party",
    "description": null, "starts_on": null, "ends_on": null,
    "locked": true, "teaser": false }
  ```
- **The first gallery is complete for guests**: the tour URL, or every work hung in it. The
  catalogue teaser does not apply to it (this replaces the 2026-11-22 limit for this gallery
  only). Non-public works and deactivated or not-yet-public artists stay hidden, for everyone.
- ⚠️ The catalogue teaser is otherwise unchanged: a guest who follows a painting from the first
  gallery to `GET /artworks/{slug}` still gets the `401` "Log in to see more of the gallery." if
  that work is outside the teaser set. Send them to login.
- `teaser` used to mark a shortened first-party wall for guests. No wall is shortened now, so it is
  always `false`; branch on `locked`.
- `404` -> `{"detail": "Exhibition not found"}` (unknown slug, or the gallery is not published)

### Wishlist (`/me/wishlist*`, Bearer auth)

Every endpoint needs a valid access token (`401 {"detail": "Not authenticated"}` otherwise) and is
blocked while `must_change_password` is true (`403 {"detail": "password_change_required"}`). Every
response carries `Cache-Control: private, no-store`.

- `POST /api/v1/me/wishlist/{artwork_id}` hearts a work. Idempotent: `200` both when it was added
  and when it was already on the list.
  ```jsonc
  // 200
  { "artwork_id": "uuid", "in_wishlist": true }
  ```
  - `404 {"detail": "Artwork not found"}`: unknown id, or not publicly visible (only `published`,
    `reserved`, `sold` works of an active artist; same rule as the catalogue)
  - `409 {"detail": "Your wishlist is full"}`: the user already has 500 items and this one is new.
    Re-adding an item already on the list at the cap is still `200`.
  - `422` if `artwork_id` is not a UUID
- `DELETE /api/v1/me/wishlist/{artwork_id}` removes it. Idempotent: `204` with no body whether or
  not it was on the list, and even if the work has since stopped being public (so a stale heart
  can always be cleared). Never `404`.
- `GET /api/v1/me/wishlist?limit=&cursor=` lists the caller's hearted works, newest added first.
  Same query params, cursor behaviour and card shape as `GET /artworks` (`limit` default 24, max
  100; bad cursor is `400 {"detail": "Invalid cursor"}`):
  ```jsonc
  { "items": [ /* artwork cards, in_wishlist always true */ ], "next_cursor": "opaque-or-null",
    "teaser": false }
  ```
  Works that are no longer publicly visible are left out (they stay on the list and reappear if
  they become public again). `teaser` is always `false` (kept so the type matches `/artworks`).

### Notifications (`/me/notifications`, Bearer auth, issue #88)

In-app only (no email or WhatsApp yet). Every endpoint needs a valid access token
(`401 {"detail": "Not authenticated"}`; `403 {"detail": "password_change_required"}` while
`must_change_password`), is scoped to the caller, and answers with `Cache-Control: private, no-store`.
There is no push channel: poll, or refetch on navigation.

#### `GET /api/v1/me/notifications?limit=&cursor=`

Newest first. `limit` default 24, max 100. `400 {"detail": "Invalid cursor"}`.
```json
{ "items": [ {
      "id": "0b7e...", "kind": "order_paid", "title": "Payment received",
      "body": "Your order CNV-2026-7K3QX9HM for “Niyantran” is confirmed.",
      "link_url": "/orders/5d1c...", "read_at": null,
      "created_at": "2026-12-12T18:06:48.404123Z" } ],
  "next_cursor": null,
  "unread_count": 1 }
```
`unread_count` counts all of the caller's unread notifications, not just this page (use it for the
badge; `?limit=1` is enough). `body` and `link_url` are nullable in the type. Every event below sets
both, except `admin_message`, whose `link_url` is `null` when the admin gave no link. `title` and
`body` are plain text (they contain user-entered titles and admin text: do not render as HTML). An
`admin_message` body may contain `\n` line breaks.

#### `POST /api/v1/me/notifications/read`

```json
{ "ids": ["0b7e...", "91aa..."] }
```
`204`, no body. No body, `{}` or `{"ids": null}` marks **all** of the caller's notifications read;
`{"ids": []}` marks none. Ids that are unknown or belong to someone else are ignored. At most 500
ids; any other field, or a non-UUID id, is `422` and nothing changes. `read_at` keeps the first
time a row was read.

#### What creates a notification

`kind` is an open set: show `title`/`body` and follow `link_url` for a kind you do not know.

| `kind` | Recipient | When | `title` / `body` | `link_url` |
| --- | --- | --- | --- | --- |
| `application_approved` | applicant | admin approves | `Your artist application was approved` / `You can now use your Artist Studio.` | `/studio` |
| `application_rejected` | applicant | admin rejects | `Your artist application was not approved` / the rejection reason | `/become-an-artist` |
| `artwork_approved` | artist | a **submitted** work (`pending_review`) is published | `Your artwork is now live` / `“{title}” was approved and published.` | `/studio/artworks/{id}` |
| `artwork_sent_back` | artist | a submitted work goes back to draft | `Your artwork was sent back` / `“{title}” needs changes: {note}`, or `“{title}” was returned to draft.` when there is no note (admin status change) | `/studio/artworks/{id}` |
| `artwork_sold` | artist | the order is paid (no buyer details) | `Your artwork has sold` / `“{title}” was sold (order {number}). We will handle shipping and your payment.` | `/studio/orders` |
| `order_paid` | buyer | payment captured (including a late payment that revives the order) | `Payment received` / `Your order {number} for “{title}” is confirmed.` | `/orders/{id}` |
| `order_fulfilled` | buyer | admin marks it shipped | `Your order has been shipped` / `Order {number} for “{title}” is on its way.` | `/orders/{id}` |
| `order_cancelled` | buyer | admin cancels, or the payment window expires | `Your order was cancelled` / `Order {number} for “{title}” was cancelled.` (expiry: `... was cancelled because payment was not completed in time.`) | `/orders/{id}` |
| `question_answered` | the user who asked | admin replies | `Your question was answered` / `Open your questions to read the reply.` | `/questions` |
| `shipping_quote_ready` | buyer | owner sends a quote (issue #102) | `Your shipping quote is ready` / `Shipping for “{title}” has been quoted. See the total and pay by {date}.` | `/quotes` |
| `shipping_quote_declined` | buyer | owner declines or withdraws | `Your shipping quote request was declined` / `“{title}”: {reason}` | `/quotes` |
| `shipping_quote_expired` | buyer | a request went 14 days unanswered | `Your shipping quote request expired` / `We could not quote shipping for “{title}” in time. You can request a new quote.` | `/quotes` |
| `shipping_quote_closed` | buyer | artwork sold or withdrawn | `Your shipping quote was closed` / `“{title}” is no longer available, so your quote was closed.` | `/quotes` |
| `order_refunded` | buyer | full `refund.processed` | `Your payment was refunded` / `The payment for order {number} (“{title}”) has been refunded.` | `/orders/{id}` |
| `admin_message` | the users the admin chose (issue #100) | admin sends from the panel | written by the admin: title up to 100 characters, body up to 500 | an internal path, or `null` |

No notification for: a checkout that never started because Razorpay failed (the buyer already got
the error), a partial refund, or an admin publishing a work the artist never submitted (bulk add,
direct publish).

### Overseas shipping quotes (`/me/shipping-quotes*`, Bearer auth, issue #102)

Buyers outside India ask for a shipping quote per order; the owner prices it in the admin panel;
the buyer pays on the site in **INR** (Razorpay). Indian checkout (`POST /artworks/{id}/purchase`)
is unchanged. Auth, `403 password_change_required` and `Cache-Control: private, no-store` are as for
notifications. Errors are `{"detail": "<message>"}`; every message below is user-facing copy except
FastAPI's own `422` list shape.

**Quote statuses:** `requested` (waiting for the owner), `quoted` (price fixed, payable until
`expires_at`, 7 days), `declined` (owner's `decline_reason`), `expired` (a quote not paid within its 7
days, or a request the owner did not answer within 14 days), `closed` (the artwork was sold or
withdrawn, or an account was deactivated), `cancelled` (by the buyer), `paid`. `requested` and `quoted` are the open
states. A quote does NOT reserve the artwork; the order made from it does (same 30-minute window).

#### `POST /api/v1/me/shipping-quotes`

```json
{ "artwork_id": "0b7e...", "shipping_name": "Jane Doe", "shipping_phone": "+44 7700 900123",
  "address": { "line1": "221B Baker Street", "line2": null, "city": "London", "state": null,
               "postal_code": "NW1 6XE", "country": "GB" } }
```
`line2`, `state`, `postal_code` optional. `shipping_phone` must start with `+` and the country code
(8 to 15 digits; spaces, dots, dashes, brackets allowed); stored and returned as `+447700900123`.
`country` is an ISO 3166-1 alpha-2 code (case-insensitive, returned upper case), never `IN`.
Invalid input is `422` (FastAPI shape; messages: `Enter the phone number with its country code, for
example +44 7700 900123`, `Choose a country outside India. Buyers in India can check out directly.`,
`Enter a valid two-letter country code`).

`201` with a quote (below). Sending the identical request again while it is open returns `200` with
the same quote. Errors: `401`; `403` `You can't buy your own artwork`; `404` `Artwork not found`
(draft, unlisted, removed, unknown, or the artist is deactivated); `409` `This artwork is no longer
available` (reserved or sold); `409` `This artwork is not for sale at a fixed price`; `409` `You
already have an open quote request for this artwork` (open, with a different address); `409` `You
already have 5 open quote requests. Please wait for one to be answered or to expire before asking
for another.`

```json
{ "id": "5d1c...", "status": "quoted",
  "artwork": { "id": "0b7e...", "slug": "niyantran", "title": "Niyantran",
               "primary_image_url": "...", "artist_name": "Elena Frost",
               "artist": { "display_name": "Elena Frost" } },
  "shipping_name": "Jane Doe", "shipping_phone": "+447700900123",
  "address": { "line1": "221B Baker Street", "line2": null, "city": "London", "state": null,
               "postal_code": "NW1 6XE", "country": "GB" },
  "currency": "INR", "artwork_price": "16000.10", "shipping_amount": "4500.50", "total": "20500.60",
  "note": "Shipped crated.", "decline_reason": null,
  "quoted_at": "2026-12-13T10:00:00Z", "expires_at": "2026-12-20T10:00:00Z",
  "created_at": "2026-12-12T18:00:00Z", "order_id": null }
```
`artwork_price`, `shipping_amount`, `total`, `note`, `quoted_at`, `expires_at` are `null` until
quoted. Amounts are rupee strings with two decimals, fixed when the owner quoted (a later change of
the artwork's price does not touch them). `order_id` is the quote's order while it is awaiting
payment or has been paid (never a cancelled one). Statuses beyond the five you listed: `closed`
and `cancelled`.

#### `GET /api/v1/me/shipping-quotes?limit=&cursor=`

`{"items": [Quote...], "next_cursor": null}`, newest first (`limit` default 24, max 100;
`400 {"detail": "Invalid cursor"}`). The caller's own quotes only. Reading releases the caller's
stale quotes (expired, or closed because the work was withdrawn).

#### `POST /api/v1/me/shipping-quotes/{id}/cancel`

No body. The buyer withdraws their own `requested` or `quoted` quote, which frees the open-request
slot (the one-open-quote-per-artwork and 5-open limits) so they can ask again, with a new address
if they like. `200` with the Quote (`status: "cancelled"`). Calling it again on a cancelled quote
returns `200` with the same quote. It never touches an order. Errors: `401`; `404` `Quote not
found` (also another user's quote); `409` `You have an order for this quote awaiting payment.
Complete it or wait for it to expire before cancelling.`; `409` `This quote can no longer be
cancelled` (declined, expired, closed or paid). After cancelling, `POST .../order` answers `409`
`This quote was cancelled`.

**Expiry.** A `requested` quote the owner has not answered within 14 days becomes `expired` and
the buyer gets a `shipping_quote_expired` notification (`Your shipping quote request expired`,
link `/quotes`). A `quoted` quote expires 7 days after sending, with no notification, and not
while its order awaits payment. Both are applied on read and every 5 minutes.

#### `POST /api/v1/me/shipping-quotes/{id}/order`

```json
{ "accept_duties": true }
```
The buyer must tick that import duties and local taxes are theirs to pay; `accept_duties` must be
the boolean `true`. There is no price field: the total is the stored `artwork_price + shipping_amount`
and the address is the quoted one. Same response as `POST /artworks/{id}/purchase`: `201`
`{"order": Order, "razorpay": {key_id, order_id, amount (integer paise), currency}}`, or `200` with
the same order and Razorpay order when this quote already has an order awaiting payment (a double
click, or resuming checkout). Then open Razorpay Checkout and call `POST /orders/{id}/pay` exactly as
for a domestic order.

Errors: `401`; `404` `Quote not found` (also another user's quote); `400` `Please accept that import
duties and local taxes are yours to pay.`; `403` `You can't buy your own artwork`; `409` `This quote
is not ready yet` (`requested`); `409` `This quote request was declined`; `409` `This quote was
closed because the artwork is no longer available`; `409` `This quote has expired. Please request a
new one.`; `409` `This quote has already been paid`; `409` `Another buyer is paying for this artwork
right now. Please try again later.` (the quote stays valid); `409` `You already have an order for this
artwork awaiting payment. Complete it or wait for it to expire.`; `503` `Payments are not available
yet`; `503`/`502` as for purchase (the reservation is released). If the reservation lapses unpaid,
call this again while the quote is valid to get a new order.

#### Order additions (additive, every `Order`)

`artwork_amount` (price of the work), `shipping_amount` (`"0.00"` for domestic), `shipping_country`
(`"IN"` for domestic), `quote_id` (`null` for domestic), `overseas_address` (`{line1, line2, city,
state, postal_code, country}`; `null` for domestic). `amount` stays the **total charged**
(`artwork_amount + shipping_amount`). For an overseas order `shipping_address` is `null` (it keeps its
Indian shape) and `overseas_address` is set. `POST /artworks/{id}/purchase` answers `409` `You have an
overseas order for this artwork awaiting payment. Complete it from your shipping quotes, or wait for
it to expire.` while the buyer has such an order. `GET /studio/orders` shows artists the artwork price
(`amount` without shipping) and, as before, nothing about the buyer. The artwork's `sold_price` is the
artwork price, not the total.

Notifications (`link_url` `/quotes`): `shipping_quote_expired` (`Your shipping quote request
expired`), `shipping_quote_ready` (`Your shipping quote is ready`),
`shipping_quote_declined` (`Your shipping quote request was declined`, body has the reason),
`shipping_quote_closed` (`Your shipping quote was closed`). Expiry sends none.

### Questions (`/me/questions`, Bearer auth, issue #89)

A signed-in user asks the owner a question; the owner answers once in the admin panel, or closes it
without a reply. A follow-up is a new question. Auth, `403 password_change_required` and
`Cache-Control: private, no-store` are as for notifications.

#### `POST /api/v1/me/questions`

```json
{ "message": "Is this still available?", "artwork_id": "uuid, optional (omit or null)" }
```
`201` with the question (shape below). `message` is trimmed and must be 1 to 2000 characters after
trimming; a line break counts as one character. `artwork_id` is the artwork's `id` (not its slug).

| Status | Body |
| --- | --- |
| `422` | `{"detail": {"message": ["Write your question."]}}` |
| `422` | `{"detail": {"message": ["Your question can be at most 2000 characters."]}}` |
| `404` | `{"detail": "Artwork not found"}` (unknown, or its page is not public) |
| `409` | `{"detail": "You already have 5 unanswered questions. Please wait for a reply before asking another."}` |
| `422` | FastAPI's list shape, when `message` is missing or `artwork_id` is not a UUID |

The limit counts `open` questions; answering or closing one frees a place.

#### `GET /api/v1/me/questions?limit=&cursor=`

The caller's own questions, newest first. `limit` default 24, max 100.
`400 {"detail": "Invalid cursor"}`.
```json
{ "items": [ {
      "id": "7c1f...", "message": "Is this still available?",
      "artwork": { "slug": "niyantran", "title": "Niyantran" },
      "status": "answered", "answer": "Yes, it is.",
      "answered_at": "2026-12-12T18:30:00.000000Z",
      "created_at": "2026-12-12T18:22:33.230249Z" } ],
  "next_cursor": null }
```
`status` is `open`, `answered` or `closed`. `answer` and `answered_at` are `null` unless `answered`
(a `closed` question has no reply: show it as closed). `artwork` is `null` when the question was not
about a work, **or the work's page is no longer public**. `message` and `answer` are plain text with
`\n` line breaks: do not render as HTML.

A reply creates a notification (`kind` `question_answered`, `link_url` `/questions`); closing does not.

---

## 4. Priority build plan

Ordered so that nothing blocks on something later in the list. Roughly follows PRD §7, adjusted
for what's actually done and for the Bearer-auth gap above.

### Phase 1 — Finish auth ✅ done except password reset
1. ✅ `get_current_user` dependency: verifies the `Authorization: Bearer` JWT, re-reads `is_admin`
   / `artist_status` from `users` on every request per PRD rule 26 (never trust stale claims).
2. ✅ `POST /auth/login`
3. ✅ `GET /auth/me`
4. ✅ `/auth/sessions` and `/auth/logout-all` now use the Bearer dependency.
5. ✅ `DELETE /auth/sessions/{id}`
6. 🚧 `POST /auth/password/forgot` / `/reset` — still needs an email-provider decision first.
7. 🚧 Fix the error envelope to match PRD §4's RFC 7807 shape (or update PRD if the team decides
   the current shape is fine) — do this **before** the frontend builds its error-handling layer.
   Still not done; see the Error shape note in §2.

### Phase 2 — Artist identity + artwork core ✅ done
8. ✅ `artist_profiles`, `artworks`, `artwork_images` tables (PRD §3.3, §3.5)
9. ✅ Public catalogue: `GET /artworks`, `/artworks/{slug}`, `/artworks/featured`, `/artists`,
   `/artists/{slug}` — home/explore/detail pages can go live against real data now. `sale`/
   `auction` listings and price sorting won't have real data until admins approve works as
   `sale` (auction listings need Phase 4).
10. ✅ `artist_applications` + `application_works` tables (PRD §3.4); `/me/artist-application*`
    endpoints (rules 1–3)
11. ✅ Admin review queue: `/admin/applications*` (rule 5–6, including the three-draft-artwork
    creation on approval) plus a session-cookie HTML admin panel at `/admin/*` (not in the
    original PRD, added for operational convenience) covering the same actions, now with PRD
    rule 10 enforced before anything can become publicly visible.

### Phase 3 — Studio
12. ✅ `/studio/overview`, `/studio/artworks` CRUD, `/publish`, `/unlist`, listing-type rule 8
    (rule 9 needs auctions)
13. ✅ `/studio/artworks/{id}/images` (multipart, server-side processing; not presigned)

### Phase 4 — Auctions & bidding
14. `auctions` + `bids` tables (PRD §3.6)
15. `/auctions*`, `/studio/artworks/{id}/auction`, `/studio/auctions/{id}`
16. Bid placement with `SELECT ... FOR UPDATE` (rule 15) — reuse the row-locking pattern already
    proven out in `/auth/refresh`
17. `open_scheduled_auctions` / `close_due_auctions` background jobs, `/ws/auctions/{id}`

### Phase 5 — Checkout
18. `orders` + `payments` tables (PRD §3.7)
19. `/artworks/{id}/purchase`, `/orders/{id}/pay`, `/webhooks/payments/{provider}`
20. `expire_unpaid_orders` job

### Phase 6 — Everything else
21. `/me/bids`, `/me/orders`, `/me/wishlist` ✅ done, `/me/profile`, `/me/notifications` ✅ done
22. `/exhibitions` ✅ done (`/testimonials` is done too)
23. Remaining notification jobs (outbid, ending-soon reminders)

---

## 5. For the frontend dev, right now

- **Login and signup are both real** — `/auth/register` and `/auth/login` return the same shape;
  store `access_token` in memory (not localStorage — 15 min lifetime, refresh via the
  cookie-backed `/auth/refresh` on 401), rely on the browser to carry `refresh_token`
  automatically since it's `httpOnly`. Use `/auth/check-email` for inline "email already taken"
  validation on the signup form, and `GET /auth/me` to hydrate the logged-in session on page load.
- **The "apply to be an artist" flow is real too** — `/me/artist-application` (create/update),
  `/me/artist-application/works/{slot}` (the 3 work-sample slots), and `/submit`. Remember `GET`
  404s until the applicant's first successful `POST` — that's the "show the empty form" signal,
  not an error.
- Don't build against the RFC 7807 error shape yet (§2) — use `error.detail` as a string (it's
  sometimes a string, sometimes an object keyed by field name — see the artist-application
  `422`s above) and expect a follow-up change.
- **The public catalogue is real now** — `GET /artworks` (filters, sort, cursor pagination),
  `/artworks/{slug}`, `/artworks/featured` (homepage), `/artists`, `/artists/{slug}`. No auth
  needed on any of these. Right now there's a handful of real published artworks under one
  artist to build against on the live deployment; `sale`/`auction` listings and price-sorted
  results stay empty until admins approve works as `sale`, so don't build the "for sale" / "live auction"
  sections expecting real data yet — `display`-listing browsing is what's real today.
  `GET /testimonials` is real now (see §3); `/exhibitions` and `/exhibitions/{slug}` are real too (see §3): one button per gallery from the
  list, vendor galleries render `vr_tour_url` in an iframe, first-party ones render a 3D room from
  `artworks`.
- Google sign-in is backed by `POST /api/v1/auth/google` (§3). The OAuth client ID the
  frontend uses must be the same one set as `GOOGLE_CLIENT_ID` on the server. Apple and
  Facebook buttons are **not** backed by anything.