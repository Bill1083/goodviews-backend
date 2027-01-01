"""Deleting an account, in the order the database allows.

A login (auth.users) can't be removed while its profile exists, and a profile
can't be removed while other rows point at it. The live database doesn't clear
either for us, so everything hanging off the profile goes first, then the
profile, then the login. Tables that hang off the login itself (sql/002, 003
and 005) do cascade and need nothing here.

A new table that points at profiles must be added to OWNED.
"""
import logging

logger = logging.getLogger(__name__)

# (table, column holding the member's id). Reviews come before the categories
# they're filed under, and group_members before the groups.
OWNED = (
    ("reviews", "user_id"),
    ("watchlist", "user_id"),
    ("favorite_actors", "user_id"),
    ("favorite_directors", "user_id"),
    ("categories", "user_id"),
    ("notifications", "user_id"),
    ("notifications", "sender_id"),
    ("friend_requests", "sender_id"),
    ("friend_requests", "receiver_id"),
    ("friendships", "user_id"),
    ("friendships", "friend_id"),
    ("group_members", "user_id"),
    ("friend_groups", "owner_id"),
)


def delete_account(supabase, profile: dict, delete_login) -> None:
    """Remove the member's data, profile and login. Raises if any step fails.

    Every step can be repeated, so after a failure the member can press the
    button again. That needs a profile, so if the login won't go the profile is
    put back: a login without one can sign in but not save anything.
    """
    user_id = profile["id"]

    groups = supabase.table("friend_groups").select("id").eq("owner_id", user_id).execute().data or []
    if groups:
        supabase.table("group_members").delete().in_("group_id", [g["id"] for g in groups]).execute()
    for table, column in OWNED:
        supabase.table(table).delete().eq(column, user_id).execute()
    supabase.table("profiles").delete().eq("id", user_id).execute()

    try:
        delete_login(user_id)
    except Exception:
        try:
            supabase.table("profiles").insert(profile).execute()
        except Exception:
            logger.exception("Could not put the profile back after a failed account deletion")
        raise
