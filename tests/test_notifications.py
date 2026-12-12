"""In-app notifications (issue #88): the events that create them, the single notify() function,
and GET /me/notifications, POST /me/notifications/read. Built on the checkout harness in
tests/test_orders.py (SQLite, fake payment provider, no network)."""
import time
import uuid

import pytest
from sqlalchemy import select

from app.models.artist_application import ApplicationStatus, ArtistApplication
from app.models.artwork import ArtworkStatus
from app.models.notification import Notification
from app.models.user import User
from app.services import artist_applications, artwork_review
from app.services import artworks as artworks_service
from app.services import notifications as notifications_service
from app.services import orders as orders_service
from app.services.payment_provider import ProviderUnavailableError
from tests.test_orders import API, captured, env, refund_event  # noqa: F401  (fixture)

URL = f"{API}/me/notifications"


def session_run(env, fn):
    async def go():
        async with env.h.session() as s:
            return await fn(s)

    return env.h.run(go())


def rows(env, uid=None) -> list[Notification]:
    async def go(s):
        query = select(Notification).order_by(Notification.created_at, Notification.kind)
        if uid is not None:
            query = query.where(Notification.user_id == uid)
        return list((await s.execute(query)).scalars())

    return session_run(env, go)


def kinds(env, uid):
    return [n.kind for n in rows(env, uid)]


def admin_user(env) -> User:
    admin = User(id=uuid.uuid4(), email=f"{uuid.uuid4().hex}@admin.test", full_name="Admin", is_admin=True)
    env.add(admin)
    return admin


def notify(env, uid, n=1, **kw):
    async def go(s):
        for i in range(n):
            await notifications_service.notify(s, uid, "test", title=f"N{i}", **kw)
            await s.commit()
            time.sleep(0.02)  # Windows clock ticks are ~16ms; keep "newest first" unambiguous

    session_run(env, go)


def paid_order(env, pay_id="pay_OK1"):
    uid, aid, oid, rzp = env.start()
    env.capture_at_provider(rzp, 1600010, pay_id=pay_id)
    assert env.pay(oid, uid, rzp, pay_id).status_code == 200
    return uid, aid, oid, rzp


# ---------------------------------------------------------------- applications

def submitted_application(env, uid):
    app_id = uuid.uuid4()
    env.add(ArtistApplication(
        id=app_id, user_id=uid, status=ApplicationStatus.submitted, full_name="New Artist",
    ))
    return app_id


@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_application_decision_notifies_the_applicant(env, decision):
    admin, uid = admin_user(env), env.user("New Artist")
    app_id = submitted_application(env, uid)

    async def go(s):
        application = await artist_applications.get_application_by_id(s, app_id)
        if decision == "approve":
            await artist_applications.approve_application(s, application, admin)
        else:
            await artist_applications.reject_application(s, application, admin, "Photos are blurry")

    session_run(env, go)
    [n] = rows(env, uid)
    if decision == "approve":
        assert (n.kind, n.link_url) == ("application_approved", "/studio")
        assert n.title == "Your artist application was approved"
        assert n.body == "You can now use your Artist Studio."
    else:
        assert (n.kind, n.link_url) == ("application_rejected", "/become-an-artist")
        assert n.title == "Your artist application was not approved"
        assert n.body == "Photos are blurry"
    assert n.read_at is None
    assert len(rows(env)) == 1  # nobody else

    with pytest.raises(artist_applications.ApplicationNotEditableError):
        session_run(env, go)
    assert len(rows(env, uid)) == 1


# ---------------------------------------------------------------- artwork review

def pending_work(env):
    aid = env.work(status=ArtworkStatus.pending_review, price=None, listing="display")
    return aid


def test_review_approval_notifies_the_artist(env):
    admin, aid = admin_user(env), pending_work(env)

    async def go(s):
        await artwork_review.approve(s, admin, aid, listing_type="display", price="", seen="")

    session_run(env, go)
    [n] = rows(env, env.artist_uid)
    assert (n.kind, n.link_url) == ("artwork_approved", f"/studio/artworks/{aid}")
    assert n.title == "Your artwork is now live"
    assert n.body == "“Niyantran” was approved and published."
    assert len(rows(env)) == 1


