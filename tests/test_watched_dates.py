"""When a film was watched: what members can say, how it is stored, and which
Wrapped the film ends up in. The rule that matters most: once a year is over,
its Wrapped never changes because of a date."""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app import create_app
from app.controllers import friends as friends_controller
from app.controllers import reviews as reviews_controller
from app.services import stats, watched
from app.utils import auth as auth_utils
from tests.fakes import FakeSupabase
from tests.test_stats import make_data, make_movie, make_review

ME, FRIEND = "me-id", "friend-id"
AUTH = {"Authorization": "Bearer good"}
SYD = ZoneInfo("Australia/Sydney")
TODAY = date(2027, 6, 15)
NEVER = watched.IN_NO_WRAPPED


def said(day, precision="day"):
    return {"watched_on": day, "watched_precision": precision}


# ─── What can be said ────────────────────────────────────────────────────────

def test_a_body_that_does_not_mention_a_date_changes_nothing():
    assert watched.parse({"rating": 4}, TODAY) is None


@pytest.mark.parametrize("body, expected", [
    ({"watched_on": "2019-03-12", "watched_precision": "day"}, said(date(2019, 3, 12))),
    ({"watched_on": "2019-03-01", "watched_precision": "month"}, said(date(2019, 3, 1), "month")),
    ({"watched_on": "2027-06-15", "watched_precision": "day"}, said(TODAY)),
    ({"watched_on": "2027-06-16", "watched_precision": "day"}, said(TODAY)),  # a clock slightly ahead of ours
    ({"watched_on": None, "watched_precision": "unknown"}, said(None, "unknown")),
    ({"watched_on": None, "watched_precision": None}, said(None, None)),
])
def test_dates_that_make_sense(body, expected):
    assert watched.parse(body, TODAY) == expected


@pytest.mark.parametrize("body", [
    {"watched_on": "2027-06-17", "watched_precision": "day"},
    {"watched_on": "1899-12-31", "watched_precision": "day"},
    {"watched_on": "2027-02-30", "watched_precision": "day"},
    {"watched_on": "last week", "watched_precision": "week"},
    {"watched_on": None, "watched_precision": "day"},
    {"watched_on": "2019-03-12"},
    {"watched_on": "2019-03-12", "watched_precision": "century"},
    {"watched_on": 20190312, "watched_precision": "day"},
])
def test_dates_that_do_not(body):
    with pytest.raises(ValueError):
        watched.parse(body, TODAY)


# ─── Which Wrapped a film belongs to ─────────────────────────────────────────

LAST_YEAR, EARLIER = date(2026, 11, 2), date(2027, 2, 3)


@pytest.mark.parametrize("why, say, logged, current, expected", [
    ("watched this year", said(date(2027, 1, 20)), TODAY, None, date(2027, 1, 20)),
    ("watched years ago", said(date(2019, 3, 12)), TODAY, None, NEVER),
    ("watched last year, which is over", said(date(2026, 12, 30)), TODAY, None, NEVER),
    ("no idea when", said(None, "unknown"), TODAY, None, NEVER),
    ("some time this year", said(date(2027, 1, 1), "year"), EARLIER, None, EARLIER),
    ("changed from years ago to this year", said(date(2027, 3, 1)), EARLIER, NEVER, date(2027, 3, 1)),
    ("changed from this year to years ago", said(date(2019, 3, 1)), EARLIER, EARLIER, NEVER),
    ("taken back", said(None, None), EARLIER, NEVER, None),
    # Logged last year, so it's in (or out of) a finished Wrapped.
    ("in last year's, now said to be older", said(date(2019, 3, 1)), LAST_YEAR, None, None),
    ("in last year's, moved within it", said(date(2026, 5, 1)), LAST_YEAR, date(2026, 10, 9), date(2026, 10, 9)),
    ("in last year's, now said to be this year", said(date(2027, 1, 5)), LAST_YEAR, None, None),
    ("left out of last year's, now said to be in it", said(date(2026, 5, 1)), LAST_YEAR, NEVER, NEVER),
    ("left out of last year's, date taken back", said(None, None), LAST_YEAR, NEVER, NEVER),
    ("left out of last year's, really watched this year", said(date(2027, 1, 5)), LAST_YEAR, NEVER, date(2027, 1, 5)),
])
def test_where_a_film_sits(why, say, logged, current, expected):
    assert watched.wrapped_on(say, logged_on=logged, current=current, today=TODAY) == expected, why


def wrapped_year(reviews, year, now):
    return stats.compute_wrapped(make_data(reviews), year, now=now, tz=SYD, min_films=5)


def test_wrapped_uses_the_day_a_film_was_watched():
    december = datetime(2027, 12, 5, 1, 0, tzinfo=timezone.utc)
    reviews = [make_review(make_movie(i), 4, december + timedelta(minutes=i), wrapped_on=f"2027-03-0{i}") for i in range(1, 6)]
    reviews += [make_review(make_movie(6), 4, december), make_review(make_movie(7), 5, december, wrapped_on="1900-01-01")]
    out = wrapped_year(reviews, 2027, december)
    assert out["films"] == 6
    months = next(s for s in out["slides"] if s["kind"] == "months")
    assert {m["month"]: m["count"] for m in months["months"] if m["count"]} == {3: 5, 12: 1}
    assert next(s for s in out["slides"] if s["kind"] == "intro")["first_rated_at"].startswith("2027-03-01")


