"""Stage 1: scan the inbox (read-only) and record every file (DESIGN.md §5.1)."""

import os
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from PIL import Image

from . import dates
from .config import Config, source_file, source_key
from . import rich
from . import videos as videos_mod
from .imaging import (
    IMAGE_EXTS,
    RICH_EXTS,
    SIDECAR_EXTS,
    VIDEO_EXTS,
    FaceDetector,
    analyze,
    is_junk,
    normalize_ext,
    sha256_file,
)


@dataclass
class IngestStats:
    new_photos: int = 0
    duplicates: int = 0
    unchanged: int = 0
    errors: int = 0  # unreadable photos/videos (still copied to unsorted_files)
    redated: int = 0  # earlier undated photos now dated from folder names
    new_videos: int = 0
    live_clips: int = 0  # iPhone Live Photo clips, kept beside their photo
    others: int = 0  # everything else, kept in unsorted_files
    junk: int = 0  # OS caches like Thumbs.db: not copied
    empty: int = 0  # 0-byte files (e.g. a camera's abandoned .temp- recording): nothing to copy
    deleted: int = 0  # photos you deleted in psort, seen again in the inbox
    arriving: int = 0  # still being copied in: left for the next run
    replaced: int = 0  # changed since last seen (e.g. a partial copy finished): old copies cleaned up
    recovered: int = 0  # unreadable before, read fine now
    rich_packages: int = 0  # Nokia Rich Capture .nar packages
    rich_frames: int = 0  # photos unpacked from them


# An empty file has nothing to keep: it's recorded (so `psort verify` says it's safe to delete) but not copied.
EMPTY_SHA = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"  # SHA-256 of zero bytes
EMPTY_REASON = "empty file (0 bytes): nothing to keep"
# Samsung's camera writes a recording to a hidden '.temp-…' file and renames it when done; a leftover one is an
# unfinished recording. It isn't put among the videos, but it's kept (in unsorted_files) in case it's partly playable.
TEMP_RECORDING_REASON = "a camera's unfinished recording (.temp- file), kept in case it's partly playable"


def drop_empty(cfg: Config, conn: sqlite3.Connection) -> int:
    """Empty files copied in by older psort versions (an empty video, an empty Live Photo clip, an empty file in
    unsorted_files): their copies are removed (only files that really are 0 bytes) and their inbox files recorded as
    empty, like new ones. Returns how many inbox files that was."""
    from .library import _remove_empty_parents

    found = conn.execute("SELECT COUNT(*) FROM sources WHERE sha256 = ? AND status != 'junk'", (EMPTY_SHA,)).fetchone()[0]
    if not found:
        return 0
    for table, root in (("videos", cfg.videos), ("live_clips", cfg.library), ("other_files", cfg.unsorted)):
        for (rel,) in conn.execute(f"SELECT library_path FROM {table} WHERE sha256 = ?", (EMPTY_SHA,)).fetchall():
            copy = root / rel if rel else None
            if copy and copy.is_file() and copy.stat().st_size == 0:
                copy.unlink()
                _remove_empty_parents(copy, root)
        conn.execute(f"DELETE FROM {table} WHERE sha256 = ?", (EMPTY_SHA,))
    conn.execute("UPDATE sources SET status = 'junk', reason = ? WHERE sha256 = ? AND status != 'junk'",
                 (EMPTY_REASON, EMPTY_SHA))
    conn.commit()
    return found


def batch_of(rel: Path) -> str:
    parts = rel.parts
    if parts and parts[0].startswith("_psort_inbox_"):
        parts = parts[1:]
    return parts[0] if len(parts) > 1 else "(inbox root)"


def inbox_files(inbox: Path, under: Path | None = None):
    """Yield (absolute, relative-to-inbox) for every file, in a stable order."""
    for path in sorted((under or inbox).rglob("*")):
        if path.is_file():
            yield path, path.relative_to(inbox)


def configured_inbox_files(cfg: Config):
    """Yield every input file with a stable DB key; root order is part of that key. An inbox that
    isn't there right now is skipped (nothing recorded from it is touched)."""
    for index, root in enumerate(cfg.input_roots):
        if not root.is_dir():
            continue
        for path, relative in inbox_files(root):
            yield path, source_key(index, relative)


