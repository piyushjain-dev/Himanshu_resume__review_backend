"""Community reviews: the "Share your feedback" form, the LinkedIn photo lookup, and the public reviews list."""

import httpx
import pytest

from src import reviews
from src.reviews import linkedin_photo as real_linkedin_photo  # kept before the autouse fixture swaps it out

REVIEW = {
    "full_name": "  Asha   Rao ",
    "rating": "5",
    "linkedin_url": "linkedin.com/in/asharao",
    "feedback": "The 1:1 call helped me fix my resume in a day. Got two interview calls the next week!",
}


def test_review_is_saved_with_a_ticked_status(client, db):
    r = client.post("/api/reviews", data=REVIEW)
    assert r.status_code == 201, r.text
    [row] = db.tabs["reviews"]
    assert list(row) == ["Submitted at", "Full name", "Rating", "LinkedIn", "Feedback", "Status", "ID", "Photo"]
    assert row["Full name"] == "Asha Rao" and row["Rating"] == 5
    assert row["LinkedIn"] == "https://linkedin.com/in/asharao"
    assert row["Status"] == "TRUE" and row["ID"] == r.json()["review_id"]


def test_review_validation(client, db):
    r = client.post("/api/reviews", data={"full_name": "", "rating": "7", "linkedin_url": "twitter.com/x", "feedback": "ok"})
    assert r.status_code == 422
    fields = r.json()["fields"]
    assert set(fields) == {"full_name", "rating", "linkedin_url", "feedback"}
    assert db.tabs["reviews"] == []


def test_review_needs_a_linkedin_profile_link_and_honeypot_blocks_bots(client, db):
    r = client.post("/api/reviews", data={**REVIEW, "linkedin_url": ""})
    assert r.status_code == 422 and "linkedin_url" in r.json()["fields"]
    r = client.post("/api/reviews", data={**REVIEW, "linkedin_url": "https://www.linkedin.com/company/acme"})
    assert r.status_code == 422 and "profile" in r.json()["fields"]["linkedin_url"]
    assert client.post("/api/reviews", data={**REVIEW, "website": "spam.example"}).status_code == 400
    assert db.tabs["reviews"] == []


def test_review_long_text_and_formula_safety(client, db):
    assert client.post("/api/reviews", data={**REVIEW, "feedback": "x" * 1001}).status_code == 422
    r = client.post("/api/reviews", data={**REVIEW, "feedback": "=HYPERLINK(\"http://evil\") nice community"})
    assert r.status_code == 201


def test_only_ticked_reviews_are_listed_newest_first(client, db):
    def row(name, status, rating="5", text="Really helpful feedback, thank you!"):
        return {"Submitted at": "18 Dec 2026, 1:05 PM", "Full name": name, "Rating": rating, "LinkedIn": "",
                "Feedback": text, "Status": status, "ID": name}
    db.tabs["reviews"] = [
        row("Old", "TRUE", "4"), row("Hidden", "FALSE"), row("Blank", ""), row("Bad rating", "TRUE", "9"),
        row("Lowercase", "true", "3"), row("New", "TRUE"),
    ]
    body = client.get("/api/reviews").json()
    assert [r["name"] for r in body["reviews"]] == ["New", "Lowercase", "Old"]
    assert body["count"] == 3 and body["average"] == 4.0
    assert body["reviews"][0] == {"id": "New", "name": "New", "rating": 5, "linkedin": None,
                                  "feedback": "Really helpful feedback, thank you!", "date": "18 Dec 2026", "photo": None}


def test_list_is_cached_but_a_new_review_shows_at_once(client, db):
    assert client.get("/api/reviews").json()["count"] == 0
    db.tabs["reviews"].append({"Full name": "Sneaky", "Rating": "5", "Feedback": "Added straight in the sheet",
                               "Status": "TRUE", "Submitted at": "", "LinkedIn": "", "ID": "s"})
    assert client.get("/api/reviews").json()["count"] == 0  # cached for a minute
    client.post("/api/reviews", data=REVIEW)  # a new review clears the cache
    assert client.get("/api/reviews").json()["count"] == 2


