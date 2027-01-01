"""When a film was watched, as opposed to when it was logged (created_at).

Members can give an exact day or a rough one ("about a year ago"), so a date
comes with how exact it is. The client turns what they tap or type into the
two (src/utils/watchedDate.ts); this module checks them and decides where the
film sits in a Wrapped.

A film belongs to the year it was watched, but only while that year is still
going: once it ends, nothing logged or changed later moves a film in or out.
"""
from __future__ import annotations

from datetime import date, timedelta

WATCHED_COLUMNS = ("watched_on", "watched_precision", "wrapped_on")

EXACT_ENOUGH = ("day", "week", "month", "year")
UNKNOWN = "unknown"  # ages ago, no idea when

# wrapped_on for a film that belongs in no Wrapped.
IN_NO_WRAPPED = date(1900, 1, 1)
EARLIEST = date(1900, 1, 1)


def parse(body: dict, today: date) -> dict | None:
    """The watched fields from a request body: {"watched_on": date | None,
    "watched_precision": str | None}, or None if it didn't mention them. Both
    null means "forget what I said". Raises ValueError with a message for the
    member if the date makes no sense."""
    if "watched_on" not in body and "watched_precision" not in body:
        return None
    raw, precision = body.get("watched_on"), body.get("watched_precision")
    if precision == UNKNOWN or (precision is None and raw is None):
        return {"watched_on": None, "watched_precision": precision}
    if precision not in EXACT_ENOUGH:
        raise ValueError("Unknown watch date precision")
    try:
        day = date.fromisoformat(raw)
    except (TypeError, ValueError):
        raise ValueError("Watch date must be a real date") from None
    if day < EARLIEST:
        raise ValueError("That watch date is too far back")
    # A day's grace, for a device clock that has reached midnight before ours.
    if day > today + timedelta(days=1):
        raise ValueError("A watch date can't be in the future")
    return {"watched_on": min(day, today), "watched_precision": precision}


def wrapped_on(watched: dict, *, logged_on: date, current: date | None, today: date) -> date | None:
    """The new reviews.wrapped_on once `watched` is saved. `current` is the
    value now. All dates are the member's local ones."""
    placed = current or logged_on
    if placed != IN_NO_WRAPPED and placed.year < today.year:
        return current  # counted in a year that is over
    day, precision = watched["watched_on"], watched["watched_precision"]
    if precision is None:
        return None if logged_on.year == today.year else IN_NO_WRAPPED
    if day is None or day.year != today.year:
        return IN_NO_WRAPPED
    # "Some time this year" says nothing about the month, so keep the logged one.
    return logged_on if precision == "year" and logged_on.year == today.year else day


def to_columns(watched: dict, *, logged_on: date, current: date | None, today: date) -> dict:
    """The three columns to write, as PostgREST wants them."""
    placed = wrapped_on(watched, logged_on=logged_on, current=current, today=today)
    return {
        "watched_on": watched["watched_on"].isoformat() if watched["watched_on"] else None,
        "watched_precision": watched["watched_precision"],
        "wrapped_on": placed.isoformat() if placed else None,
    }


def parse_day(value) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


def columns_missing(exc: Exception) -> bool:
    """True if the database rejected a query because sql/015 isn't applied."""
    message = str(exc)
    return any(col in message for col in WATCHED_COLUMNS)


def long_ago(review: dict, since: date) -> bool:
    """Watched before `since`, or at some forgotten time: logged recently, but
    not something the member has just seen."""
    if review.get("watched_precision") == UNKNOWN:
        return True
    day = parse_day(review.get("watched_on"))
    return day is not None and day < since