def _taken_at(path: Path, rel: Path, exif_value: object, mtime: float) -> tuple[datetime, str]:
    if dt := dates.parse_exif_datetime(exif_value):
        return dt, "exif"
    if dt := dates.from_filename(path.name):
        return dt, "filename"
    if found := dates.from_folders(str(rel)):
        return found
    return datetime.fromtimestamp(mtime).replace(microsecond=0), "mtime"


def thm_date(video: Path) -> datetime | None:
    """Older cameras save a small JPEG (.THM) beside each video, with the date in its EXIF."""
    for ext in (".THM", ".thm"):
        thm = video.with_suffix(ext)
        if thm.exists():
            try:
                with Image.open(thm) as im:
                    exif = im.getexif()
                    return dates.parse_exif_datetime(exif.get_ifd(0x8769).get(36867) or exif.get(306))
            except OSError:
                return None
    return None


def redate_videos_from_thm(cfg: Config, conn: sqlite3.Connection) -> int:
    """Videos dated only roughly (folder or file time) whose .THM companion has the real date."""
    changed = 0
    rows = conn.execute(
        f"""SELECT v.sha256, (SELECT MIN(s.path) FROM sources s WHERE s.sha256 = v.sha256) AS path
            FROM videos v WHERE v.date_source IN {dates.sql_in(dates.NO_TIME)}"""
    ).fetchall()
    for r in rows:
        if r["path"] and (dt := thm_date(source_file(cfg, r["path"]))):
            conn.execute("UPDATE videos SET taken_at = ?, date_source = 'meta', name = NULL WHERE sha256 = ?",
                         (dt.isoformat(), r["sha256"]))
            changed += 1
    conn.commit()
    return changed


def redate_from_folders(conn: sqlite3.Connection) -> int:
    """Photos ingested before folder dates existed (or dated only by file time): try their folder
    names now. Their library names follow the new date unless already in the tray or exported."""
    changed = 0
    rows = conn.execute(
        """SELECT p.sha256, (SELECT MIN(s.path) FROM sources s WHERE s.sha256 = p.sha256) AS path,
                  EXISTS (SELECT 1 FROM tray t WHERE t.sha256 = p.sha256)
                  OR EXISTS (SELECT 1 FROM exports e WHERE e.sha256 = p.sha256) AS published
           FROM photos p WHERE p.date_source = 'mtime'"""
    ).fetchall()
    for r in rows:
        if r["path"] and (found := dates.from_folders(r["path"])):
            dt, source = found
            conn.execute(
                "UPDATE photos SET taken_at = ?, date_source = ?" + ("" if r["published"] else ", name = NULL")
                + " WHERE sha256 = ?",
                (dt.isoformat(), source, r["sha256"]),
            )
            changed += 1
    conn.commit()
    return changed


def _is_screenshot(path: Path, camera: str | None) -> bool:
    return "screenshot" in path.name.lower() or (normalize_ext(path.suffix) == ".png" and camera is None)


def _record_source(conn, rel: Path, st, status: str, reason: str | None = None, sha: str | None = None):
    conn.execute(
        "INSERT OR REPLACE INTO sources (path, batch, size, mtime, status, reason, sha256) VALUES (?,?,?,?,?,?,?)",
        (str(rel), batch_of(rel), st.st_size, st.st_mtime, status, reason, sha),
    )


def kind_of(path: Path) -> str:
    if is_junk(path):
        return "junk"
    ext = path.suffix.lower()
    if ext in IMAGE_EXTS:
        return "image"
    if ext in VIDEO_EXTS:
        return "video"
    if ext in RICH_EXTS:
        return "rich"
    if ext in SIDECAR_EXTS:
        return "sidecar"
    return "other"


def _unchanged(known, st, path: Path) -> bool:
    """Already recorded and nothing to redo for this file."""
    return bool(
        known and known["size"] == st.st_size and known["mtime"] == st.st_mtime
        and (known["sha256"] is not None or known["status"] == "junk")
        and known["status"] != "error"  # unreadable last time: try again (psort may have improved)
        and not (known["status"] == "other" and kind_of(path) in ("rich", "image"))  # understood since
    )


