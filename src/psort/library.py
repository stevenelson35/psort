"""Stage 4: build the library from the inbox, plus verify and the manifest (DESIGN.md §5.4–5.5)."""

import json
import os
import re
import shutil
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .config import Config, source_display, source_file, source_key
from .dates import NO_TIME
from .events import named_ranges, slug_for
from .imaging import sha256_file
from .ingest import inbox_files

UNDATED_DIR = "_undated"
ALTERNATES_DIR = "_alternates"
DUPLICATES_DIR = "_duplicates"
UNKNOWN_DAY = "unknown-day"


@dataclass
class CurateStats:
    copied: int = 0
    moved: int = 0
    unchanged: int = 0
    missing: list[str] = field(default_factory=list)  # names with no library copy and no inbox source
    repaired: int = 0  # files found left behind in another folder of their day, moved into place
    videos_copied: int = 0
    videos_moved: int = 0
    clips_copied: int = 0
    others_copied: int = 0


def assign_names(conn: sqlite3.Connection) -> None:
    """Give each new photo a permanent library name, YYYYMMDD_HHMMSS[_n]. Names never change once
    assigned, so a name used on the blog keeps pointing at the same photo."""
    if not conn.execute("SELECT 1 FROM photos WHERE name IS NULL LIMIT 1").fetchone():
        return  # the usual case for a review click: skip reading 100,000 names
    taken = {r["name"] for r in conn.execute("SELECT name FROM photos WHERE name IS NOT NULL")}
    # Same-second photos are numbered in original-filename order, which follows the burst sequence.
    rows = conn.execute(
        """SELECT p.sha256, p.taken_at,
                  (SELECT MIN(s.path) FROM sources s WHERE s.sha256 = p.sha256) AS first_path
           FROM photos p WHERE p.name IS NULL ORDER BY p.taken_at, first_path, p.sha256"""
    ).fetchall()
    for row in rows:
        stem = datetime.fromisoformat(row["taken_at"]).strftime("%Y%m%d_%H%M%S")
        name, n = stem, 0
        while name in taken:
            n += 1
            name = f"{stem}_{n}"
        taken.add(name)
        conn.execute("UPDATE photos SET name = ? WHERE sha256 = ?", (name, row["sha256"]))
    conn.commit()


def desired_paths(conn: sqlite3.Connection, moments: set[str] | None = None) -> dict[str, str]:
    """sha256 → library-relative path, from the current moments and best picks (for every photo,
    or just those in `moments`: a photo's path depends only on its own moment)."""
    from .moments import _in_moments

    where, params = _in_moments(moments, "moment_id")
    rows = conn.execute(
        f"SELECT sha256, name, ext, taken_at, date_source, moment_id, is_best, duplicate_of FROM photos WHERE {where}",
        params,
    ).fetchall()
    names = {r["sha256"]: r["name"] for r in rows}
    if stray := {r["duplicate_of"] for r in rows if r["duplicate_of"] and r["duplicate_of"] not in names}:
        # A stale pointer to a copy outside these moments (normal runs fix those); still name it.
        names |= {r[0]: r[1] for r in conn.execute(
            f"SELECT sha256, name FROM photos WHERE sha256 IN ({','.join('?' * len(stray))})", sorted(stray))}
    best = {r["moment_id"]: r for r in rows if r["is_best"]}
    ranges = named_ranges(conn)
    paths = {}
    for r in rows:
        if r["date_source"] == "mtime":
            paths[r["sha256"]] = f"{UNDATED_DIR}/{r['name']}{r['ext']}"
            continue
        if r["date_source"] == "folder-month":
            month = r["taken_at"][:7]  # the day is unknown, so it waits in a per-month folder
            paths[r["sha256"]] = f"{month[:4]}/{month}_{UNKNOWN_DAY}/{r['name']}{r['ext']}"
            continue
        b = best[r["moment_id"]]
        day = b["taken_at"][:10]  # alternates live with their best shot, even across midnight
        # Without a real time we can't tell whether it was during a named event.
        slug = None if b["date_source"] in NO_TIME else slug_for(b["taken_at"], ranges)
        folder = f"{day[:4]}/{day}_{slug}" if slug else f"{day[:4]}/{day}"
        if r["is_best"]:
            paths[r["sha256"]] = f"{folder}/{r['name']}{r['ext']}"
        elif r["duplicate_of"]:
            # Grouped under the copy that was kept, e.g. _duplicates/20260703_145634/…
            paths[r["sha256"]] = f"{folder}/{DUPLICATES_DIR}/{names[r['duplicate_of']]}/{r['name']}{r['ext']}"
        else:
            paths[r["sha256"]] = f"{folder}/{ALTERNATES_DIR}/{b['name']}/{r['name']}{r['ext']}"
    return paths


