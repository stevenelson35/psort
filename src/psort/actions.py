"""Review decisions, shared by the review UI and the CLI. Each one updates the database and then
rearranges the library to match."""

import sqlite3
import hashlib
from datetime import date, datetime, time

from . import daystatus, highlights, ranking, suggestions, trash
from .config import Config
from .library import assign_names, curate, day_of, write_manifest
from .moments import cluster, regroup, score


class ActionError(Exception):
    pass


# The review UI sets this to write manifest.json in the background a few seconds after the last
# change (it's ~10 MB on OneDrive); the CLI leaves it unset and writes right away.
manifest_later = None


def _manifest(cfg: Config, conn: sqlite3.Connection) -> None:
    if manifest_later:
        manifest_later()
    else:
        write_manifest(cfg, conn)


def refresh(cfg: Config, conn: sqlite3.Connection, recluster: bool = False, moments: set[str] | None = None) -> None:
    """Re-derive moments/best picks and move just the library files that need to move. Files that
    stay put aren't re-checked on disk (that's `psort run`'s job), so a click takes a moment,
    not minutes. `moments` limits the work to the moments a click changed: re-scoring and
    re-curating all ~100,000 photos took ~3 s per click. `recluster` always does everything."""
    if recluster:
        cluster(cfg, conn)
        moments = None
    score(cfg, conn, moments)
    curate(cfg, conn, log=lambda _: None, check_files=False, moments=moments)
    shas = None
    if moments is not None:
        marks = ",".join("?" * len(moments)) or "NULL"
        shas = {r[0] for r in conn.execute(f"SELECT sha256 FROM photos WHERE moment_id IN ({marks})", sorted(moments))}
    highlights.sync(cfg, conn, shas=shas)  # highlight copies follow their originals
    _manifest(cfg, conn)