def plan(cfg: Config, conn: sqlite3.Connection,
         note: Callable[[str], None] | None = None,
         inbox_event: Callable[[str], None] | None = None) -> tuple[list[tuple[Path, Path, os.stat_result]], int]:
    """(every inbox file with its stat, how many need processing). Looking at thousands of files on
    a Windows drive takes a minute or more, so this reports as it goes, and ingest reuses the stats
    instead of checking every file twice."""
    known = {r["path"]: r for r in conn.execute("SELECT path, size, mtime, status, sha256 FROM sources")}
    files, pending = [], 0
    roots = cfg.input_roots
    for index, root in enumerate(roots):
        if not root.is_dir():
            if inbox_event:
                inbox_event(f"Inbox {index + 1}/{len(roots)}: {root} — not found, skipped")
            continue
        started = time.monotonic()
        root_files = list(inbox_files(root))
        root_pending = 0
        if inbox_event:
            inbox_event(f"Inbox {index + 1}/{len(roots)}: {root} — scanning {len(root_files):,} files")
        for path, relative in root_files:
            rel = source_key(index, relative)
            st = path.stat()
            files.append((path, rel, st))
            if not _unchanged(known.get(str(rel)), st, path):
                pending += 1
                root_pending += 1
            if note and len(files) % 250 == 0:
                note(f"looking at the inbox: {len(files):,} files so far, {pending:,} new or changed")
        if inbox_event:
            inbox_event(f"Inbox {index + 1}/{len(roots)}: scan complete in {time.monotonic() - started:.1f}s"
                        f" — {len(root_files):,} files, {root_pending:,} new or changed")
    return files, pending


