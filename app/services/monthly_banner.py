"""The landing page's monthly banner: a still from a popular film, with a joke
about that picture as its subtitle.

A cheap model looks at the still and writes five jokes; a stronger one looks at
the same still and picks the best, tightening it if that helps, or turns all
five down. That is two small calls a month, made by the `monthly-banner`
command and never by a visitor's request: visitors only read the saved row.

Only the still and the film's title are sent. Nothing about members is.
"""
from __future__ import annotations

import base64
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

import requests
from flask import current_app
from pydantic import BaseModel, ValidationError

from app.services import tmdb
from app.services.cache import cache_delete, cache_get, cache_set

logger = logging.getLogger(__name__)

TABLE = "monthly_banners"
CACHE_KEY = "banner:current"
CACHE_TTL_SECONDS = 60 * 60

# A film isn't used again while its old banner is kept. Old rows are dropped
# well inside TMDB's 6-month limit on storing their data.
KEEP_MONTHS = 5
# Films to try in one run before giving up, so a bad day can't run up a bill.
MAX_FILMS = 2
MAX_LINE_LENGTH = 48
# Plenty for a model to read the picture, at about 450 tokens.
IMAGE_URL = "https://image.tmdb.org/t/p/w780"
MAX_TOKENS = 4000

# US dollars per million tokens (input, output), for the cost the command prints.
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-6": (2.00, 10.00),
    "claude-opus-5-6": (4.00, 20.00),
}


class BannerError(Exception):
    """Something the person running the command should read."""


class Joke(BaseModel):
    first: str
    second: str


class Jokes(BaseModel):
    # Asked for first, so the picture gets looked at properly before it gets
    # joked about: the joke has to fit what's really in it.
    what_the_picture_shows: str
    jokes: list[Joke]


class Choice(BaseModel):
    # 1 to 5, or 0 when none should be used.
    pick: int
    first: str
    second: str


RULES = f"""The joke is a two-line exchange, written the way subtitles show two people talking: \
one line sets it up, the other lands it. Each line is {MAX_LINE_LENGTH} characters at the very most, \
and shorter is funnier.

What makes one work:
- It is about what is visibly happening in this picture: the pose, the faces, who is where, the \
situation. Somebody who has never heard of the film should still laugh.
- It is dry and underplayed. The people in it are having an ordinary conversation in a ridiculous situation.

Two that worked:
- Two figures with knives drawn, facing each other across a desert sunset:
  "You stayed for the credits." / "I always stay for the credits."
- A soldier bellowing beside a giant burning wooden horse:
  "Did anyone look inside the horse?" / "It had a bow on it."

Never: spoilers; anything about the real actors, their looks or their lives; anything cruel, sexual or \
political; swearing; puns on the title; hashtags, emoji or explaining the joke. Don't put a dash or \
quotation marks around the lines."""

WRITER = f"""You write the joke subtitle for the film still on the front page of a film diary website. \
Say what the picture shows, then write five different jokes for it. Make them five different ideas, \
not five versions of one.

{RULES}"""

EDITOR = f"""You are the comedy editor for the front page of a film diary website. Each month it shows \
one film still with a joke as its subtitle. A writer has sent you five for this picture.

Look at the picture yourself, then pick the funniest one that really fits it. If a small change makes \
it land better, make it: cut a word, sharpen the last line, fix anything that doesn't match the picture. \
If it's already right, leave it alone.

Answer with pick 0 and empty lines if none of them is good enough to publish, if the picture is mostly \
a title or a logo, or if the film is about a real tragedy or real suffering, where a joke would be in \
poor taste.

{RULES}"""


@dataclass
class Spend:
    """What the calls used, so the command can say what they cost."""

    lines: list[str] = field(default_factory=list)
    dollars: float = 0.0

    def add(self, model: str, usage) -> None:
        price_in, price_out = PRICES.get(model, (0.0, 0.0))
        self.dollars += (usage.input_tokens * price_in + usage.output_tokens * price_out) / 1_000_000
        self.lines.append(f"{model}: {usage.input_tokens} tokens in, {usage.output_tokens} out")


