"""Admin "amount paid" box and price hints (issue #69).

The owner typed a price next to status "published" on /admin/artworks and nothing happened, because
the box is only read for status "sold" and PRD rule 8 allows a price only on a sale listing.
"""
import re
from decimal import Decimal

from app.models.artwork import ArtworkStatus
from tests.test_sold_artworks import Shop, shop  # noqa: F401  (fixture)

API = "/api/v1"
HINT = "To put this work up for sale, choose listing type: sale and enter a price."


def test_price_typed_with_status_published_is_not_a_silent_noop(shop):
    aid = shop.work(price=None)  # approved + published display work, like "Niyantran3"
    r = shop.post(f"/admin/artworks/{aid}/status", new_status="published", sold_price="45000")
    assert r.status_code == 303
    location = r.headers["location"]
    assert location.startswith("/admin/artworks?error=")  # back to the list with a flash
    page = shop.c.get(location)
    assert "applies to sold works only" in page.text
    assert "set listing type to sale and enter a price" in page.text
    a = shop.row(aid)
    assert (a.listing_type.value, a.price, a.status, a.sold) == ("display", None, ArtworkStatus.published, False)
    assert shop.public(aid)["badge"] == "On Display"


def test_amount_paid_still_works_with_sold(shop):
    aid = shop.work()
    r = shop.post(f"/admin/artworks/{aid}/status", new_status="sold", sold_price="40000")
    assert r.headers["location"] == "/admin/artworks"
    assert shop.row(aid).sold_price == Decimal("40000.00")


def test_blank_amount_with_other_status_is_fine(shop):
    aid = shop.work()
    shop.post(f"/admin/artworks/{aid}/status", new_status="unlisted", sold_price="  ")
    assert shop.row(aid).status == ArtworkStatus.unlisted


def test_error_goes_back_to_the_edit_page_when_sent_from_there(shop):
    aid = shop.work(price=None)
    location = shop.panel_status(aid, "published", sold_price="10")
    assert location.startswith(f"/admin/artworks/{aid}/edit?error=")
    assert "applies to sold works only" in shop.c.get(location).text


def test_status_row_labels_the_box_as_amount_paid(shop):
    shop.work(price=None)
    page = shop.c.get("/admin/artworks").text
    assert 'placeholder="Amount paid (INR)"' in page
    assert "Sale price (INR)" not in page
    assert '<input type="text" inputmode="decimal" name="sold_price"' in page  # visible without JS
    assert "hidden" not in re.search(r"<input[^>]*name=\"sold_price\"[^>]*>", page).group(0)


def test_edit_form_hints_how_to_sell_only_for_display_listings(shop):
    display = shop.work(price=None)
    for_sale = shop.work()
    assert HINT in shop.c.get(f"/admin/artworks/{display}/edit").text
    assert HINT not in shop.c.get(f"/admin/artworks/{for_sale}/edit").text


def test_price_on_display_is_still_rejected_with_the_hint(shop):
    aid = shop.work(price=None)
    values = {"title": "Niyantran", "year": "2024", "medium": "Oil", "listing_type": "display", "price": "500"}
    values["artist_id"] = str(shop.artist)
    r = shop.post(f"/admin/artworks/{aid}/edit", **values)
    assert r.status_code == 422
    assert "Items on display only can&#39;t have a price." in r.text and HINT in r.text
    assert shop.row(aid).price is None


def test_edit_form_makes_a_published_display_work_for_sale_and_public_api_follows(shop):
    aid = shop.work(price=None)
    assert shop.public(aid)["badge"] == "On Display"
    r = shop.post(
        f"/admin/artworks/{aid}/edit", artist_id=str(shop.artist), title="Niyantran", year="2024",
        medium="Oil", listing_type="sale", price="45000",
    )
    assert r.status_code == 303
    body = shop.public(aid)
    assert (body["listing_type"], body["price"], body["status"], body["sold"]) == (
        "sale", "45000.00", "published", False,
    )
    assert body["badge"] != "On Display"
    listed = shop.c.get(f"{API}/artworks").json()
    items = listed["items"] if isinstance(listed, dict) else listed
    assert [i["price"] for i in items if i["id"] == str(aid)] == ["45000.00"]