def ingest(cfg: Config, conn: sqlite3.Connection, log: Callable[[str], None] = print,
           progress: Callable[[int, int], None] | None = None,
           files: list[tuple] | None = None,
           inbox_event: Callable[[str], None] | None = None) -> IngestStats:
    """Record every inbox file. Every file except OS caches ends up copied somewhere: photos to
    the library, videos to videos/, Live Photo clips beside their photo, the rest to unsorted_files/."""
    if not any(root.is_dir() for root in cfg.input_roots):
        raise FileNotFoundError("No inbox found: " + ", ".join(str(r) for r in cfg.input_roots))
    detector = FaceDetector.load(cfg.face_model)
    stats = IngestStats()
    siblings: dict[Path, dict[str, str]] = {}  # folder → {lowercase name: real name}, for Live Photo pairing

    files = files if files is not None else list(configured_inbox_files(cfg))
    by_root: dict[int, list[tuple]] = {index: [] for index in range(len(cfg.input_roots))}
    for item in files:
        rel = item[1]
        index = 0 if not rel.parts or not rel.parts[0].startswith("_psort_inbox_") else int(rel.parts[0].split("_")[-1])
        by_root.setdefault(index, []).append(item)

    processed = 0
    for index, root in enumerate(cfg.input_roots):
        if not root.is_dir():
            if inbox_event:
                inbox_event(f"Inbox {index + 1}/{len(cfg.input_roots)}: {root} — not found, skipped")
            continue
        root_files = by_root.get(index, [])
        started = time.monotonic()
        root_pending = sum(
            not _unchanged(
                conn.execute("SELECT size, mtime, status, sha256 FROM sources WHERE path = ?", (str(item[1]),)).fetchone(),
                item[2] if len(item) > 2 else item[0].stat(), item[0],
            )
            for item in root_files
        )
        if inbox_event:
            inbox_event(f"Inbox {index + 1}/{len(cfg.input_roots)}: {root} — processing "
                        f"{len(root_files):,} files, {root_pending:,} new or changed")
        root_new = stats.new_photos
        root_unchanged = stats.unchanged
        for item in root_files:
            if progress:
                progress(processed, len(files))
            processed += 1
            path, rel = item[0], item[1]
            st = item[2] if len(item) > 2 else path.stat()  # plan() already looked at it
            known = conn.execute("SELECT size, mtime, status, sha256 FROM sources WHERE path = ?", (str(rel),)).fetchone()
        # Unchanged files are skipped, except ones recorded without a copy by an earlier version.
            if _unchanged(known, st, path):
                stats.unchanged += 1
                continue

        # Still being copied in? Windows keeps a file's change time current while it's written (its
        # size is often reserved up front), so a recently touched file is left for the next run.
            if time.time() - max(st.st_mtime, st.st_ctime) < cfg.settle_seconds:
                stats.arriving += 1
                continue

            kind = kind_of(path)
            ext = path.suffix.lower()
            old_sha = known["sha256"] if known else None
            try:
                if st.st_size == 0:
                    _record_source(conn, rel, st, "junk", EMPTY_REASON, EMPTY_SHA)
                    stats.empty += 1
                elif kind == "junk":
                    _record_source(conn, rel, st, "junk", "OS cache file (rebuilt automatically; not needed)")
                    stats.junk += 1
                elif kind == "video" and path.name.lower().startswith(".temp-"):
                    _ingest_other(conn, path, rel, st, "other", TEMP_RECORDING_REASON)
                    stats.others += 1
                elif kind == "image":
                    _ingest_photo(cfg, conn, path, rel, st, ext, detector, stats)
                elif kind == "video":
                    if path.parent not in siblings:
                        siblings[path.parent] = {p.name.lower(): p.name for p in path.parent.iterdir()}
                    _ingest_video(conn, path, rel, st, ext, siblings[path.parent], stats)
                elif kind == "rich" and rich.is_package(path):
                    if path.parent not in siblings:
                        siblings[path.parent] = {p.name.lower(): p.name for p in path.parent.iterdir()}
                    _ingest_rich(cfg, conn, path, rel, st, siblings[path.parent], detector, stats)
                elif kind == "sidecar":
                    _ingest_other(conn, path, rel, st, "sidecar", SIDECAR_EXTS[ext])
                    stats.others += 1
                else:
                    _ingest_other(conn, path, rel, st, "other", f"not a photo or video ('{ext or 'no extension'}')")
                    stats.others += 1
            except StillArriving:
                stats.arriving += 1
                continue
            except Exception as e:  # corrupt or truncated file: keep its bytes in unsorted_files anyway
                reason = f"unreadable: {type(e).__name__}: {e}"
                try:
                    _ingest_other(conn, path, rel, st, "error", reason)
                except StillArriving:  # "unreadable" only because it's half-copied
                    stats.arriving += 1
                    continue
                except OSError:
                    _record_source(conn, rel, st, "error", reason)  # can't even read it; verify will flag it
                stats.errors += 1

            new = conn.execute("SELECT sha256, status FROM sources WHERE path = ?", (str(rel),)).fetchone()
            if old_sha and new and new["sha256"] != old_sha and forget_content(cfg, conn, old_sha):
                stats.replaced += 1
            if known and known["status"] == "error" and new and new["status"] != "error":
                stats.recovered += 1
                _drop_unsorted_copy(cfg, conn, new["sha256"])
            elif known and known["status"] == "other" and new and new["status"] in ("rich", "image"):
                _drop_unsorted_copy(cfg, conn, new["sha256"])  # filed as "other" before psort understood this type

            if processed % 100 == 0:
                conn.commit()
                if not progress:
                    log(f"  …{processed} files scanned")

        if inbox_event:
            inbox_event(f"Inbox {index + 1}/{len(cfg.input_roots)}: processing complete in "
                        f"{time.monotonic() - started:.1f}s — {stats.new_photos - root_new:,} new photos, "
                        f"{stats.unchanged - root_unchanged:,} unchanged")

    conn.commit()
    stats.redated = redate_from_folders(conn)
    redate_videos_from_thm(cfg, conn)
    return stats


class StillArriving(Exception):
    """The file changed while psort was reading it."""


def _steady(path: Path, st) -> None:
    now = path.stat()
    if (now.st_size, now.st_mtime) != (st.st_size, st.st_mtime):
        raise StillArriving


