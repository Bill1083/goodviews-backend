from flask import Blueprint, jsonify, request

from app import limiter
from app.utils.auth import require_auth
from app.services import cache, watched
from app.services.supabase_client import get_supabase
from app.utils.errors import server_error

friends_bp = Blueprint("friends", __name__)


@friends_bp.get("/search")
@require_auth
@limiter.limit("60 per minute")
def search_users():
    user = request.current_user
    q = request.args.get("q", "").strip()
    if len(q) < 2:
        return jsonify([])

    supabase = get_supabase()
    try:
        result = (
            supabase.table("profiles")
            .select("id, username, avatar_url, avatar_color, avatar_focal_y, avatar_zoom")
            .ilike("username", f"%{q}%")
            .neq("id", str(user.id))
            .limit(10)
            .execute()
        )
        friends_result = (
            supabase.table("friendships")
            .select("friend_id")
            .eq("user_id", str(user.id))
            .execute()
        )
        friend_ids = {r["friend_id"] for r in friends_result.data}

        # Check for outgoing pending requests sent by the current user
        pending_result = (
            supabase.table("friend_requests")
            .select("receiver_id")
            .eq("sender_id", str(user.id))
            .execute()
        )
        pending_ids = {r["receiver_id"] for r in pending_result.data}

        results = [
            {
                "id": p["id"],
                "username": p["username"],
                "avatar_url": p.get("avatar_url"),
                "avatar_color": p.get("avatar_color"),
                "avatar_focal_y": p.get("avatar_focal_y"),
                "avatar_zoom": p.get("avatar_zoom"),
                "is_friend": p["id"] in friend_ids,
                "has_pending_request": p["id"] in pending_ids,
            }
            for p in result.data
        ]
        return jsonify(results)
    except Exception as exc:
        return server_error("Search failed", exc, 500)


@friends_bp.get("/")
@require_auth
@limiter.limit("60 per minute")
def list_friends():
    user = request.current_user
    supabase = get_supabase()
    try:
        result = (
            supabase.table("friendships")
            .select("friend_id, profiles!friendships_friend_id_fkey(id, username, avatar_url, avatar_color, avatar_focal_y, avatar_zoom)")
            .eq("user_id", str(user.id))
            .order("created_at")
            .execute()
        )
        friends = [
            {
                "id": r["profiles"]["id"],
                "username": r["profiles"]["username"],
                "avatar_url": r["profiles"].get("avatar_url"),
                "avatar_color": r["profiles"].get("avatar_color"),
                "avatar_focal_y": r["profiles"].get("avatar_focal_y"),
                "avatar_zoom": r["profiles"].get("avatar_zoom"),
            }
            for r in result.data
            if r.get("profiles")
        ]
        return jsonify(friends)
    except Exception as exc:
        return server_error("Failed to fetch friends", exc, 500)