def _stray_copy(lib: Path, target: str, sha: str) -> Path | None:
    """This photo's file somewhere else in its day's folders (same name, same content), as left by a move that was
    interrupted, e.g. still in the old best shot's _alternates folder. None if there isn't one."""
    parts = target.split("/")
    if len(parts) < 3:
        return None  # undated: no day folder to look in
    day = parts[1][:10]
    name = parts[-1]
    for candidate in sorted((lib / parts[0]).glob(f"{day}*/**/{name}")):
        if candidate.is_file() and candidate.relative_to(lib).as_posix() != target and sha256_file(candidate) == sha:
            return candidate
    return None


def _remove_empty_parents(path: Path, root: Path) -> None:
    parent = path.parent
    while parent != root and parent.is_dir() and not any(parent.iterdir()):
        parent.rmdir()
        parent = parent.parent


def _copy_verified(src: Path, dest: Path, sha: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = dest.with_name(dest.name + ".partial")
    shutil.copy2(src, partial)
    if sha256_file(partial) != sha:
        partial.unlink()
        raise OSError(f"Copy of {src} did not verify")
    os.replace(partial, dest)


def day_of(target: str) -> str | None:
    """The 'YYYY-MM-DD' day a library-relative path's folder belongs to, or None when the day
    isn't known (undated, or only the month is known)."""
    parts = target.split("/")
    if parts[0] == UNDATED_DIR or len(parts) < 2 or parts[1].endswith(f"_{UNKNOWN_DAY}"):
        return None
    return parts[1][:10]


def curate(
    cfg: Config, conn: sqlite3.Connection, dry_run: bool = False, log: Callable[[str], None] = print,
    progress: Callable[[int, int], None] | None = None, check_files: bool = True,
    moments: set[str] | None = None,
) -> CurateStats:
    """Copy or move files so the library matches the database. check_files=False trusts the
    database for files that aren't moving: checking ~10,000 files on a Windows/OneDrive drive takes
    minutes, fine for `psort run` but not for a click in the review UI. `moments` limits this to
    the photos (and their Live clips / Rich packages) in those moments, for a review click that
    changed only them; videos and unsorted files don't depend on moments, so they're left alone."""
    assign_names(conn)
    stats = CurateStats()
    lib = cfg.library
    desired_by_sha = desired_paths(conn, moments)
    if moments is None:
        current = {r["sha256"]: r for r in conn.execute("SELECT sha256, name, library_path FROM photos")}
    else:
        marks = ",".join("?" * len(desired_by_sha)) or "NULL"
        current = {r["sha256"]: r for r in conn.execute(
            f"SELECT sha256, name, library_path FROM photos WHERE sha256 IN ({marks})", list(desired_by_sha))}

    desired = sorted(desired_by_sha.items(), key=lambda kv: kv[1])
    for i, (sha, target) in enumerate(desired):
        if progress:
            progress(i, len(desired))
        row = current[sha]
        dest = lib / target
        existing = lib / row["library_path"] if row["library_path"] else None

        if row["library_path"] == target and (not check_files or dest.exists()):
            stats.unchanged += 1
            continue

        if dest.exists():
            # Something already sits at the target. Adopt it only if it's this exact photo.
            if sha256_file(dest) != sha:
                raise FileExistsError(f"{dest} exists and is a different file; refusing to overwrite")
            action = "adopt"
        elif existing and existing.exists():
            action = "move"
        else:
            action = "copy"

        if action == "move":
            log(f"  move {row['library_path']} → {target}")
            if not dry_run:
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.replace(existing, dest)
                _remove_empty_parents(existing, lib)
            stats.moved += 1
        elif action == "copy":
            src = _find_source(cfg, conn, sha)
            if src is None and (stray := _stray_copy(lib, target, sha)) is not None:
                # Left behind by an interrupted move (e.g. in an old _alternates folder): move it into place.
                log(f"  found {stray.relative_to(lib).as_posix()} (left behind earlier) → {target}")
                if not dry_run:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(stray, dest)
                    _remove_empty_parents(stray, lib)
                    conn.execute("UPDATE photos SET library_path = ? WHERE sha256 = ?", (target, sha))
                stats.moved += 1
                stats.repaired += 1
                continue
            if src is None:
                stats.missing.append(row["name"])
                continue
            if dry_run:
                log(f"  copy {source_display(cfg, src)} → {target}")
            else:
                _copy_verified(src, dest, sha)
            stats.copied += 1

        if not dry_run:
            conn.execute("UPDATE photos SET library_path = ? WHERE sha256 = ?", (target, sha))
            conn.commit()

    if moments is not None:
        # Live Photo clips and Rich Capture packages follow their photo; only these photos moved.
        for table, paths, label in (("live_clips", _clip_paths(conn, set(desired_by_sha)), "Live Photo clip"),
                                    ("rich_packages", _rich_paths(conn, set(desired_by_sha)), "Rich Capture package")):
            copied, _, missing = _sync(cfg, conn, cfg.library, table, paths, dry_run, log, label, check_files)
            stats.clips_copied += copied
            stats.missing += missing
        return stats

    # Videos follow the same folder names in their own tree, so an event rename moves both.
    from . import videos as videos_mod

    v = videos_mod.curate(cfg, conn, dry_run=dry_run, log=log, check_files=check_files)
    stats.videos_copied, stats.videos_moved = v.copied, v.moved
    stats.missing += v.missing or []

    # Live Photo clips follow their photo (same name, video extension), wherever it moves.
    copied, _, missing = _sync(cfg, conn, cfg.library, "live_clips", _clip_paths(conn), dry_run, log,
                               "Live Photo clip", check_files)
    stats.clips_copied = copied
    stats.missing += missing
    # Rich Capture packages sit beside their finished photo (same name, .nar).
    copied, _, missing = _sync(cfg, conn, cfg.library, "rich_packages", _rich_paths(conn), dry_run, log, label="Rich Capture package",
                               check_files=check_files)
    stats.clips_copied += copied
    stats.missing += missing
    # Everything else keeps its original inbox path under unsorted_files/.
    copied, _, missing = _sync(cfg, conn, cfg.unsorted, "other_files", _other_paths(conn), dry_run, log, "file",
                               check_files)
    stats.others_copied = copied
    stats.missing += missing
    shutil.rmtree(cfg.state_dir / "tmp", ignore_errors=True)  # extracted frames, once copied
    return stats


def _clip_paths(conn: sqlite3.Connection, photos: set[str] | None = None) -> dict[str, str]:
    """Clip sha256 → path beside its photo (for every clip, or just those of `photos`)."""
    paths, used = {}, set()
    only = f"AND p.sha256 IN ({','.join('?' * len(photos)) or 'NULL'})" if photos is not None else ""
    rows = conn.execute(
        f"""SELECT c.sha256, c.ext, p.library_path FROM live_clips c
           JOIN sources s ON s.path = c.photo_path JOIN photos p ON p.sha256 = s.sha256
           WHERE p.library_path IS NOT NULL {only} ORDER BY c.sha256""",
        sorted(photos or []),
    ).fetchall()
    for r in rows:
        base = r["library_path"].rsplit(".", 1)[0]
        target, n = f"{base}{r['ext'].lower()}", 1
        while target in used:  # a second, different clip for the same photo (rare)
            n += 1
            target = f"{base}_live{n}{r['ext'].lower()}"
        used.add(target)
        paths[r["sha256"]] = target
    return paths


def _rich_paths(conn: sqlite3.Connection, photos: set[str] | None = None) -> dict[str, str]:
    """Package sha256 → path beside its photo (for every package, or just those of `photos`)."""
    from .rich import package_photo_sha

    paths = {}
    for r in conn.execute("SELECT sha256 FROM rich_packages ORDER BY sha256").fetchall():
        photo = package_photo_sha(conn, r["sha256"])
        if photos is not None and photo not in photos:
            continue
        row = photo and conn.execute("SELECT library_path FROM photos WHERE sha256 = ?", (photo,)).fetchone()
        if row and row["library_path"]:
            paths[r["sha256"]] = row["library_path"].rsplit(".", 1)[0] + ".nar"
    return paths


def _no_spaces(part: str) -> str:
    """'2016-01-03 - Jacksonville Bank Marathon' → '2016-01-03-Jacksonville-Bank-Marathon'."""
    return re.sub(r"-{2,}", "-", re.sub(r"\s*-\s*|\s+", "-", part.strip())) or "_"


def _other_paths(conn: sqlite3.Connection) -> dict[str, str]:
    paths, used = {}, set()
    for r in conn.execute(
        "SELECT o.sha256, (SELECT MIN(s.path) FROM sources s WHERE s.sha256 = o.sha256) AS path "
        "FROM other_files o ORDER BY path"
    ):
        if r["path"] is None:
            continue
        target = "/".join(_no_spaces(p) for p in Path(r["path"]).parts)
        stem, dot, ext = target.rpartition(".") if "." in Path(target).name else (target, "", "")
        n = 1
        while target in used:
            n += 1
            target = f"{stem}_{n}{dot}{ext}"
        used.add(target)
        paths[r["sha256"]] = target
    return paths


def _sync(cfg: Config, conn: sqlite3.Connection, root: Path, table: str, desired: dict[str, str],
          dry_run: bool, log: Callable[[str], None], label: str,
          check_files: bool = True) -> tuple[int, int, list[str]]:
    """Copy (from the inbox) or move files so each sha256 in `table` sits at its desired path."""
    copied = moved = 0
    missing: list[str] = []
    current = {r["sha256"]: r["library_path"] for r in conn.execute(f"SELECT sha256, library_path FROM {table}")}
    for sha, target in sorted(desired.items(), key=lambda kv: kv[1]):
        dest, cur = root / target, current.get(sha)
        if cur == target and (not check_files or dest.exists()):
            continue
        if dest.exists():
            if sha256_file(dest) != sha:
                raise FileExistsError(f"{dest} exists and is a different file; refusing to overwrite")
        elif cur and (root / cur).exists():
            log(f"  move {label} {cur} → {target}")
            if not dry_run:
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.replace(root / cur, dest)
                _remove_empty_parents(root / cur, root)
            moved += 1
        else:
            src = _find_source(cfg, conn, sha)
            if src is None:
                missing.append(target)
                continue
            log(f"  copy {label} {source_display(cfg, src)} → {target}")
            if not dry_run:
                _copy_verified(src, dest, sha)
            copied += 1
        if not dry_run:
            conn.execute(f"UPDATE {table} SET library_path = ? WHERE sha256 = ?", (target, sha))
            conn.commit()
    return copied, moved, missing


def _find_source(cfg: Config, conn: sqlite3.Connection, sha: str) -> Path | None:
    for r in conn.execute("SELECT path FROM sources WHERE sha256 = ? ORDER BY path", (sha,)):
        path = source_file(cfg, r["path"])
        if path.exists():
            return path
    from .recover import recovered_file

    if (saved := recovered_file(cfg, sha)).exists():  # a re-saved copy of a damaged image
        return saved
    # A frame unpacked from a Rich Capture package: extract it again from the package.
    from .rich import extract_frame

    return extract_frame(cfg, conn, sha)


@dataclass
class VerifyResult:
    path: str
    ok: bool
    message: str


def verify(cfg: Config, conn: sqlite3.Connection, batch: str | None = None) -> list[VerifyResult]:
    """Is every file in an inbox batch (or the whole inbox) safe to delete? (DESIGN.md §5.5)"""
    results = []
    selected = []
    for index, root in enumerate(cfg.input_roots):
        root = root.resolve()
        if batch:
            batch_dir = (root / batch).resolve()
            if batch_dir.is_dir() and batch_dir.is_relative_to(root):
                selected.append((index, root, batch_dir))
        else:
            if not root.is_dir():
                continue  # not there right now: nothing in it to check
            selected.append((index, root, root))
    if not selected:
        raise FileNotFoundError(f"No matching batch folder {batch!r} in configured inboxes" if batch
                                else "No inbox found: " + ", ".join(str(r) for r in cfg.input_roots))

    for index, root, under in selected:
        for path, relative in inbox_files(root, under):
            key = source_key(index, relative)
            label = str(relative) if len(cfg.input_roots) == 1 else f"inbox {index + 1}/{relative}"
            src = conn.execute("SELECT * FROM sources WHERE path = ?", (str(key),)).fetchone()
            st = path.stat()
            if src is None:
                results.append(VerifyResult(label, False, "not ingested yet (run `psort run`, or it's still arriving)"))
            elif src["size"] != st.st_size or src["mtime"] != st.st_mtime:
                results.append(VerifyResult(label, False, "changed since it was ingested (run `psort run`)"))
            elif src["status"] == "junk":
                results.append(VerifyResult(label, True, src["reason"]))
            elif src["status"] == "rich":
                results.append(_placed(conn, cfg.library, "rich_packages", src["sha256"],
                                       "Rich Capture package beside its photo: ", rel=label))
            elif src["status"] == "livephoto" and _photo_deleted(conn, str(key)):
                results.append(VerifyResult(label, True, "Live Photo clip of a photo you deleted"))
            elif src["status"] == "livephoto":
                results.append(_placed(conn, cfg.library, "live_clips", src["sha256"],
                                       "Live Photo clip beside its photo: ", rel=label))
            elif src["status"] in ("sidecar", "other", "error"):
                results.append(_placed(conn, cfg.unsorted, "other_files", src["sha256"],
                                       f"{src['reason']}; kept in unsorted_files/", rel=label))
            elif src["status"] == "video":
                video = conn.execute("SELECT library_path FROM videos WHERE sha256 = ?", (src["sha256"],)).fetchone()
                if video and video["library_path"] and (cfg.videos / video["library_path"]).exists():
                    results.append(VerifyResult(label, True, f"video: {video['library_path']}"))
                else:
                    results.append(VerifyResult(label, False, "video not copied yet (run `psort run`)"))
            elif src["status"] != "image":
                results.append(VerifyResult(label, False, f"not in library: {src['reason']}"))
            elif deleted := conn.execute("SELECT purged FROM deleted_photos WHERE sha256 = ?", (src["sha256"],)).fetchone():
                results.append(VerifyResult(label, True, "you deleted this photo" +
                                            (" (gone for good)" if deleted["purged"] else " (it's in library/_trash)")))
            else:
                photo = conn.execute("SELECT library_path FROM photos WHERE sha256 = ?", (src["sha256"],)).fetchone()
                if photo["library_path"] and (cfg.library / photo["library_path"]).exists():
                    results.append(VerifyResult(label, True, photo["library_path"]))
                else:
                    results.append(VerifyResult(label, False, "not copied to the library yet (run `psort run`)"))
    return results


def _photo_deleted(conn, clip_rel: str) -> bool:
    return bool(conn.execute(
        """SELECT 1 FROM live_clips c JOIN sources s ON s.path = c.photo_path
           JOIN deleted_photos d ON d.sha256 = s.sha256
           WHERE c.sha256 = (SELECT sha256 FROM sources WHERE path = ?)""", (clip_rel,)).fetchone())


def _placed(conn, root: Path, table: str, sha: str | None, ok_prefix: str, rel: str | None = None) -> "VerifyResult":
    row = sha and conn.execute(f"SELECT library_path FROM {table} WHERE sha256 = ?", (sha,)).fetchone()
    path = rel or ""
    if row and row["library_path"] and (root / row["library_path"]).exists():
        return VerifyResult(path, True, f"{ok_prefix}{row['library_path']}")
    if table == "rich_packages" and sha and conn.execute(
            """SELECT 1 FROM rich_packages r JOIN sources s ON s.path = r.photo_path
               JOIN deleted_photos d ON d.sha256 = s.sha256 WHERE r.sha256 = ?""", (sha,)).fetchone():
        return VerifyResult(path, True, "Rich Capture package of a photo you deleted")
    return VerifyResult(path, False, "not copied yet (run `psort run`)")


def write_manifest(cfg: Config, conn: sqlite3.Connection) -> Path:
    """A JSON copy of the state inside the library, so the library documents itself (DESIGN.md §2)."""
    people = {}
    for r in conn.execute(
        "SELECT DISTINCT f.sha256, p.name FROM faces f JOIN people p ON p.id = f.person_id ORDER BY p.name"
    ):
        people.setdefault(r["sha256"], []).append(r["name"])
    tags = {}
    for r in conn.execute("SELECT sha256, tag FROM tags ORDER BY tag"):
        tags.setdefault(r["sha256"], []).append(r["tag"])
    favorites = {r["sha256"] for r in conn.execute("SELECT sha256 FROM favorites")}
    photos = []
    for r in conn.execute("SELECT * FROM photos ORDER BY taken_at, name"):
        data = dict(r)
        data.pop("semantic", None)  # local semantic fingerprints stay in the private state DB
        photos.append({**data, "people": people.get(r["sha256"], []), "tags": tags.get(r["sha256"], []),
                       "favorite": r["sha256"] in favorites})
    events = [dict(r) for r in named_ranges(conn)]
    sources = [dict(r) for r in conn.execute("SELECT path, sha256 FROM sources WHERE status = 'image' ORDER BY path")]
    out = cfg.library / ".psort" / "manifest.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    partial = out.with_name(out.name + ".partial")
    partial.write_text(
        json.dumps(
            {
                "version": 1,
                "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "photos": photos,
                "events": events,
                "videos": [dict(r) for r in conn.execute("SELECT * FROM videos ORDER BY taken_at, name")],
                "live_clips": [dict(r) for r in conn.execute("SELECT * FROM live_clips ORDER BY library_path")],
                "rich_packages": [dict(r) for r in conn.execute("SELECT * FROM rich_packages ORDER BY library_path")],
                "derived_frames": [dict(r) for r in conn.execute("SELECT * FROM derived_frames")],
                "other_files": [dict(r) for r in conn.execute("SELECT * FROM other_files ORDER BY library_path")],
                "deleted_photos": [{k: r[k] for k in ("sha256", "name", "taken_at", "trash_path", "purged", "deleted_at")}
                                   for r in conn.execute("SELECT * FROM deleted_photos ORDER BY deleted_at")],
                "sources": sources,
            },
            indent=1,
        )
    )
    os.replace(partial, out)
    return out
