"""Community reviews: the "Share your feedback" form, the LinkedIn photo lookup, and the public reviews list."""

import httpx
import pytest

from src import reviews
from src.reviews import linkedin_profile as real_linkedin_profile  # kept before the autouse fixture swaps it out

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
    assert list(row) == ["Submitted at", "Full name", "Rating", "LinkedIn", "Feedback", "Status", "ID", "Photo", "Role",
                         "Experience", "Fetched"]  # new columns only at the end, so the existing columns never move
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


def test_only_ticked_reviews_are_listed_newest_first_when_no_experience_is_set(client, db):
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
                                  "feedback": "Really helpful feedback, thank you!", "date": "18 Dec 2026", "photo": None,
                                  "role": None, "experience": None}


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


def test_linkedin_photo_and_role_are_added_to_the_row_after_saving(client, db, monkeypatch):
    async def found(url, transport=None):
        assert url == "https://linkedin.com/in/asharao"
        return {"photo": PHOTO, "role": "SDE 2"}

    monkeypatch.setattr(reviews, "linkedin_profile", found)
    r = client.post("/api/reviews", data=REVIEW)
    assert r.status_code == 201
    [row] = db.tabs["reviews"]  # the same row is updated, not a second one added
    assert row["Photo"] == PHOTO and row["Role"] == "SDE 2" and row["Status"] == "TRUE"
    shown = client.get("/api/reviews").json()["reviews"][0]
    assert shown["photo"] == PHOTO and shown["role"] == "SDE 2" and shown["experience"] is None


def test_no_photo_shows_initials(client, db):
    client.post("/api/reviews", data=REVIEW)
    assert db.tabs["reviews"][0]["Photo"] == ""
    assert client.get("/api/reviews").json()["reviews"][0]["photo"] is None


def page(status=200, image=PHOTO, title="Asha Rao - SDE 2 - Google | LinkedIn"):
    def handler(request):
        return httpx.Response(status, text=(
            f'<html><meta property="og:image" content="{image.replace("&", "&amp;")}">'
            f'<meta property="og:title" content="{title}"></html>'))
    return httpx.MockTransport(handler)


@pytest.mark.parametrize("transport, photo, role", [
    (page(), PHOTO, "SDE 2"),
    (page(image="https://static.licdn.com/aero-v1/sc/h/ghost-person.svg"), "", "SDE 2"),  # LinkedIn's grey placeholder
    (page(image="https://evil.example/x.png", title="Asha Rao | LinkedIn"), "", ""),
    (page(status=999), "", ""),  # LinkedIn refused the request
])
async def test_linkedin_profile_reads_only_real_photos_and_the_role(transport, photo, role):
    assert await real_linkedin_profile("https://www.linkedin.com/in/x", transport) == {"photo": photo, "role": role}


def test_cards_are_sorted_by_experience_most_first(client, db):
    def row(name, exp, role=""):
        return {"Full name": name, "Rating": "5", "Feedback": "Great help with my resume", "Status": "TRUE",
                "Submitted at": "", "LinkedIn": "", "ID": name, "Photo": "", "Role": role, "Experience": exp}
    db.tabs["reviews"] = [row("Old", ""), row("Student", "Student"), row("Five", "5+ years", "SDE 2"),
                          row("Ten", "10+ years"), row("Two", "2+ years"), row("New", "")]
    shown = client.get("/api/reviews").json()["reviews"]
    assert [r["name"] for r in shown] == ["Ten", "Five", "Two", "Student", "New", "Old"]  # no experience: last, newest first
    assert shown[1]["role"] == "SDE 2" and shown[1]["experience"] == "5+ years"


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


# ---------- LinkedIn data through Bright Data ----------
from datetime import date  # noqa: E402
from pathlib import Path  # noqa: E402

from src import linkedin_data  # noqa: E402
from src.config import get_settings  # noqa: E402

TODAY = date(2026, 12, 21)
RID = "3edf4247-94e8-4ac5-b745-11ef4e13c06c"


@pytest.mark.parametrize("record, role, experience", [
    ({"position": "SDE 2 at Google", "experience": [{"start_date": "2021-07"}, {"start_date": "2023-01"}]},
     "SDE 2 at Google", "5+ years"),
    ({"about": "As a Data Engineer at Genpact, I build pipelines", "current_company": {"name": "Genpact"},
      "education": [{"title": "SRIT", "end_year": "2023"}]}, "Data Engineer at Genpact", "3+ years"),
    ({"about": "Embedded Software Engineer with 5+ years of experience", "current_company": {"name": "Enphase Energy"},
      "education": [{"title": "IIT Guwahati", "end_year": "2021"}]}, "Embedded Software Engineer at Enphase Energy", "5+ years"),
    ({"about": "I’m an IT student at GCE Karad", "education": [{"title": None, "end_year": "2023-03"}]}, "Student", "Student"),
    ({"education": [{"title": "NMIMS", "start_year": "2023", "end_year": "2027"}]}, "Student, NMIMS", "Student"),
    ({"current_company": {"name": "Hevo Data"}, "education": [{"title": "IIIT Nagpur", "end_year": "2026"}]},
     "Working at Hevo Data", "Fresher"),
    ({}, "", ""),
])
def test_role_and_experience_are_worked_out_from_the_profile(record, role, experience):
    assert linkedin_data.role(record, TODAY) == role
    assert linkedin_data.experience(record, TODAY) == experience


