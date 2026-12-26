"""Command-line interface (DESIGN.md §9)."""

import dataclasses
import fcntl
import os
import sqlite3
import sys
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

import typer

from . import backup as backup_mod
from . import config as config_mod
from . import events as events_mod
from . import faces as faces_mod
from . import blog as blog_mod
from . import browse as browse_mod
from . import highlights as highlights_mod
from . import recover as recover_mod
from . import ranking as ranking_mod
from . import suggestions as suggestions_mod
from .config import DEFAULT_CONFIG_PATH, DEFAULT_STATE_DIR, Config, ConfigError
from .dates import UNCERTAIN, sql_in
from .db import connect
from .export import ExportError, export
from . import ingest as ingest_mod
from .ingest import ingest
from .imaging import FaceDetector, analyze
from .library import curate, verify, write_manifest
from .moments import cluster, score
from .imaging import sha256_file
from .progress import Progress, Stage
from .winpath import windows_path

app = typer.Typer(no_args_is_help=True, help="Local photo curation. See DESIGN.md.")
events_app = typer.Typer(help="Suggested events, and naming them.", invoke_without_command=True)
faces_app = typer.Typer(help="Face recognition: see who's who and name people.", no_args_is_help=True)
app.add_typer(events_app, name="events")
app.add_typer(faces_app, name="faces")

ConfigOpt = Annotated[Path, typer.Option("--config", "-c", help="Path to psort.toml.")]
_config_path = DEFAULT_CONFIG_PATH


@app.callback()
def main(config: ConfigOpt = DEFAULT_CONFIG_PATH) -> None:
    global _config_path
    _config_path = config


def _open() -> tuple[Config, sqlite3.Connection]:
    try:
        cfg = config_mod.load(_config_path)
    except ConfigError as e:
        typer.secho(str(e), fg="red", err=True)
        raise typer.Exit(1) from e
    conn = connect(cfg.db_path)
    # Before any re-clustering, so a day reviewed under an older psort keeps the grouping it had.
    from . import daystatus

    daystatus.backfill(conn)
    return cfg, conn


@app.command()
def init(
    inbox: Annotated[list[Path], typer.Option(help="Input folder; repeat --inbox for additional folders. psort never writes here.")],
    library: Annotated[Path, typer.Option(help="Where the curated library is built.")],
    outbox: Annotated[Path, typer.Option(help="Where exports for blog posts go.")],
    state_dir: Annotated[Path, typer.Option(help="psort's database and models (keep inside WSL).")] = DEFAULT_STATE_DIR,
    videos: Annotated[Path | None, typer.Option(help="Video tree (default: videos/ beside the library).")] = None,
    face_model: Annotated[bool, typer.Option(help="Download local face, expression and semantic models (~58 MB).")] = True,
    force: Annotated[bool, typer.Option(help="Overwrite an existing config.")] = False,
) -> None:
    """Create psort.toml and the state database."""
    if _config_path.exists() and not force:
        typer.secho(f"{_config_path} already exists (use --force to overwrite).", fg="red", err=True)
        raise typer.Exit(1)
    if not inbox:
        typer.secho("At least one --inbox directory is required.", fg="red", err=True)
        raise typer.Exit(1)
    inbox = [p.expanduser().resolve() for p in inbox]
    library, outbox, state_dir = (p.expanduser().resolve() for p in (library, outbox, state_dir))
    videos = videos.expanduser().resolve() if videos else None
    config_mod.write_default(_config_path, inbox, library, outbox, state_dir, videos)
    cfg = config_mod.load(_config_path)
    connect(cfg.db_path).close()
    library.mkdir(parents=True, exist_ok=True)
    outbox.mkdir(parents=True, exist_ok=True)
    typer.echo(f"Wrote {_config_path}")
    for index, root in enumerate(inbox):
        if not root.is_dir():
            typer.secho(f"Note: inbox {index + 1} {root} doesn't exist yet.", fg="yellow")
    if face_model:
        _download_models(cfg)


@app.command("fetch-models")
def fetch_models() -> None:
    """Download local face, expression and semantic models if missing."""
    cfg, _ = _open()
    _download_models(cfg)


@app.command("backup")
def backup_cmd(
    out: Annotated[Path, typer.Option(help="Folder to save the backup archive in.")] = Path.home() / "psort-backups",
    include_caches: Annotated[
        bool, typer.Option(help="Also include thumbnail/face-crop/poster caches (regenerated automatically; much bigger).")
    ] = False,
) -> None:
    """Archive the config directory and the state directory (database, face models) into one
    dated, commit-tagged .tar.gz, so you can restore psort's review state after a disk loss or a
    move to another computer without redoing any analysis."""
    cfg, _ = _open()
    try:
        archive = backup_mod.create_backup(_config_path, cfg, out.expanduser().resolve(), include_caches)
    except backup_mod.BackupError as e:
        typer.secho(str(e), fg="red", err=True)
        raise typer.Exit(1) from e
    typer.echo(f"Backed up to {archive}")


def _ask_path(label: str, current: str) -> str:
    note = "" if Path(current).expanduser().is_dir() else typer.style("  (not found on this computer)", fg="yellow")
    typer.echo(f"{label}: {current}{note}")
    return typer.prompt("  new path (Enter keeps it)", default="", show_default=False)


def _show_paths(cfg: Config) -> None:
    for label, path, exists in backup_mod.path_report(cfg):
        typer.echo(f"  {'ok     ' if exists else typer.style('missing', fg='yellow')} {label}: {path}")