@friends_bp.get("/recent-activity")
@require_auth
@limiter.limit("60 per minute")
def friends_recent_activity():
    """Return friends' reviews from the last 7 days, grouped by friend.
    Friends who have hide_recent_movies=true are excluded.
    """
    user = request.current_user
    supabase = get_supabase()
    from datetime import datetime, timedelta, timezone
    since = datetime.now(timezone.utc) - timedelta(days=7)

    try:
        # Get friend IDs (exclude those who have hidden their recent activity)
        friends_result = (
            supabase.table("friendships")
            .select("friend_id, profiles!friendships_friend_id_fkey(id, username, hide_recent_movies)")
            .eq("user_id", str(user.id))
            .execute()
        )
        visible_friends = [
            {"id": r["profiles"]["id"], "username": r["profiles"]["username"]}
            for r in friends_result.data
            if r.get("profiles") and not r["profiles"].get("hide_recent_movies", False)
        ]

        if not visible_friends:
            return jsonify([])

        friend_ids = [f["id"] for f in visible_friends]
        friend_map = {f["id"]: f["username"] for f in visible_friends}

        # Get reviews in the last 7 days for these friends — excluding
        # onboarding "quick ratings" (a burst of several reviews created in
        # a couple of minutes isn't genuine "just watched this" activity).
        def recent_reviews(extra: str):
            return (
                supabase.table("reviews")
                .select(f"id, user_id, movie_id, rating, review_text, rewatch_count, created_at{extra}, movies(id, title, poster_path, release_date)")
                .in_("user_id", friend_ids)
                .gte("created_at", since.isoformat())
                .eq("is_onboarding", False)
                .order("created_at", desc=True)
                .execute()
            )

        try:
            reviews_result = recent_reviews(", watched_on, watched_precision")
        except Exception as exc:
            if not watched.columns_missing(exc):
                raise
            reviews_result = recent_reviews("")  # sql/015 not applied yet

        # Group by friend, deduping each friend's list by movie — a stray
        # second review row for the same (friend, movie) (e.g. from a
        # double-submit; see create_review's own guard against that) would
        # otherwise render as two identical tiles. Results are already
        # ordered by created_at desc, so keeping the first occurrence per
        # movie keeps the most recent one.
        by_friend: dict = {}
        for r in reviews_result.data:
            # Catching up on a film seen years ago isn't recent activity either.
            if watched.long_ago(r, since.date()):
                continue
            r.pop("watched_on", None)
            r.pop("watched_precision", None)
            uid = r["user_id"]
            if uid not in by_friend:
                by_friend[uid] = {
                    "friend_id": uid,
                    "username": friend_map.get(uid, "Unknown"),
                    "reviews": [],
                    "_seen_movie_ids": set(),
                }
            bucket = by_friend[uid]
            movie_id = r["movie_id"]
            if movie_id in bucket["_seen_movie_ids"]:
                continue
            bucket["_seen_movie_ids"].add(movie_id)
            bucket["reviews"].append(r)

        for bucket in by_friend.values():
            del bucket["_seen_movie_ids"]

        # Return only friends who have at least one review
        result = [v for v in by_friend.values() if v["reviews"]]
        return jsonify(result)
    except Exception as exc:
        return server_error("Failed to fetch friend activity", exc, 500)


@friends_bp.post("/")
@require_auth
@limiter.limit("20 per hour")
def send_friend_request():
    """Send a friend request. If the target has already sent one to us, auto-accept."""
    user = request.current_user
    body = request.get_json(silent=True) or {}
    friend_id = body.get("friend_id", "").strip()
    if not friend_id or friend_id == str(user.id):
        return jsonify({"error": "Invalid friend_id"}), 400

    supabase = get_supabase()
    target = supabase.table("profiles").select("id").eq("id", friend_id).execute()
    if not target.data:
        return jsonify({"error": "User not found"}), 404

    # Already friends?
    existing = (
        supabase.table("friendships")
        .select("id")
        .eq("user_id", str(user.id))
        .eq("friend_id", friend_id)
        .execute()
    )
    if existing.data:
        return jsonify({"message": "Already friends"}), 200

    # Already sent a request?
    already_sent = (
        supabase.table("friend_requests")
        .select("id")
        .eq("sender_id", str(user.id))
        .eq("receiver_id", friend_id)
        .execute()
    )
    if already_sent.data:
        return jsonify({"message": "Request already sent"}), 200

    # Reverse request exists? Auto-accept — create friendship and clean up.
    reverse = (
        supabase.table("friend_requests")
        .select("id")
        .eq("sender_id", friend_id)
        .eq("receiver_id", str(user.id))
        .execute()
    )
    if reverse.data:
        try:
            supabase.table("friendships").insert([
                {"user_id": str(user.id), "friend_id": friend_id},
                {"user_id": friend_id, "friend_id": str(user.id)},
            ]).execute()
            supabase.table("friend_requests").delete() \
                .eq("sender_id", friend_id).eq("receiver_id", str(user.id)).execute()
            # Friend-compatibility stats change for both people.
            cache.invalidate_user_stats(str(user.id))
            cache.invalidate_user_stats(friend_id)
            return jsonify({"message": "Friend added"}), 201
        except Exception as exc:
            return server_error("Failed to add friend", exc, 500)

    # Create the request
    try:
        supabase.table("friend_requests").insert([
            {"sender_id": str(user.id), "receiver_id": friend_id},
        ]).execute()
        return jsonify({"message": "Friend request sent"}), 201
    except Exception as exc:
        return server_error("Failed to send request", exc, 500)


