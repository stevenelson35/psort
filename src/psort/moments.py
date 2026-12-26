"""Stages 2 and 3: group near-duplicate bursts into moments, then pick each moment's best shot
(DESIGN.md §5.2–5.3)."""

import sqlite3
from collections import defaultdict
from datetime import datetime
from itertools import groupby
from statistics import median

import imagehash

from .config import Config
from .dates import NO_TIME, sql_in
from .imaging import face_framing
from .models import semantic_similarity
from .ranking import load as load_ranking_model, personal_scores


def cluster(cfg: Config, conn: sqlite3.Connection) -> int:
    """Assign moment_id to every photo. Returns the number of moments."""
    rows = conn.execute(
        """SELECT sha256, taken_at, date_source, camera, phash, semantic
           FROM photos ORDER BY camera, taken_at, sha256"""
    ).fetchall()

    moments: list[list[sqlite3.Row]] = []
    dated = [r for r in rows if r["date_source"] not in NO_TIME]
    uncertain = [r for r in rows if r["date_source"] in ("mtime", "folder-month")]
    day_only = [r for r in rows if r["date_source"] in ("folder", "user-day")]
    moments.extend([r] for r in uncertain)

    hashes = {r["sha256"]: imagehash.hex_to_hash(r["phash"]) for r in rows}
    for _, camera_rows in groupby(dated, key=lambda r: r["camera"] or ""):
        current: list[sqlite3.Row] = []
        for row in camera_rows:
            if current and _joins(cfg, row, current, hashes):
                current.append(row)
            else:
                if current:
                    moments.append(current)
                current = [row]
        if current:
            moments.append(current)
    moments.extend(_cluster_day_only(cfg, day_only))
    moments = _merge_cross_camera(cfg, conn, moments, hashes)

    for members in moments:
        moment_id = members[0]["sha256"]  # earliest photo: stable as later batches arrive
        conn.executemany(
            "UPDATE photos SET moment_id = ? WHERE sha256 = ?", [(moment_id, m["sha256"]) for m in members]
        )
    overrides = conn.execute("SELECT sha256, moment_id FROM moment_overrides").fetchall()
    conn.executemany(
        "UPDATE photos SET moment_id = ? WHERE sha256 = ?",
        [(r["moment_id"], r["sha256"]) for r in overrides],
    )
    conn.execute("DELETE FROM library_pins WHERE moment_id NOT IN (SELECT DISTINCT moment_id FROM photos)")
    conn.commit()
    mark_duplicates(cfg, conn)
    return conn.execute("SELECT COUNT(DISTINCT moment_id) FROM photos").fetchone()[0]


def regroup(cfg: Config, conn: sqlite3.Connection, assignments: dict[str, str]) -> set[str]:
    """Apply manual moment changes (sha256 → moment_id, already saved in moment_overrides) to just
    those photos, instead of re-clustering the whole library: the next full cluster() reapplies the
    overrides and gets the same answer. Returns every moment touched (old and new)."""
    if not assignments:
        return set()
    shas = list(assignments)
    marks = ",".join("?" * len(shas))
    touched = {r[0] for r in conn.execute(f"SELECT DISTINCT moment_id FROM photos WHERE sha256 IN ({marks})", shas)}
    touched |= set(assignments.values())
    conn.executemany("UPDATE photos SET moment_id = ? WHERE sha256 = ?", [(m, s) for s, m in assignments.items()])
    gone_marks = ",".join("?" * len(touched))
    conn.execute(f"""DELETE FROM library_pins WHERE moment_id IN ({gone_marks})
                     AND moment_id NOT IN (SELECT DISTINCT moment_id FROM photos WHERE moment_id IN ({gone_marks}))""",
                 [*touched, *touched])
    conn.commit()
    mark_duplicates(cfg, conn, touched)
    return touched


def _in_moments(moments: set[str] | None, column: str = "p.moment_id") -> tuple[str, list[str]]:
    """An SQL condition (and its parameters) limiting a query to some moments; all when None."""
    if moments is None:
        return "1", []
    return f"{column} IN ({','.join('?' * len(moments)) or 'NULL'})", sorted(moments)


