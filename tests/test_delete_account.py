"""Deleting an account from Settings (DELETE /api/profile/).

The stand-in database refuses what the live one refuses: a profile can't go
while rows point at it, and a login can't go while its profile is there.
"""
from types import SimpleNamespace

import pytest

from app import create_app, limiter
from app.config import Config
from app.controllers import profile as profile_controller
from app.services import accounts
from app.utils import auth as auth_utils
from tests.fakes import FakeQuery, FakeSupabase

ME, MATE = "me-id", "mate-id"
AUTH = {"Authorization": "Bearer good"}

# Every link in the live database that leads to a profile, directly or not.
LINKS = [
    ("categories", "user_id", "profiles"), ("favorite_actors", "user_id", "profiles"),
    ("favorite_directors", "user_id", "profiles"), ("friend_groups", "owner_id", "profiles"),
    ("friend_requests", "sender_id", "profiles"), ("friend_requests", "receiver_id", "profiles"),
    ("friendships", "user_id", "profiles"), ("friendships", "friend_id", "profiles"),
    ("group_members", "user_id", "profiles"), ("group_members", "group_id", "friend_groups"),
    ("notifications", "user_id", "profiles"), ("notifications", "sender_id", "profiles"),
    ("reviews", "user_id", "profiles"), ("reviews", "category_id", "categories"),
    ("watchlist", "user_id", "profiles"),
]


class StrictQuery(FakeQuery):
    _one = False

    def single(self):
        self._one = True
        return self

    def execute(self):
        if self.op == "delete":
            if self.table in self.db.broken:
                raise RuntimeError("database went away")
            going = {r["id"] for r in self.db.tables.get(self.table, []) if self._matches(r)}
            for child, column, parent in LINKS:
                if parent == self.table and any(r.get(column) in going for r in self.db.tables.get(child, [])):
                    raise RuntimeError(f"23503 still referenced from {child}.{column}")
        result = super().execute()
        if self._one:
            result.data = result.data[0]
        return result


class StrictSupabase(FakeSupabase):
    broken: set = set()

    def table(self, name):
        return StrictQuery(self, name)


def rows():
    """Me and a mate, tangled together in every table."""
    return {
        "profiles": [{"id": ME, "username": "sam", "bio": "hi", "has_onboarded": True},
                     {"id": MATE, "username": "mate", "bio": None, "has_onboarded": True}],
        "categories": [{"id": "c1", "user_id": ME}, {"id": "c2", "user_id": MATE}],
        "reviews": [{"id": "r1", "user_id": ME, "category_id": "c1"}, {"id": "r2", "user_id": MATE, "category_id": "c2"}],
        "watchlist": [{"id": "w1", "user_id": ME}, {"id": "w2", "user_id": MATE}],
        "favorite_actors": [{"id": "a1", "user_id": ME}, {"id": "a2", "user_id": MATE}],
        "favorite_directors": [{"id": "d1", "user_id": ME}, {"id": "d2", "user_id": MATE}],
        "notifications": [{"id": "n1", "user_id": ME, "sender_id": MATE}, {"id": "n2", "user_id": MATE, "sender_id": ME},
                          {"id": "n3", "user_id": MATE, "sender_id": None}],
        "friend_requests": [{"id": "q1", "sender_id": ME, "receiver_id": MATE}, {"id": "q2", "sender_id": MATE, "receiver_id": ME}],
        "friendships": [{"id": "f1", "user_id": ME, "friend_id": MATE}, {"id": "f2", "user_id": MATE, "friend_id": ME}],
        "friend_groups": [{"id": "g1", "owner_id": ME}, {"id": "g2", "owner_id": MATE}],
        "group_members": [{"id": "m1", "group_id": "g1", "user_id": MATE}, {"id": "m2", "group_id": "g2", "user_id": ME},
                          {"id": "m3", "group_id": "g2", "user_id": MATE}],
    }


