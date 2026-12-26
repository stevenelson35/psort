"""Priority queue for reviewing photos that are most useful for current-date views."""

import calendar
import sqlite3
from datetime import date, datetime


def _date(year: int, month: int, day: int) -> date:
    if month == 2 and day == 29:
        day = 29 if calendar.isleap(year) else 28
    return date(year, month, day)


def annual_offset(day: str, today: date) -> tuple[int, bool]:
    """Distance from this month/day to today, preferring today and upcoming days over the past."""
    target = date.fromisoformat(day)
    candidates = []
    for year in (today.year - 1, today.year, today.year + 1):
        current = _date(year, target.month, target.day)
        candidates.append((abs((current - today).days), (current - today).days < 0))
    return min(candidates)


def queue(conn: sqlite3.Connection, folders: list[dict], today: date | None = None,
          limit: int | None = None) -> list[dict]:
    """Unreviewed folders ordered for an 'on this day' web view."""
    today = today or date.today()
    pending: dict[str, list[sqlite3.Row]] = {}
    for row in conn.execute(
        """SELECT s.kind, s.confidence, p.library_path FROM photo_suggestions s
           JOIN photos p ON p.sha256 = s.sha256 WHERE s.status = 'pending'"""
    ):
        key = row["library_path"].split("/")
        folder = "/".join(key[:2])
        pending.setdefault(folder, []).append(row)
    previews = {}
    for row in conn.execute(
        """SELECT sha256, name, library_path, score FROM photos
           WHERE is_best = 1 AND library_path IS NOT NULL ORDER BY score DESC"""
    ):
        key = "/".join(row["library_path"].split("/")[:2])
        previews.setdefault(key, row)

    result = []
    for folder in folders:
        if not folder["day"] or folder["reviewed"]:
            continue
        distance, past = annual_offset(folder["day"], today)
        suggestions = pending.get(folder["key"], [])
        confidence = sum(r["confidence"] for r in suggestions)
        priority = 1000 / (distance + 1) + confidence * 20 + folder["close_calls"] * 8
        priority += 15 if folder["status"] == "moments updated" else 10
        preview = previews.get(folder["key"])
        reason = []
        if distance == 0:
            reason.append("today's calendar date")
        elif not past:
            reason.append(f"in {distance} day{'s' if distance != 1 else ''}")
        else:
            reason.append(f"{distance} days from today")
        if suggestions:
            reason.append(f"{len(suggestions)} suggestion{'s' if len(suggestions) != 1 else ''}")
        if folder["close_calls"]:
            reason.append(f"{folder['close_calls']} close call{'s' if folder['close_calls'] != 1 else ''}")
        result.append({
            **folder,
            "annual_distance": distance,
            "upcoming": not past,
            "priority": priority,
            "reason": ", ".join(reason),
            "suggestions": len(suggestions),
            "preview_sha": preview["sha256"] if preview else None,
            "preview_name": preview["name"] if preview else None,
        })
    result.sort(key=lambda item: (-item["priority"], item["key"]))
    return result if limit is None else result[:limit]


def next_after(conn: sqlite3.Connection, folders: list[dict], key: str,
               today: date | None = None) -> dict | None:
    current_day = next((item["day"] for item in folders if item["key"] == key), None)
    for item in queue(conn, folders, today):
        if item["key"] != key and item["day"] != current_day:
            return item
    return None


def reference_date(value: str | None) -> date:
    if not value:
        return date.today()
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return date.today()
