"""The plumbing behind every request: steady database connections, telling a
bad sign-in from one that couldn't be checked, and small responses."""
import gzip
import http.server
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest
from gotrue.errors import AuthApiError, AuthRetryableError

from app import create_app
from app.services import movie_cache, supabase_client, tmdb
from app.utils import auth as auth_utils

KEY = "eyJhbGciOiJIUzI1NiJ9.eyJyb2xlIjoieCJ9.AAAA"


# ─── Database connections ────────────────────────────────────────────────────

class FlakyDatabase(http.server.BaseHTTPRequestHandler):
    """Hangs up, without answering, on the first `drops` requests."""
    protocol_version = "HTTP/1.1"
    drops, seen, lock = 0, [], threading.Lock()

    def _answer(self):
        cls = type(self)
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        with cls.lock:
            cls.seen.append((self.command, self.request_version, self.path))
            drop = cls.drops > 0
            cls.drops -= drop
        if drop:
            self.close_connection = True
            return
        body = b'[{"id": 1}]'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _answer

    def log_message(self, *args):
        pass


@pytest.fixture
def database(monkeypatch):
    FlakyDatabase.drops, FlakyDatabase.seen = 0, []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FlakyDatabase)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(supabase_client, "_supabase_client", None)
    app = create_app()
    app.config.update(SUPABASE_URL=f"http://127.0.0.1:{server.server_port}", SUPABASE_SERVICE_ROLE_KEY=KEY)
    with app.app_context():
        yield FlakyDatabase
    server.shutdown()
    server.server_close()


def test_a_read_survives_a_dropped_connection(database):
    database.drops = 1
    assert supabase_client.get_supabase().table("movies").select("*").execute().data == [{"id": 1}]
    assert len(database.seen) == 2


def test_a_write_is_never_sent_twice(database):
    database.drops = 1
    with pytest.raises(httpx.HTTPError):
        supabase_client.get_supabase().table("movies").insert({"id": 1}).execute()
    assert [method for method, *_ in database.seen] == ["POST"]


def test_many_threads_share_the_client(database):
    client = supabase_client.get_supabase()
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: client.table("movies").select("*").execute().data, range(200)))
    assert results == [[{"id": 1}]] * 200


def test_neither_half_uses_the_shared_http2_connection(database):
    client = supabase_client.get_supabase()
    sessions = [client.postgrest.session, client.auth._http_client, client.auth.admin._http_client]
    for session in sessions:
        assert isinstance(session._transport, supabase_client._RetryingTransport)
        assert session._transport._pool._http2 is False
        assert session.timeout.read < 15  # the browser gives up at 15 seconds


def test_queries_still_carry_the_service_key(database):
    assert supabase_client.get_supabase().postgrest.session.headers["apikey"] == KEY


# ─── Sign-in check ───────────────────────────────────────────────────────────

def client_whose_sign_in_service(monkeypatch, outcome):
    def get_user(_token):
        if isinstance(outcome, Exception):
            raise outcome
        return SimpleNamespace(user=outcome)

    monkeypatch.setattr(auth_utils, "get_supabase", lambda: SimpleNamespace(auth=SimpleNamespace(get_user=get_user)))
    return create_app().test_client()


@pytest.mark.parametrize("outcome, status", [
    (AuthRetryableError("connection dropped", 0), 503),
    (AuthRetryableError("bad gateway", 502), 503),
    (AuthApiError("broken", 500, None), 503),
    (AuthApiError("slow down", 429, "over_request_rate_limit"), 503),
    (AuthApiError("expired", 403, "bad_jwt"), 401),
    (ValueError("nonsense"), 401),
])
def test_only_a_rejected_token_means_signed_out(monkeypatch, outcome, status):
    client = client_whose_sign_in_service(monkeypatch, outcome)
    response = client.get("/api/profile/", headers={"Authorization": "Bearer token"})
    assert response.status_code == status
    assert response.get_json()["error"]


# ─── Response size ───────────────────────────────────────────────────────────

FILMS = {"page": 1, "results": [{"id": i, "title": f"Film {i}", "overview": "A film. " * 20} for i in range(20)]}


@pytest.fixture
def web(monkeypatch):
    monkeypatch.setattr(tmdb, "get_trending_movies", lambda page: FILMS)
    return create_app().test_client()


def test_json_is_compressed(web):
    response = web.get("/api/movies/trending", headers={"Accept-Encoding": "gzip, deflate, br"})
    assert response.headers["Content-Encoding"] == "gzip"
    assert int(response.headers["Content-Length"]) == len(response.data) < 1000
    assert json.loads(gzip.decompress(response.data)) == FILMS
    assert "Accept-Encoding" in response.headers["Vary"]


@pytest.mark.parametrize("accepts", [None, "identity", "gzip;q=0"])
def test_not_for_someone_who_cannot_read_it(web, accepts):
    response = web.get("/api/movies/trending", headers={"Accept-Encoding": accepts} if accepts else {})
    assert "Content-Encoding" not in response.headers
    assert response.get_json() == FILMS


def test_tiny_answers_are_left_alone(web):
    response = web.get("/api/health", headers={"Accept-Encoding": "gzip"})
    assert "Content-Encoding" not in response.headers


def test_the_cross_site_vary_survives(web):
    origin = create_app().config["CORS_ORIGINS"][0]
    response = web.get("/api/movies/trending", headers={"Accept-Encoding": "gzip", "Origin": origin})
    assert response.headers["Access-Control-Allow-Origin"] == origin


def test_browsers_may_remember_the_preflight(web):
    origin = create_app().config["CORS_ORIGINS"][0]
    response = web.options("/api/profile/", headers={
        "Origin": origin, "Access-Control-Request-Method": "GET", "Access-Control-Request-Headers": "authorization",
    })
    assert response.headers["Access-Control-Max-Age"] == "7200"


# ─── Film details ────────────────────────────────────────────────────────────

def test_film_details_keep_only_what_the_site_shows():
    au = {"link": "https://example.com", "flatrate": [{"provider_id": 8}]}
    film = {
        "id": 1, "title": "Dune", "runtime": 155, "videos": {"results": [{"key": "x"}]},
        "credits": {
            "cast": [{"id": 5, "name": "A", "character": "B", "order": 0, "profile_path": "/a.jpg", "popularity": 9}],
            "crew": [{"id": 6, "name": "D", "job": "Director", "profile_path": None, "gender": 2}, {"id": 7, "name": "S", "job": "Set Dresser"}],
        },
        "watch/providers": {"results": {"AU": au, "US": {"link": "y"}}},
    }
    assert movie_cache.for_client(film) == {
        "id": 1, "title": "Dune", "runtime": 155,
        "credits": {
            "cast": [{"id": 5, "name": "A", "character": "B", "order": 0, "profile_path": "/a.jpg"}],
            "crew": [{"id": 6, "name": "D", "job": "Director", "profile_path": None}],
        },
        "watch/providers": {"results": {"AU": au}},
    }
    assert len(film["credits"]["crew"]) == 2  # the stored copy is untouched


@pytest.mark.parametrize("film", [
    {"id": 1, "credits": None, "watch/providers": None},
    {"id": 1, "credits": {"cast": [], "crew": []}, "watch/providers": {"results": {"US": {}}}},
])
def test_a_film_with_nothing_known(film):
    slim = movie_cache.for_client(film)
    assert slim["credits"] == {"cast": [], "crew": []}
    assert slim["watch/providers"] == {"results": {}}
