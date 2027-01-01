import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

from flask import Blueprint, current_app, jsonify, request

from app import limiter
from app.utils.auth import require_auth
from app.utils.sanitize import sanitize_text
from app.utils.social import filter_friend_ids, filter_owned_group_ids, send_recommendations
from app.services.supabase_client import get_supabase
from app.services import cache, daily_picks, movie_cache, watched
from app.utils.errors import server_error
from app.utils.tz import parse_tz

logger = logging.getLogger(__name__)

reviews_bp = Blueprint("reviews", __name__)


def _read_watched(body: dict):
    """(watched fields or None, the member's timezone, error response or None)."""
    tz = parse_tz(request.args.get("tz"))
    if tz is None:
        return None, None, (jsonify({"error": "Invalid tz"}), 400)
    try:
        return watched.parse(body, datetime.now(tz).date()), tz, None
    except ValueError as exc:
        return None, tz, (jsonify({"error": str(exc)}), 400)


def _watched_columns(fields: dict | None, tz, review: dict | None) -> dict:
    """The watch-date columns to write on `review` (None for a new one)."""
    if fields is None:
        return {}
    today = datetime.now(tz).date()
    logged_on = today
    if review and review.get("created_at"):
        logged_on = datetime.fromisoformat(review["created_at"].replace("Z", "+00:00")).astimezone(tz).date()
    current = watched.parse_day((review or {}).get("wrapped_on"))
    return watched.to_columns(fields, logged_on=logged_on, current=current, today=today)


def _write_review(write, payload: dict):
    """Run `write(payload)`. If sql/015 isn't applied, save everything but the
    watch date rather than lose the rating. When the date is all there is to
    save, the error stands: the member has to know it didn't take."""
    try:
        return write(payload)
    except Exception as exc:
        rest = {k: v for k, v in payload.items() if k not in watched.WATCHED_COLUMNS}
        if not rest or len(rest) == len(payload) or not watched.columns_missing(exc):
            raise
        logger.error("reviews table is missing the sql/015 columns - apply the migration. Saving without the watch date.")
        return write(rest)


def _enrich_movies(movies: list[dict], supabase) -> list[dict]:
    """Backfill genre_ids and vote_average for movies missing those fields.
    Uses parallel TMDB requests so a cold cache doesn't block serially.
    """
    # Build a unique map; skip movies that already have both fields
    movie_map: dict[int, dict] = {}
    for m in movies:
        if m and m["id"] not in movie_map:
            movie_map[m["id"]] = dict(m)

    to_enrich = {
        mid: m for mid, m in movie_map.items()
        if m.get("genre_ids") is None or m.get("vote_average") is None
    }

    if not to_enrich:
        return movies

    # Each worker thread needs its own pushed Flask app context —
    # movie_cache.get_movie relies on current_app (TTL config, TMDB API
    # key), which a ThreadPoolExecutor worker doesn't inherit by default.
    app = current_app._get_current_object()

    def _fetch_one(movie_id: int, movie: dict) -> tuple[int, dict]:
        with app.app_context():
            try:
                fresh = movie_cache.get_movie(movie_id, segments=("core",))
                update: dict = {}
                if movie.get("genre_ids") is None and fresh.get("genre_ids"):
                    update["genre_ids"] = fresh["genre_ids"]
                if movie.get("vote_average") is None and fresh.get("vote_average") is not None:
                    update["vote_average"] = fresh["vote_average"]
                return movie_id, update
            except Exception:
                return movie_id, {}

    # movie_cache.get_movie already persists the core segment to the DB, so we
    # only need to merge the fetched values into the in-memory response here.
    with ThreadPoolExecutor(max_workers=min(len(to_enrich), 10)) as executor:
        futures = {executor.submit(_fetch_one, mid, m): mid for mid, m in to_enrich.items()}
        for future in as_completed(futures):
            mid, update = future.result()
            if update:
                movie_map[mid].update(update)

    return [movie_map.get(m["id"], m) if m else m for m in movies]