@app.command("restore")
def restore_cmd(
    archive: Annotated[Path, typer.Argument(help="A psort-backup-*.tar.gz made by `psort backup`.")],
    relocate: Annotated[bool, typer.Option(help="Review and edit each path in the restored psort.toml, for "
                                           "a new computer.")] = False,
    force: Annotated[bool, typer.Option(help="Replace an existing config/state, moving the old ones aside "
                                        "(*.before-restore-<time>) rather than deleting them.")] = False,
) -> None:
    """Restore psort.toml, the database and face models from a backup. Close `psort review` first.
    On a new computer add --relocate to fix the paths as it goes."""
    try:
        result = backup_mod.restore_backup(archive.expanduser(), _config_path, force=force,
                                           ask=_ask_path if relocate else None)
    except backup_mod.BackupError as e:
        typer.secho(str(e), fg="red", err=True)
        raise typer.Exit(1) from e
    info = result.info
    typer.echo(f"Restored backup from {info.get('created_at', '?')} (host {info.get('host', '?')}, "
               f"psort {info.get('psort_commit', '?')}).")
    typer.echo(f"  config: {result.config_path}\n  state:  {result.state_dir}")
    for old in result.moved_aside:
        typer.echo(f"  moved aside: {old}")
    cfg = config_mod.load(result.config_path)
    typer.echo("Paths on this computer:")
    _show_paths(cfg)
    if any(not exists for _, _, exists in backup_mod.path_report(cfg)):
        typer.secho("Some paths don't exist here. Fix them with `psort relocate` (keep inbox entries in "
                    "their original order; a missing inbox is simply skipped).", fg="yellow")
    typer.echo("Thumbnails and face crops were not in the backup and are rebuilt as you browse. "
               "Next: `psort status`, then `psort run`.")


@app.command("relocate")
def relocate_cmd() -> None:
    """Review each path in psort.toml and change the ones that moved (new drive letter, new computer).
    Enter keeps a path. Inbox entries keep their order, which psort's records depend on."""
    try:
        old_state = config_mod.load(_config_path).state_dir  # not _open(): never create a database here
        changed = backup_mod.relocate_config(_config_path, _ask_path)
    except (backup_mod.BackupError, ConfigError) as e:
        typer.secho(str(e), fg="red", err=True)
        raise typer.Exit(1) from e
    if not changed:
        typer.echo("No changes.")
        return
    typer.echo(f"Updated {_config_path} (previous version kept as {_config_path.name}.before-relocate).")
    new_cfg = config_mod.load(_config_path)
    if new_cfg.state_dir != old_state:
        typer.secho(f"state_dir changed: move the contents of {old_state} to {new_cfg.state_dir} yourself; "
                    "psort doesn't move its database.", fg="yellow")
    _show_paths(new_cfg)


def _download_models(cfg: Config) -> None:
    for path, url, expected_sha in cfg.models:
        if path.exists():
            if not expected_sha or sha256_file(path) == expected_sha:
                continue
            typer.secho(f"Replacing corrupted {path.name}.", fg="yellow")
            path.unlink()
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(path.name + ".partial")
        try:
            urllib.request.urlretrieve(url, partial)
            if expected_sha and sha256_file(partial) != expected_sha:
                partial.unlink(missing_ok=True)
                raise OSError("download checksum did not match")
            os.replace(partial, path)
            typer.echo(f"Downloaded {path.name}")
        except OSError as e:
            typer.secho(f"Couldn't download {path.name} ({e}); its optional feature stays off.", fg="yellow")


@app.command("ingest")
def ingest_cmd() -> None:
    """Scan the inbox and record every file."""
    cfg, conn = _open()
    _warn_missing_inboxes(cfg)
    _ingest(cfg, conn)


@app.command("cluster")
def cluster_cmd() -> None:
    """Group near-duplicate bursts into moments."""
    cfg, conn = _open()
    _cluster(cfg, conn)


@app.command("score")
def score_cmd() -> None:
    """Score photos and pick each moment's best shot."""
    cfg, conn = _open()
    score(cfg, conn)
    ranking_mod.train(conn)
    score(cfg, conn)
    suggestions_mod.refresh(conn)
    typer.echo("Scored.")


@app.command("learn-preferences")
def learn_preferences_cmd() -> None:
    """Learn and report local best-shot preferences from confirmed review choices."""
    _, conn = _open()
    ranking_mod.train(conn)
    model = ranking_mod.summary(conn)
    if not model["pairs"]:
        typer.echo(f"Not enough confirmed choices yet; need at least {ranking_mod.MIN_PAIRS} comparison pairs.")
    else:
        accuracy = f"{model['accuracy']:.0%}" if model["accuracy"] is not None else "not enough for holdout"
        typer.echo(f"Learned from {model['pairs']} comparison pairs; holdout accuracy {accuracy}.")
        for item in model["top"]:
            typer.echo(f"  {item['name']}: {item['weight']:+.3f}")
    for kind in ranking_mod.RECOMMENDATION_KINDS:
        ranking_mod.train_recommendation(conn, kind)
        learned = ranking_mod.recommendation_summary(conn, kind)
        status = "active" if learned["enabled"] else "warming up"
        accuracy = f"{learned['accuracy']:.0%}" if learned["accuracy"] is not None else "n/a"
        typer.echo(f"{kind.title()} model: {status}, {learned['pairs']} decisions, holdout {accuracy}.")