def _is_copy(cfg: Config, a, b, hashes) -> bool:
    """Visual duplicate: the same picture saved twice (re-download, re-compression, resized share),
    as opposed to two frames of a burst. Same camera is implied (moments are per camera)."""
    gap = abs(datetime.fromisoformat(a["taken_at"]) - datetime.fromisoformat(b["taken_at"]))
    if gap.total_seconds() > cfg.duplicate_gap_seconds:
        return False
    if hashes[a["sha256"]] - hashes[b["sha256"]] > cfg.duplicate_phash_threshold:
        return False
    if abs(a["exposure"] - b["exposure"]) > 0.05:
        return False
    if (a["width"], a["height"]) != (b["width"], b["height"]):
        # One camera shoots one size, so a same-shape, different-size twin is a resized copy.
        return abs(a["width"] / a["height"] - b["width"] / b["height"]) < 0.01
    # Same size: a blurry burst frame looks identical to a sharp one at hash level, so require
    # matching sharpness too. Real re-saved copies measure within a few percent.
    return min(a["sharpness"], b["sharpness"]) >= 0.9 * max(a["sharpness"], b["sharpness"])


def mark_duplicates(cfg: Config, conn: sqlite3.Connection, moments: set[str] | None = None) -> int:
    """Within each moment (or just `moments`), set duplicate_of on every visual copy except the
    best-quality one (most pixels, then sharpest, then largest file). Returns how many copies were set aside."""
    where, params = _in_moments(moments)
    rows = conn.execute(
        f"""SELECT p.sha256, p.moment_id, p.taken_at, p.phash, p.width, p.height, p.sharpness, p.exposure,
                  (SELECT MAX(s.size) FROM sources s WHERE s.sha256 = p.sha256) AS size
           FROM photos p WHERE p.date_source NOT IN {sql_in(NO_TIME)} AND {where} ORDER BY p.moment_id, p.taken_at""",
        params,
    ).fetchall()
    hashes = {r["sha256"]: imagehash.hex_to_hash(r["phash"]) for r in rows}
    duplicate_of: dict[str, str | None] = {r["sha256"]: None for r in rows}

    for _, group in groupby(rows, key=lambda r: r["moment_id"]):
        members = list(group)
        if len(members) < 2:
            continue
        # Group copies transitively, then keep the best-quality member of each group.
        parent = {m["sha256"]: m["sha256"] for m in members}

        def find(x):
            while parent[x] != x:
                x = parent[x]
            return x

        for i, a in enumerate(members):
            for b in members[i + 1 :]:
                if _is_copy(cfg, a, b, hashes):
                    parent[find(b["sha256"])] = find(a["sha256"])
        copies: dict[str, list] = {}
        for m in members:
            copies.setdefault(find(m["sha256"]), []).append(m)
        for group_members in copies.values():
            if len(group_members) > 1:
                keeper = max(group_members, key=lambda m: (m["width"] * m["height"], m["sharpness"], m["size"] or 0))
                for m in group_members:
                    if m is not keeper:
                        duplicate_of[m["sha256"]] = keeper["sha256"]

    no_time, params = _in_moments(moments, "moment_id")
    conn.execute(f"UPDATE photos SET duplicate_of = NULL WHERE date_source IN {sql_in(NO_TIME)} AND {no_time}", params)
    conn.executemany("UPDATE photos SET duplicate_of = ? WHERE sha256 = ?", [(v, k) for k, v in duplicate_of.items()])
    conn.commit()
    return sum(v is not None for v in duplicate_of.values())


