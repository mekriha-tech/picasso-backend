"""Wishlist (heart): /me/wishlist endpoints, in_wishlist on every artwork card, caching headers,
and the rule that a deactivated user's artist profile and works are not public (issue #77).
SQLite stands in for Postgres with foreign keys enforced; real Bearer tokens are used throughout
(no auth dependency overrides) so invalid and expired tokens behave as in production."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from jose import jwt
from sqlalchemy import delete, func, select

from app.api.deps import PASSWORD_CHANGE_REQUIRED
from app.core.config import settings
from app.core.security import create_access_token
from app.db.session import get_db
from app.main import app
from app.models.artist_profile import ArtistProfile
from app.models.artwork import Artwork, ArtworkStatus, ListingType
from app.models.exhibition import Exhibition, ExhibitionArtwork
from app.models.user import ArtistStatus, User
from app.models.wishlist_item import WishlistItem
from app.services import wishlist as wishlist_service

API = "/api/v1"
FULL = "Your wishlist is full"


class Env:
    def __init__(self, client, harness):
        self.c, self.h = client, harness
        self.artist_uid, self.artist = self.make_artist("Elena Frost")
        self.me = self.user("Asha Rao")
        self.other = self.user("Ben Other")

    def add(self, *objs):
        async def go():
            async with self.h.session() as s:
                s.add_all(objs)
                await s.commit()

        self.h.run(go())

    def run_query(self, fn):
        async def go():
            async with self.h.session() as s:
                return await fn(s)

        return self.h.run(go())

    def make_artist(self, name, **user_kw):
        uid, pid = uuid.uuid4(), uuid.uuid4()
        self.add(User(id=uid, email=f"{uid.hex}@a.test", full_name=name,
                      artist_status=ArtistStatus.approved, **user_kw))
        self.add(ArtistProfile(id=pid, user_id=uid, display_name=name, slug=f"a-{pid.hex[:6]}",
                               primary_medium="Oil"))
        return uid, pid

    def user(self, name="U", **kw):
        uid = uuid.uuid4()
        self.add(User(id=uid, email=f"{uid.hex}@b.test", full_name=name, **kw))
        return uid

    def work(self, status=ArtworkStatus.published, artist=None, listing=ListingType.sale, title="W",
             published_at=None):
        aid = uuid.uuid4()
        self.add(Artwork(
            id=aid, artist_id=artist or self.artist, title=title, slug=f"w-{aid.hex[:8]}",
            year=2024, medium="Oil", status=status, listing_type=listing,
            price="1000.00" if listing == ListingType.sale else None,
            published_at=published_at or datetime.now(timezone.utc),
        ))
        return aid

    def slug(self, aid):
        return self.run_query(lambda s: _scalar(s, select(Artwork.slug).where(Artwork.id == aid)))

    def hdr(self, uid):
        return {"Authorization": f"Bearer {create_access_token(subject=str(uid))}"}

    def heart(self, uid, aid):
        return self.c.post(f"{API}/me/wishlist/{aid}", headers=self.hdr(uid))

    def unheart(self, uid, aid):
        return self.c.delete(f"{API}/me/wishlist/{aid}", headers=self.hdr(uid))

    def listing(self, uid, **params):
        return self.c.get(f"{API}/me/wishlist", headers=self.hdr(uid), params=params)

    def rows(self, uid=None):
        async def q(s):
            stmt = select(WishlistItem.artwork_id)
            if uid is not None:
                stmt = stmt.where(WishlistItem.user_id == uid)
            return set((await s.execute(stmt)).scalars().all())

        return self.run_query(q)


async def _scalar(s, stmt):
    return (await s.execute(stmt)).scalar_one()


@pytest.fixture
def env(harness):
    async def override_db():
        async with harness.session() as s:
            yield s

    app.dependency_overrides[get_db] = override_db
    yield Env(TestClient(app), harness)
    app.dependency_overrides.clear()


def expired_token(uid):
    return jwt.encode(
        {"exp": datetime.now(timezone.utc) - timedelta(minutes=5), "sub": str(uid), "type": "access"},
        settings.SECRET_KEY, algorithm="HS256",
    )


# ------------------------------------------------------------------ add / remove

def test_add_returns_200_and_is_idempotent(env):
    w = env.work()
    for _ in range(2):
        r = env.heart(env.me, w)
        assert r.status_code == 200
        assert r.json() == {"artwork_id": str(w), "in_wishlist": True}
    assert env.rows(env.me) == {w}


def test_remove_is_idempotent_204(env):
    w = env.work()
    env.heart(env.me, w)
    for _ in range(2):
        r = env.unheart(env.me, w)
        assert r.status_code == 204
        assert r.content == b""
    assert env.rows(env.me) == set()


def test_remove_of_never_added_or_unknown_artwork_is_204(env):
    assert env.unheart(env.me, env.work()).status_code == 204
    assert env.unheart(env.me, uuid.uuid4()).status_code == 204


def test_add_requires_auth(env):
    w = env.work()
    assert env.c.post(f"{API}/me/wishlist/{w}").status_code == 401
    assert env.c.delete(f"{API}/me/wishlist/{w}").status_code == 401
    assert env.c.get(f"{API}/me/wishlist").status_code == 401
    bad = {"Authorization": "Bearer nonsense"}
    assert env.c.post(f"{API}/me/wishlist/{w}", headers=bad).status_code == 401


def test_deactivated_user_cannot_use_wishlist(env):
    uid = env.user("Gone", is_active=False)
    assert env.heart(uid, env.work()).status_code == 401


def test_must_change_password_user_is_blocked(env):
    uid = env.user("Temp", must_change_password=True)
    w = env.work()
    for r in (env.heart(uid, w), env.unheart(uid, w), env.listing(uid)):
        assert r.status_code == 403
        assert r.json() == {"detail": PASSWORD_CHANGE_REQUIRED}
    assert env.rows(uid) == set()


@pytest.mark.parametrize("status", [ArtworkStatus.draft, ArtworkStatus.pending_review,
                                    ArtworkStatus.removed])
def test_add_non_public_artwork_404(env, status):
    r = env.heart(env.me, env.work(status=status))
    assert r.status_code == 404
    assert r.json() == {"detail": "Artwork not found"}
    assert env.rows() == set()


def test_add_unknown_artwork_404(env):
    r = env.heart(env.me, uuid.uuid4())
    assert (r.status_code, r.json()) == (404, {"detail": "Artwork not found"})


def test_add_reserved_and_sold_allowed(env):
    for st in (ArtworkStatus.reserved, ArtworkStatus.sold):
        assert env.heart(env.me, env.work(status=st)).status_code == 200


def test_add_work_of_deactivated_artist_404(env):
    _, pid = env.make_artist("Hidden", is_active=False)
    r = env.heart(env.me, env.work(artist=pid))
    assert (r.status_code, r.json()) == (404, {"detail": "Artwork not found"})


def test_malformed_artwork_id_is_422(env):
    assert env.c.post(f"{API}/me/wishlist/not-a-uuid", headers=env.hdr(env.me)).status_code == 422


def test_remove_still_works_after_artwork_became_invisible(env):
    w = env.work()
    env.heart(env.me, w)

    async def retire(s):
        a = await s.get(Artwork, w)
        a.status = ArtworkStatus.removed
        await s.commit()

    env.run_query(retire)
    assert env.listing(env.me).json()["items"] == []
    assert env.unheart(env.me, w).status_code == 204
    assert env.rows(env.me) == set()


def test_add_response_is_not_cacheable(env):
    r = env.heart(env.me, env.work())
    assert r.headers["cache-control"] == "private, no-store"


# ------------------------------------------------------------------ cap

def _fill(env, uid, n):
    ids = [env.work(title=f"F{i}") for i in range(n)]
    now = datetime.now(timezone.utc)
    env.add(*[WishlistItem(user_id=uid, artwork_id=a, created_at=now) for a in ids])
    return ids


def test_cap_blocks_new_item_with_409(env):
    assert wishlist_service.WISHLIST_LIMIT == 500
    ids = _fill(env, env.me, 500)
    extra = env.work()
    r = env.heart(env.me, extra)
    assert (r.status_code, r.json()) == (409, {"detail": FULL})
    assert extra not in env.rows(env.me)
    assert len(env.rows(env.me)) == 500
    # An already-present item stays an idempotent 200 at the cap.
    assert env.heart(env.me, ids[0]).status_code == 200
    # Removing one frees a slot.
    assert env.unheart(env.me, ids[0]).status_code == 204
    assert env.heart(env.me, extra).status_code == 200


def test_cap_is_per_user(env):
    _fill(env, env.me, 500)
    assert env.heart(env.other, env.work()).status_code == 200


# ------------------------------------------------------------------ concurrency

def test_double_add_race_is_a_single_row(env):
    """Both requests passed the existence check before either inserted: the loser's insert hits
    the primary key. It must come back as success, not a 500."""
    w = env.work()

    async def go():
        async with env.h.session() as s1, env.h.session() as s2:
            assert await wishlist_service.add(s1, env.me, w) is True
            # s2 behaves as if it checked before s1 committed
            real = wishlist_service._exists
            calls = {"n": 0}

            async def stale(db, uid, aid):
                calls["n"] += 1
                return False if calls["n"] == 1 else await real(db, uid, aid)

            wishlist_service._exists = stale
            try:
                assert await wishlist_service.add(s2, env.me, w) is True
            finally:
                wishlist_service._exists = real

    env.h.run(go())
    assert env.rows(env.me) == {w}


# ------------------------------------------------------------------ list

def test_list_newest_added_first_and_only_mine(env):
    a, b, c = env.work(title="a"), env.work(title="b"), env.work(title="c")
    env.heart(env.me, a)
    env.heart(env.me, c)
    env.heart(env.me, b)
    env.heart(env.other, a)
    body = env.listing(env.me).json()
    assert [i["title"] for i in body["items"]] == ["b", "c", "a"]
    assert all(i["in_wishlist"] is True for i in body["items"])
    assert body["next_cursor"] is None
    assert body["teaser"] is False
    assert [i["title"] for i in env.listing(env.other).json()["items"]] == ["a"]
    assert env.listing(env.user("Nobody")).json()["items"] == []


def test_list_card_shape_matches_artworks(env):
    w = env.work()
    env.heart(env.me, w)
    card = env.listing(env.me).json()["items"][0]
    catalogue_card = env.c.get(f"{API}/artworks", headers=env.hdr(env.me)).json()["items"][0]
    assert set(card) == set(catalogue_card)


def test_list_pagination_walks_every_item_once(env):
    ids = [env.work(title=f"t{i}") for i in range(5)]
    for w in ids:
        env.heart(env.me, w)
    seen, cursor, pages = [], None, 0
    while True:
        params = {"limit": 2}
        if cursor:
            params["cursor"] = cursor
        body = env.listing(env.me, **params).json()
        seen += [i["id"] for i in body["items"]]
        pages += 1
        cursor = body["next_cursor"]
        if cursor is None:
            break
    assert pages == 3
    assert seen == [str(w) for w in reversed(ids)]


def test_list_same_instant_rows_paginate_without_loss(env):
    now = datetime.now(timezone.utc)
    ids = [env.work() for _ in range(4)]
    env.add(*[WishlistItem(user_id=env.me, artwork_id=a, created_at=now) for a in ids])
    first = env.listing(env.me, limit=2).json()
    second = env.listing(env.me, limit=2, cursor=first["next_cursor"]).json()
    got = [i["id"] for i in first["items"] + second["items"]]
    assert sorted(got) == sorted(str(a) for a in ids) and second["next_cursor"] is None


def test_list_bad_cursor_and_limit(env):
    assert env.listing(env.me, cursor="garbage").status_code == 400
    assert env.listing(env.me, limit=0).status_code == 422
    assert env.listing(env.me, limit=101).status_code == 422


def test_list_only_currently_visible_works(env):
    keep, gone, unlisted = env.work(title="keep"), env.work(title="gone"), env.work(title="draft")
    _, hidden_artist = env.make_artist("Hidden", is_active=False)
    from_hidden = env.work(artist=hidden_artist, title="hidden")
    env.add(*[WishlistItem(user_id=env.me, artwork_id=a, created_at=datetime.now(timezone.utc))
              for a in (keep, gone, unlisted, from_hidden)])

    async def retire(s):
        (await s.get(Artwork, gone)).status = ArtworkStatus.removed
        (await s.get(Artwork, unlisted)).status = ArtworkStatus.draft
        await s.commit()

    env.run_query(retire)
    assert [i["title"] for i in env.listing(env.me).json()["items"]] == ["keep"]


def test_list_is_not_cacheable(env):
    r = env.listing(env.me)
    assert r.headers["cache-control"] == "private, no-store"


# ------------------------------------------------------------------ cascade

def test_rows_cascade_when_artwork_deleted(env):
    w = env.work()
    env.heart(env.me, w)
    env.heart(env.other, w)

    async def go(s):
        await s.execute(delete(Artwork).where(Artwork.id == w))
        await s.commit()

    env.run_query(go)
    assert env.rows() == set()


def test_rows_cascade_when_user_deleted(env):
    w = env.work()
    env.heart(env.me, w)
    env.heart(env.other, w)

    async def go(s):
        await s.execute(delete(User).where(User.id == env.me))
        await s.commit()

    env.run_query(go)
    assert env.rows(env.me) == set()
    assert env.rows(env.other) == {w}


def test_duplicate_row_is_rejected_by_the_database(env):
    from sqlalchemy.exc import IntegrityError

    w = env.work()
    env.heart(env.me, w)
    with pytest.raises(IntegrityError):
        env.add(WishlistItem(user_id=env.me, artwork_id=w))


# ------------------------------------------------------------------ in_wishlist on cards

def _flags(items):
    return {i["title"]: i["in_wishlist"] for i in items}


def test_artworks_list_flags_per_viewer(env):
    a, b = env.work(title="a"), env.work(title="b")
    env.heart(env.me, a)
    env.heart(env.other, b)
    assert _flags(env.c.get(f"{API}/artworks", headers=env.hdr(env.me)).json()["items"]) == {
        "a": True, "b": False}
    assert _flags(env.c.get(f"{API}/artworks", headers=env.hdr(env.other)).json()["items"]) == {
        "a": False, "b": True}


def test_artworks_list_anonymous_all_false(env):
    env.heart(env.me, env.work(title="a"))
    r = env.c.get(f"{API}/artworks")
    assert r.status_code == 200
    assert _flags(r.json()["items"]) == {"a": False}


def test_featured_flags_per_viewer_and_anonymous(env):
    s = env.work(title="s", listing=ListingType.sale)
    env.work(title="d", listing=ListingType.display)
    env.heart(env.me, s)
    mine = env.c.get(f"{API}/artworks/featured", headers=env.hdr(env.me)).json()
    assert [c["in_wishlist"] for c in mine["sale"]] == [True]
    assert [c["in_wishlist"] for c in mine["display"]] == [False]
    other = env.c.get(f"{API}/artworks/featured", headers=env.hdr(env.other)).json()
    assert [c["in_wishlist"] for c in other["sale"]] == [False]
    anon = env.c.get(f"{API}/artworks/featured").json()
    assert [c["in_wishlist"] for c in anon["sale"]] == [False]


def test_featured_never_401s_on_a_bad_token(env):
    """Featured has always ignored the token; it must keep answering 200 for any Authorization."""
    s = env.work(title="s")
    env.heart(env.me, s)
    for token in ("garbage", expired_token(env.me)):
        r = env.c.get(f"{API}/artworks/featured", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200
        assert [c["in_wishlist"] for c in r.json()["sale"]] == [False]
    temp = env.user("Temp", must_change_password=True)
    assert env.c.get(f"{API}/artworks/featured", headers=env.hdr(temp)).status_code == 200


def test_detail_flags_per_viewer(env):
    w = env.work()
    slug = env.slug(w)
    env.heart(env.me, w)
    assert env.c.get(f"{API}/artworks/{slug}", headers=env.hdr(env.me)).json()["in_wishlist"] is True
    assert env.c.get(f"{API}/artworks/{slug}", headers=env.hdr(env.other)).json()["in_wishlist"] is False
    assert env.c.get(f"{API}/artworks/{slug}").json()["in_wishlist"] is False


def test_artist_page_works_flag_per_viewer(env):
    a, b = env.work(title="a"), env.work(title="b")
    env.heart(env.me, b)
    slug = env.run_query(lambda s: _scalar(s, select(ArtistProfile.slug).where(
        ArtistProfile.id == env.artist)))
    works = env.c.get(f"{API}/artists/{slug}", headers=env.hdr(env.me)).json()["works"]
    assert _flags(works) == {"a": False, "b": True}
    works = env.c.get(f"{API}/artists/{slug}", headers=env.hdr(env.other)).json()["works"]
    assert _flags(works) == {"a": False, "b": False}
    works = env.c.get(f"{API}/artists/{slug}").json()["works"]
    assert _flags(works) == {"a": False, "b": False}


def test_first_party_exhibition_walls_flag_per_viewer(env):
    ex = uuid.uuid4()
    env.add(Exhibition(id=ex, title="Room", slug="room", viewer_kind="first_party", is_published=True))
    a, b = env.work(title="a"), env.work(title="b")
    env.add(ExhibitionArtwork(exhibition_id=ex, artwork_id=a, wall_position=1),
            ExhibitionArtwork(exhibition_id=ex, artwork_id=b, wall_position=2))
    env.heart(env.me, a)
    mine = env.c.get(f"{API}/exhibitions/room", headers=env.hdr(env.me)).json()["artworks"]
    assert _flags(mine) == {"a": True, "b": False}
    anon = env.c.get(f"{API}/exhibitions/room").json()["artworks"]
    assert _flags(anon) == {"a": False, "b": False}


def test_invalid_and_expired_tokens_unchanged_on_optional_auth_endpoints(env):
    """The existing contract (docs/API_REFERENCE.md): a token that is present but bad is a 401 so
    the client refreshes, not a silent downgrade to the anonymous view. Wishlist does not alter it."""
    w = env.work()
    slug = env.slug(w)
    env.heart(env.me, w)
    for token in ("garbage", expired_token(env.me)):
        h = {"Authorization": f"Bearer {token}"}
        assert env.c.get(f"{API}/artworks", headers=h).status_code == 401
        assert env.c.get(f"{API}/artworks/{slug}", headers=h).status_code == 401


def test_membership_is_one_batched_query_per_response(env):
    from sqlalchemy import event

    for i in range(6):
        env.heart(env.me, env.work(title=f"w{i}"))
    statements = []

    def count(conn, cursor, statement, *a):
        if "wishlist_items" in statement:
            statements.append(statement)

    engine = env.h.engine.sync_engine
    event.listen(engine, "before_cursor_execute", count)
    try:
        r = env.c.get(f"{API}/artworks", headers=env.hdr(env.me))
        assert len(r.json()["items"]) == 6
        assert len(statements) == 1
        statements.clear()
        env.c.get(f"{API}/artworks/featured", headers=env.hdr(env.me))
        assert len(statements) == 1
    finally:
        event.remove(engine, "before_cursor_execute", count)


# ------------------------------------------------------------------ caching

@pytest.mark.parametrize("path", [
    "/artworks", "/artworks/featured", "/artworks/{slug}", "/artists/{artist}", "/exhibitions/room",
])
def test_viewer_dependent_responses_vary_and_are_private_with_a_token(env, path):
    w = env.work()
    env.add(Exhibition(id=uuid.uuid4(), title="Room", slug="room", viewer_kind="first_party",
                       is_published=True))
    artist_slug = env.run_query(lambda s: _scalar(s, select(ArtistProfile.slug).where(
        ArtistProfile.id == env.artist)))
    url = API + path.format(slug=env.slug(w), artist=artist_slug)
    anon = env.c.get(url)
    assert anon.status_code == 200
    assert "authorization" in anon.headers["vary"].lower()
    authed = env.c.get(url, headers=env.hdr(env.me))
    assert authed.status_code == 200
    assert "authorization" in authed.headers["vary"].lower()
    assert authed.headers["cache-control"] == "private, no-store"


# ------------------------------------------------------------------ deactivated users are not public

@pytest.fixture
def ghost(env):
    """A deactivated artist with a published work, plus a normal artist for contrast."""
    uid, pid = env.make_artist("Smoke Artist", is_active=False)
    work = env.work(artist=pid, title="ghost-work")
    env.work(title="visible-work")
    slug = env.run_query(lambda s: _scalar(s, select(ArtistProfile.slug).where(ArtistProfile.id == pid)))
    return env, uid, pid, work, slug


def test_deactivated_artist_absent_from_every_public_surface(ghost):
    env, uid, pid, work, artist_slug = ghost
    h = env.hdr(env.me)
    work_slug = env.slug(work)

    artists = env.c.get(f"{API}/artists", headers=h).json()["items"]
    assert artist_slug not in [a["slug"] for a in artists]
    assert len(artists) == 1

    assert [i["title"] for i in env.c.get(f"{API}/artworks", headers=h).json()["items"]] == [
        "visible-work"]
    assert env.c.get(f"{API}/artworks", headers=h, params={"q": "ghost"}).json()["items"] == []
    assert env.c.get(f"{API}/artworks", headers=h, params={"artist_id": str(pid)}).json()["items"] == []
    assert [i["title"] for i in env.c.get(f"{API}/artworks").json()["items"]] == ["visible-work"]
    feat = env.c.get(f"{API}/artworks/featured").json()
    assert [c["title"] for c in feat["sale"]] == ["visible-work"]
    assert env.c.get(f"{API}/artists/{artist_slug}", headers=h).status_code == 404
    assert env.c.get(f"{API}/artists/{artist_slug}").status_code == 404
    assert env.c.get(f"{API}/artworks/{work_slug}", headers=h).status_code == 404
    assert env.c.get(f"{API}/artworks/{work_slug}").status_code == 404


def test_deactivated_artist_works_absent_from_exhibition_walls(ghost):
    env, uid, pid, work, _ = ghost
    ex = uuid.uuid4()
    env.add(Exhibition(id=ex, title="Room", slug="room", viewer_kind="first_party", is_published=True))
    env.add(ExhibitionArtwork(exhibition_id=ex, artwork_id=work, wall_position=1))
    assert env.c.get(f"{API}/exhibitions/room", headers=env.hdr(env.me)).json()["artworks"] == []


def test_reactivating_restores_the_artist(ghost):
    env, uid, pid, work, artist_slug = ghost

    async def go(s):
        (await s.get(User, uid)).is_active = True
        await s.commit()

    env.run_query(go)
    assert env.c.get(f"{API}/artists/{artist_slug}").status_code == 200