def test_send_back_notifies_each_time_with_the_note(env):
    admin, aid = admin_user(env), pending_work(env)

    async def go(s):
        await artwork_review.send_back(s, admin, aid, note="Retake the photo", seen="")

    session_run(env, go)
    with pytest.raises(artwork_review.ReviewStateError):
        session_run(env, go)
    [n] = rows(env, env.artist_uid)
    assert (n.kind, n.link_url) == ("artwork_sent_back", f"/studio/artworks/{aid}")
    assert n.title == "Your artwork was sent back"
    assert n.body == "“Niyantran” needs changes: Retake the photo"

    async def resubmit(s):
        artwork = await artworks_service.get_artwork_by_id(s, aid)
        artworks_service.apply_status(artwork, ArtworkStatus.pending_review)
        await s.commit()
        return artwork_review.submission_token(await artworks_service.get_artwork_by_id(s, aid))

    seen = session_run(env, resubmit)

    async def again(s):
        artwork = await artworks_service.get_artwork_by_id(s, aid)
        seen_now = artwork_review.submission_token(artwork)
        await artwork_review.send_back(s, admin, aid, note="Again", seen=seen_now)

    assert seen
    session_run(env, again)
    assert kinds(env, env.artist_uid) == ["artwork_sent_back", "artwork_sent_back"]


@pytest.mark.parametrize("new_status,kind,body", [
    ("published", "artwork_approved", "“Niyantran” was approved and published."),
    ("draft", "artwork_sent_back", "“Niyantran” was returned to draft."),
])
def test_admin_status_change_of_a_submitted_work_notifies(env, new_status, kind, body):
    aid = pending_work(env)

    async def go(s):
        artwork = await artworks_service.get_artwork_by_id(s, aid)
        await artworks_service.set_artwork_status(s, artwork, new_status)

    session_run(env, go)
    [n] = rows(env, env.artist_uid)
    assert (n.kind, n.body) == (kind, body)


@pytest.mark.parametrize("start,end", [
    (ArtworkStatus.draft, "published"),  # admin publishing her own draft: not a review decision
    (ArtworkStatus.published, "unlisted"),
    (ArtworkStatus.unlisted, "published"),
])
def test_other_status_changes_do_not_notify(env, start, end):
    aid = env.work(status=start)

    async def go(s):
        artwork = await artworks_service.get_artwork_by_id(s, aid)
        await artworks_service.set_artwork_status(s, artwork, end)

    session_run(env, go)
    assert rows(env) == []


# ---------------------------------------------------------------- orders

def test_paid_order_notifies_buyer_and_artist_once_across_retries(env):
    uid, aid, oid, rzp = paid_order(env)
    number = env.order(oid).order_number
    assert env.pay(oid, uid, rzp, "pay_OK1").status_code == 200  # the client retries
    for event_id, name in (("e1", "payment.captured"), ("e1", "payment.captured"), ("e2", "order.paid")):
        assert env.hook(captured(rzp, event=name), event_id=event_id).status_code == 200

    [buyer] = rows(env, uid)
    assert (buyer.kind, buyer.link_url) == ("order_paid", f"/orders/{oid}")
    assert buyer.title == "Payment received"
    assert buyer.body == f"Your order {number} for “Niyantran” is confirmed."
    [artist] = rows(env, env.artist_uid)
    assert (artist.kind, artist.link_url) == ("artwork_sold", "/studio/orders")
    assert artist.title == "Your artwork has sold"
    assert artist.body == (
        f"“Niyantran” was sold (order {number}). We will handle shipping and your payment."
    )
    # nothing about the buyer
    text = artist.title + artist.body
    assert "Asha" not in text and "98765" not in text and "Pune" not in text
    assert len(rows(env)) == 2


def test_webhook_first_payment_notifies_once(env):
    uid, aid, oid, rzp = env.start()
    assert env.hook(captured(rzp), event_id="e1").status_code == 200
    assert env.hook(captured(rzp), event_id="e1").json()["status"] == "duplicate"
    assert kinds(env, uid) == ["order_paid"] and kinds(env, env.artist_uid) == ["artwork_sold"]