@app.command("reanalyze-quality")
def reanalyze_quality_cmd() -> None:
    """Recompute saliency, edge and horizon signals for existing library photos, then re-score."""
    cfg, conn = _open()
    detector = FaceDetector.load(cfg.face_model)
    rows = conn.execute(
        "SELECT sha256, library_path FROM photos WHERE library_path IS NOT NULL ORDER BY taken_at"
    ).fetchall()
    updated = 0
    missing = 0
    for i, row in enumerate(rows, 1):
        path = cfg.library / row["library_path"]
        if not path.exists():
            missing += 1
            continue
        analysis = analyze(path, detector)
        conn.execute(
            """UPDATE photos SET sharpness = ?, exposure = ?, faces = ?, face_sharpness = ?,
               subject_sharpness = ?, composition = ?, face_quality = ?, saliency = ?,
               edge_truncation = ?, horizon_tilt = ? WHERE sha256 = ?""",
            (analysis.sharpness, analysis.exposure, analysis.faces, analysis.face_sharpness,
             analysis.subject_sharpness, analysis.composition, analysis.face_quality, analysis.saliency,
             analysis.edge_truncation, analysis.horizon_tilt, row["sha256"]),
        )
        updated += 1
        if i % 100 == 0:
            conn.commit()
            typer.echo(f"  …{updated:,} of {len(rows):,} quality metrics updated")
    conn.commit()
    faces_mod.rescan_optional_models(cfg, conn, log=typer.echo)
    cluster(cfg, conn)
    score(cfg, conn)
    suggestions_mod.refresh(conn)
    _curate(cfg, conn, dry_run=False)
    _highlights(cfg, conn)
    write_manifest(cfg, conn)
    typer.echo(f"Reanalyzed {updated:,} photo(s); {missing:,} missing library file(s) were skipped.")


@app.command("suggestions")
def suggestions_cmd() -> None:
    """Rebuild review-only suggestions for daily thumbnails, favorites and top picks."""
    _, conn = _open()
    count = suggestions_mod.refresh(conn)
    pending = conn.execute("SELECT COUNT(*) FROM photo_suggestions WHERE status = 'pending'").fetchone()[0]
    typer.echo(f"Evaluated {count} suggestions: {pending} pending in `psort review`.")


@app.command("curate")
def curate_cmd(dry_run: Annotated[bool, typer.Option(help="Show what would change.")] = False) -> None:
    """Copy and arrange photos in the library."""
    cfg, conn = _open()
    _curate(cfg, conn, dry_run)


@app.command()
def run(
    dry_run: Annotated[bool, typer.Option(help="Don't touch the library; show what would change.")] = False,
    recover: Annotated[bool | None, typer.Option(
        "--recover/--no-recover", help="Unreadable images: always try to recover them / never ask. "
        "Default: ask at the end of the run when run from a terminal.")] = None,
) -> None:
    """Ingest → group moments → score → arrange library → faces → highlights, with progress."""
    cfg, conn = _open()
    missing = config_mod.missing_inboxes(cfg)
    if len(missing) == len(cfg.input_roots):
        typer.secho("Inbox not found: " + ", ".join(f"{i}: {root}" for i, root in missing), fg="red", err=True)
        raise typer.Exit(1)
    with _run_lock(cfg):
        _run_pipeline(cfg, conn, dry_run, recover)


@contextmanager
def _run_lock(cfg: Config):
    """Only one `psort run` at a time: two would plan from the same state and copy or move the same
    files. An OS lock (not a marker file) so it's released however the process ends, even kill -9;
    a run paused with Ctrl+Z still holds it."""
    path = cfg.state_dir / "run.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            f.seek(0)
            pid = f.read().strip() or "?"
            typer.secho(f"Another `psort run` is already running (process {pid}); not starting a second one.\n"
                        "If it's paused (Ctrl+Z), resume it with `fg` in its terminal, or end it with "
                        f"`kill -9 {pid}` (safe: unfinished work is rolled back).", fg="red", err=True)
            raise typer.Exit(1) from None
        f.seek(0)
        f.truncate()
        f.write(str(os.getpid()))
        f.flush()
        yield


def _run_pipeline(cfg: Config, conn: sqlite3.Connection, dry_run: bool, recover: bool | None) -> None:
    _warn_missing_inboxes(cfg)
    # One progress display for the whole run, showing from the very first moment: just looking at a
    # big inbox on a Windows drive takes a minute or more. Step sizes are filled in once known.
    names = ["Scanning inbox", "Grouping moments", "Scoring", "Arranging library"]
    if not dry_run:
        names += ["Finding faces", "Updating highlights"]
    p = Progress([Stage(n, 1) for n in names])
    p.start(0, "looking at the inbox…")
    try:
        if not dry_run and (dropped := ingest_mod.drop_empty(cfg, conn)):
            p.echo(f"Empty files: removed the copies of {dropped} empty (0-byte) file(s) from earlier runs")
        files, pending = ingest_mod.plan(cfg, conn, note=p.note, inbox_event=p.echo)
    except BaseException:
        p.close()
        raise
    photos = conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0] + pending
    faces_on = cfg.recognition_model.exists() and cfg.face_model.exists()
    unscanned = conn.execute("SELECT COUNT(*) FROM photos WHERE faces_scanned = 0").fetchone()[0] + pending
    # Rough seconds per step, so "overall" and "time left" reflect this run's actual work.
    estimates = [1 + 0.02 * len(files) + 0.5 * pending, 1 + 0.0005 * photos, 0.5 + 0.0003 * photos,
                 2 + 0.2 * pending, 0.5 + (0.3 * unscanned if faces_on else 0), 1]
    for i in range(len(names)):
        p.set_weight(i, estimates[i])
    try:
        p.start(0, f"{len(files):,} files, {pending:,} new or changed")
        _ingest(cfg, conn, p, files)
        p.finish(0)
        p.start(1)
        _cluster(cfg, conn, p)
        p.finish(1)
        p.start(2)
        score(cfg, conn)
        for kind in ranking_mod.RECOMMENDATION_KINDS:
            ranking_mod.train_recommendation(conn, kind)
        ranking_mod.train(conn)
        score(cfg, conn)
        close = conn.execute("SELECT COUNT(DISTINCT moment_id) FROM photos WHERE close_call = 1").fetchone()[0]
        p.finish(2, f"{close:,} close call(s)")
        p.start(3)
        _curate(cfg, conn, dry_run, p)
        p.finish(3)
        if not dry_run:
            todo = conn.execute("SELECT COUNT(*) FROM photos WHERE faces_scanned = 0 AND library_path IS NOT NULL"
                                ).fetchone()[0]
            p.set_weight(4, 0.5 + (0.3 * todo if faces_on else 0))  # now we know exactly
            p.start(4, f"{todo:,} photos to scan" if faces_on else "")
            _faces(cfg, conn, p)
            p.finish(4)
            # Recognition adds person coverage and per-face sharpness. Re-rank and arrange before
            # recommendations or highlights consume the final best shots.
            cluster(cfg, conn)
            ranking_mod.train(conn)
            score(cfg, conn)
            _curate(cfg, conn, False, p)
            recommendation_count = suggestions_mod.refresh(conn)
            write_manifest(cfg, conn)
            p.echo(f"Suggestions: {recommendation_count} review-only recommendation(s); none applied")
            p.start(5)
            _highlights(cfg, conn, p)
            p.finish(5)
        p.done()
    finally:
        p.close()  # stop the spinner even if the run is interrupted
    if not dry_run:
        _offer_recovery(cfg, conn, recover, interactive=sys.stdin.isatty() and sys.stdout.isatty())