@friends_bp.get("/requests")
@require_auth
@limiter.limit("60 per minute")
def get_friend_requests():
    """Return pending incoming friend requests for the current user."""
    user = request.current_user
    supabase = get_supabase()
    try:
        result = (
            supabase.table("friend_requests")
            .select("id, sender_id, created_at, profiles!friend_requests_sender_id_fkey(id, username, avatar_url, avatar_color, avatar_focal_y, avatar_zoom)")
            .eq("receiver_id", str(user.id))
            .order("created_at")
            .execute()
        )
        requests_data = [
            {
                "id": r["id"],
                "sender_id": r["sender_id"],
                "sender_username": r["profiles"]["username"] if r.get("profiles") else r["sender_id"],
                "sender_avatar_url": r["profiles"].get("avatar_url") if r.get("profiles") else None,
                "sender_avatar_color": r["profiles"].get("avatar_color") if r.get("profiles") else None,
                "sender_avatar_focal_y": r["profiles"].get("avatar_focal_y") if r.get("profiles") else None,
                "sender_avatar_zoom": r["profiles"].get("avatar_zoom") if r.get("profiles") else None,
                "created_at": r["created_at"],
            }
            for r in result.data
        ]
        return jsonify(requests_data)
    except Exception as exc:
        return server_error("Failed to fetch requests", exc, 500)


@friends_bp.post("/requests/<request_id>/accept")
@require_auth
@limiter.limit("30 per hour")
def accept_friend_request(request_id):
    user = request.current_user
    supabase = get_supabase()

    req = (
        supabase.table("friend_requests")
        .select("id, sender_id, receiver_id")
        .eq("id", request_id)
        .eq("receiver_id", str(user.id))
        .execute()
    )
    if not req.data:
        return jsonify({"error": "Request not found"}), 404

    sender_id = req.data[0]["sender_id"]
    try:
        supabase.table("friendships").insert([
            {"user_id": str(user.id), "friend_id": sender_id},
            {"user_id": sender_id, "friend_id": str(user.id)},
        ]).execute()
        supabase.table("friend_requests").delete().eq("id", request_id).execute()
        cache.invalidate_user_stats(str(user.id))
        cache.invalidate_user_stats(sender_id)
        return jsonify({"message": "Friend request accepted"}), 200
    except Exception as exc:
        return server_error("Failed to accept request", exc, 500)


@friends_bp.delete("/requests/<request_id>")
@require_auth
@limiter.limit("30 per hour")
def deny_friend_request(request_id):
    user = request.current_user
    supabase = get_supabase()

    req = (
        supabase.table("friend_requests")
        .select("id")
        .eq("id", request_id)
        .eq("receiver_id", str(user.id))
        .execute()
    )
    if not req.data:
        return jsonify({"error": "Request not found"}), 404

    try:
        supabase.table("friend_requests").delete().eq("id", request_id).execute()
        return jsonify({"message": "Friend request denied"}), 200
    except Exception as exc:
        return server_error("Failed to deny request", exc, 500)


@friends_bp.delete("/<friend_id>")
@require_auth
@limiter.limit("20 per hour")
def remove_friend(friend_id):
    user = request.current_user
    supabase = get_supabase()
    try:
        supabase.table("friendships").delete() \
            .eq("user_id", str(user.id)).eq("friend_id", friend_id).execute()
        supabase.table("friendships").delete() \
            .eq("user_id", friend_id).eq("friend_id", str(user.id)).execute()
        cache.invalidate_user_stats(str(user.id))
        cache.invalidate_user_stats(friend_id)
        return jsonify({"message": "Friend removed"}), 200
    except Exception as exc:
        return server_error("Failed to remove friend", exc, 500)