def _joins(cfg: Config, row, current, hashes) -> bool:
    gap = datetime.fromisoformat(row["taken_at"]) - datetime.fromisoformat(current[-1]["taken_at"])
    seconds = gap.total_seconds()
    h = hashes[row["sha256"]]
    if seconds > cfg.burst_gap_seconds:
        if seconds > cfg.semantic_gap_seconds:
            return False
        similarity = max(
            semantic_similarity(row["semantic"], member["semantic"]) for member in current
        )
        return similarity >= cfg.semantic_threshold
    distances = sorted(hashes[row["sha256"]] - hashes[m["sha256"]] for m in current)
    # Requiring the median member to agree prevents a long A~B~C chain where A and C are really
    # different scenes. The nearest member still permits slight drift within one burst.
    return distances[0] <= cfg.phash_threshold and median(distances) <= cfg.phash_threshold


def _phash_buckets(value: imagehash.ImageHash) -> tuple[bytes, ...]:
    """Hash chunks that form a pigeonhole index for near matches.

    Eleven non-overlapping chunks cover 64 bits. With at most ten differing bits, two matching
    hashes must have at least one identical chunk, so every threshold match remains discoverable.
    """
    raw = value.hash.tobytes()
    return tuple(raw[i * 6 : i * 6 + 6] for i in range(11))