class FakeBrightData:
    def __init__(self, record=None):
        self.record, self.calls = record, []

    async def profile(self, url):
        self.calls.append(url)
        return self.record

    async def photo(self, url):
        return (b"\xff\xd8\xff photo", "jpg") if url else None

    async def aclose(self):
        pass


RECORD = {"name": "Arin", "avatar": PHOTO, "default_avatar": False,
          "education": [{"title": "NMIMS", "end_year": "2027"}]}


def review_row(**extra):
    return {"Submitted at": "", "Full name": "Arin", "Rating": "5", "LinkedIn": "https://www.linkedin.com/in/arin/",
            "Feedback": "Great help with my resume", "Status": "TRUE", "ID": RID, "Photo": "", "Role": "",
            "Experience": "", "Fetched": "", **extra}


async def test_look_up_fills_only_empty_fields_keeps_the_photo_and_marks_it_fetched(db):
    db.tabs["reviews"] = [review_row(Role="Founder, hand-written")]
    photo_dir = Path(get_settings().review_photo_dir)
    await reviews.look_up(db, FakeBrightData(RECORD), RID, "https://www.linkedin.com/in/arin/", photo_dir)
    [row] = db.tabs["reviews"]
    assert row["Role"] == "Founder, hand-written"  # typed in the sheet: never overwritten
    assert row["Experience"] == "Student"
    assert row["Photo"] == f"/api/reviews/photos/{RID}.jpg"
    assert (photo_dir / f"{RID}.jpg").read_bytes() == b"\xff\xd8\xff photo"
    assert row["Fetched"] and "no data" not in row["Fetched"] and row["Status"] == "TRUE"


async def test_a_profile_bright_data_cannot_find_is_marked_so_it_is_not_paid_for_again(db):
    db.tabs["reviews"] = [review_row()]
    await reviews.look_up(db, FakeBrightData(None), RID, "https://www.linkedin.com/in/arin/", Path("/nonexistent"))
    [row] = db.tabs["reviews"]
    assert row["Fetched"].endswith("(no data)") and row["Photo"] == "" and row["Role"] == ""


async def test_background_job_looks_up_only_shown_reviews_not_fetched_yet(db):
    db.tabs["reviews"] = [review_row(), review_row(ID="b" * 36, Status="FALSE"),
                          review_row(ID="c" * 36, Fetched="20 Dec 2026"), review_row(ID="d" * 36, LinkedIn="")]
    bd = FakeBrightData(RECORD)
    assert await reviews.look_up_missing(db, bd, Path(get_settings().review_photo_dir)) == 1
    assert bd.calls == ["https://www.linkedin.com/in/arin/"]
    assert await reviews.look_up_missing(db, bd, Path(get_settings().review_photo_dir)) == 0  # never twice


def test_new_review_is_looked_up_and_its_photo_is_served_to_the_website(client, db):
    bd = FakeBrightData(RECORD)
    client.app.state.brightdata = bd
    assert client.post("/api/reviews", data=REVIEW).status_code == 201
    assert bd.calls == ["https://linkedin.com/in/asharao"]
    shown = client.get("/api/reviews").json()["reviews"][0]
    assert shown["experience"] == "Student" and shown["role"] == "Student, NMIMS"
    r = client.get(shown["photo"])
    assert r.status_code == 200 and r.content == b"\xff\xd8\xff photo"
    assert r.headers["cross-origin-resource-policy"] == "cross-origin"  # the website is on another domain


@pytest.mark.parametrize("name", ["../secret.jpg", "x.jpg", f"{RID}.svg", "00000000-0000-0000-0000-000000000000.jpg"])
def test_photo_route_serves_only_saved_photos(client, name):
    assert client.get(f"/api/reviews/photos/{name}").status_code == 404


async def test_a_photo_missing_on_this_server_is_fetched_again(db, tmp_path):
    db.tabs["reviews"] = [review_row(Photo=f"/api/reviews/photos/{RID}.jpg", Fetched="20 Dec 2026", Role="SDE 2")]
    bd = FakeBrightData(RECORD)
    assert await reviews.look_up_missing(db, bd, tmp_path) == 1
    [row] = db.tabs["reviews"]
    assert (tmp_path / f"{RID}.jpg").is_file() and row["Role"] == "SDE 2"
    assert await reviews.look_up_missing(db, bd, tmp_path) == 0


@pytest.mark.parametrize("raw, shown", [("18 Dec 2026, 1:43 AM", "18 Dec 2026"), ("12/17/2026", "17 Dec 2026"),
                                        ("12/9/2026", "9 Dec 2026"), ("13/45/2026", "13/45/2026"), ("", "")])
def test_dates_are_shown_the_same_way(raw, shown):
    assert reviews.nice_date(raw) == shown