def test_revived_late_payment_notifies_paid(env):
    uid, aid, oid, rzp = env.start()
    env.expire(oid)
    assert env.c.get(f"{API}/me/orders", headers=env.headers(uid)).status_code == 200
    assert kinds(env, uid) == ["order_cancelled"]
    env.hook(captured(rzp), event_id="late")
    assert sorted(kinds(env, uid)) == ["order_cancelled", "order_paid"]
    assert kinds(env, env.artist_uid) == ["artwork_sold"]


def test_fulfil_notifies_the_buyer(env):
    uid, aid, oid, _ = paid_order(env)

    session_run(env, lambda s: orders_service.fulfil_order(s, oid))
    with pytest.raises(orders_service.OrderError):
        session_run(env, lambda s: orders_service.fulfil_order(s, oid))
    assert sorted(kinds(env, uid)) == ["order_fulfilled", "order_paid"]
    n = [r for r in rows(env, uid) if r.kind == "order_fulfilled"][0]
    assert n.title == "Your order has been shipped" and n.link_url == f"/orders/{oid}"
    assert n.body == f"Order {env.order(oid).order_number} for “Niyantran” is on its way."


def test_admin_cancel_notifies_the_buyer(env):
    uid, aid, oid, _ = env.start()
    session_run(env, lambda s: orders_service.cancel_pending_order(s, oid))
    [n] = rows(env, uid)
    assert (n.kind, n.link_url) == ("order_cancelled", f"/orders/{oid}")
    assert n.title == "Your order was cancelled"
    assert n.body == f"Order {env.order(oid).order_number} for “Niyantran” was cancelled."


def test_expiry_notifies_once(env):
    uid, aid, oid, _ = env.start()
    env.expire(oid)
    assert session_run(env, orders_service.expire_unpaid_orders) == 1
    assert session_run(env, orders_service.expire_unpaid_orders) == 0
    [n] = rows(env, uid)
    assert n.body == (
        f"Order {env.order(oid).order_number} for “Niyantran” was cancelled because payment "
        "was not completed in time."
    )


def test_expiry_during_another_purchase_notifies_the_stale_buyer(env):
    uid, aid, oid, _ = env.start()
    env.expire(oid)
    other = env.user("Second")
    assert env.buy(aid, other).status_code == 201
    assert kinds(env, uid) == ["order_cancelled"] and kinds(env, other) == []


def test_checkout_that_never_started_does_not_notify(env):
    uid, aid = env.user(), env.work()
    env.provider.create_error = ProviderUnavailableError("down")
    assert env.buy(aid, uid).status_code == 503
    assert rows(env) == []


def test_refund_notifies_the_buyer_once(env):
    uid, aid, oid, _ = paid_order(env)
    assert env.hook(refund_event(), event_id="r1").status_code == 200
    assert env.hook(refund_event(), event_id="r1").status_code == 200
    assert env.hook(refund_event(), event_id="r2").status_code == 200
    assert sorted(kinds(env, uid)) == ["order_paid", "order_refunded"]
    n = [r for r in rows(env, uid) if r.kind == "order_refunded"][0]
    assert n.title == "Your payment was refunded" and n.link_url == f"/orders/{oid}"
    assert n.body == (
        f"The payment for order {env.order(oid).order_number} (“Niyantran”) has been refunded."
    )
    assert kinds(env, env.artist_uid) == ["artwork_sold"]


def test_partial_refund_does_not_notify(env):
    uid, *_ = paid_order(env)
    env.hook(refund_event(amount=100), event_id="r1")
    assert kinds(env, uid) == ["order_paid"]


# ---------------------------------------------------------------- the one notify function

def test_notify_does_not_commit_and_dedupes_per_user(env):
    one, two = env.user("One"), env.user("Two")

    async def rolled_back(s):
        await notifications_service.notify(s, one, "test", title="x")
        await s.rollback()

    session_run(env, rolled_back)
    assert rows(env) == []

    notify(env, one, n=2, dedupe_key="k")
    notify(env, two, dedupe_key="k")
    assert len(rows(env, one)) == 1 and len(rows(env, two)) == 1
    notify(env, one, n=2)  # no key: every call creates one
    assert len(rows(env, one)) == 3


def test_delivery_channels_are_pluggable(env, monkeypatch):
    seen = []

    async def channel(db, notification):
        seen.append((notification.user_id, notification.kind, notification.title))

    monkeypatch.setattr(notifications_service, "DELIVERY_CHANNELS", [channel])
    uid = env.user()
    notify(env, uid, n=2, dedupe_key="k")
    assert seen == [(uid, "test", "N0")]  # a suppressed duplicate is not delivered either