def _offer_recovery(cfg: Config, conn: sqlite3.Connection, assume: bool | None, retry: bool = False,
                    interactive: bool = True) -> None:
    """Unreadable images: offer to re-save whatever can be read as new library photos. `assume` is
    True/False to answer for the user, None to ask (or, when not interactive, just mention it)."""
    found = recover_mod.candidates(cfg, conn, retry)
    if not found or assume is False:
        return
    typer.echo(f"\n{len(found)} unreadable image(s) found (kept untouched in unsorted_files):")
    for c in found[:10]:
        typer.echo(f"  {c.source_path} — {c.reason[:90]}")
    if len(found) > 10:
        typer.echo(f"  … and {len(found) - 10} more")
    if assume is None:
        if not interactive:
            typer.echo("Run `psort recover` to try recovering them.")
            return
        if not typer.confirm("Try to recover them by opening what can be read and saving new copies to the library?"):
            return
    outcomes = recover_mod.recover_all(cfg, conn, found, log=typer.echo)
    added = sum(o.new for o in outcomes)
    typer.echo(f"Recovered {sum(o.sha is not None for o in outcomes)} of {len(found)}"
               f"{f' ({added} new photo(s))' if added else ''}. The damaged originals were left as they are.")
    if added:
        _place_recovered(cfg, conn, {o.sha for o in outcomes if o.new and o.sha})


def _place_recovered(cfg: Config, conn: sqlite3.Connection, shas: set[str]) -> None:
    """Put newly recovered photos in the library: regroup, then score and arrange only the moments they ended up
    in (checking every file in a library on OneDrive takes many minutes, and nothing else changed), with the same
    progress display as a run."""
    names = ["Grouping moments", "Scoring", "Arranging their moments", "Finding faces", "Updating highlights"]
    p = Progress([Stage(n, 1) for n in names])
    try:
        p.start(0)
        _cluster(cfg, conn, p)
        p.finish(0)
        marks = ",".join("?" * len(shas))
        moments = {r[0] for r in conn.execute(f"SELECT DISTINCT moment_id FROM photos WHERE sha256 IN ({marks})", sorted(shas))}
        p.start(1, f"{len(moments)} moment(s)")
        score(cfg, conn, moments)
        p.finish(1)
        p.start(2, f"{len(moments)} moment(s)")
        _curate(cfg, conn, False, p, moments=moments)
        p.finish(2)
        p.start(3)
        _faces(cfg, conn, p)
        p.finish(3)
        affected = {r[0] for r in conn.execute(
            f"SELECT sha256 FROM photos WHERE moment_id IN ({','.join('?' * len(moments))})", sorted(moments))}
        p.start(4)
        _highlights(cfg, conn, p, shas=affected)
        p.finish(4)
        p.done()
    finally:
        p.close()


@app.command("recover")
def recover_cmd(
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask first.")] = False,
    retry: Annotated[bool, typer.Option(help="Also try again the files that couldn't be recovered before.")] = False,
) -> None:
    """Try to recover unreadable images (truncated or damaged JPEGs and the like) by opening what can be
    read and saving it as a new photo in the library. The damaged original is never changed or removed.
    Works on files already in unsorted_files too."""
    cfg, conn = _open()
    if not recover_mod.candidates(cfg, conn, retry):
        typer.echo("No unreadable images to recover." + ("" if retry else " (--retry tries earlier failures again.)"))
        return
    _offer_recovery(cfg, conn, True if yes else None, retry)


@app.command()
def review(port: Annotated[int, typer.Option(help="Port on 127.0.0.1.")] = 5000) -> None:
    """Open the review UI in your browser at http://localhost:<port>."""
    from .review import create_app

    cfg, _ = _open()
    typer.echo(f"psort review running at http://localhost:{port}  (Ctrl+C to stop)")
    create_app(cfg, _config_path).run(host="127.0.0.1", port=port, threaded=True)


@app.command("export")
def export_cmd(
    post: Annotated[str, typer.Argument(help="Post name; becomes the outbox folder (e.g. go-dogs-go).")],
    names: Annotated[list[str] | None, typer.Argument(help="Library names to export instead of the tray.")] = None,
    keep_tray: Annotated[bool, typer.Option(help="Leave exported photos in the tray.")] = False,
) -> None:
    """Export the post tray as web-ready JPEGs (upright, ≤2048px, no location data)."""
    cfg, conn = _open()
    try:
        result = export(cfg, conn, post, names, keep_tray)
    except (ExportError, ValueError) as e:
        typer.secho(str(e), fg="red", err=True)
        raise typer.Exit(1) from e
    typer.echo(f"Exported {len(result.files)} photo(s) to {result.folder}")
    typer.echo(f"In Windows: {windows_path(result.folder)}")