@reviews_bp.post("/")
@require_auth
@limiter.limit("20 per hour")
def create_review():
    user = request.current_user
    body = request.get_json(silent=True)
    if not body:
        return jsonify({"error": "JSON body required"}), 400

    movie_id = body.get("movie_id")
    rating = body.get("rating")
    review_text = sanitize_text(body.get("review_text", ""))

    if not movie_id or not isinstance(movie_id, int):
        return jsonify({"error": "Valid movie_id (integer) is required"}), 400

    if rating is None or not (1 <= float(rating) <= 5):
        return jsonify({"error": "Rating must be between 1 and 5"}), 400

    watched_fields, tz, problem = _read_watched(body)
    if problem:
        return problem

    # Lightweight fallback stub, used only if the authoritative TMDB-backed
    # fetch below fails (e.g. TMDB unreachable) — keeps review creation from
    # hard-failing just because TMDB is down.
    fallback_movie_data = {
        "id": movie_id,
        "title": sanitize_text(body.get("title", "")),
        "poster_path": body.get("poster_path"),
        "release_date": body.get("release_date"),
        "last_viewed_at": datetime.now(timezone.utc).isoformat(),
    }
    raw_genre_ids = body.get("genre_ids") or []
    genre_ids_list = [int(g) for g in raw_genre_ids if isinstance(g, (int, float))] if isinstance(raw_genre_ids, list) else []
    if genre_ids_list:
        fallback_movie_data["genre_ids"] = genre_ids_list
    vote_average = body.get("vote_average")
    if vote_average is not None:
        try:
            fallback_movie_data["vote_average"] = float(vote_average)
        except (ValueError, TypeError):
            pass

    # Optional: category_id, category_ids, group_ids, friend_ids
    category_id = body.get("category_id") or None
    raw_category_ids = body.get("category_ids") or ([] if category_id is None else [category_id])
    category_ids = [str(c) for c in raw_category_ids if c] if isinstance(raw_category_ids, list) else []
    raw_group_ids = body.get("group_ids") or []
    group_ids = [str(g) for g in raw_group_ids if g] if isinstance(raw_group_ids, list) else []
    raw_friend_ids = body.get("friend_ids") or []
    friend_ids = [str(f) for f in raw_friend_ids if f] if isinstance(raw_friend_ids, list) else []

    supabase = get_supabase()

    # Route through the segmented read-through cache so the movie record ends
    # up fully persisted (not just the FK-satisfying stub) on the first touch.
    # Falls back to the client-supplied stub if TMDB is unreachable so review
    # creation never hard-fails on a TMDB outage.
    try:
        movie_cache.get_movie(movie_id, segments=("core",))
    except Exception:
        try:
            supabase.table("movies").upsert(fallback_movie_data, on_conflict="id").execute()
        except Exception:
            pass

    try:
        review_payload = {
            "user_id": str(user.id),
            "movie_id": movie_id,
            "rating": float(rating),
            "review_text": review_text,
            "category_id": category_id,
            "category_ids": category_ids,
            "is_onboarding": bool(body.get("is_onboarding")),
        }

        # A non-onboarding review for this (user, movie) may already exist —
        # e.g. a double-submit from a double-tap or a retried request. The
        # data model only ever grows a repeat watch via rewatch_count, never
        # a second review row, so treat a second POST as an edit of the
        # existing row instead of inserting a duplicate. Without this guard,
        # two rows for the same (user, movie) surface as two identical
        # tiles in friends' "recently watched" feed (see
        # friends_recent_activity's matching per-friend dedup).
        existing_review = None
        if not review_payload["is_onboarding"]:
            existing_result = (
                supabase.table("reviews")
                .select("*")
                .eq("user_id", str(user.id))
                .eq("movie_id", movie_id)
                .eq("is_onboarding", False)
                .limit(1)
                .execute()
            )
            if existing_result.data:
                existing_review = existing_result.data[0]

        if existing_review:
            update_payload = {
                "rating": review_payload["rating"],
                "review_text": review_payload["review_text"],
                "category_id": review_payload["category_id"],
                "category_ids": review_payload["category_ids"],
                **_watched_columns(watched_fields, tz, existing_review),
            }
            result = _write_review(
                lambda payload: supabase.table("reviews").update(payload).eq("id", existing_review["id"]).execute(),
                update_payload,
            )
            review = result.data[0] if result.data else existing_review
            status_code = 200
        else:
            result = _write_review(
                lambda payload: supabase.table("reviews").insert(payload).execute(),
                {**review_payload, **_watched_columns(watched_fields, tz, None)},
            )
            review = result.data[0]
            status_code = 201

        # Auto-remove from watchlist when a review is written
        supabase.table("watchlist").delete().eq("user_id", str(user.id)).eq("movie_id", movie_id).execute()

        # Taste dashboard / Wrapped caches are versioned per user - bump so
        # the next profile visit recomputes (see app/services/cache.py).
        cache.invalidate_user_stats(str(user.id))

        # Invalidate the cached For You feed so the next GET recomputes fresh
        # instead of serving a stale 24h list that still reflects pre-review
        # state. Deliberately lazy — no synchronous recompute here, that
        # would slow down review submission with TMDB calls; the next
        # GET /api/movies/for-you pays that cost instead.
        try:
            supabase.table("user_recommendations").delete().eq("user_id", str(user.id)).execute()
        except Exception:
            logger.exception("Failed to invalidate for-you cache after review")

        # If the reviewed movie is one of today's picks, patch just that
        # slot out rather than keep showing an already-watched film as a
        # Movie of the Day; the next fetch refills just that slot.
        try:
            daily_picks.drop_from_daily_picks(supabase, str(user.id), movie_id)
        except Exception:
            logger.exception("Failed to patch Movies of the Day after review")

        # A resubmission of an already-reviewed movie shouldn't re-notify
        # anyone — same "don't send the same thing twice" reasoning as the
        # recipient-dedup just below, just at the review level instead of
        # the recipient level.
        if not existing_review:
            # Only fan out to groups the caller actually owns and friends they actually
            # have — otherwise any logged-in user could spam arbitrary users/probe
            # group sizes by passing IDs they found or guessed.
            allowed_group_ids = filter_owned_group_ids(supabase, str(user.id), group_ids)
            allowed_friend_ids = filter_friend_ids(supabase, str(user.id), friend_ids)

            # Expand group_ids to individual member user_ids and merge with the
            # directly-selected friends into ONE recipient set — a friend who is
            # both picked individually *and* a member of a selected group must
            # only ever get one notification, not one per source (previously
            # these were two separate inserts with no dedup between them, so
            # that exact overlap sent the same recommendation twice).
            recipient_ids: set[str] = set(allowed_friend_ids)
            for gid in allowed_group_ids:
                members = supabase.table("group_members").select("user_id").eq("group_id", gid).execute()
                for m in members.data:
                    recipient_ids.add(m["user_id"])

            if review.get("id"):
                send_recommendations(supabase, str(user.id), movie_id, recipient_ids)

            # Record in group_recommendations for feed tracking (non-fatal if it fails)
            if allowed_group_ids:
                try:
                    if review.get("id"):
                        rec_rows = [{"review_id": review["id"], "group_id": gid} for gid in allowed_group_ids]
                        supabase.table("group_recommendations").upsert(rec_rows, on_conflict="review_id,group_id").execute()
                except Exception:
                    pass

        return jsonify(review), status_code
    except Exception as exc:
        return server_error("Failed to save review", exc, 500)