def test_no_delivery_channel_is_built_yet():
    assert notifications_service.DELIVERY_CHANNELS == []


# ---------------------------------------------------------------- API

def get(env, uid, **params):
    return env.c.get(URL, params=params, headers=env.headers(uid))


def read(env, uid, body="absent"):
    if body == "absent":
        return env.c.post(f"{URL}/read", headers=env.headers(uid))
    return env.c.post(f"{URL}/read", headers=env.headers(uid), json=body)


def test_endpoints_need_a_signed_in_user(env):
    assert env.c.get(URL).status_code == 401
    assert env.c.post(f"{URL}/read").status_code == 401
    uid = env.user(must_change_password=True)
    assert get(env, uid).status_code == 403


def test_list_shape_order_pagination_and_unread_count(env):
    uid, other = env.user("One"), env.user("Two")
    notify(env, uid, n=3, body="B", link_url="/orders")
    notify(env, other)

    r = get(env, uid)
    assert r.status_code == 200
    assert r.headers["cache-control"] == "private, no-store"
    body = r.json()
    assert set(body) == {"items", "next_cursor", "unread_count"}
    assert [i["title"] for i in body["items"]] == ["N2", "N1", "N0"]
    first = body["items"][0]
    assert set(first) == {"id", "kind", "title", "body", "link_url", "read_at", "created_at"}
    assert (first["kind"], first["body"], first["link_url"], first["read_at"]) == (
        "test", "B", "/orders", None)
    assert first["created_at"].endswith("Z")
    assert body["next_cursor"] is None and body["unread_count"] == 3

    page = get(env, uid, limit=2).json()
    assert [i["title"] for i in page["items"]] == ["N2", "N1"] and page["unread_count"] == 3
    rest = get(env, uid, limit=2, cursor=page["next_cursor"]).json()
    assert [i["title"] for i in rest["items"]] == ["N0"] and rest["next_cursor"] is None


def test_bad_cursor_and_limit(env):
    uid = env.user()
    r = get(env, uid, cursor="nonsense")
    assert (r.status_code, r.json()) == (400, {"detail": "Invalid cursor"})
    assert get(env, uid, limit=0).status_code == 422
    assert get(env, uid, limit=101).status_code == 422


def test_mark_selected_then_all_as_read_only_for_the_caller(env):
    uid, other = env.user("One"), env.user("Two")
    notify(env, uid, n=3)
    notify(env, other)
    mine = [i["id"] for i in get(env, uid).json()["items"]]
    theirs = get(env, other).json()["items"][0]["id"]

    r = read(env, uid, {"ids": [mine[0], theirs, str(uuid.uuid4())]})
    assert (r.status_code, r.content) == (204, b"")
    body = get(env, uid).json()
    assert body["unread_count"] == 2
    stamp = body["items"][0]["read_at"]
    assert stamp.endswith("Z") and body["items"][1]["read_at"] is None
    assert get(env, other).json()["unread_count"] == 1  # someone else's id is ignored

    assert read(env, uid, {"ids": []}).status_code == 204  # an empty list marks nothing
    assert get(env, uid).json()["unread_count"] == 2

    assert read(env, uid, {}).status_code == 204
    body = get(env, uid).json()
    assert body["unread_count"] == 0 and body["items"][0]["read_at"] == stamp  # not re-stamped
    assert get(env, other).json()["unread_count"] == 1


@pytest.mark.parametrize("body", ["absent", {"ids": None}])
def test_no_ids_means_all(env, body):
    uid = env.user()
    notify(env, uid, n=2)
    assert read(env, uid, body).status_code == 204
    assert get(env, uid).json()["unread_count"] == 0


@pytest.mark.parametrize("body", [{"id": "x"}, {"ids": ["not-a-uuid"]},
                                  {"ids": [str(uuid.uuid4()) for _ in range(501)]}])
def test_bad_read_bodies_are_refused_and_change_nothing(env, body):
    uid = env.user()
    notify(env, uid)
    assert read(env, uid, body).status_code == 422
    assert get(env, uid).json()["unread_count"] == 1