def forget_content(cfg: Config, conn: sqlite3.Connection, sha: str) -> bool:
    """Remove psort's copies of content no inbox file has any more (the partial version of a file
    that has since finished copying). Only ever touches files psort made."""
    if conn.execute("SELECT 1 FROM sources WHERE sha256 = ?", (sha,)).fetchone():
        return False  # still in the inbox somewhere
    removed = False
    # Frames unpacked from a package that's gone go with it.
    for f in conn.execute("SELECT sha256 FROM derived_frames WHERE package_sha = ?", (sha,)).fetchall():
        other = conn.execute("""SELECT 1 FROM derived_frames d JOIN sources s ON s.sha256 = d.package_sha
                                WHERE d.sha256 = ? AND d.package_sha != ?""", (f["sha256"], sha)).fetchone()
        if not other:
            forget_content(cfg, conn, f["sha256"])
            conn.execute("DELETE FROM derived_frames WHERE sha256 = ?", (f["sha256"],))
    for table, root in (("photos", cfg.library), ("videos", cfg.videos), ("other_files", cfg.unsorted),
                        ("live_clips", cfg.library), ("rich_packages", cfg.library)):
        row = conn.execute(f"SELECT library_path FROM {table} WHERE sha256 = ?", (sha,)).fetchone()
        if row is None:
            continue
        if row["library_path"] and (root / row["library_path"]).exists():
            (root / row["library_path"]).unlink()
            _remove_empty(root / row["library_path"], root)
        conn.execute(f"DELETE FROM {table} WHERE sha256 = ?", (sha,))
        removed = True
    if removed:
        for table in ("faces", "favorites", "tray", "tags", "photo_suggestions"):
            conn.execute(f"DELETE FROM {table} WHERE sha256 = ?", (sha,))
        conn.commit()
    return removed


def _drop_unsorted_copy(cfg: Config, conn: sqlite3.Connection, sha: str | None) -> None:
    """A file that was kept in unsorted_files only because it couldn't be read, and now can."""
    if not sha or conn.execute("SELECT 1 FROM sources WHERE sha256 = ? AND status IN ('other', 'sidecar', 'error')",
                               (sha,)).fetchone():
        return
    row = conn.execute("SELECT library_path FROM other_files WHERE sha256 = ?", (sha,)).fetchone()
    if row:
        if row["library_path"] and (cfg.unsorted / row["library_path"]).exists():
            (cfg.unsorted / row["library_path"]).unlink()
            _remove_empty(cfg.unsorted / row["library_path"], cfg.unsorted)
        conn.execute("DELETE FROM other_files WHERE sha256 = ?", (sha,))
        conn.commit()


def _remove_empty(path: Path, root: Path) -> None:
    parent = path.parent
    while parent != root and parent.is_dir() and not any(parent.iterdir()):
        parent.rmdir()
        parent = parent.parent


