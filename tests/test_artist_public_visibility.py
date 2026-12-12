"""An artist is public only while the account is active and at least one of their artworks is
published, reserved or sold (issue #86). Derived from artworks on every request. Covers every
public surface, and that the artist's own and studio views are unchanged."""
import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.security import create_access_token
from app.db.session import get_db
from app.main import app
from app.models.artist_profile import ArtistProfile
from app.models.artwork import Artwork, ArtworkStatus, ListingType
from app.models.artwork_image import ArtworkImage
from app.models.exhibition import Exhibition, ExhibitionArtwork
from app.models.user import ArtistStatus, User
from app.services import artwork_admin, artwork_review

API = "/api/v1"
HIDDEN = (ArtworkStatus.draft, ArtworkStatus.pending_review, ArtworkStatus.unlisted,
          ArtworkStatus.removed)
PUBLIC = (ArtworkStatus.published, ArtworkStatus.reserved, ArtworkStatus.sold)


class Env:
    def __init__(self, client, harness):
        self.c, self.h = client, harness
        self.viewer = self.user("Viewer")
        self.admin = self.user("Boss", is_admin=True)
        self.uid = self.user("Nila Nair", artist_status=ArtistStatus.approved)
        self.pid, self.slug = uuid.uuid4(), "nila-nair"
        self.add(ArtistProfile(id=self.pid, user_id=self.uid, display_name="Nila Nair",
                               slug=self.slug, primary_medium="Oil"))

    def add(self, *objs):
        async def go():
            async with self.h.session() as s:
                for o in objs:
                    s.add(o)
                    await s.flush()
                await s.commit()

        self.h.run(go())

    def db(self, fn):
        async def go():
            async with self.h.session() as s:
                return await fn(s)

        return self.h.run(go())

    def user(self, name, **kw):
        uid = uuid.uuid4()
        self.add(User(id=uid, email=f"{uid.hex}@t.test", full_name=name, **kw))
        return uid

    def work(self, status, *, artist=None, listing=ListingType.display):
        aid = uuid.uuid4()
        self.add(
            Artwork(id=aid, artist_id=artist or self.pid, title="Monsoon", slug=f"w-{aid.hex[:8]}",
                    year=2024, medium="Oil", status=status, listing_type=listing,
                    price="1000.00" if listing == ListingType.sale else None),
            ArtworkImage(artwork_id=aid, url="https://img.test/a.jpg", is_primary=True,
                         sort_order=0),
        )
        return aid

    def work_slug(self, aid):
        return f"w-{aid.hex[:8]}"

    def hdr(self, uid):
        return {"Authorization": f"Bearer {create_access_token(subject=str(uid))}"}

    def get(self, path, uid=None, **params):
        return self.c.get(f"{API}{path}", headers=self.hdr(uid) if uid else {}, params=params)

    def gallery(self, *artwork_ids):
        ex = uuid.uuid4()
        self.add(Exhibition(id=ex, title="Room", slug="room", viewer_kind="first_party",
                            is_published=True))
        self.add(*[ExhibitionArtwork(exhibition_id=ex, artwork_id=a) for a in artwork_ids])

    def assert_absent_everywhere(self):
        for uid in (None, self.viewer, self.uid):  # the artist too: these are public pages
            assert self.get(f"/artists/{self.slug}", uid).status_code == 404
            assert self.get("/artists", uid).json()["items"] == []
            assert self.get("/artworks", uid).json()["items"] == []
            featured = self.get("/artworks/featured", uid).json()
            assert featured == {"sale": [], "auction": [], "display": []}
        assert self.get("/artworks", self.viewer, artist_id=str(self.pid)).json()["items"] == []
        assert self.get("/artworks", self.viewer, q="Monsoon").json()["items"] == []

    def assert_present(self):
        for uid in (None, self.viewer):
            detail = self.get(f"/artists/{self.slug}", uid)
            assert detail.status_code == 200
            assert len(detail.json()["works"]) == 1
            assert [a["slug"] for a in self.get("/artists", uid).json()["items"]] == [self.slug]
            assert len(self.get("/artworks", uid).json()["items"]) == 1


@pytest.fixture
def env(harness):
    async def override_db():
        async with harness.session() as s:
            yield s

    app.dependency_overrides[get_db] = override_db
    yield Env(TestClient(app), harness)
    app.dependency_overrides.clear()