@app.command()
def status() -> None:
    """Library totals."""
    cfg, conn = _open()
    counts = {
        "Photos": "SELECT COUNT(*) FROM photos",
        "Moments": "SELECT COUNT(DISTINCT moment_id) FROM photos",
        "Alternates": "SELECT COUNT(*) FROM photos WHERE is_best = 0 AND duplicate_of IS NULL",
        "Visual duplicates": "SELECT COUNT(*) FROM photos WHERE duplicate_of IS NOT NULL",
        "Close calls": "SELECT COUNT(DISTINCT moment_id) FROM photos WHERE close_call = 1",
        "Favorites": "SELECT COUNT(*) FROM favorites",
        "In trash": "SELECT COUNT(*) FROM deleted_photos WHERE purged = 0",
        "Deleted for good": "SELECT COUNT(*) FROM deleted_photos WHERE purged = 1",
        "Named events": "SELECT COUNT(*) FROM named_events",
        "Named people": "SELECT COUNT(*) FROM people",
        "Faces found": "SELECT COUNT(*) FROM faces",
        "Exact duplicates": "SELECT COUNT(*) - COUNT(DISTINCT sha256) FROM sources WHERE status = 'image'",
        "Undated": f"SELECT COUNT(*) FROM photos WHERE date_source IN {sql_in(UNCERTAIN)}",
        "Screenshots": "SELECT COUNT(*) FROM photos WHERE is_screenshot = 1",
        "Videos": "SELECT COUNT(*) FROM videos",
        "Live Photo clips": "SELECT COUNT(*) FROM live_clips",
        "Rich Capture": "SELECT COUNT(*) FROM rich_packages",
        "Rich frames": "SELECT COUNT(*) FROM derived_frames d JOIN photos p ON p.sha256 = d.sha256",
        "Other files": "SELECT COUNT(*) FROM other_files",
        "Unreadable": "SELECT COUNT(*) FROM sources WHERE status = 'error'",
        "Not copied yet": """SELECT (SELECT COUNT(*) FROM photos WHERE library_path IS NULL)
            + (SELECT COUNT(*) FROM videos WHERE library_path IS NULL)
            + (SELECT COUNT(*) FROM live_clips WHERE library_path IS NULL)
            + (SELECT COUNT(*) FROM other_files WHERE library_path IS NULL)""",
    }
    for label, sql in counts.items():
        typer.echo(f"{label + ':':19}{conn.execute(sql).fetchone()[0]}")
    typer.echo(f"{'Face detection:':19}{'on' if cfg.face_model.exists() else 'off (model not downloaded)'}")
    typer.echo(f"{'Face recognition:':19}{'on' if cfg.recognition_model.exists() else 'off (model not downloaded)'}")
    typer.echo(f"{'Smile/expression:':19}{'on' if cfg.expression_model.exists() else 'off (model not downloaded)'}")
    typer.echo(f"{'Semantic clustering:':19}{'on' if cfg.semantic_model.exists() else 'off (model not downloaded)'}")


@app.command("blog-login")
def blog_login(
    user: Annotated[str, typer.Option(help="FTP username.")] = "sjnelson@itsallonesong.com",
    host: Annotated[str, typer.Option(help="FTP server (Turbify's name matches its TLS certificate).")] = "cpanel292.turbify.biz",
    remote_dir: Annotated[str, typer.Option(help="Blog photos folder, from the FTP account's top.")] = "pics/blog",
    repo: Annotated[Path, typer.Option(help="Your local blog repo.")] = Path.home() / "repos/stevenelson35.github.io",
    site_url: Annotated[str, typer.Option(help="The blog's address.")] = "https://blog.itsallonesong.com",
    tls: Annotated[bool, typer.Option(hidden=True)] = True,
    port: Annotated[int, typer.Option(hidden=True)] = 21,
) -> None:
    """Test your Turbify FTP login and save it for publishing posts (password stays on this PC)."""
    _open()  # make sure psort is set up
    s = blog_mod.BlogSettings(repo=repo.expanduser().resolve(), ftp_host=host, ftp_user=user, remote_dir=remote_dir,
                              site_url=site_url, ftp_tls=tls, ftp_port=port)
    password = typer.prompt(f"FTP password for {user}", hide_input=True)
    typer.echo(f"Connecting to {host}{' with TLS' if tls else ''}…")
    try:
        up = blog_mod.Uploader(s, password)
    except blog_mod.BlogError as e:
        typer.secho(str(e), fg="red", err=True)
        raise typer.Exit(1) from e
    sample = up.check()
    up.close()
    if not sample:
        typer.secho(f"Logged in, but {remote_dir}/1024 has no photos. Is {remote_dir!r} the blog photos folder?",
                    fg="yellow")
        raise typer.Exit(1)
    typer.echo(f"Login OK. {remote_dir}/1024 has photos such as {', '.join(sample)}.")
    if not (s.posts_dir).is_dir():
        typer.secho(f"Warning: {s.posts_dir} not found. Check --repo.", fg="yellow")
    blog_mod.save_password(password)
    blog_mod.write_settings(_config_path, s)
    typer.echo(f"Saved. Settings are in {_config_path} [blog]; the password is in {blog_mod.SECRETS_PATH} (private).")