@reviews_bp.put("/<review_id>")
@require_auth
@limiter.limit("60 per hour")
def update_review(review_id: str):
    user = request.current_user
    body = request.get_json(silent=True)
    if not body:
        return jsonify({"error": "JSON body required"}), 400

    supabase = get_supabase()

    # Verify ownership
    existing_result = (
        supabase.table("reviews")
        .select("*")
        .eq("id", review_id)
        .eq("user_id", str(user.id))
        .execute()
    )
    if not existing_result.data:
        return jsonify({"error": "Review not found or not owned by user"}), 404
    existing = existing_result.data[0]

    update_data = {}

    rating = body.get("rating")
    if rating is not None:
        if not (1 <= float(rating) <= 5):
            return jsonify({"error": "Rating must be between 1 and 5"}), 400
        update_data["rating"] = float(rating)

    if "review_text" in body:
        update_data["review_text"] = sanitize_text(body.get("review_text", ""))

    if "category_id" in body:
        update_data["category_id"] = body.get("category_id") or None

    watched_fields, tz, problem = _read_watched(body)
    if problem:
        return problem

    try:
        update_data.update(_watched_columns(watched_fields, tz, existing))

        if "category_ids" in body:
            raw_cids = body.get("category_ids") or []
            if isinstance(raw_cids, list):
                update_data["category_ids"] = [str(c) for c in raw_cids if c]
                # Keep legacy category_id as the first element for backwards compat
                update_data["category_id"] = update_data["category_ids"][0] if update_data["category_ids"] else None

        if update_data:
            result = _write_review(
                lambda payload: (
                    supabase.table("reviews")
                    .update(payload)
                    .eq("id", review_id)
                    .eq("user_id", str(user.id))
                    .execute()
                ),
                update_data,
            )
            review = result.data[0] if result.data else existing
        else:
            review = existing
        cache.invalidate_user_stats(str(user.id))

        # Expand group_ids to individual member user_ids and merge with the
        # directly-selected friends into ONE recipient set — see the same
        # merge in create_review for why (a friend picked directly *and* in
        # a selected group must only get one notification, not two).
        raw_group_ids = body.get("group_ids") or []
        group_ids = [str(g) for g in raw_group_ids if g] if isinstance(raw_group_ids, list) else []
        allowed_group_ids = filter_owned_group_ids(supabase, str(user.id), group_ids)

        raw_friend_ids = body.get("friend_ids") or []
        friend_ids = [str(f) for f in raw_friend_ids if f] if isinstance(raw_friend_ids, list) else []
        allowed_friend_ids = filter_friend_ids(supabase, str(user.id), friend_ids)

        recipient_ids: set[str] = set(allowed_friend_ids)
        for gid in allowed_group_ids:
            members = supabase.table("group_members").select("user_id").eq("group_id", gid).execute()
            for m in members.data:
                recipient_ids.add(m["user_id"])
        send_recommendations(supabase, str(user.id), existing["movie_id"], recipient_ids)

        if allowed_group_ids:
            try:
                rec_rows = [{"review_id": review_id, "group_id": gid} for gid in allowed_group_ids]
                supabase.table("group_recommendations").upsert(rec_rows, on_conflict="review_id,group_id").execute()
            except Exception:
                pass

        return jsonify(review), 200
    except Exception as exc:
        return server_error("Failed to update review", exc, 500)


