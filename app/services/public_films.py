"""Which films a signed-out visitor may open.

Members can open any film. Without this, so could anyone else: every film id
on TMDB has an address here, and opening one for the first time costs a TMDB
call and a new row in `movies`, so a script counting upwards could run up
both. A visitor gets the films the public site is about:

- the trending list the landing page shows,
- well-known films (POPULAR_MIN_VOTES) that are already stored,
- films enough members have rated, which are the ones in the film sitemap.

Answers only from what is already stored or cached. Apart from the trending
list, a visitor's request must never be the reason a film is fetched.
"""
from __future__ import annotations

import logging

from app.services import community, tmdb

logger = logging.getLogger(__name__)

# TMDB votes. About 5,000 films have this many.
POPULAR_MIN_VOTES = 1000


def _on_the_landing_page(movie_id: int) -> bool:
    try:
        trending = tmdb.get_trending_movies(1).get("results") or []
    except Exception:
        logger.warning("Trending list unavailable while checking film %s", movie_id, exc_info=True)
        return False
    return any(film.get("id") == movie_id for film in trending)


def is_public(supabase, movie_id: int) -> bool:
    if _on_the_landing_page(movie_id):
        return True
    rows = supabase.table("movies").select("vote_count").eq("id", movie_id).limit(1).execute().data
    if not rows:
        return False
    if (rows[0].get("vote_count") or 0) >= POPULAR_MIN_VOTES:
        return True
    return community.community_stats(supabase, movie_id)["rating_count"] >= community.COMMUNITY_MIN_RATINGS