@app.command("publish-browse")
def publish_browse_cmd(
    dry_run: Annotated[bool, typer.Option(help="Render and stage files, but don't upload.")] = False,
    remote_dir: Annotated[str, typer.Option(help="Turbify folder for browse images and the manifest.")] = "pics/browse",
    verify: Annotated[bool, typer.Option(help="Also list the server and repair anything missing or extra "
                                              "(automatic the first time).")] = False,
) -> None:
    """Publish favorites (not private ones) for the photo browser page: only what changed since last time."""
    cfg, conn = _open()
    try:
        s = blog_mod.settings(_config_path)
    except blog_mod.BlogError as e:
        typer.secho(str(e), fg="red", err=True)
        raise typer.Exit(1) from e
    if remote_dir.strip("/") == s.remote_dir.strip("/"):
        # Publishing removes photos that are no longer favorites; the blog's photos must never be touched.
        typer.secho(f"--remote-dir can't be the blog's photo folder ({s.remote_dir}).", fg="red", err=True)
        raise typer.Exit(1)
    s = dataclasses.replace(s, remote_dir=remote_dir)
    password = None if dry_run else blog_mod.load_password()
    try:
        browse_mod.publish(cfg, conn, s, password, dry_run=dry_run, log=typer.echo, verify=verify)
    except (browse_mod.BrowseError, blog_mod.BlogError) as e:
        typer.secho(str(e), fg="red", err=True)
        raise typer.Exit(1) from e


@app.command("reconcile")
def reconcile_cmd(apply: Annotated[bool, typer.Option(help="Make the changes (otherwise just report).")] = False) -> None:
    """Catch up with files you moved, renamed or deleted by hand in the library, videos or unsorted files."""
    from . import actions
    from .reconcile import reconcile

    cfg, conn = _open()
    r = reconcile(cfg, conn, apply=apply)
    for label, old, new in r.moved:
        typer.echo(f"  moved   {label}: {old} → {new}")
    for label, path in r.missing:
        typer.echo(f"  missing {label}: {path}")
    if r.unknown:
        typer.echo(f"  {len(r.unknown)} file(s) psort didn't put there (left alone):")
        for path in r.unknown[:20]:
            typer.echo(f"    {path}")
    if not (r.moved or r.missing):
        typer.echo("Everything is where psort expects it.")
        return
    if not apply:
        typer.echo(f"\n{len(r.moved)} moved, {len(r.missing)} missing. Run `psort reconcile --apply` to:\n"
                   "  - adopt moved files (psort then files them back in its usual place, without re-copying)\n"
                   "  - record missing photos as deleted, so they're never copied back from the inbox")
        return
    actions.refresh(cfg, conn, recluster=True)
    typer.echo(f"Adopted {len(r.moved)} moved file(s); recorded missing photos as deleted. Library is back in order.")


@app.command("empty-trash")
def empty_trash_cmd() -> None:
    """Permanently delete the photos in library/_trash (psort still won't copy them back)."""
    from . import actions

    cfg, conn = _open()
    n = conn.execute("SELECT COUNT(*) FROM deleted_photos WHERE purged = 0").fetchone()[0]
    if n and typer.confirm(f"Permanently delete {n} photo(s) in the trash?"):
        typer.echo(f"Deleted {actions.empty_trash(cfg, conn)} photo(s) for good.")
    elif not n:
        typer.echo("The trash is empty.")


@app.command("top-picks")
def top_picks_cmd(
    out: Annotated[Path | None, typer.Option(help="Also copy the top picks, flat, into this folder.")] = None,
    originals: Annotated[bool, typer.Option(help="With --out: copy the full-resolution originals instead of "
                                            "web-size JPEGs.")] = False,
) -> None:
    """Bring top_picks/ up to date with your ◆ top picks (also part of `psort run`), and optionally copy
    them to another folder for sharing or export. Existing files there are left alone."""
    cfg, conn = _open()
    _highlights(cfg, conn)
    n = conn.execute("SELECT COUNT(*) FROM top_picks").fetchone()[0]
    typer.echo(f"{n} top pick(s) in {cfg.top_picks}\nIn Windows: {windows_path(cfg.top_picks)}")
    if out is None:
        return
    if not n:
        typer.echo("No top picks yet. Click ◇ on a photo in the review UI.")
        return
    copied, skipped = highlights_mod.export_top_picks(cfg, conn, out.expanduser().resolve(), originals)
    typer.echo(f"Copied {copied} {'original' if originals else 'web-size'} file(s) to {out}"
               + (f"; {skipped} already there or missing" if skipped else ""))


@app.command("highlights")
def highlights_cmd() -> None:
    """Bring highlights/ up to date with your favorites (also part of `psort run`)."""
    cfg, conn = _open()
    _highlights(cfg, conn)
    n = conn.execute("SELECT COUNT(*) FROM highlights").fetchone()[0]
    typer.echo(f"{n} favorite(s) in {cfg.highlights}\nIn Windows: {windows_path(cfg.highlights)}")


@app.command("close-calls")
def close_calls() -> None:
    """Moments where the automatic best pick was a near tie. Worth a quick look."""
    cfg, conn = _open()
    rows = conn.execute(
        """SELECT moment_id, name, library_path, score, is_best FROM photos
           WHERE close_call = 1 ORDER BY moment_id, is_best DESC, score DESC"""
    ).fetchall()
    if not rows:
        typer.echo("No close calls.")
        return
    moment = None
    for r in rows:
        if r["moment_id"] != moment:
            moment = r["moment_id"]
            typer.echo("")
        typer.echo(f"  {'★' if r['is_best'] else ' '} {r['score']:.3f}  {r['library_path']}")
    count = len({r["moment_id"] for r in rows})
    typer.echo(f"\n{count} close call(s). ★ = current pick. The review UI will let you choose.")


@events_app.callback()
def events_list(ctx: typer.Context) -> None:
    """List suggested events (a new one starts after a long gap in shooting)."""
    if ctx.invoked_subcommand:
        return
    cfg, conn = _open()
    events = events_mod.suggest(conn, cfg.event_gap_hours)
    for e in events:
        span = e.start[:16].replace("T", " ") + (" → " + e.end[:16].replace("T", " ") if e.end != e.start else "")
        typer.echo(f"  {e.id}  {e.photos:4} photos  {span}  {events_mod.pretty(e.slug) if e.slug else ''}")
    typer.echo(f"{len(events)} events. Name one: psort events name <id> <name> [--through <id>] [--within <event>]")


