"""The landing page's monthly banner. The real Anthropic library runs here,
against a pretend server, so these check what would actually be sent."""
import json
from datetime import date
from types import SimpleNamespace

import anthropic
import httpx2
import pytest

from app import create_app
from app.controllers import movies as movies_controller
from app.services import monthly_banner as banner
from tests.fakes import FakeSupabase

FEB = date(2027, 2, 1)
JANUARY = {
    "month": "2027-01-01", "movie_id": 1, "title": "Old Film", "backdrop_path": "/old.jpg",
    "line_one": "Old setup.", "line_two": "Old punchline.", "candidates": [],
}
FILMS = [
    {"id": 1, "title": "Old Film", "popularity": 900, "backdrop_path": "/old.jpg"},
    {"id": 2, "title": "Small Film", "popularity": 10, "backdrop_path": "/small.jpg"},
    {"id": 3, "title": "Big Film", "popularity": 500, "backdrop_path": "/big-default.jpg"},
    {"id": 4, "title": "Middle Film", "popularity": 100, "backdrop_path": "/middle.jpg"},
]
JOKES = {
    "what_the_picture_shows": "A man and his reflection.",
    "jokes": [{"first": f"Setup {n}.", "second": f"Punchline {n}."} for n in range(1, 6)],
}


class PretendClaude:
    """Answers each request in turn and keeps what it was sent."""

    def __init__(self, *answers):
        self.answers, self.sent = list(answers), []
        transport = httpx2.MockTransport(self._answer)
        self.client = anthropic.Anthropic(
            api_key="test", max_retries=0, http_client=anthropic.DefaultHttpxClient(transport=transport),
        )

    def _answer(self, request):
        self.sent.append(json.loads(request.content))
        answer = self.answers.pop(0)
        if isinstance(answer, int):
            return httpx2.Response(answer, json={"type": "error", "error": {"type": "x", "message": "Nope"}})
        stop = "end_turn"
        if isinstance(answer, str):
            stop, answer = answer, ""
        text = answer if isinstance(answer, str) else json.dumps(answer)
        return httpx2.Response(200, json={
            "id": "msg_1", "type": "message", "role": "assistant", "model": self.sent[-1]["model"],
            "content": [{"type": "text", "text": text}] if text else [],
            "stop_reason": stop, "stop_sequence": None,
            "usage": {"input_tokens": 1000, "output_tokens": 500},
        })


@pytest.fixture
def app(monkeypatch):
    app = create_app()
    app.config.update(TESTING=True, RATELIMIT_ENABLED=False, ANTHROPIC_API_KEY="")
    monkeypatch.setattr(banner.tmdb, "get_trending_movies", lambda page=1: {"results": FILMS})
    monkeypatch.setattr(banner.tmdb, "get_movie_images", lambda movie_id: {"backdrops": [
        {"file_path": "/titled.jpg", "iso_639_1": "en", "width": 3840, "vote_average": 9.9},
        {"file_path": f"/{movie_id}-clean.jpg", "iso_639_1": None, "width": 3840, "vote_average": 5.5},
        {"file_path": "/tiny.jpg", "iso_639_1": None, "width": 500, "vote_average": 8.0},
    ]})
    app.downloads = []

    def download(url, timeout):
        app.downloads.append(url)
        return SimpleNamespace(content=b"picture", raise_for_status=lambda: None)

    monkeypatch.setattr(banner.requests, "get", download)
    with app.app_context():
        yield app


@pytest.fixture
def db():
    return FakeSupabase({banner.TABLE: [dict(JANUARY)]})


def pick(n, first=None, second=None):
    return {"pick": n, "first": first or f"Setup {n}.", "second": second or f"Punchline {n}."}


def saved(db, month="2027-02-01"):
    return next((r for r in db.tables[banner.TABLE] if r["month"] == month), None)


def test_two_calls_make_a_banner_from_the_most_popular_unused_film(app, db):
    claude = PretendClaude(JOKES, pick(3, second="Sharper punchline."))
    row, spend = banner.make(db, ai=True, today=FEB, client=claude.client)

    assert row == saved(db)
    assert (row["movie_id"], row["backdrop_path"]) == (3, "/3-clean.jpg")
    assert (row["line_one"], row["line_two"]) == ("Setup 3.", "Sharper punchline.")
    assert len(row["candidates"]) == 5
    assert app.downloads == ["https://image.tmdb.org/t/p/w780/3-clean.jpg"]

    writer, editor = claude.sent
    assert (writer["model"], editor["model"]) == ("claude-haiku-5-5", "claude-opus-5-6")
    assert editor["output_config"]["effort"] == "low"
    for request in claude.sent:
        assert request["output_config"]["format"]["type"] == "json_schema"
        picture, words = request["messages"][0]["content"]
        assert picture["source"]["type"] == "base64"
        assert "Big Film" in words["text"]
    assert '3. "Setup 3." / "Punchline 3."' in editor["messages"][0]["content"][1]["text"]
    assert spend.dollars == pytest.approx((1000 * 0.10 + 500 * 0.50 + 1000 * 4 + 500 * 20) / 1_000_000)