@pytest.fixture
def site(monkeypatch):
    monkeypatch.setattr(Config, "RATELIMIT_STORAGE_URI", "memory://")
    app = create_app()
    app.config.update(TESTING=True, SUPABASE_URL="https://db.test", SUPABASE_SERVICE_ROLE_KEY="service")
    monkeypatch.setattr(limiter, "enabled", False)
    user = SimpleNamespace(id=ME, factors=[])
    monkeypatch.setattr(auth_utils, "_validate_token", lambda token: user if token == "good" else None)

    db = StrictSupabase(rows())
    monkeypatch.setattr(profile_controller, "get_supabase", lambda: db)
    state = SimpleNamespace(db=db, logins={ME, MATE}, login_down=False)

    def delete_login(url, headers, timeout):
        assert headers["Authorization"] == "Bearer service"
        uid = url.removeprefix("https://db.test/auth/v1/admin/users/")
        if state.login_down or any(p["id"] == uid for p in db.tables["profiles"]):
            return SimpleNamespace(status_code=500, text='{"code":"23503","message":"profiles_id_fkey"}')
        state.logins.discard(uid)
        return SimpleNamespace(status_code=200, text="{}")

    monkeypatch.setattr(profile_controller.http_requests, "delete", delete_login)
    with app.test_client() as client:
        state.press = lambda name="sam": client.delete("/api/profile/", headers=AUTH, json={"confirm_username": name})
        yield state


def test_everything_of_mine_goes_and_nothing_of_anyone_elses(site):
    assert site.press().status_code == 200
    assert site.logins == {MATE}
    left = {table: [r["id"] for r in found] for table, found in site.db.tables.items()}
    assert left == {
        "profiles": [MATE], "categories": ["c2"], "reviews": ["r2"], "watchlist": ["w2"],
        "favorite_actors": ["a2"], "favorite_directors": ["d2"], "notifications": ["n3"],
        "friend_requests": [], "friendships": [], "friend_groups": ["g2"], "group_members": ["m3"],
    }


def test_a_member_with_nothing_saved_can_leave(site):
    site.db.tables = {"profiles": rows()["profiles"]}
    assert site.press().status_code == 200
    assert site.logins == {MATE}


@pytest.mark.parametrize("name, status", [("", 400), ("mate", 409), ("Sam", 409)])
def test_the_wrong_username_deletes_nothing(site, name, status):
    assert site.press(name).status_code == status
    assert site.db.tables == rows() and site.logins == {ME, MATE}


def test_if_the_login_will_not_go_the_profile_comes_back_and_a_second_try_works(site):
    site.login_down = True
    res = site.press()
    assert res.status_code == 500
    assert "23503" not in res.get_data(as_text=True)
    assert next(p for p in site.db.tables["profiles"] if p["id"] == ME) == rows()["profiles"][0]

    site.login_down = False
    assert site.press().status_code == 200
    assert site.logins == {MATE}


def test_if_the_database_stops_part_way_the_account_survives(site):
    site.db.broken = {"friendships"}
    assert site.press().status_code == 500
    assert ME in site.logins and any(p["id"] == ME for p in site.db.tables["profiles"])

    site.db.broken = set()
    assert site.press().status_code == 200


def test_failures_on_our_side_do_not_use_up_tries(site, monkeypatch):
    monkeypatch.setattr(limiter, "enabled", True)
    limiter.reset()
    site.login_down = True
    assert [site.press().status_code for _ in range(5)] == [500] * 5
    site.login_down = False
    assert site.press().status_code == 200


def test_too_many_wrong_names_says_so_in_plain_words(site, monkeypatch):
    monkeypatch.setattr(limiter, "enabled", True)
    limiter.reset()
    assert [site.press("nope").status_code for _ in range(3)] == [409] * 3
    res = site.press()
    assert res.status_code == 429
    assert res.get_json() == {"error": "That's too many tries. Please wait an hour and try again."}
    assert ME in site.logins


def test_every_link_to_a_profile_is_cleared():
    assert set(accounts.OWNED) == {(child, column) for child, column, parent in LINKS if parent == "profiles"}