@events_app.command("name")
def events_name(
    event: Annotated[str, typer.Argument(help="Event id from `psort events`.")],
    name: Annotated[str, typer.Argument(help="e.g. birthday-party (spaces become hyphens).")],
    through: Annotated[str | None, typer.Option(help="Last event id, for a multi-day event.")] = None,
    within: Annotated[str | None, typer.Option(help="A named event it's part of (one level deep), e.g. spring-vacation-2026.")] = None,
) -> None:
    """Name an event; its day folders become YYYY-MM-DD_<name> (YYYY-MM-DD_<event>/<name> when --within)."""
    cfg, conn = _open()
    try:
        slug = events_mod.name(conn, cfg.event_gap_hours, event, name, through, within)
    except events_mod.EventError as e:
        typer.secho(str(e), fg="red", err=True)
        raise typer.Exit(1) from e
    typer.echo(f"Named {slug!r}.")
    _curate(cfg, conn, dry_run=False)


@events_app.command("unname")
def events_unname(name: str) -> None:
    """Remove an event name; its folders go back to plain dates (events within it are unnamed too)."""
    cfg, conn = _open()
    try:
        events_mod.unname(conn, name)
    except events_mod.EventError as e:
        typer.secho(str(e), fg="red", err=True)
        raise typer.Exit(1) from e
    _curate(cfg, conn, dry_run=False)


@faces_app.command("scan")
def faces_scan() -> None:
    """Find faces in library photos that haven't been scanned yet (also part of `psort run`)."""
    cfg, conn = _open()
    _faces(cfg, conn)


@faces_app.command("list")
def faces_list() -> None:
    """Named people, and the biggest groups of unnamed look-alike faces."""
    cfg, conn = _open()
    people, clusters = faces_mod.summary(conn)
    typer.echo("People:" if people else "No named people yet.")
    for p in people:
        typer.echo(f"  {p['name']:20} {p['photos']:5} photos  ({p['user']} named by you, {p['auto']} auto)")
    typer.echo("Unnamed groups:" if clusters else "No unnamed faces.")
    for c in clusters:
        typer.echo(f"  group {c['cluster']:<6} {c['faces']:5} faces in {c['photos']} photos")
    if clusters:
        typer.echo("See them: psort faces crops   Name one: psort faces label <name> --group <id>")
    ignored = faces_mod.ignored_faces(conn)
    if ignored:
        typer.echo(f"{len(ignored)} face(s) ignored (not worth identifying).")


@faces_app.command("crops")
def faces_crops() -> None:
    """Write face thumbnails per person and group, to browse in File Explorer."""
    cfg, conn = _open()
    out = faces_mod.write_crops(cfg, conn)
    typer.echo(f"Face thumbnails in {out}\nIn Windows: {windows_path(out)}")


@faces_app.command("label")
def faces_label(
    name: Annotated[str, typer.Argument(help="Person's name, e.g. Steve.")],
    group: Annotated[int | None, typer.Option(help="Unnamed group id from `psort faces list`.")] = None,
    face: Annotated[list[int] | None, typer.Option(help="Face id (from a thumbnail name). Repeatable.")] = None,
) -> None:
    """Name the faces in a group (or specific faces). Similar faces get the name automatically."""
    cfg, conn = _open()
    if group is None and not face:
        typer.secho("Give --group or --face.", fg="red", err=True)
        raise typer.Exit(1)
    try:
        n = faces_mod.label(cfg, conn, name, group, face)
    except faces_mod.FaceError as e:
        typer.secho(str(e), fg="red", err=True)
        raise typer.Exit(1) from e
    auto = conn.execute(
        "SELECT COUNT(*) FROM faces f JOIN people p ON p.id = f.person_id WHERE p.name = ? AND f.label_source = 'auto'",
        (name.strip(),),
    ).fetchone()[0]
    typer.echo(f"Named {n} face(s) {name!r}; {auto} more matched automatically.")
    write_manifest(cfg, conn)


@faces_app.command("unlabel")
def faces_unlabel(face: Annotated[list[int], typer.Option(help="Face id. Repeatable.")]) -> None:
    """Remove a wrong name from specific faces."""
    cfg, conn = _open()
    faces_mod.unlabel(cfg, conn, face)
    typer.echo(f"Unlabeled {len(face)} face(s).")


@faces_app.command("ignore")
def faces_ignore(face: Annotated[list[int], typer.Option(help="Face id. Repeatable.")]) -> None:
    """Mark faces as not worth identifying (e.g. a stranger); they won't be listed again."""
    cfg, conn = _open()
    faces_mod.ignore(cfg, conn, face)
    typer.echo(f"Ignored {len(face)} face(s).")


@faces_app.command("unignore")
def faces_unignore(face: Annotated[list[int], typer.Option(help="Face id. Repeatable.")]) -> None:
    """Undo `faces ignore`."""
    cfg, conn = _open()
    faces_mod.unignore(cfg, conn, face)
    typer.echo(f"Unignored {len(face)} face(s).")
    write_manifest(cfg, conn)