def test_a_month_that_has_one_costs_nothing(app, db):
    claude = PretendClaude()
    db.tables[banner.TABLE][0]["candidates"] = JOKES["jokes"]
    row, spend = banner.make(db, ai=True, today=date(2027, 1, 20), client=claude.client)
    assert row is None and spend.dollars == 0 and claude.sent == []


def test_redo_replaces_it_with_a_different_film(app, db):
    row, _ = banner.make(db, ai=True, redo=True, today=date(2027, 1, 20), client=PretendClaude(JOKES, pick(1)).client)
    assert row["movie_id"] == 3 and len(db.tables[banner.TABLE]) == 1


@pytest.mark.parametrize("bad", [
    [JOKES, {"pick": 0, "first": "", "second": ""}],      # the editor turned them all down
    [JOKES, pick(9)],                                       # an answer that makes no sense
    ["refusal"],                                            # the writer declined
    [JOKES, "schema_enforcement_failed"],
    [{"what_the_picture_shows": "x", "jokes": []}],
])
def test_when_a_film_does_not_work_out_the_next_is_tried(app, db, bad):
    claude = PretendClaude(*bad, JOKES, pick(2))
    row, _ = banner.make(db, ai=True, today=FEB, client=claude.client)
    assert row["movie_id"] == 4 and row["line_one"] == "Setup 2."


def test_it_gives_up_after_two_films_and_leaves_the_last_banner_up(app, db):
    no = {"pick": 0, "first": "", "second": ""}
    claude = PretendClaude(JOKES, no, JOKES, no)
    with pytest.raises(banner.BannerError, match="good enough"):
        banner.make(db, ai=True, today=FEB, client=claude.client)
    assert len(claude.sent) == 4 and db.tables[banner.TABLE] == [JANUARY]


def test_lines_are_tidied_and_an_edit_that_is_too_long_is_ignored(app, db):
    jokes = {**JOKES, "jokes": [{"first": '– "Stop copying me."', "second": " - Stop  copying me. "}]}
    row, _ = banner.make(db, ai=True, today=FEB, client=PretendClaude(jokes, pick(1, second="x" * 60)).client)
    assert (row["line_one"], row["line_two"]) == ("Stop copying me.", "Stop copying me.")


def test_a_bad_key_or_an_outage_is_explained_and_changes_nothing(app, db):
    for status, message in ((401, "ANTHROPIC_API_KEY"), (400, "Nope"), (529, "529")):
        with pytest.raises(banner.BannerError, match=message):
            banner.make(db, ai=True, today=FEB, client=PretendClaude(status).client)
    with pytest.raises(banner.BannerError, match="isn't set"):
        banner.make(db, ai=True, today=FEB)
    assert db.tables[banner.TABLE] == [JANUARY]


def test_old_banners_are_dropped_within_five_months(app, db):
    db.tables[banner.TABLE] = [{**JANUARY, "month": m, "movie_id": i} for i, m in enumerate(["2026-08-01", "2026-09-01"], 50)]
    banner.make(db, ai=True, today=FEB, client=PretendClaude(JOKES, pick(1)).client)
    assert sorted(r["month"] for r in db.tables[banner.TABLE]) == ["2026-09-01", "2027-02-01"]


def test_swapping_in_another_joke(app, db):
    banner.make(db, ai=True, today=FEB, client=PretendClaude(JOKES, pick(1)).client)
    assert banner.use(db, 4, today=FEB)["line_one"] == "Setup 4."
    assert saved(db)["line_two"] == "Punchline 4."
    with pytest.raises(banner.BannerError):
        banner.use(db, 6, today=FEB)


def visit(app, monkeypatch, db, month):
    monkeypatch.setattr(movies_controller, "get_supabase", lambda: db)
    monkeypatch.setattr(banner, "cache_get", lambda _key: None)
    monkeypatch.setattr(banner, "this_month", lambda today=None: month)
    return app.test_client().get("/api/movies/monthly-banner").get_json()["banner"]


def test_our_three_jokes_take_turns_and_fit_the_banner(app):
    year = [banner._with_our_joke(FILMS, date(2027, m, 1))["line_one"] for m in range(1, 13)]
    assert len(set(year[:3])) == 3 and year == year[:3] * 4
    assert all(0 < len(line) <= banner.MAX_LINE_LENGTH for joke in banner.JOKES for line in joke.values())