def _cluster_day_only(cfg: Config, rows: list[sqlite3.Row]) -> list[list[sqlite3.Row]]:
    """Conservatively group visually identical folder/user-dated photos within one day."""
    grouped: dict[tuple[str, str], list[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        grouped[(row["taken_at"][:10], row["camera"] or "")].append(row)
    result: list[list[sqlite3.Row]] = []
    for members in grouped.values():
        index: dict[bytes, set[int]] = defaultdict(set)
        clusters: list[list[sqlite3.Row]] = []
        hashes = {r["sha256"]: imagehash.hex_to_hash(r["phash"]) for r in members}
        for row in sorted(members, key=lambda r: (r["phash"], r["sha256"])):
            candidates = set()
            for bucket in _phash_buckets(hashes[row["sha256"]]):
                candidates.update(index.get(bucket, ()))
            match = None
            best_distance = cfg.phash_threshold + 1
            for number in candidates:
                distances = [hashes[row["sha256"]] - hashes[m["sha256"]] for m in clusters[number]]
                distance = median(distances)
                if min(distances) <= cfg.phash_threshold and distance < best_distance:
                    match, best_distance = number, distance
            if match is None or best_distance > cfg.phash_threshold:
                match = len(clusters)
                clusters.append([])
            clusters[match].append(row)
            for bucket in _phash_buckets(hashes[row["sha256"]]):
                index[bucket].add(match)
        result.extend(clusters)
    return result


def _merge_cross_camera(cfg: Config, conn: sqlite3.Connection, moments: list[list[sqlite3.Row]],
                        hashes: dict[str, imagehash.ImageHash]) -> list[list[sqlite3.Row]]:
    """Merge only strong evidence across cameras: named-person overlap, close time and pHash."""
    people: dict[str, set[int]] = defaultdict(set)
    for row in conn.execute(
        "SELECT sha256, person_id FROM faces WHERE person_id IS NOT NULL AND ignored = 0"
    ):
        people[row["sha256"]].add(row["person_id"])
    parent = list(range(len(moments)))

    def find(number: int) -> int:
        while parent[number] != number:
            parent[number] = parent[parent[number]]
            number = parent[number]
        return number

    def union(a: int, b: int) -> None:
        a, b = find(a), find(b)
        if a != b:
            parent[b] = a

    ordered = sorted(enumerate(moments), key=lambda item: item[1][0]["taken_at"])
    active: list[tuple[int, list[sqlite3.Row]]] = []
    for number, members in ordered:
        started = datetime.fromisoformat(members[0]["taken_at"])
        active = [(i, other) for i, other in active if (
            started - datetime.fromisoformat(other[-1]["taken_at"])
        ).total_seconds() <= cfg.cross_camera_gap_seconds]
        cameras = {m["camera"] or "" for m in members}
        names = set().union(*(people.get(m["sha256"], set()) for m in members))
        for other_number, other in active:
            other_cameras = {m["camera"] or "" for m in other}
            if cameras == other_cameras or cameras.intersection(other_cameras):
                continue
            other_names = set().union(*(people.get(m["sha256"], set()) for m in other))
            if not names.intersection(other_names):
                continue
            distance = min(
                hashes[a["sha256"]] - hashes[b["sha256"]] for a in members for b in other
            )
            if distance <= cfg.cross_camera_phash_threshold:
                union(number, other_number)
        active.append((number, members))
    merged: dict[int, list[sqlite3.Row]] = defaultdict(list)
    for number, members in enumerate(moments):
        merged[find(number)].extend(members)
    return [sorted(members, key=lambda r: (r["taken_at"], r["sha256"])) for members in merged.values()]


def score(cfg: Config, conn: sqlite3.Connection, moments: set[str] | None = None) -> None:
    """Score each photo relative to its moment and mark the best (a user pick always wins; a
    favorite is preferred next, over the automatic score-based pick). `moments` limits this to
    those moments: a review click only changes one or two, and the library has ~100,000 photos."""
    w = cfg.weights
    where, params = _in_moments(moments)
    rows = conn.execute(
        f"""SELECT p.*, EXISTS (SELECT 1 FROM favorites f WHERE f.sha256 = p.sha256) AS is_favorite
           FROM photos p WHERE {where}
           ORDER BY p.moment_id, p.taken_at, p.sha256""",
        params,
    ).fetchall()
    face_people: dict[str, set[int]] = defaultdict(set)
    face_boxes: dict[str, list[tuple[float, float, float, float]]] = defaultdict(list)
    face_details: dict[str, list[tuple[float, float | None]]] = defaultdict(list)
    face_where, face_params = _in_moments(moments, "p.moment_id")
    for r in conn.execute(
        f"""SELECT f.sha256, f.x, f.y, f.w, f.h, f.confidence, f.sharpness, f.person_id
            FROM faces f JOIN photos p ON p.sha256 = f.sha256
            WHERE {face_where} AND f.ignored = 0""",
        face_params,
    ):
        face_boxes[r["sha256"]].append((r["x"], r["y"], r["w"], r["h"]))
        face_details[r["sha256"]].append((r["confidence"], r["sharpness"]))
        if r["person_id"] is not None:
            face_people[r["sha256"]].add(r["person_id"])
    personal = personal_scores(conn, moments)
    model = load_ranking_model(conn)
    personal_weight = model.confidence * 0.15 if model else 0.0
    updates = []
    for _, group in groupby(rows, key=lambda r: r["moment_id"]):
        everyone = list(group)
        everyone_shas = {m["sha256"] for m in everyone}
        # Visual duplicates never compete: they're copies of a member that's still here.
        members = [m for m in everyone if not m["duplicate_of"]] or everyone
        max_sharp = max(m["sharpness"] for m in members) or 1.0
        max_faces = max(m["faces"] or 0 for m in members)
        max_face_sharp = max(m["face_sharpness"] or 0.0 for m in members)
        max_pixels = max((m["width"] or 0) * (m["height"] or 0) for m in members) or 1
        def subject_sharpness(m):
            if m["subject_sharpness"] is not None:
                return m["subject_sharpness"]
            values = [s for _, s in face_details.get(m["sha256"], ()) if s is not None]
            if values:
                return min(values)
            return m["face_sharpness"] if m["face_sharpness"] is not None else m["sharpness"]

        def composition(m):
            return m["composition"] if m["composition"] is not None else face_framing(face_boxes.get(m["sha256"], []))

        for m in everyone:
            confidences = [c for c, _ in face_details.get(m["sha256"], ()) if c is not None]
            face_quality = m["face_quality"] if m["face_quality"] is not None else (
                min(confidences) if confidences else None
            )
            updates.append((subject_sharpness(m), composition(m), face_quality, m["sha256"]))

        max_subject_sharp = max(subject_sharpness(m) for m in members) or 1.0
        important_people = set().union(*(face_people.get(m["sha256"], set()) for m in everyone))

        scores = {}
        for m in members:
            s = w.sharpness * m["sharpness"] / max_sharp + w.exposure * m["exposure"]
            if max_faces:
                count_score = (m["faces"] or 0) / max_faces
                coverage = (len(face_people.get(m["sha256"], set()) & important_people) / len(important_people)
                            if important_people else count_score)
                s += w.faces * (0.4 * count_score + 0.6 * coverage)
            if max_face_sharp:
                s += w.face_sharpness * (m["face_sharpness"] or 0.0) / max_face_sharp
            s += w.resolution * ((m["width"] or 0) * (m["height"] or 0)) / max_pixels
            s += w.subject_sharpness * subject_sharpness(m) / max_subject_sharp
            s += w.composition * composition(m)
            s += w.smile * (m["smile"] or 0.0)
            s += w.expression * (m["expression_confidence"] or 0.0)
            s += personal_weight * personal.get(m["sha256"], 0.0)
            scores[m["sha256"]] = s

        # A pick of a copy counts as a pick of the copy it duplicates. If that pointer is stale
        # (e.g. the photo moved to a different moment since duplicates were last recomputed),
        # fall back to the photo itself so a pick never silently vanishes.
        def _resolve(m):
            pick = m["duplicate_of"] or m["sha256"]
            return pick if pick in everyone_shas else m["sha256"]

        user_picks = [_resolve(m) for m in everyone if m["user_best"]]
        favorite_targets = {_resolve(m) for m in everyone if m["is_favorite"]}
        favorite_members = [m for m in members if m["sha256"] in favorite_targets]

        if user_picks:
            best = user_picks[0]
        elif favorite_members:
            # Prefer a favorite over the plain top score, but still the sharpest/best-exposed one
            # if more than one shot in this moment happens to be starred.
            best = max(favorite_members, key=lambda m: scores[m["sha256"]])["sha256"]
        else:
            best = max(members, key=lambda m: scores[m["sha256"]])["sha256"]
        # Close call: the runner-up is nearly as good, so the automatic pick deserves a look.
        # Once you've picked (or a favorite settled it), it's settled.
        ranked = sorted(scores.values(), reverse=True)
        settled = bool(user_picks or favorite_members)
        close = not settled and len(ranked) > 1 and ranked[0] - ranked[1] <= cfg.close_call_margin * ranked[0]
        def reasons(m) -> str:
            parts = []
            if m["sha256"] == best:
                if m["user_best"]:
                    parts.append("you selected this as best")
                elif m["is_favorite"]:
                    parts.append("favorite selected as representative")
                else:
                    parts.append("automatic best for this moment")
            if subject_sharpness(m) >= 0.95 * max_subject_sharp:
                parts.append("subject is in focus")
            if composition(m) >= 0.8:
                parts.append("faces are safely framed")
            if m["saliency"] is not None and m["saliency"] >= 0.8:
                parts.append("strong subject placement")
            if m["edge_truncation"] is not None and m["edge_truncation"] <= 0.01:
                parts.append("subject is clear of the frame edges")
            if m["horizon_tilt"] is not None and m["horizon_tilt"] <= 1:
                parts.append("level framing")
            if m["smile"] is not None and m["smile"] >= 0.5:
                parts.append("faces appear happy")
            if personal_weight and personal.get(m["sha256"], 0.0) > 0:
                parts.append("matches your review preferences")
            if face_people.get(m["sha256"]) and important_people and (
                len(face_people[m["sha256"]] & important_people) == len(important_people)
            ):
                parts.append("includes all identified people in the moment")
            if (m["exposure"] or 0) >= 0.85:
                parts.append("well exposed")
            return "; ".join(parts)
        conn.executemany(
            "UPDATE photos SET score = ?, is_best = ?, close_call = ?, score_reasons = ? WHERE sha256 = ?",
            [(scores.get(m["sha256"]), int(m["sha256"] == best), int(close and not m["duplicate_of"]),
              reasons(m), m["sha256"]) for m in everyone],
        )
    conn.executemany(
        "UPDATE photos SET subject_sharpness = ?, composition = ?, face_quality = ? WHERE sha256 = ?",
        updates,
    )
    conn.commit()