def this_month(today: date | None = None) -> date:
    return (today or datetime.now(timezone.utc).date()).replace(day=1)


def _months_back(month: date, n: int) -> date:
    index = month.year * 12 + month.month - 1 - n
    return date(index // 12, index % 12 + 1, 1)


# ─── What visitors see ───────────────────────────────────────────────────────


def current(supabase) -> dict | None:
    """The newest banner up to this month, or None to use the site's own. A
    month whose banner couldn't be made keeps showing the one before."""
    cached = cache_get(CACHE_KEY)
    if cached:
        return cached
    try:
        rows = (
            supabase.table(TABLE)
            .select("month, movie_id, title, backdrop_path, line_one, line_two")
            .lte("month", this_month().isoformat())
            .order("month", desc=True)
            .limit(1)
            .execute()
            .data
        )
    except Exception:  # sql/016 not applied yet, or the database is briefly away
        logger.warning("Monthly banner unavailable", exc_info=True)
        return None
    if not rows:
        return None
    cache_set(CACHE_KEY, rows[0], ttl=CACHE_TTL_SECONDS)
    return rows[0]


# ─── Making one ──────────────────────────────────────────────────────────────


def _still(film: dict) -> str | None:
    """The film's best wide picture with no writing on it."""
    try:
        wide = tmdb.get_movie_images(film["id"]).get("backdrops") or []
    except Exception:
        logger.warning("No picture list for film %s", film["id"], exc_info=True)
        wide = []
    textless = [b for b in wide if not b.get("iso_639_1") and (b.get("width") or 0) >= 1280]
    if textless:
        best = max(textless, key=lambda b: (b.get("vote_average") or 0, b.get("vote_count") or 0))
        return best["file_path"]
    return film.get("backdrop_path")


def _popular_films(used: set[int]) -> list[dict]:
    films = tmdb.get_trending_movies(1).get("results") or []
    fresh = [f for f in films if f["id"] not in used and f.get("title") and not f.get("adult")]
    return sorted(fresh, key=lambda f: f.get("popularity") or 0, reverse=True)


def _picture(path: str) -> dict:
    response = requests.get(f"{IMAGE_URL}{path}", timeout=20)
    response.raise_for_status()
    media_type = "image/png" if path.endswith(".png") else "image/jpeg"
    data = base64.standard_b64encode(response.content).decode("ascii")
    return {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}}


def _ask(client, spend: Spend, *, model: str, effort: str, system: str, picture: dict, text: str, shape):
    """One call. None when the model declined or its answer can't be used."""
    try:
        response = client.messages.parse(
            model=model,
            max_tokens=MAX_TOKENS,
            system=system,
            output_config={"effort": effort},
            output_format=shape,
            messages=[{"role": "user", "content": [picture, {"type": "text", "text": text}]}],
        )
    except ValidationError:  # cut off part-way through
        logger.warning("%s gave an unfinished answer", model)
        return None
    spend.add(model, response.usage)
    if response.stop_reason != "end_turn":
        logger.warning("%s gave no usable answer: %s", model, response.stop_reason)
        return None
    return response.parsed_output


def _tidy(joke) -> Joke | None:
    """A joke that fits the banner, or None."""
    first, second = (" ".join(line.split()).lstrip("-–— ").strip("\"“” ") for line in (joke.first, joke.second))
    if not first or not second or max(len(first), len(second)) > MAX_LINE_LENGTH:
        return None
    return Joke(first=first, second=second)