def test_the_first_visit_of_a_month_makes_its_banner_without_ai(app, db, monkeypatch):
    app.config["ANTHROPIC_API_KEY"] = "a-key-that-must-not-be-used"
    monkeypatch.setattr(banner, "_client", lambda: pytest.fail("called the AI"))
    shown = visit(app, monkeypatch, db, FEB)
    assert (shown["movie_id"], shown["backdrop_path"], shown["month"]) == (3, "/3-clean.jpg", "2027-02-01")
    assert shown["line_one"] == banner.JOKES[1]["first"]
    assert saved(db)["movie_id"] == 3 and app.downloads == []


def test_later_visits_only_read_it(app, monkeypatch):
    db = FakeSupabase({banner.TABLE: [{**JANUARY, "month": "2027-02-01"}]})
    assert visit(app, monkeypatch, db, FEB)["title"] == "Old Film"
    assert not db.writes("upsert", banner.TABLE) and not db.writes("delete", banner.TABLE)


def test_two_first_visits_at_once_agree(app, db, monkeypatch):
    real = banner._popular_films

    def someone_else_gets_there_first(supabase):
        films = real(supabase)
        db.tables[banner.TABLE].append({**JANUARY, "month": "2027-02-01", "title": "Their Film"})
        return films

    monkeypatch.setattr(banner, "_popular_films", someone_else_gets_there_first)
    assert visit(app, monkeypatch, db, FEB)["title"] == "Their Film"


def test_last_month_stays_up_when_films_cannot_be_fetched(app, db, monkeypatch):
    def down(page=1):
        raise RuntimeError("TMDB is down")

    monkeypatch.setattr(banner.tmdb, "get_trending_movies", down)
    kept = []
    monkeypatch.setattr(banner, "cache_set", lambda key, value, ttl: kept.append(value["title"]))
    assert visit(app, monkeypatch, db, FEB)["title"] == "Old Film"
    assert kept == ["Old Film"] and db.tables[banner.TABLE] == [JANUARY]


def test_films_about_real_events_are_left_alone(app, db, monkeypatch):
    films = [{**FILMS[2], "genre_ids": [18, 10752]}, {**FILMS[3], "genre_ids": [28]}]
    monkeypatch.setattr(banner.tmdb, "get_trending_movies", lambda page=1: {"results": films})
    assert visit(app, monkeypatch, db, FEB)["movie_id"] == 4


def test_ai_replaces_our_joke_but_not_its_own(app, db):
    banner.make(db, today=FEB)
    assert saved(db)["candidates"] == [] and banner.use(db, 3, today=FEB)["line_one"] == banner.JOKES[2]["first"]
    row, _ = banner.make(db, ai=True, today=FEB, client=PretendClaude(JOKES, pick(1)).client)
    assert row["line_one"] == "Setup 1."
    assert banner.make(db, ai=True, today=FEB, client=PretendClaude().client)[0] is None
    assert banner.make(db, today=FEB)[0] is None


def test_visitors_can_read_it_and_nothing_else(app, db, monkeypatch):
    monkeypatch.setattr(banner, "this_month", lambda today=None: date(2027, 1, 1))
    monkeypatch.setattr(movies_controller, "get_supabase", lambda: db)
    monkeypatch.setattr(banner, "cache_get", lambda _key: None)
    shown = app.test_client().get("/api/movies/monthly-banner")
    assert shown.status_code == 200 and shown.get_json()["banner"]["title"] == "Old Film"

    def no_table(_name):
        raise RuntimeError("relation does not exist")

    monkeypatch.setattr(db, "table", no_table)
    assert app.test_client().get("/api/movies/monthly-banner").get_json() == {"banner": None}


def test_the_command_prints_the_choices_and_the_cost(app, db, monkeypatch):
    monkeypatch.setattr("app.services.supabase_client.get_supabase", lambda: db)
    monkeypatch.setattr(banner, "this_month", lambda today=None: FEB)
    monkeypatch.setattr(banner, "_client", lambda: PretendClaude(JOKES, pick(2)).client)
    run = app.test_cli_runner().invoke
    first = run(args=["monthly-banner", "--ai"])
    assert first.exit_code == 0 and "Big Film" in first.output and "5. Setup 5." in first.output
    assert "Cost: $0.014" in first.output
    assert "already has a banner" in run(args=["monthly-banner"]).output
    assert "- Setup 5." in run(args=["monthly-banner", "--use", "5"]).output

    before = [dict(r) for r in db.tables[banner.TABLE]]
    trial = run(args=["monthly-banner", "--try"])
    assert "Cost" not in trial.output and "Middle Film" in trial.output and "hasn't changed" in trial.output
    assert db.tables[banner.TABLE] == before

    bad = run(args=["monthly-banner", "--use", "8"])
    assert bad.exit_code == 1 and "no number 8" in bad.output