@reviews_bp.patch("/<review_id>/rewatch")
@require_auth
@limiter.limit("120 per hour")
def increment_rewatch(review_id: str):
    user = request.current_user
    supabase = get_supabase()
    try:
        result = (
            supabase.table("reviews")
            .select("rewatch_count")
            .eq("id", review_id)
            .eq("user_id", str(user.id))
            .execute()
        )
        if not result.data:
            return jsonify({"error": "Review not found"}), 404

        current = result.data[0].get("rewatch_count") or 0
        new_count = current + 1

        supabase.table("reviews").update({"rewatch_count": new_count}).eq("id", review_id).eq("user_id", str(user.id)).execute()
        cache.invalidate_user_stats(str(user.id))
        return jsonify({"rewatch_count": new_count}), 200
    except Exception as exc:
        return server_error("Failed to update rewatch count", exc, 500)


@reviews_bp.patch("/<review_id>/rewatch/decrement")
@require_auth
@limiter.limit("120 per hour")
def decrement_rewatch(review_id: str):
    user = request.current_user
    supabase = get_supabase()
    try:
        result = (
            supabase.table("reviews")
            .select("rewatch_count")
            .eq("id", review_id)
            .eq("user_id", str(user.id))
            .execute()
        )
        if not result.data:
            return jsonify({"error": "Review not found"}), 404

        current = result.data[0].get("rewatch_count") or 0
        new_count = max(0, current - 1)

        supabase.table("reviews").update({"rewatch_count": new_count}).eq("id", review_id).eq("user_id", str(user.id)).execute()
        cache.invalidate_user_stats(str(user.id))
        return jsonify({"rewatch_count": new_count}), 200
    except Exception as exc:
        return server_error("Failed to update rewatch count", exc, 500)


@reviews_bp.get("/bulk-friend-ratings")
@require_auth
@limiter.limit("60 per minute")
def bulk_friend_ratings():
    """Return avg friend rating (including self) for all of the user's reviewed movies."""
    user = request.current_user
    supabase = get_supabase()
    try:
        # Get the calling user's reviewed movie IDs
        my_reviews_result = (
            supabase.table("reviews")
            .select("movie_id, rating")
            .eq("user_id", str(user.id))
            .execute()
        )
        my_ratings = {r["movie_id"]: r["rating"] for r in my_reviews_result.data}
        if not my_ratings:
            return jsonify({})

        movie_ids = list(my_ratings.keys())

        # Get friend IDs
        friends_result = (
            supabase.table("friendships")
            .select("friend_id")
            .eq("user_id", str(user.id))
            .execute()
        )
        friend_ids = [r["friend_id"] for r in friends_result.data]

        friend_ratings: dict[int, list[float]] = {mid: [] for mid in movie_ids}
        if friend_ids:
            fr_result = (
                supabase.table("reviews")
                .select("movie_id, rating")
                .in_("movie_id", movie_ids)
                .in_("user_id", friend_ids)
                .execute()
            )
            for r in fr_result.data:
                mid = r["movie_id"]
                if mid in friend_ratings:
                    friend_ratings[mid].append(r["rating"])

        # Build result: avg of (my rating + friend ratings) per movie
        result = {}
        for mid, my_r in my_ratings.items():
            all_r = [my_r] + friend_ratings.get(mid, [])
            result[str(mid)] = round(sum(all_r) / len(all_r), 2)

        return jsonify(result)
    except Exception as exc:
        return server_error("Failed to fetch bulk ratings", exc, 500)