def _write(client, film: dict, path: str, spend: Spend) -> tuple[Joke, list[Joke]] | None:
    """(the joke to publish, all the jokes), or None when nothing was good enough."""
    config = current_app.config
    picture = _picture(path)
    wrote = _ask(
        client, spend, model=config["BANNER_WRITER_MODEL"], effort="medium", system=WRITER,
        picture=picture, text=f"The film is {film['title']}.", shape=Jokes,
    )
    jokes = [j for j in map(_tidy, wrote.jokes if wrote else []) if j][:5]
    if not jokes:
        return None

    listed = "\n".join(f'{n}. "{j.first}" / "{j.second}"' for n, j in enumerate(jokes, 1))
    chose = _ask(
        client, spend, model=config["BANNER_EDITOR_MODEL"], effort="low", system=EDITOR,
        picture=picture, text=f"The film is {film['title']}.\n\n{listed}", shape=Choice,
    )
    if not chose or not 1 <= chose.pick <= len(jokes):
        return None
    return _tidy(chose) or jokes[chose.pick - 1], jokes


def _client():
    """Imported here so the web workers never load the library."""
    import anthropic

    key = current_app.config["ANTHROPIC_API_KEY"]
    if not key:
        raise BannerError("ANTHROPIC_API_KEY isn't set, so no banner was made. The site keeps showing the last one.")
    return anthropic.Anthropic(api_key=key, timeout=120.0)


def _row(supabase, month: date) -> dict | None:
    rows = supabase.table(TABLE).select("*").eq("month", month.isoformat()).limit(1).execute().data
    return rows[0] if rows else None


def make(
    supabase, *, redo: bool = False, save: bool = True, today: date | None = None, client=None,
) -> tuple[dict | None, Spend]:
    """Make this month's banner. Returns (None, no spend) when it already has
    one, unless `redo`, which replaces it with a different film. With
    save=False nothing is stored, and it doesn't matter that there's one."""
    import anthropic

    month, spend = this_month(today), Spend()
    if save and not redo and _row(supabase, month):
        return None, spend
    client = client or _client()

    used = {r["movie_id"] for r in supabase.table(TABLE).select("movie_id").execute().data or []}
    for film in _popular_films(used)[:MAX_FILMS]:
        path = _still(film)
        if not path:
            continue
        try:
            written = _write(client, film, path, spend)
        except anthropic.AuthenticationError as exc:
            raise BannerError("Anthropic didn't accept ANTHROPIC_API_KEY.") from exc
        except anthropic.APIStatusError as exc:
            raise BannerError(f"Anthropic refused the request ({exc.status_code}): {exc.message}") from exc
        except anthropic.APIConnectionError as exc:
            raise BannerError("Couldn't reach Anthropic.") from exc
        except requests.RequestException:
            logger.warning("Couldn't download the picture for film %s", film["id"], exc_info=True)
            continue
        if not written:
            continue

        joke, jokes = written
        row = {
            "month": month.isoformat(), "movie_id": film["id"], "title": film["title"], "backdrop_path": path,
            "line_one": joke.first, "line_two": joke.second, "candidates": [j.model_dump() for j in jokes],
        }
        if not save:
            return row, spend
        supabase.table(TABLE).upsert(row, on_conflict="month").execute()
        supabase.table(TABLE).delete().lt("month", _months_back(month, KEEP_MONTHS).isoformat()).execute()
        cache_delete(CACHE_KEY)
        return row, spend

    raise BannerError(f"Nothing was good enough this time (spent ${spend.dollars:.3f}). The site keeps showing the last one.")


def use(supabase, number: int, *, today: date | None = None) -> dict:
    """Swap in one of this month's other jokes. Costs nothing."""
    month = this_month(today)
    row = _row(supabase, month)
    jokes = (row or {}).get("candidates") or []
    if not 1 <= number <= len(jokes):
        raise BannerError(f"This month has {len(jokes)} jokes to choose from, so there's no number {number}.")
    lines = {"line_one": jokes[number - 1]["first"], "line_two": jokes[number - 1]["second"]}
    supabase.table(TABLE).update(lines).eq("month", month.isoformat()).execute()
    cache_delete(CACHE_KEY)
    return {**row, **lines}