def test_artist_with_no_artworks_is_hidden(env):
    env.assert_absent_everywhere()


def test_artist_with_only_unapproved_or_withdrawn_works_is_hidden(env):
    ids = [env.work(status) for status in HIDDEN]
    env.gallery(*ids)
    env.assert_absent_everywhere()
    assert env.get("/exhibitions/room", env.viewer).json()["artworks"] == []
    for aid in ids:
        assert env.get(f"/artworks/{env.work_slug(aid)}", env.viewer).status_code == 404
        assert env.get(f"/artworks/{env.work_slug(aid)}").status_code == 404
        assert env.c.post(f"{API}/me/wishlist/{aid}",
                          headers=env.hdr(env.viewer)).status_code == 404


@pytest.mark.parametrize("status", PUBLIC)
def test_one_public_work_makes_the_artist_public(env, status):
    env.work(ArtworkStatus.draft)
    env.work(status)
    env.assert_present()


def test_artist_is_not_hidden_because_their_works_are_outside_the_teaser(env):
    """Visibility is about the artist's works as a whole, not the anonymous sample."""
    env.work(ArtworkStatus.published)  # oldest
    other = uuid.uuid4()
    env.add(ArtistProfile(id=other, user_id=env.user("Other"), display_name="Other", slug="other",
                          primary_medium="Oil"))
    for _ in range(15):
        env.work(ArtworkStatus.published, artist=other)

    async def date(s):
        rows = (await s.execute(select(Artwork))).scalars().all()
        for row in rows:
            row.published_at = datetime(2020 if row.artist_id == env.pid else 2025, 1, 1,
                                        tzinfo=timezone.utc)
        await s.commit()

    env.db(date)
    response = env.get(f"/artists/{env.slug}")
    assert response.status_code == 200
    assert response.json()["works"] == [] and response.json()["teaser"] is True


def test_first_approval_publishes_the_artist_and_removing_the_last_work_hides_them(env):
    aid = env.work(ArtworkStatus.draft)
    studio = f"{API}/studio/artworks/{aid}"
    me = env.hdr(env.uid)
    env.assert_absent_everywhere()

    assert env.c.post(f"{studio}/submit", headers=me).status_code == 200
    env.assert_absent_everywhere()

    async def approve(s):
        row = await s.get(Artwork, aid)
        await artwork_review.approve(
            s, await s.get(User, env.admin), aid, listing_type="display", price="",
            seen=artwork_review.submission_token(row),
        )

    env.db(approve)
    env.assert_present()
    assert env.c.post(f"{API}/me/wishlist/{aid}", headers=env.hdr(env.viewer)).status_code == 200
    assert len(env.get("/me/wishlist", env.viewer).json()["items"]) == 1

    assert env.c.post(f"{studio}/unlist", headers=me).status_code == 200
    env.assert_absent_everywhere()
    assert env.get("/me/wishlist", env.viewer).json()["items"] == []

    assert env.c.post(f"{studio}/publish", headers=me).status_code == 200
    env.assert_present()
    assert len(env.get("/me/wishlist", env.viewer).json()["items"]) == 1

    async def remove(s):
        await artwork_admin.delete_artwork(s, await s.get(Artwork, aid))

    env.db(remove)
    env.assert_absent_everywhere()


def test_owner_views_are_unchanged_while_hidden(env):
    env.work(ArtworkStatus.draft)
    env.work(ArtworkStatus.pending_review)
    me = env.get("/auth/me", env.uid).json()
    assert me["artist_status"] == "approved" and me["artist_profile_id"] == str(env.pid)
    assert env.get("/me/artist-profile", env.uid).json()["slug"] == env.slug
    listing = env.get("/studio/artworks", env.uid).json()["items"]
    assert sorted(a["status"] for a in listing) == ["draft", "pending_review"]
    overview = env.get("/studio/overview", env.uid).json()
    assert overview["total"] == 2


def test_deactivated_artist_with_a_public_work_stays_hidden(env):
    env.work(ArtworkStatus.published)

    async def deactivate(s):
        (await s.get(User, env.uid)).is_active = False
        await s.commit()

    env.db(deactivate)
    assert env.get(f"/artists/{env.slug}", env.viewer).status_code == 404
    assert env.get("/artists", env.viewer).json()["items"] == []
    assert env.get("/artworks", env.viewer).json()["items"] == []
