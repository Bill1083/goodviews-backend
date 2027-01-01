from flask import Blueprint, jsonify, request

from app import limiter
from app.utils.auth import require_auth
from app.services.supabase_client import get_supabase
from app.utils.errors import server_error

notifications_bp = Blueprint("notifications", __name__)


def _one_per_film(notifs: list[dict]) -> list[dict]:
    """Each film once per sender, in the order given (newest first). Copies
    exist from before sending skipped them, and two simultaneous requests can
    still make one. Seen counts as seen whichever copy was opened."""
    kept: dict[tuple, dict] = {}
    for n in notifs:
        first = kept.setdefault((n.get("sender_id"), n.get("movie_id")), n)
        if n.get("is_read"):
            first["is_read"] = True
    return list(kept.values())


def _update_with_copies(supabase, user_id: str, notif_id: str, changes: dict) -> bool:
    """Apply `changes` to a recommendation and any copies of it (same film,
    same sender), so a hidden copy doesn't reappear once this one is dealt
    with. False if it isn't one of the user's."""
    found = (
        supabase.table("notifications")
        .select("sender_id, movie_id")
        .eq("id", notif_id)
        .eq("user_id", user_id)
        .limit(1)
        .execute()
    )
    if not found.data:
        return False
    row = found.data[0]
    query = supabase.table("notifications").update(changes).eq("user_id", user_id)
    if row.get("sender_id") and row.get("movie_id"):
        query = query.eq("sender_id", row["sender_id"]).eq("movie_id", row["movie_id"])
    else:
        query = query.eq("id", notif_id)
    query.execute()
    return True


@notifications_bp.get("/recommendations")
@require_auth
@limiter.limit("60 per minute")
def get_recommendations():
    """Return all non-dismissed movie recommendations for the current user."""
    user = request.current_user
    supabase = get_supabase()
    try:
        result = (
            supabase.table("notifications")
            .select(
                "id, movie_id, is_read, dismissed, created_at, sender_id,"
                "movies(id, title, poster_path, release_date)"
            )
            .eq("user_id", str(user.id))
            .eq("dismissed", False)
            .order("created_at", desc=True)
            .execute()
        )

        notifs = _one_per_film(result.data)

        # Resolve sender usernames and fetch their review for each movie
        sender_ids = list({n["sender_id"] for n in notifs if n.get("sender_id")})
        sender_map: dict = {}
        if sender_ids:
            prof_result = (
                supabase.table("profiles")
                .select("id, username")
                .in_("id", sender_ids)
                .execute()
            )
            sender_map = {p["id"]: p for p in prof_result.data}

        for notif in notifs:
            sid = notif.get("sender_id")
            notif["sender"] = sender_map.get(sid) if sid else None

            # Fetch sender's review for this movie
            if sid and notif.get("movie_id"):
                rev_result = (
                    supabase.table("reviews")
                    .select("id, rating, review_text, created_at")
                    .eq("user_id", sid)
                    .eq("movie_id", notif["movie_id"])
                    .limit(1)
                    .execute()
                )
                notif["sender_review"] = rev_result.data[0] if rev_result.data else None
            else:
                notif["sender_review"] = None

        return jsonify(notifs)
    except Exception as exc:
        return server_error("Failed to fetch recommendations", exc, 500)


@notifications_bp.patch("/<notif_id>/read")
@require_auth
@limiter.limit("120 per minute")
def mark_read(notif_id: str):
    """Mark a recommendation notification as read."""
    user = request.current_user
    supabase = get_supabase()
    try:
        if not _update_with_copies(supabase, str(user.id), notif_id, {"is_read": True}):
            return jsonify({"error": "Notification not found"}), 404
        return jsonify({"updated": True}), 200
    except Exception as exc:
        return server_error("Failed to mark read", exc, 500)


@notifications_bp.patch("/<notif_id>/dismiss")
@require_auth
@limiter.limit("60 per minute")
def dismiss(notif_id: str):
    """Dismiss (and mark read) a recommendation notification."""
    user = request.current_user
    supabase = get_supabase()
    try:
        if not _update_with_copies(supabase, str(user.id), notif_id, {"dismissed": True, "is_read": True}):
            return jsonify({"error": "Notification not found"}), 404
        return jsonify({"dismissed": True}), 200
    except Exception as exc:
        return server_error("Failed to dismiss notification", exc, 500)