def add_photo(conn, sha: str, ext: str, a, taken: datetime, source: str, screenshot: bool) -> None:
    conn.execute(
        """INSERT INTO photos (sha256, ext, taken_at, tz_offset, date_source, camera, width, height,
               is_screenshot, phash, sharpness, exposure, faces, face_sharpness, subject_sharpness,
               composition, face_quality, saliency, edge_truncation, horizon_tilt)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (sha, normalize_ext(ext), taken.isoformat(), a.exif_offset, source, a.camera, a.width,
         a.height, int(screenshot), a.phash, a.sharpness, a.exposure, a.faces, a.face_sharpness,
         a.subject_sharpness, a.composition, a.face_quality, a.saliency, a.edge_truncation,
         a.horizon_tilt),
    )


def _ingest_photo(cfg, conn, path, rel, st, ext, detector, stats) -> None:
    sha = sha256_file(path)
    if conn.execute("SELECT 1 FROM photos WHERE sha256 = ?", (sha,)).fetchone():
        stats.duplicates += 1
    elif conn.execute("SELECT 1 FROM deleted_photos WHERE sha256 = ?", (sha,)).fetchone():
        stats.deleted += 1  # you deleted it: never copied back
    else:
        a = analyze(path, detector)
        _steady(path, st)  # don't record a file that changed while we read it
        taken, source = _taken_at(path, rel, a.exif_datetime, st.st_mtime)
        add_photo(conn, sha, ext, a, taken, source, _is_screenshot(path, a.camera))
        stats.new_photos += 1
    _record_source(conn, rel, st, "image", sha=sha)


def _ingest_video(conn, path, rel, st, ext, sibling_names: dict[str, str], stats) -> None:
    info = videos_mod.probe(path)
    sha = sha256_file(path)
    _steady(path, st)
    if videos_mod.is_live_photo_clip(path, set(sibling_names), info.duration):
        photo_name = next(sibling_names[f"{path.stem.lower()}{e}"] for e in (".heic", ".heif", ".jpg", ".jpeg")
                          if f"{path.stem.lower()}{e}" in sibling_names)
        conn.execute("INSERT OR IGNORE INTO live_clips (sha256, ext, photo_path) VALUES (?, ?, ?)",
                     (sha, ext, str(rel.parent / photo_name)))
        _record_source(conn, rel, st, "livephoto", "Live Photo clip (kept beside its photo)", sha)
        stats.live_clips += 1
        return
    if conn.execute("SELECT 1 FROM videos WHERE sha256 = ?", (sha,)).fetchone():
        stats.duplicates += 1
    else:
        if created := info.created or thm_date(path):
            taken, source = created, "meta"
        else:
            taken, source = _taken_at(path, rel, None, st.st_mtime)
        conn.execute(
            "INSERT INTO videos (sha256, ext, taken_at, date_source, duration, width, height) VALUES (?,?,?,?,?,?,?)",
            (sha, ext, taken.replace(microsecond=0).isoformat(), source, info.duration, info.width, info.height),
        )
        stats.new_videos += 1
    _record_source(conn, rel, st, "video", sha=sha)


def _ingest_rich(cfg, conn, path, rel, st, sibling_names: dict[str, str], detector, stats) -> None:
    """A Rich Capture package: kept beside its finished photo; each frame becomes a photo too."""
    sha = sha256_file(path)
    _steady(path, st)
    photo_name = next((sibling_names[f"{path.stem.lower()}{e}"] for e in (".jpg", ".jpeg")
                       if f"{path.stem.lower()}{e}" in sibling_names), None)
    conn.execute("INSERT OR IGNORE INTO rich_packages (sha256, photo_path) VALUES (?, ?)",
                 (sha, str(rel.parent / photo_name) if photo_name else None))
    for member, label, data in rich.frames(path):
        frame_sha = rich.sha256_bytes(data)
        conn.execute("INSERT OR IGNORE INTO derived_frames (sha256, package_sha, member, label) VALUES (?,?,?,?)",
                     (frame_sha, sha, member, label))
        if conn.execute("SELECT 1 FROM photos WHERE sha256 = ? UNION SELECT 1 FROM deleted_photos WHERE sha256 = ?",
                        (frame_sha, frame_sha)).fetchone():
            continue
        tmp = rich.with_frame_file(data, cfg, f"analyze-{frame_sha}.jpg")
        try:
            a = analyze(tmp, detector)
        finally:
            tmp.unlink(missing_ok=True)
        # Frames carry their own EXIF date; failing that, the package's name/folder/file time.
        taken, source = _taken_at(path, rel, a.exif_datetime, st.st_mtime)
        conn.execute(
            """INSERT INTO photos (sha256, ext, taken_at, tz_offset, date_source, camera, width, height,
                   is_screenshot, phash, sharpness, exposure, faces, face_sharpness, subject_sharpness,
                   composition, face_quality, saliency, edge_truncation, horizon_tilt)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (frame_sha, ".jpg", taken.isoformat(), a.exif_offset, source, a.camera, a.width, a.height, 0,
             a.phash, a.sharpness, a.exposure, a.faces, a.face_sharpness, a.subject_sharpness,
             a.composition, a.face_quality, a.saliency, a.edge_truncation, a.horizon_tilt),
        )
        stats.rich_frames += 1
    _record_source(conn, rel, st, "rich", "Rich Capture package (kept beside its photo; frames added)", sha)
    stats.rich_packages += 1


def _ingest_other(conn, path, rel, st, status: str, reason: str) -> None:
    sha = sha256_file(path)
    _steady(path, st)
    conn.execute("INSERT OR IGNORE INTO other_files (sha256) VALUES (?)", (sha,))
    _record_source(conn, rel, st, status, reason, sha)
