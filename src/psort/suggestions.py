"""Conservative, review-only recommendations for daily thumbnails, favorites and top picks."""

import sqlite3
from bisect import bisect_right
from collections import defaultdict

import imagehash

from .library import day_of
from .ranking import personal_scores, recommendation_scores

MODEL_VERSION = 2


def _percentiles(values: dict[str, float | None]) -> dict[str, float]:
    ordered = sorted((value for value in values.values() if value is not None))
    if not ordered:
        return {sha: 0.0 for sha in values}
    return {
        sha: bisect_right(ordered, value) / len(ordered) if value is not None else 0.0
        for sha, value in values.items()
    }


def _quality(rows: list[sqlite3.Row], personal: dict[str, float] | None = None) -> dict[str, float]:
    by_sha = {r["sha256"]: r for r in rows}
    sharp = _percentiles({sha: r["sharpness"] for sha, r in by_sha.items()})
    subject = _percentiles({sha: r["subject_sharpness"] for sha, r in by_sha.items()})
    pixels = _percentiles({sha: (r["width"] or 0) * (r["height"] or 0) for sha, r in by_sha.items()})
    faces = _percentiles({sha: r["face_quality"] for sha, r in by_sha.items()})
    quality = {
        sha: (
            0.25 * sharp[sha]
            + 0.2 * subject[sha]
            + 0.15 * (r["exposure"] or 0.0)
            + 0.15 * (r["composition"] if r["composition"] is not None else 0.5)
            + 0.1 * pixels[sha]
            + 0.1 * faces[sha]
            + 0.05 * min(1.0, r["score"] or 0.0)
        )
        for sha, r in by_sha.items()
    }
    if personal:
        learned = _percentiles({sha: personal.get(sha) for sha in by_sha})
        return {sha: 0.85 * value + 0.15 * learned[sha] for sha, value in quality.items()}
    return quality


def _reasons(row: sqlite3.Row, quality: float, extra: str | None = None) -> str:
    parts = []
    existing = (row["score_reasons"] or "").split("; ")
    for reason in existing:
        if reason and reason not in {"automatic best for this moment", "includes all identified people in the moment"}:
            parts.append(reason)
    if "includes all identified people in the moment" in existing:
        parts.append("includes the identified people visible in this moment")
    if not parts and quality >= 0.7:
        parts.append("strong overall image quality")
    if extra:
        parts.append(extra)
    return "; ".join(parts)