@reviews_bp.get("/me")
@require_auth
@limiter.limit("60 per minute")
def my_reviews():
    user = request.current_user
    page = request.args.get("page", 1, type=int)
    page_size = min(request.args.get("page_size", 20, type=int), 500)
    offset = (page - 1) * page_size

    supabase = get_supabase()
    try:
        result = (
            supabase.table("reviews")
            .select("*, movies(id, title, poster_path, release_date, vote_average, genre_ids)")
            .eq("user_id", str(user.id))
            .order("created_at", desc=True)
            .range(offset, offset + page_size - 1)
            .execute()
        )
        reviews = result.data
        # Enrich movies missing genre_ids or vote_average from TMDB (cached)
        movie_map: dict[int, dict] = {}
        for rev in reviews:
            m = rev.get("movies")
            if m and m["id"] not in movie_map:
                movie_map[m["id"]] = m
        enriched_movies = _enrich_movies(list(movie_map.values()), supabase)
        enriched_map = {m["id"]: m for m in enriched_movies if m}
        for rev in reviews:
            if rev.get("movies") and rev["movies"]["id"] in enriched_map:
                rev["movies"] = enriched_map[rev["movies"]["id"]]
        return jsonify({"reviews": reviews, "page": page, "page_size": page_size})
    except Exception as exc:
        return server_error("Failed to fetch reviews", exc, 500)


@reviews_bp.delete("/<review_id>")
@require_auth
def delete_review(review_id: str):
    user = request.current_user
    supabase = get_supabase()
    try:
        result = (
            supabase.table("reviews")
            .delete()
            .eq("id", review_id)
            .eq("user_id", str(user.id))
            .execute()
        )
        if not result.data:
            return jsonify({"error": "Review not found or not owned by user"}), 404
        cache.invalidate_user_stats(str(user.id))
        return jsonify({"deleted": True}), 200
    except Exception as exc:
        return server_error("Failed to delete review", exc, 500)


@reviews_bp.get("/movie/<int:movie_id>")
@require_auth
@limiter.limit("60 per minute")
def movie_reviews(movie_id: int):
    """Returns the current user's review + friends' reviews for a given movie."""
    user = request.current_user
    supabase = get_supabase()
    try:
        # User's own review for this movie
        my_result = (
            supabase.table("reviews")
            .select("*")
            .eq("user_id", str(user.id))
            .eq("movie_id", movie_id)
            .order("created_at", desc=True)
            .limit(1)
            .execute()
        )
        my_review = my_result.data[0] if my_result.data else None

        # Friend IDs
        friends_result = (
            supabase.table("friendships")
            .select("friend_id")
            .eq("user_id", str(user.id))
            .execute()
        )
        friend_ids = [r["friend_id"] for r in friends_result.data]

        friend_reviews = []
        avg_rating = None
        if friend_ids:
            fr_result = (
                supabase.table("reviews")
                .select("id, rating, review_text, created_at, user_id, rewatch_count, profiles(id, username)")
                .eq("movie_id", movie_id)
                .in_("user_id", friend_ids)
                .order("created_at", desc=True)
                .execute()
            )
            friend_reviews = fr_result.data

        # Include the user's own rating in the average (if they have a review)
        all_ratings = [r["rating"] for r in friend_reviews]
        if my_review:
            all_ratings.append(my_review["rating"])
        if all_ratings:
            avg_rating = round(sum(all_ratings) / len(all_ratings), 1)

        return jsonify({
            "my_review": my_review,
            "friend_reviews": friend_reviews,
            "avg_friend_rating": avg_rating,
        })
    except Exception as exc:
        return server_error("Failed to fetch movie reviews", exc, 500)