def test_list_survives_a_sheet_outage(client, db):
    db.tabs["reviews"] = [{"Full name": "A", "Rating": "5", "Feedback": "Great help with my resume",
                           "Status": "TRUE", "Submitted at": "", "LinkedIn": "https://www.linkedin.com/in/a", "ID": "a"}]
    assert client.get("/api/reviews").json()["count"] == 1
    from src.reviews import feed
    feed.clear()
    db.fail = True
    r = client.get("/api/reviews")
    assert r.status_code == 200 and r.json()["count"] == 1  # last good list
    assert client.post("/api/reviews", data=REVIEW).status_code == 502


PHOTO = "https://media.licdn.com/dms/image/v2/ABC/profile-displayphoto-shrink_200_200/0/1?e=2147483647&v=beta&t=x"


def test_linkedin_photo_is_added_to_the_row_after_saving(client, db, monkeypatch):
    async def found(url, transport=None):
        assert url == "https://linkedin.com/in/asharao"
        return PHOTO

    monkeypatch.setattr(reviews, "linkedin_photo", found)
    r = client.post("/api/reviews", data=REVIEW)
    assert r.status_code == 201
    [row] = db.tabs["reviews"]  # the same row is updated, not a second one added
    assert row["Photo"] == PHOTO and row["Status"] == "TRUE"
    assert client.get("/api/reviews").json()["reviews"][0]["photo"] == PHOTO


def test_no_photo_shows_initials(client, db):
    client.post("/api/reviews", data=REVIEW)
    assert db.tabs["reviews"][0]["Photo"] == ""
    assert client.get("/api/reviews").json()["reviews"][0]["photo"] is None


def page(status=200, image=PHOTO):
    def handler(request):
        return httpx.Response(status, text=f'<html><meta property="og:image" content="{image.replace("&", "&amp;")}"></html>')
    return httpx.MockTransport(handler)


@pytest.mark.parametrize("transport, expected", [
    (page(), PHOTO),
    (page(image="https://static.licdn.com/aero-v1/sc/h/ghost-person.svg"), ""),  # LinkedIn's grey placeholder
    (page(image="https://evil.example/x.png"), ""),
    (page(status=999), ""),  # LinkedIn refused the request
])
async def test_linkedin_photo_reads_only_real_profile_photos(transport, expected):
    assert await real_linkedin_photo("https://www.linkedin.com/in/x", transport) == expected


def test_a_photo_link_pasted_in_the_sheet_is_used(client, db):
    db.tabs["reviews"] = [{"Full name": "A", "Rating": "5", "Feedback": "Great help with my resume", "Status": "TRUE",
                           "Submitted at": "", "LinkedIn": "https://www.linkedin.com/in/a", "ID": "a",
                           "Photo": "https://example.com/a.jpg"},
                          {"Full name": "B", "Rating": "5", "Feedback": "Great help with my resume", "Status": "TRUE",
                           "Submitted at": "", "LinkedIn": "https://www.linkedin.com/in/b", "ID": "b",
                           "Photo": "javascript:alert(1)"}]
    photos = {r["name"]: r["photo"] for r in client.get("/api/reviews").json()["reviews"]}
    assert photos == {"A": "https://example.com/a.jpg", "B": None}


async def test_a_read_that_started_before_a_new_review_is_not_cached():
    """The page loads the list while someone sends a review: the old (empty) answer must not stick for a minute."""
    import asyncio

    class SlowSheet:
        def __init__(self):
            self.rows, self.gate = [], asyncio.Event()

        async def read(self, tab):
            snapshot = list(self.rows)
            await self.gate.wait()
            return snapshot

    db, feed = SlowSheet(), reviews.ReviewFeed()
    slow = asyncio.create_task(feed.get(db))  # started before the review is saved
    await asyncio.sleep(0)
    db.rows.append({"Full name": "New", "Rating": "5", "Feedback": "Saved while the list was loading",
                    "Status": "TRUE", "Submitted at": "", "LinkedIn": "https://www.linkedin.com/in/n", "ID": "n"})
    feed.clear()  # what submit_review does after saving
    db.gate.set()
    assert await slow == []  # that request still gets its (old) answer...
    assert [r["name"] for r in await feed.get(db)] == ["New"]  # ...but the next one reads the sheet again