def test_the_list_of_wrappeds_agrees_with_them():
    rows = [
        {"id": str(i), "user_id": ME, "movie_id": i, "is_onboarding": False, "created_at": "2027-06-01T00:00:00+00:00", "wrapped_on": on}
        for i, on in enumerate([None, "2027-01-01", "2027-12-31", "1900-01-01"])
    ]
    for tz in (SYD, ZoneInfo("Pacific/Auckland"), ZoneInfo("America/Los_Angeles")):
        dates = stats.load_review_dates(ME, FakeSupabase({"reviews": rows}), tz)
        assert sorted(d.astimezone(tz).year for d in dates) == [1900, 2027, 2027, 2027]
    unmigrated = [{k: v for k, v in r.items() if k != "wrapped_on"} for r in rows]
    without = FakeSupabase({"reviews": unmigrated}, {"reviews": {"wrapped_on"}})
    assert {d.year for d in stats.load_review_dates(ME, without, SYD)} == {2027}


# ─── Saving it ───────────────────────────────────────────────────────────────

@pytest.fixture
def client(monkeypatch):
    app = create_app()
    app.config.update(TESTING=True, RATELIMIT_ENABLED=False)
    fake_user = SimpleNamespace(id=ME, factors=[])
    monkeypatch.setattr(auth_utils, "_validate_token", lambda token: fake_user if token == "good" else None)
    db = FakeSupabase({"friendships": [], "movies": [], "notifications": [], "reviews": []})
    for module in (reviews_controller, friends_controller):
        monkeypatch.setattr(module, "get_supabase", lambda: db)
    monkeypatch.setattr(reviews_controller.movie_cache, "get_movie", lambda *a, **k: {})
    monkeypatch.setattr(reviews_controller.cache, "invalidate_user_stats", lambda *_a, **_k: None)
    monkeypatch.setattr(reviews_controller.daily_picks, "drop_from_daily_picks", lambda *_a, **_k: False)
    with app.test_client() as c:
        yield c, db


def local_today():
    return datetime.now(SYD).date()


def create(c, **extra):
    return c.post("/api/reviews/?tz=Australia/Sydney", headers=AUTH, json={"movie_id": 1, "title": "Film", "rating": 4, **extra})


def test_a_new_review_keeps_the_date(client):
    c, db = client
    assert create(c, watched_on="2019-03-01", watched_precision="month").status_code == 201
    row = db.tables["reviews"][0]
    assert (row["watched_on"], row["watched_precision"], row["wrapped_on"]) == ("2019-03-01", "month", "1900-01-01")


def test_a_review_without_a_date_is_stored_as_before(client):
    c, db = client
    create(c)
    assert not set(watched.WATCHED_COLUMNS) & set(db.tables["reviews"][0])


def test_a_bad_date_is_refused_and_nothing_is_saved(client):
    c, db = client
    later = (local_today() + timedelta(days=5)).isoformat()
    res = create(c, watched_on=later, watched_precision="day")
    assert res.status_code == 400 and "future" in res.get_json()["error"]
    assert db.tables["reviews"] == []


def test_changing_only_the_date_leaves_the_review_alone(client):
    c, db = client
    today = local_today()
    db.tables["reviews"] = [{
        "id": "r1", "user_id": ME, "movie_id": 1, "rating": 5, "review_text": "Great",
        "created_at": datetime.now(timezone.utc).isoformat(), "is_onboarding": False,
    }]
    url = "/api/reviews/r1?tz=Australia/Sydney"
    assert c.put(url, headers=AUTH, json={"watched_on": today.isoformat(), "watched_precision": "day"}).status_code == 200
    row = db.tables["reviews"][0]
    assert (row["rating"], row["review_text"], row["wrapped_on"]) == (5, "Great", today.isoformat())
    c.put(url, headers=AUTH, json={"rating": 3})  # and the other way round
    assert (row["rating"], row["watched_on"]) == (3, today.isoformat())


def test_until_the_migration_runs_ratings_still_save_but_a_lost_date_is_reported(client):
    c, db = client
    db.missing_columns["reviews"] = {"watched_on", "watched_precision", "wrapped_on"}
    assert create(c, watched_on="2019-03-01", watched_precision="month").status_code == 201
    assert db.tables["reviews"][0]["rating"] == 4
    rid = db.tables["reviews"][0]["id"]
    res = c.put(f"/api/reviews/{rid}", headers=AUTH, json={"watched_on": "2019-03-01", "watched_precision": "month"})
    assert res.status_code == 500


# ─── Friends ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("migrated", [True, False])
def test_catching_up_on_old_films_does_not_fill_friends_feeds(client, migrated):
    c, db = client
    now = datetime.now(timezone.utc)
    say = {1: {}, 2: said(now.date().isoformat()), 3: said("2019-03-01", "month"), 4: said(None, "unknown")}
    db.tables["friendships"] = [{
        "user_id": ME, "friend_id": FRIEND,
        "profiles": {"id": FRIEND, "username": "friend", "hide_recent_movies": False},
    }]
    db.tables["reviews"] = [
        {"id": f"r{m}", "user_id": FRIEND, "movie_id": m, "rating": 4, "created_at": now.isoformat(), "is_onboarding": False,
         "movies": {"id": m}, **(extra if migrated else {})}
        for m, extra in say.items()
    ]
    if not migrated:
        db.missing_columns["reviews"] = {"watched_on"}
    shown = c.get("/api/friends/recent-activity", headers=AUTH).get_json()[0]["reviews"]
    assert [r["movie_id"] for r in shown] == ([1, 2] if migrated else [1, 2, 3, 4])
    assert not any("watched_on" in r for r in shown)