@app.command("verify")
def verify_cmd(
    batch: Annotated[str | None, typer.Argument(help="Batch folder in the inbox (default: the whole inbox).")] = None,
    show_ok: Annotated[bool, typer.Option("--all", help="List safe files too.")] = False,
) -> None:
    """Report whether an inbox batch (or the whole inbox) is safe to delete."""
    cfg, conn = _open()
    _warn_missing_inboxes(cfg)
    try:
        results = verify(cfg, conn, batch)
    except FileNotFoundError as e:
        typer.secho(str(e), fg="red", err=True)
        raise typer.Exit(1) from e
    problems = [r for r in results if not r.ok]
    for r in results if show_ok else problems:
        typer.echo(f"{'✅' if r.ok else '⚠️ '} {r.path}  —  {r.message}")
    if problems:
        typer.secho(f"{len(problems)} of {len(results)} files are NOT copied anywhere yet. Don't delete.", fg="yellow")
        raise typer.Exit(2)
    what = repr(batch) if batch else "The whole inbox"
    typer.secho(f"All {len(results)} files are copied (or are OS cache files). {what} is safe to delete.", fg="green")


def _say(p: "Progress | None"):
    return p.echo if p else typer.echo


def _warn_missing_inboxes(cfg: Config) -> None:
    for position, root in config_mod.missing_inboxes(cfg):
        typer.secho(f"Inbox {position} not found, skipped: {root}. Keep its entry in place in "
                    "paths.inboxes (positions matter); fix the path with `psort relocate`.", fg="yellow")


def _ingest(cfg: Config, conn: sqlite3.Connection, p: "Progress | None" = None, files=None) -> None:
    say = _say(p)
    try:
        s = ingest(cfg, conn, log=say, files=files,
                   progress=(lambda d, t: p.update(d, t, "files")) if p else None,
                   inbox_event=say)
    except FileNotFoundError as e:
        typer.secho(str(e), fg="red", err=True)
        raise typer.Exit(1) from e
    say(
        f"Ingest: {s.new_photos} new, {s.duplicates} exact duplicates, {s.unchanged} unchanged, "
        f"{s.others} other files, {s.errors} unreadable"
        + (f", {s.deleted} you deleted before (not copied)" if s.deleted else "")
    )
    if s.empty:
        say(f"Empty files: {s.empty} skipped (0 bytes, nothing to keep)")
    if s.arriving:
        say(typer.style(f"{s.arriving} file(s) still arriving (changed in the last {cfg.settle_seconds:.0f}s): "
                        "left for the next run.", fg="yellow"))
    if s.recovered:
        say(f"{s.recovered} previously unreadable file(s) read fine now and moved out of unsorted_files.")
    if s.replaced:
        say(f"{s.replaced} file(s) changed since last seen (e.g. a copy finished): old copies cleaned up.")
    if s.redated:
        say(f"Dated {s.redated} earlier undated photo(s) from their folder names")
    if s.rich_packages:
        say(f"Rich Capture: {s.rich_packages} package(s), {s.rich_frames} frame(s) added as photos")
    if s.new_videos or s.live_clips:
        say(f"Videos: {s.new_videos} new, {s.live_clips} Live Photo clip(s) kept beside their photos")


def _cluster(cfg: Config, conn: sqlite3.Connection, p: "Progress | None" = None) -> None:
    moments = cluster(cfg, conn)
    copies = conn.execute("SELECT COUNT(*) FROM photos WHERE duplicate_of IS NOT NULL").fetchone()[0]
    _say(p)(f"Moments: {moments} ({copies} visual duplicates set aside in _duplicates)")


def _highlights(cfg: Config, conn: sqlite3.Connection, p: "Progress | None" = None, shas: set[str] | None = None) -> None:
    s = highlights_mod.sync(cfg, conn, log=_say(p), shas=shas)
    if s.written or s.moved or s.removed:
        _say(p)(f"Highlights: {s.written} written, {s.moved} moved, {s.removed} removed → {cfg.highlights}")
    if (t := s.top) and (t.written or t.moved or t.removed):
        _say(p)(f"Top picks: {t.written} written, {t.moved} moved, {t.removed} removed → {cfg.top_picks}")


def _faces(cfg: Config, conn: sqlite3.Connection, p: "Progress | None" = None) -> None:
    scanned = faces_mod.scan(cfg, conn, log=_say(p), progress=(lambda d, t: p.update(d, t, "photos")) if p else None)
    if scanned is None:
        _say(p)("Faces: recognition model not downloaded (run `psort fetch-models`).")
        return
    faces_mod.assign(cfg, conn)
    _say(p)(f"Faces: scanned {scanned} new photos")
    missing = []
    if not cfg.expression_model.exists():
        missing.append("smile/expression")
    if not cfg.semantic_model.exists():
        missing.append("semantic")
    if missing:
        _say(p)("Optional models missing (" + ", ".join(missing) + "); run `psort fetch-models`.")
    write_manifest(cfg, conn)


def _curate(cfg: Config, conn: sqlite3.Connection, dry_run: bool, p: "Progress | None" = None,
            moments: set[str] | None = None) -> None:
    say = _say(p)
    s = curate(cfg, conn, dry_run=dry_run, log=say, progress=(lambda d, t: p.update(d, t, "photos")) if p else None,
               moments=moments)
    prefix = "Would curate" if dry_run else "Curate"
    say(f"{prefix}: {s.copied} copied, {s.moved} moved, {s.unchanged} unchanged")
    if s.repaired:
        say(f"Repaired: {s.repaired} photo(s) found left behind by an interrupted move, now in place")
    if s.videos_copied or s.videos_moved:
        say(f"{prefix} videos: {s.videos_copied} copied, {s.videos_moved} moved → {cfg.videos}")
    if s.clips_copied:
        say(f"{prefix} Live Photo clips / Rich Capture packages: {s.clips_copied} copied beside their photos")
    if s.others_copied:
        say(f"{prefix} other files: {s.others_copied} copied → {cfg.unsorted}")
    if s.missing:
        say(typer.style(f"{len(s.missing)} photos have no library copy and their inbox files are gone: "
                        + ", ".join(s.missing[:10]), fg="red"))
    if not dry_run:
        write_manifest(cfg, conn)