def _photo(conn: sqlite3.Connection, sha: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM photos WHERE sha256 = ?", (sha,)).fetchone()
    if row is None:
        raise ActionError(f"No photo {sha[:12]}…")
    return row


def _reviewed_days_of_moments(conn: sqlite3.Connection, moment_ids: set[str]) -> list[str]:
    """Currently-reviewed days holding these moments, to re-mark after an edit you made there."""
    if not moment_ids:
        return []
    marks = ",".join("?" * len(moment_ids))
    days = {day_of(r["library_path"]) for r in conn.execute(
        f"SELECT library_path FROM photos WHERE library_path IS NOT NULL AND moment_id IN ({marks})",
        tuple(moment_ids))}
    return daystatus.keep_reviewed(conn, {d for d in days if d})


def _remark(conn: sqlite3.Connection, days: list[str]) -> None:
    for day in days:
        daystatus.mark(conn, day)


def pick_best(cfg: Config, conn: sqlite3.Connection, sha: str) -> None:
    """Your choice of best shot for its moment. It sticks through every later run."""
    photo = _photo(conn, sha)
    conn.execute("UPDATE photos SET user_best = (sha256 = ?) WHERE moment_id = ?", (sha, photo["moment_id"]))
    conn.commit()
    refresh(cfg, conn, moments={photo["moment_id"]})


def clear_pick(cfg: Config, conn: sqlite3.Connection, moment_id: str) -> None:
    """Go back to the automatic best pick."""
    conn.execute("UPDATE photos SET user_best = 0 WHERE moment_id = ?", (moment_id,))
    conn.commit()
    refresh(cfg, conn, moments={moment_id})


def combine_moments(cfg: Config, conn: sqlite3.Connection, photo_shas: list[str]) -> int:
    """Combine the moments represented by selected day-page best shots; return moments combined."""
    shas = sorted(set(photo_shas))
    if len(shas) < 2:
        raise ActionError("Select best shots from at least two moments to combine them.")
    marks = ",".join("?" * len(shas))
    selected = conn.execute(
        f"SELECT sha256, moment_id, is_best FROM photos WHERE sha256 IN ({marks})", shas
    ).fetchall()
    if len(selected) != len(shas) or any(not r["is_best"] for r in selected):
        raise ActionError("Select best-shot cards from the day page.")
    moment_ids = {r["moment_id"] for r in selected}
    if len(moment_ids) < 2:
        raise ActionError("Select best shots from at least two different moments.")
    moment_marks = ",".join("?" * len(moment_ids))
    members = conn.execute(
        f"SELECT sha256, moment_id, taken_at FROM photos WHERE moment_id IN ({moment_marks})", tuple(moment_ids)
    ).fetchall()
    target = min(members, key=lambda r: (r["taken_at"], r["sha256"]))["moment_id"]
    keep = _reviewed_days_of_moments(conn, moment_ids)
    conn.executemany(
        "INSERT OR REPLACE INTO moment_overrides (sha256, moment_id) VALUES (?, ?)",
        [(r["sha256"], target) for r in members],
    )
    if conn.execute(f"SELECT 1 FROM library_pins WHERE moment_id IN ({moment_marks})", tuple(moment_ids)).fetchone():
        conn.execute("INSERT OR IGNORE INTO library_pins (moment_id) VALUES (?)", (target,))
    conn.execute(f"UPDATE photos SET user_best = 0 WHERE moment_id IN ({moment_marks})", tuple(moment_ids))
    conn.commit()
    # Just these photos change moment; re-clustering the whole library took ~4 s.
    refresh(cfg, conn, moments=regroup(cfg, conn, {r["sha256"]: target for r in members}))
    _remark(conn, keep)
    return len(moment_ids)


def moments_snapshot(conn: sqlite3.Connection, photo_shas: list[str]) -> dict:
    """What combining the moments of these photos would change, so it can be undone exactly: each
    member's moment, manual override and explicit pick, and which of the moments were pinned."""
    shas = sorted(set(photo_shas))
    marks = ",".join("?" * len(shas)) or "NULL"
    moment_ids = sorted({r[0] for r in conn.execute(f"SELECT moment_id FROM photos WHERE sha256 IN ({marks})", shas)})
    moment_marks = ",".join("?" * len(moment_ids)) or "NULL"
    members = conn.execute(
        f"""SELECT p.sha256, p.moment_id, p.user_best, o.moment_id AS override FROM photos p
            LEFT JOIN moment_overrides o ON o.sha256 = p.sha256 WHERE p.moment_id IN ({moment_marks})""",
        moment_ids,
    ).fetchall()
    pins = [r[0] for r in conn.execute(f"SELECT moment_id FROM library_pins WHERE moment_id IN ({moment_marks})",
                                       moment_ids)]
    return {"members": [dict(r) for r in members], "pins": pins}


def restore_moments(cfg: Config, conn: sqlite3.Connection, snapshot: dict) -> int:
    """Undo a combine: put every member back in its old moment, with its old override and pick, and
    the old moments' pins. Returns how many moments there are again."""
    members = snapshot.get("members") or []
    if not members:
        raise ActionError("Nothing to undo.")
    shas = [m["sha256"] for m in members]
    marks = ",".join("?" * len(shas))
    now = {r["sha256"]: r["moment_id"] for r in conn.execute(
        f"SELECT sha256, moment_id FROM photos WHERE sha256 IN ({marks})", shas)}
    if len(now) != len(shas):
        raise ActionError("Can't undo: some of those photos have been deleted since.")
    touched = set(now.values()) | {m["moment_id"] for m in members}
    keep = _reviewed_days_of_moments(conn, set(now.values()))
    for m in members:
        if m["override"] is None:
            conn.execute("DELETE FROM moment_overrides WHERE sha256 = ?", (m["sha256"],))
        else:
            conn.execute("INSERT OR REPLACE INTO moment_overrides (sha256, moment_id) VALUES (?, ?)",
                         (m["sha256"], m["override"]))
        conn.execute("UPDATE photos SET user_best = ? WHERE sha256 = ?", (int(bool(m["user_best"])), m["sha256"]))
    touched_marks = ",".join("?" * len(touched))
    conn.execute(f"DELETE FROM library_pins WHERE moment_id IN ({touched_marks})", sorted(touched))
    conn.executemany("INSERT OR IGNORE INTO library_pins (moment_id) VALUES (?)", [(m,) for m in snapshot.get("pins", [])])
    conn.commit()
    refresh(cfg, conn, moments=regroup(cfg, conn, {m["sha256"]: m["moment_id"] for m in members}))
    _remark(conn, keep)
    return len({m["moment_id"] for m in members})


def split_moment(cfg: Config, conn: sqlite3.Connection, moment_id: str, photo_shas: list[str]) -> int:
    """Move selected photos into their own persistent moment; return photos moved."""
    shas = sorted(set(photo_shas))
    if not shas:
        raise ActionError("Select at least one photo to move into a new moment.")
    members = conn.execute(
        "SELECT sha256, taken_at FROM photos WHERE moment_id = ? ORDER BY taken_at, sha256", (moment_id,)
    ).fetchall()
    if not members:
        raise ActionError("That moment no longer exists.")
    member_shas = {r["sha256"] for r in members}
    if not set(shas) <= member_shas:
        raise ActionError("Select photos from this moment only.")
    if len(shas) == len(members):
        raise ActionError("Leave at least one photo in the current moment.")

    remaining = member_shas - set(shas)
    seed = ":".join(shas)
    split_id = hashlib.sha256(f"psort-split:{moment_id}:{seed}".encode()).hexdigest()
    occupied = {r[0] for r in conn.execute("SELECT DISTINCT moment_id FROM photos")}
    counter = 1
    while split_id in occupied:
        split_id = hashlib.sha256(f"psort-split:{moment_id}:{seed}:{counter}".encode()).hexdigest()
        counter += 1
    keep = _reviewed_days_of_moments(conn, {moment_id})
    conn.executemany(
        "INSERT OR REPLACE INTO moment_overrides (sha256, moment_id) VALUES (?, ?)",
        [(sha, moment_id) for sha in remaining] + [(sha, split_id) for sha in shas],
    )
    conn.commit()
    refresh(cfg, conn, moments=regroup(cfg, conn, {sha: split_id for sha in shas} | {sha: moment_id for sha in remaining}))
    _remark(conn, keep)
    return len(shas)


def set_date(cfg: Config, conn: sqlite3.Connection, sha: str, when: datetime) -> None:
    """Correct a photo's capture time. Its library name follows the new date unless it's in the
    post tray (so a name you may be about to publish doesn't change underneath you)."""
    _photo(conn, sha)
    in_tray = conn.execute("SELECT 1 FROM tray WHERE sha256 = ?", (sha,)).fetchone()
    conn.execute(
        "UPDATE photos SET taken_at = ?, date_source = 'user', user_best = 0" + ("" if in_tray else ", name = NULL")
        + " WHERE sha256 = ?",
        (when.replace(microsecond=0).isoformat(), sha),
    )
    conn.commit()
    assign_names(conn)
    refresh(cfg, conn, recluster=True)


def set_day(cfg: Config, conn: sqlite3.Connection, shas: list[str], day: date) -> int:
    """Give several photos the same day (time unknown), e.g. a batch of PhotoPass downloads.
    They leave the Undated list and go to that day's folder, but aren't grouped into bursts."""
    if not shas:
        raise ActionError("Tick at least one photo.")
    for sha in shas:
        _photo(conn, sha)
    noon = datetime.combine(day, time(12, 0)).isoformat()
    for sha in shas:
        in_tray = conn.execute("SELECT 1 FROM tray WHERE sha256 = ?", (sha,)).fetchone()
        conn.execute(
            "UPDATE photos SET taken_at = ?, date_source = 'user-day', user_best = 0"
            + ("" if in_tray else ", name = NULL") + " WHERE sha256 = ?",
            (noon, sha),
        )
    conn.commit()
    assign_names(conn)
    refresh(cfg, conn, recluster=True)
    return len(shas)


def set_tags(cfg: Config, conn: sqlite3.Connection, sha: str, text: str) -> list[str]:
    """Replace a photo's tags with a comma-separated list."""
    _photo(conn, sha)
    tags = sorted({t.strip().lower() for t in text.split(",") if t.strip()})
    conn.execute("DELETE FROM tags WHERE sha256 = ?", (sha,))
    conn.executemany("INSERT INTO tags (sha256, tag) VALUES (?, ?)", [(sha, t) for t in tags])
    conn.commit()
    highlights.sync(cfg, conn, shas={sha})  # tags show as Windows Tags on highlight copies
    _manifest(cfg, conn)
    return tags


# Offered on the Tags page until you've made your own list.
SUGGESTED_TAGS = ["christmas card", "school day", "school year", "professional", "ballet", "nutcracker",
                  "disney", "dogs", "cats"]


def clean_tag(text: str) -> str:
    """A tag as stored: lowercase, single spaces, at most 40 characters, no commas (they separate tags)."""
    tag = " ".join(text.lower().split())
    if not tag:
        raise ActionError("Type a tag first.")
    if "," in tag or len(tag) > 40:
        raise ActionError("A tag is one short name (up to 40 characters, no commas).")
    return tag


def tag_moments(cfg: Config, conn: sqlite3.Connection, moment_ids: list[str], text: str, add: bool = True) -> int:
    """Add (or remove) a tag on every photo of these moments, alternates and duplicates included, so the moment
    is found by it whichever shot ends up best. Returns how many moments."""
    tag = clean_tag(text)
    ids = sorted(set(moment_ids))
    if not ids:
        raise ActionError("Tick the moments to tag first.")
    marks = ",".join("?" * len(ids))
    shas = [r[0] for r in conn.execute(f"SELECT sha256 FROM photos WHERE moment_id IN ({marks})", ids)]
    if not shas:
        raise ActionError("Those moments no longer exist.")
    if add:
        conn.executemany("INSERT OR IGNORE INTO tags (sha256, tag) VALUES (?, ?)", [(s, tag) for s in shas])
    else:
        conn.execute(f"DELETE FROM tags WHERE tag = ? AND sha256 IN ({','.join('?' * len(shas))})", [tag, *shas])
    conn.commit()
    highlights.sync(cfg, conn, shas=set(shas))  # tags show as Windows Tags on highlight copies
    _manifest(cfg, conn)
    return len({r[0] for r in conn.execute(f"SELECT DISTINCT moment_id FROM photos WHERE moment_id IN ({marks})", ids)})


def tag_choices(conn: sqlite3.Connection) -> list[str]:
    """Your fixed set of tags, in the order you added them."""
    return [r[0] for r in conn.execute("SELECT tag FROM tag_list ORDER BY position, tag")]


def add_tag_choice(conn: sqlite3.Connection, text: str) -> str:
    tag = clean_tag(text)
    position = conn.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM tag_list").fetchone()[0]
    conn.execute("INSERT OR IGNORE INTO tag_list (tag, position) VALUES (?, ?)", (tag, position))
    conn.commit()
    return tag


def remove_tag_choice(conn: sqlite3.Connection, text: str) -> None:
    """Take a tag off the chips (photos keep it; the Tags page still lists it)."""
    conn.execute("DELETE FROM tag_list WHERE tag = ?", (clean_tag(text),))
    conn.commit()


def toggle_tray(conn: sqlite3.Connection, sha: str) -> bool:
    """Add to / remove from the post tray. Returns True if it's now in the tray."""
    _photo(conn, sha)
    if conn.execute("DELETE FROM tray WHERE sha256 = ?", (sha,)).rowcount:
        conn.commit()
        return False
    conn.execute("INSERT INTO tray (sha256, position) VALUES (?, (SELECT COALESCE(MAX(position), 0) + 1 FROM tray))",
                 (sha,))
    conn.commit()
    return True


def move_in_tray(conn: sqlite3.Connection, sha: str, step: int) -> None:
    """Move a photo up (-1) or down (+1) in the post."""
    order = [r["sha256"] for r in conn.execute("SELECT t.sha256 FROM tray t JOIN photos p ON p.sha256 = t.sha256 "
                                               "ORDER BY t.position, p.taken_at, p.name")]
    if sha not in order:
        raise ActionError("That photo isn't in the post tray.")
    i = order.index(sha)
    j = max(0, min(len(order) - 1, i + step))
    order.insert(j, order.pop(i))
    conn.executemany("UPDATE tray SET position = ? WHERE sha256 = ?", [(n, s) for n, s in enumerate(order)])
    conn.commit()


def toggle_reviewed(conn: sqlite3.Connection, day: str) -> bool:
    """Mark a day reviewed as it is now, or un-mark it if it's currently reviewed. A day flagged
    'pics added' or 'moments updated' is re-marked (not un-marked). Returns True if now reviewed."""
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError as e:
        raise ActionError(f"Not a day: {day!r}") from e
    if daystatus.status(conn, day) == daystatus.REVIEWED:
        conn.execute("DELETE FROM reviewed WHERE day = ?", (day,))
        conn.commit()
        return False
    daystatus.mark(conn, day)
    return True


def set_pin(conn: sqlite3.Connection, moment_id: str, pinned: bool) -> None:
    """Show (or stop showing) a moment's best shot beside its day on the Library page."""
    if not conn.execute("SELECT 1 FROM photos WHERE moment_id = ?", (moment_id,)).fetchone():
        raise ActionError("That moment no longer exists.")
    if pinned:
        conn.execute("INSERT OR IGNORE INTO library_pins (moment_id) VALUES (?)", (moment_id,))
    else:
        conn.execute("DELETE FROM library_pins WHERE moment_id = ?", (moment_id,))
    conn.commit()


def accept_suggestion(cfg: Config, conn: sqlite3.Connection, sha: str, kind: str) -> None:
    photo = _photo(conn, sha)
    if kind == "day":
        set_pin(conn, photo["moment_id"], True)
    elif kind == "favorite":
        if not conn.execute("SELECT 1 FROM favorites WHERE sha256 = ?", (sha,)).fetchone():
            toggle_favorite(cfg, conn, sha)
    elif kind == "top":
        if not conn.execute("SELECT 1 FROM favorites WHERE sha256 = ? AND top = 1", (sha,)).fetchone():
            toggle_top_pick(cfg, conn, sha)
    else:
        raise ActionError(f"Unknown suggestion kind: {kind}")
    try:
        suggestions.accept(conn, sha, kind)
        if kind in ranking.RECOMMENDATION_KINDS:
            ranking.train_recommendation(conn, kind)
    except ValueError as e:
        raise ActionError(str(e)) from e


def dismiss_suggestion(conn: sqlite3.Connection, sha: str, kind: str) -> None:
    try:
        suggestions.dismiss(conn, sha, kind)
        if kind in ranking.RECOMMENDATION_KINDS:
            ranking.train_recommendation(conn, kind)
    except ValueError as e:
        raise ActionError(str(e)) from e


def toggle_favorite(cfg: Config, conn: sqlite3.Connection, sha: str) -> bool:
    """Star / unstar a photo; its highlights/ copy appears or disappears to match. Starring a shot
    (without an explicit pick already pinned) also makes it its moment's best, if it wasn't, and
    shows the moment on the Library page. Un-starring leaves that Library setting alone."""
    try:
        now = highlights.toggle_favorite(conn, sha)
    except highlights.HighlightError as e:
        raise ActionError(str(e)) from e
    if now:
        conn.execute("INSERT OR IGNORE INTO library_pins (moment_id) SELECT moment_id FROM photos WHERE sha256 = ?",
                     (sha,))
        conn.commit()
    refresh(cfg, conn, moments={_photo(conn, sha)["moment_id"]})
    return now


def toggle_top_pick(cfg: Config, conn: sqlite3.Connection, sha: str) -> bool:
    """Mark / unmark a top pick (◆). Marking one also makes it a favorite (highlights/ copy, moment
    shown on the Library page); unmarking leaves it a favorite. Its flat top_picks/ copy follows."""
    try:
        now = highlights.toggle_top(conn, sha)
    except highlights.HighlightError as e:
        raise ActionError(str(e)) from e
    if now:
        conn.execute("INSERT OR IGNORE INTO library_pins (moment_id) SELECT moment_id FROM photos WHERE sha256 = ?",
                     (sha,))
        conn.commit()
    refresh(cfg, conn, moments={_photo(conn, sha)["moment_id"]})
    return now


def toggle_private(cfg: Config, conn: sqlite3.Connection, sha: str) -> bool:
    """Mark / unmark a photo private: it stays in the library, highlights/ and top_picks/, but is
    never published (blog post, export, or the browse page). Returns True if it's now private."""
    now = not _photo(conn, sha)["private"]
    conn.execute("UPDATE photos SET private = ? WHERE sha256 = ?", (int(now), sha))
    conn.commit()
    _manifest(cfg, conn)  # the library manifest records the flag
    return now


def delete_photos(cfg: Config, conn: sqlite3.Connection, shas: list[str]) -> int:
    """Move photos to library/_trash (restorable); they're never copied back from the inbox."""
    marks = ",".join("?" * len(shas)) or "''"
    moments = {r[0] for r in conn.execute(f"SELECT moment_id FROM photos WHERE sha256 IN ({marks})", shas)}
    keep = _reviewed_days_of_moments(conn, moments)
    try:
        n = trash.delete(cfg, conn, shas)
    except trash.TrashError as e:
        raise ActionError(str(e)) from e
    refresh(cfg, conn, recluster=True)  # another shot may become the best
    _remark(conn, keep)
    return n


def restore_photo(cfg: Config, conn: sqlite3.Connection, sha: str) -> None:
    try:
        trash.restore(cfg, conn, sha)
    except trash.TrashError as e:
        raise ActionError(str(e)) from e
    refresh(cfg, conn, recluster=True)


def empty_trash(cfg: Config, conn: sqlite3.Connection) -> int:
    n = trash.empty(cfg, conn)
    _manifest(cfg, conn)
    return n