def refresh(conn: sqlite3.Connection) -> int:
    """Rebuild pending recommendations while preserving decisions the user already reviewed."""
    rows = conn.execute(
        """SELECT p.* FROM photos p WHERE p.is_best = 1 AND p.duplicate_of IS NULL
           AND p.library_path IS NOT NULL ORDER BY p.taken_at, p.name"""
    ).fetchall()
    if not rows:
        return 0
    quality = _quality(rows, personal_scores(conn))
    learned_favorites = recommendation_scores(conn, "favorite")
    learned_top = recommendation_scores(conn, "top")
    pinned = {r[0] for r in conn.execute("SELECT moment_id FROM library_pins")}
    favorites = {r[0] for r in conn.execute("SELECT sha256 FROM favorites")}
    top_picks = {r[0] for r in conn.execute("SELECT sha256 FROM favorites WHERE top = 1")}
    by_day: dict[str, list[sqlite3.Row]] = defaultdict(list)
    by_month: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        day = day_of(row["library_path"])
        if day:
            by_day[day].append(row)
            by_month[day[:7]].append(row)

    pending: list[tuple[str, str, float, str]] = []
    for day, members in by_day.items():
        ranked = sorted(members, key=lambda r: (quality[r["sha256"]], r["score"] or 0), reverse=True)
        limit = min(6, max(2, round(len(ranked) ** 0.5)))
        selected = []
        selected_hashes = []
        for row in ranked:
            if len(selected) >= limit or quality[row["sha256"]] < 0.55 or row["moment_id"] in pinned:
                continue
            sha = row["sha256"]
            if row["phash"] and any(
                imagehash.hex_to_hash(row["phash"]) - imagehash.hex_to_hash(by_sha["phash"]) <= 6
                for by_sha in selected_hashes
            ):
                continue
            selected.append(row)
            selected_hashes.append(row)
            pending.append((sha, "day", quality[sha], _reasons(
                row, quality[sha], f"one of the strongest, visually distinct moments for {day}"
            )))

    for month, members in by_month.items():
        favorite_quality = {
            sha: 0.75 * value + 0.25 * learned_favorites[sha]
            if sha in learned_favorites else value
            for sha, value in quality.items()
        }
        top_quality = {
            sha: 0.75 * value + 0.25 * learned_top[sha]
            if sha in learned_top else value
            for sha, value in quality.items()
        }
        candidates = sorted(
            (r for r in members if r["sha256"] not in favorites),
            key=lambda r: favorite_quality[r["sha256"]],
            reverse=True,
        )
        for row in candidates[:3]:
            confidence = favorite_quality[row["sha256"]]
            if confidence >= 0.68:
                pending.append((row["sha256"], "favorite", confidence,
                                _reasons(row, confidence, "strong enough to consider as a favorite")))

        top_candidates = [
            r for r in candidates[:12]
            if r["sha256"] not in top_picks and top_quality[r["sha256"]] >= 0.82
        ]
        if top_candidates:
            row = max(top_candidates, key=lambda r: top_quality[r["sha256"]])
            confidence = top_quality[row["sha256"]]
            pending.append((row["sha256"], "top", confidence,
                            _reasons(row, confidence, f"standout candidate for {month}")))

    wanted = {(sha, kind) for sha, kind, _, _ in pending}
    conn.execute("DELETE FROM photo_suggestions WHERE status = 'pending'")
    for sha, kind, confidence, reasons in pending:
        conn.execute(
            """INSERT INTO photo_suggestions
               (sha256, kind, confidence, reasons, status, model_version)
               VALUES (?, ?, ?, ?, 'pending', ?)
               ON CONFLICT(sha256, kind) DO UPDATE SET
                 confidence = excluded.confidence, reasons = excluded.reasons,
                 model_version = excluded.model_version, status = photo_suggestions.status""",
            (sha, kind, confidence, reasons, MODEL_VERSION),
        )
    # A dismissed suggestion remains dismissed when that candidate is generated again.
    for kind, accepted in (("day", pinned), ("favorite", favorites), ("top", top_picks)):
        if accepted:
            marks = ",".join("?" * len(accepted))
            if kind == "day":
                conn.execute(
                    f"""UPDATE photo_suggestions SET status = 'accepted', reviewed_at = datetime('now')
                        WHERE kind = 'day' AND status = 'pending' AND sha256 IN
                        (SELECT sha256 FROM photos WHERE moment_id IN ({marks}))""",
                    tuple(accepted),
                )
            else:
                conn.execute(
                    f"""UPDATE photo_suggestions SET status = 'accepted', reviewed_at = datetime('now')
                        WHERE kind = ? AND status = 'pending' AND sha256 IN ({marks})""",
                    (kind, *accepted),
                )
    conn.commit()
    return len(wanted)


def pending(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT s.*, p.name, p.library_path, p.taken_at, p.moment_id
           FROM photo_suggestions s JOIN photos p ON p.sha256 = s.sha256
           WHERE s.status = 'pending' ORDER BY s.kind, s.confidence DESC, p.taken_at DESC"""
    ).fetchall()


def dismiss(conn: sqlite3.Connection, sha: str, kind: str) -> None:
    if conn.execute(
        "UPDATE photo_suggestions SET status = 'dismissed', reviewed_at = datetime('now') "
        "WHERE sha256 = ? AND kind = ? AND status = 'pending'", (sha, kind)
    ).rowcount != 1:
        raise ValueError("That suggestion is no longer pending.")
    conn.commit()


def accept(conn: sqlite3.Connection, sha: str, kind: str) -> None:
    if not conn.execute(
        "SELECT 1 FROM photo_suggestions WHERE sha256 = ? AND kind = ? AND status = 'pending'",
        (sha, kind),
    ).fetchone():
        raise ValueError("That suggestion is no longer pending.")
    if not conn.execute("SELECT 1 FROM photos WHERE sha256 = ?", (sha,)).fetchone():
        raise ValueError("That photo no longer exists.")
    conn.execute(
        "UPDATE photo_suggestions SET status = 'accepted', reviewed_at = datetime('now') "
        "WHERE sha256 = ? AND kind = ?",
        (sha, kind),
    )
    conn.commit()

