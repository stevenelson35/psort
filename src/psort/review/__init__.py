"""Local review UI (DESIGN.md §6). Runs on 127.0.0.1 only; never exposed to the network."""

import atexit
import calendar as calendar_mod
import json
import os
import secrets
import threading
import sqlite3
from collections import Counter, defaultdict
from datetime import date as calendar_date
from datetime import datetime
from pathlib import Path

from flask import (Flask, abort, flash, g, jsonify, make_response, redirect, render_template, render_template_string,
                   request, send_file, url_for)
from PIL import Image
from werkzeug.exceptions import HTTPException

from .. import actions
from .. import backup as backup_mod
from .. import daystatus
from .. import export as export_mod
from .. import events as events_mod
from .. import faces as faces_mod
from .. import videos as videos_mod
from .. import blog as blog_mod
from .. import suggestions as suggestions_mod
from .. import guided as guided_mod
from .. import ranking as ranking_mod
from ..config import DEFAULT_CONFIG_PATH, Config
from ..dates import NO_TIME, UNCERTAIN, sql_in
from ..db import connect
from ..library import write_manifest
from ..imaging import to_rgb, upright
from ..winpath import windows_path

THUMB_SIZES = {320, 1280}
GROUP_PAGE_LIMIT = 400  # faces shown at once on a group's page
MANIFEST_DELAY = 4.0  # seconds after the last change before manifest.json (~10 MB) is rewritten
BACKUP_DIR = Path.home() / "psort-backups"  # where `psort backup` / the Backup page save archives
EVENT_PREVIEW = 8  # thumbnails in an event's preview strip, spread across its time range
MAX_DAY_THUMBS = 12  # pinned moment thumbnails shown per day on the Library page; the rest are counted
MONTH_COVER = 6  # photos in a month's cover collage on the Library page
LIBRARY_VIEWS = ("grouped", "list", "calendar", "favorites", "top", "private")
GALLERY_VIEWS = ("favorites", "top", "private")  # Library views that show just those photos
LOCAL_HOSTS = {"127.0.0.1", "localhost"}


def create_app(cfg: Config, config_path: Path | None = None) -> Flask:
    app = Flask(__name__)
    config_path = config_path or DEFAULT_CONFIG_PATH
    token = secrets.token_urlsafe(32)
    app.secret_key = token
    # A global, not just template context: macros imported from _macros.html can't see context.
    app.jinja_env.globals["csrf"] = token

    def db() -> sqlite3.Connection:
        if "db" not in g:
            g.db = connect(cfg.db_path)
        return g.db

    startup = connect(cfg.db_path)
    try:
        daystatus.backfill(startup)
    finally:
        startup.close()

    # manifest.json is big and lives on OneDrive: write it once things go quiet, not on every click.
    pending = {"timer": None}
    pending_lock = threading.Lock()

    def write_manifest_now():
        with pending_lock:
            pending["timer"] = None
        conn = connect(cfg.db_path)
        try:
            write_manifest(cfg, conn)
        finally:
            conn.close()

    def manifest_later():
        with pending_lock:
            if pending["timer"]:
                pending["timer"].cancel()
            pending["timer"] = threading.Timer(MANIFEST_DELAY, write_manifest_now)
            pending["timer"].daemon = True
            pending["timer"].start()

    def flush_manifest():
        with pending_lock:
            timer, pending["timer"] = pending["timer"], None
        if timer:
            timer.cancel()
            write_manifest_now()

    atexit.register(flush_manifest)  # Ctrl+C on `psort review` still leaves an up-to-date manifest
    app.flush_manifest = flush_manifest

    # One change at a time: Flask serves requests on threads, and two quick clicks (or a click while
    # an earlier one is still moving files) must not interleave database updates and file moves.
    change_lock = threading.Lock()

    @app.before_request
    def one_change_at_a_time():
        if request.method == "POST":
            change_lock.acquire()
            g.holds_change_lock = True
            # Only while holding the lock: a GET finishing on another thread mustn't switch it back.
            actions.manifest_later = manifest_later

    @app.teardown_request
    def release_change_lock(_exc):
        if g.pop("holds_change_lock", False):
            actions.manifest_later = None
            change_lock.release()

    @app.teardown_appcontext
    def close_db(_exc):
        if (conn := g.pop("db", None)) is not None:
            conn.close()

    @app.before_request
    def guard():
        # A web page elsewhere can't use this app: the Host check defeats DNS rebinding,
        # and every change needs the per-launch token embedded in our own forms.
        if request.host.split(":")[0] not in LOCAL_HOSTS:
            abort(403)
        if request.method == "POST" and not secrets.compare_digest(request.form.get("csrf", ""), token):
            # Usually a page left open from before `psort review` was restarted.
            return (
                "<p>This page is out of date (psort review was restarted since it loaded). "
                "Go back, reload the page, and try again.</p>",
                403,
            )

    @app.context_processor
    def nav():
        conn = db()
        one = lambda sql: conn.execute(sql).fetchone()[0]  # noqa: E731
        return {
            "counts": {
                "close_calls": one("SELECT COUNT(DISTINCT moment_id) FROM photos WHERE close_call = 1"),
                "undated": one(f"SELECT COUNT(*) FROM photos WHERE date_source IN {sql_in(UNCERTAIN)}"),
                "tray": one("SELECT COUNT(*) FROM tray"),
                "favorites": one("SELECT COUNT(*) FROM favorites"),
                "trash": one("SELECT COUNT(*) FROM deleted_photos WHERE purged = 0"),
                "videos": one("SELECT COUNT(*) FROM videos WHERE library_path IS NOT NULL"),
                "unnamed_groups": one("SELECT COUNT(DISTINCT cluster) FROM faces WHERE cluster IS NOT NULL"),
                "suggestions": one("SELECT COUNT(*) FROM photo_suggestions WHERE status = 'pending'"),
            },
        }

    def back(default: str):
        """Redirect to the ?next= page if it's one of ours."""
        target = request.form.get("next") or default
        if not target.startswith("/") or target.startswith("//"):
            target = default
        return redirect(target)

    def wants_json() -> bool:
        """The day page's script sends clicks with fetch() and updates the page in place."""
        return request.headers.get("X-Requested-With") == "fetch"

    def fail(message: str, default: str, status: int = 400):
        if wants_json():
            return jsonify(ok=False, error=message), status
        flash(message, "error")
        return back(default)

    def act(fn, *args, default="/"):
        try:
            fn(*args)
        except (actions.ActionError, events_mod.EventError, faces_mod.FaceError, FileExistsError,
                backup_mod.BackupError) as e:
            return fail(str(e), default)
        if wants_json():
            return jsonify(ok=True)
        return back(default)

    @app.errorhandler(Exception)
    def handle_unexpected_error(e):
        # Flask hides the real cause behind a bare "Internal Server Error" when debug is off.
        # Log it to the terminal running `psort review` and show something actionable instead.
        if isinstance(e, HTTPException):
            return e
        app.logger.exception("Unhandled error on %s %s", request.method, request.path)
        message = f"Something went wrong ({type(e).__name__}: {e}). Full details were printed to the terminal."
        if request.method == "POST":
            return fail(message, "/", 500)
        return render_template("error.html", message=message), 500

    # ---- Browsing ----

    @app.get("/")
    def index():
        view = request.args.get("view") or request.cookies.get("psort-library-view") or "grouped"
        if view not in LIBRARY_VIEWS:
            view = "grouped"
        all_folders = folders(db())
        stats = db().execute(
            "SELECT COUNT(*) AS photos, COUNT(DISTINCT moment_id) AS moments FROM photos WHERE library_path IS NOT NULL"
        ).fetchone()
        # Progress across the whole library: reviewable folders are ones with a known day.
        reviewable = [f for f in all_folders if f["day"]]
        progress = {
            "folders": len(reviewable),
            "folders_done": sum(1 for f in reviewable if f["reviewed"]),
            "photos": sum(f["photos"] for f in reviewable),
            "photos_done": sum(f["photos"] for f in reviewable if f["reviewed"]),
        }
        thumbs = defaultdict(list)
        for r in db().execute(
            """SELECT p.sha256, p.name, p.library_path, p.moment_id FROM library_pins lp
               JOIN photos p ON p.moment_id = lp.moment_id AND p.is_best = 1
               WHERE p.library_path IS NOT NULL ORDER BY p.taken_at, p.name"""
        ):
            thumbs[folder_key(r["library_path"])].append(r)
        overview = library_overview(db(), all_folders, with_calendar=view == "calendar")
        picks = dict(db().execute("SELECT COUNT(*) AS favorites, COALESCE(SUM(top), 0) AS top FROM favorites f "
                                   "JOIN photos p ON p.sha256 = f.sha256 WHERE p.library_path IS NOT NULL").fetchone())
        picks["private"] = db().execute(
            "SELECT COUNT(*) FROM photos WHERE private = 1 AND library_path IS NOT NULL").fetchone()[0]
        gallery = picks_gallery(db(), view) if view in GALLERY_VIEWS else None
        resp = make_response(render_template(
            "index.html", overview=overview, stats=stats, progress=progress, thumbs=thumbs, gallery=gallery,
            picks=picks, max_thumbs=MAX_DAY_THUMBS, view=view,
            todo_count=progress["folders"] - progress["folders_done"]))
        if request.args.get("view") in LIBRARY_VIEWS:
            resp.set_cookie("psort-library-view", view, max_age=365 * 86400, samesite="Lax")
        return resp

    @app.get("/folder/<path:key>")
    def folder(key):
        all_folders = folders(db())
        keys = [f["key"] for f in all_folders]
        if key not in keys:
            abort(404)
        i = keys.index(key)
        info = all_folders[i]
        todo = [f["key"] for f in all_folders if f["day"] and not f["reviewed"]]
        nav = {
            "prev": keys[i - 1] if i > 0 else None,
            "next": keys[i + 1] if i + 1 < len(keys) else None,
            "prev_todo": next((k for k in reversed(todo) if k < key), None),
            "next_todo": next((k for k in todo if k > key), None),
        }
        prefix = key + "/"
        photos, photo_people = day_cards(db(), key)
        people = sorted({name for names in photo_people.values() for name in names})
        videos = db().execute(
            "SELECT * FROM videos WHERE substr(library_path, 1, ?) = ? ORDER BY taken_at, name",
            (len(prefix), prefix),
        ).fetchall()
        pinned = {r[0] for r in db().execute("SELECT moment_id FROM library_pins")}
        guided = request.args.get("guided") == "1"
        guided_date = request.args.get("today") or None
        guided_next = guided_mod.next_after(
            db(), all_folders, key, guided_mod.reference_date(guided_date)
        ) if guided else None
        return render_template("folder.html", info=info, photos=photos, videos=videos,
                               people=people, photo_people=photo_people, nav=nav, pinned=pinned,
                               tag_choices=actions.tag_choices(db()) or actions.SUGGESTED_TAGS,
                               guided=guided, guided_next=guided_next, guided_date=guided_date)

    @app.get("/folder/<path:key>/cards")
    def folder_cards(key):
        """The day page's cards for some moments (?m=<moment id>, repeated), after a click changed
        them, plus the day's new counts. A moment that's gone (combined away) has no cards."""
        moment_ids = request.args.getlist("m")
        photos, photo_people = day_cards(db(), key, moment_ids)
        pinned = {r[0] for r in db().execute("SELECT moment_id FROM library_pins")}
        html = render_template_string(
            '{% from "_day_card.html" import day_card %}'
            "{% for p in photos %}{{ day_card(p, photo_people, pinned, day_url) }}{% endfor %}",
            photos=photos, photo_people=photo_people, pinned=pinned, day_url=url_for("folder", key=key))
        prefix = key + "/"
        counts = db().execute("SELECT COUNT(DISTINCT moment_id), COUNT(*) FROM photos WHERE substr(library_path, 1, ?) = ?",
                              (len(prefix), prefix)).fetchone()
        return jsonify(html=html, moments=counts[0], photos=counts[1])

    @app.post("/moment/<moment_id>/pin")
    def pin_moment(moment_id):
        return act(actions.set_pin, db(), moment_id, bool(request.form.get("pinned")))

    @app.get("/moment/<moment_id>")
    def moment(moment_id):
        shots = db().execute(
            f"""SELECT {CARD_COLUMNS}, p.sharpness, p.exposure, p.faces, p.score, p.user_best, p.taken_at,
                       p.face_quality, p.subject_sharpness, p.composition, p.saliency,
                       p.edge_truncation, p.horizon_tilt, p.score_reasons,
                       p.date_source, p.camera
                FROM photos p WHERE p.moment_id = ? ORDER BY p.is_best DESC, p.score DESC""",
            (moment_id,),
        ).fetchall()
        if not shots:
            abort(404)
        shas = [s["sha256"] for s in shots]
        marks = ",".join("?" * len(shas))
        detected_faces = defaultdict(list)
        for face in db().execute(
            f"""SELECT f.id, f.sha256, f.label_source, f.similarity, f.ignored, f.expression,
                       f.expression_confidence, f.smile, pe.name AS person_name
                FROM faces f LEFT JOIN people pe ON pe.id = f.person_id
                WHERE f.sha256 IN ({marks}) ORDER BY f.id""",
            shas,
        ):
            detected_faces[face["sha256"]].append(face)
        people = [r["name"] for r in db().execute("SELECT name FROM people ORDER BY name")]
        moment_tags = [r[0] for r in db().execute(
            "SELECT DISTINCT t.tag FROM tags t JOIN photos p ON p.sha256 = t.sha256 WHERE p.moment_id = ? ORDER BY t.tag",
            (moment_id,))]
        return render_template("moment.html", shots=shots, moment_id=moment_id,
                               folder_key=folder_key(shots[0]["library_path"]),
                               detected_faces=detected_faces, face_people=people, moment_tags=moment_tags,
                               tag_choices=actions.tag_choices(db()) or actions.SUGGESTED_TAGS)

    @app.get("/close-calls")
    def close_calls():
        rows = db().execute(
            f"""SELECT {CARD_COLUMNS}, p.score, p.moment_id FROM photos p WHERE p.close_call = 1
                ORDER BY p.taken_at"""
        ).fetchall()
        moments = defaultdict(list)
        for r in rows:
            moments[r["moment_id"]].append(r)
        for shots in moments.values():
            shots.sort(key=lambda r: (-r["is_best"], -r["score"]))
        return render_template("close_calls.html", moments=moments)

    @app.get("/suggestions")
    def suggestions_page():
        rows = suggestions_mod.pending(db())
        by_kind = {
            "day": [r for r in rows if r["kind"] == "day"],
            "favorite": [r for r in rows if r["kind"] == "favorite"],
            "top": [r for r in rows if r["kind"] == "top"],
        }
        return render_template("suggestions.html", suggestions=rows, by_kind=by_kind,
                               ranking=ranking_mod.summary(db()),
                               recommendation_models={
                                   kind: ranking_mod.recommendation_summary(db(), kind)
                                   for kind in ranking_mod.RECOMMENDATION_KINDS
                               })

    @app.get("/guided")
    def guided_review():
        today = guided_mod.reference_date(request.args.get("today"))
        items = guided_mod.queue(db(), folders(db()), today)
        return render_template("guided.html", items=items, today=today)

    @app.get("/guided/start")
    def guided_start():
        today = guided_mod.reference_date(request.args.get("today"))
        items = guided_mod.queue(db(), folders(db()), today, limit=1)
        if not items:
            flash("Every reviewable day has been reviewed.")
            return redirect(url_for("index"))
        args = {"guided": "1"}
        if request.args.get("today"):
            args["today"] = request.args["today"]
        return redirect(url_for("folder", key=items[0]["key"], **args))

    @app.post("/suggestions/refresh")
    def refresh_suggestions():
        ranking_mod.train(db())
        for kind in ranking_mod.RECOMMENDATION_KINDS:
            ranking_mod.train_recommendation(db(), kind)
        count = suggestions_mod.refresh(db())
        flash(f"Updated {count} recommendation(s). Nothing was applied.")
        return back("/suggestions")

    @app.post("/suggestions/<sha>/<kind>/accept")
    def accept_suggestion(sha, kind):
        return act(actions.accept_suggestion, cfg, db(), sha, kind, default="/suggestions")

    @app.post("/suggestions/<sha>/<kind>/dismiss")
    def dismiss_suggestion(sha, kind):
        return act(actions.dismiss_suggestion, db(), sha, kind, default="/suggestions")

    @app.get("/videos")
    def videos():
        rows = db().execute("SELECT * FROM videos WHERE library_path IS NOT NULL ORDER BY taken_at, name").fetchall()
        by_folder = defaultdict(list)
        for r in rows:
            by_folder[folder_key(r["library_path"])].append(r)
        return render_template("videos.html", by_folder=dict(sorted(by_folder.items(), reverse=True)),
                               root=windows_path(cfg.videos))

    @app.get("/poster/<sha>.jpg")
    def video_poster(sha):
        row = db().execute("SELECT library_path FROM videos WHERE sha256 = ?", (sha,)).fetchone()
        if row is None or row["library_path"] is None:
            abort(404)
        out = videos_mod.poster(cfg, sha, row["library_path"])
        if out is None:
            abort(404)
        return send_file(out, mimetype="image/jpeg", max_age=86400)

    @app.get("/video/<sha>")
    def video_file(sha):
        row = db().execute("SELECT library_path FROM videos WHERE sha256 = ?", (sha,)).fetchone()
        if row is None or row["library_path"] is None or not (cfg.videos / row["library_path"]).exists():
            abort(404)
        # conditional=True answers Range requests, so the browser can seek.
        return send_file(cfg.videos / row["library_path"], conditional=True, max_age=0)

    @app.get("/undated")
    def undated():
        photos = db().execute(
            f"""SELECT {CARD_COLUMNS}, p.taken_at, p.date_source FROM photos p
                WHERE p.date_source IN {sql_in(UNCERTAIN)} ORDER BY p.taken_at, p.name"""
        ).fetchall()
        return render_template("undated.html", photos=photos)

    def blog_settings():
        try:
            return blog_mod.settings(config_path)
        except blog_mod.BlogError:
            return None

    @app.get("/tray")
    def tray():
        photos = db().execute(
            f"""SELECT {CARD_COLUMNS}, p.taken_at FROM photos p JOIN tray t ON t.sha256 = p.sha256
                ORDER BY t.position, p.taken_at, p.name"""
        ).fetchall()
        posts = db().execute(
            "SELECT post, COUNT(*) AS photos, MAX(exported_at) AS last FROM exports GROUP BY post ORDER BY last DESC LIMIT 10"
        ).fetchall()
        s = blog_settings()
        draft = blog_mod.load_draft(db())
        if s and not draft.author:
            draft.author = s.default_author
        return render_template("tray.html", photos=photos, posts=posts, outbox=windows_path(cfg.outbox),
                               draft=draft, blog=s, choices=blog_mod.blog_choices(s) if s else None,
                               first_date=photos[0]["taken_at"][:10] if photos else "")

    @app.post("/tray/<sha>/move")
    def tray_move(sha):
        return act(actions.move_in_tray, db(), sha, request.form.get("step", 0, type=int), default="/tray")

    @app.post("/tray/compose")
    def tray_compose():
        f = request.form
        shas = [r["sha256"] for r in db().execute("SELECT sha256 FROM tray")]
        draft = blog_mod.Draft(
            **{k: f.get(k, "") for k in ("title", "author", "categories", "tags", "top_text", "youtube_id",
                                         "bottom_text", "quote", "quote_attribution", "existing_post", "post_date")},
            captions={sha: {"text_before": f.get(f"text_before_{sha}", ""), "alt": f.get(f"alt_{sha}", "")}
                      for sha in shas},
        )
        blog_mod.save_draft(db(), draft)
        action = f.get("action", "save")
        if action == "save":
            flash("Draft saved.", "ok")
            return redirect(url_for("tray"))
        s = blog_settings()
        if s is None:
            flash("Publishing isn't set up yet: run `psort blog-login` in a terminal first.", "error")
            return redirect(url_for("tray"))
        try:
            photos = blog_mod.tray_photos(db())
            filename = blog_mod.post_filename(draft, photos)
            if action == "preview":
                existing = (s.posts_dir / filename).read_text() if draft.existing_post and (s.posts_dir / filename).exists() else None
                text = blog_mod.render_post(draft, photos, existing)
                return render_template("publish.html", mode="preview", filename=filename, text=text,
                                       url=blog_mod.post_url(s, filename, text), log=[])
            result = blog_mod.publish(cfg, db(), s, dry_run=(action == "dryrun"))
        except (blog_mod.BlogError, FileExistsError, OSError) as e:
            flash(str(e), "error")
            return redirect(url_for("tray"))
        return render_template("publish.html", mode=action, filename=result.filename, text=result.text,
                               url=result.url, log=result.log, staged=windows_path(result.staged))

    # ---- Decisions ----

    @app.post("/tray/export")
    def tray_export():
        try:
            result = export_mod.export(cfg, db(), request.form.get("post", ""))
        except (export_mod.ExportError, events_mod.EventError) as e:
            flash(str(e), "error")
            return redirect(url_for("tray"))
        flash(f"Exported {len(result.files)} photo(s) to {windows_path(result.folder)}. "
              "Upload them from there with blogupdate.html.", "ok")
        return redirect(url_for("tray"))

    @app.post("/photo/<sha>/best")
    def best(sha):
        return act(actions.pick_best, cfg, db(), sha)

    # ---- Tags ----

    def tag_response(moment_ids: list[str], default: str):
        """Tag (or untag) moments from a day or moment page; the day page's script gets JSON and refreshes the cards."""
        tag, add = request.form.get("tag", ""), request.form.get("mode", "add") != "remove"
        try:
            n = actions.tag_moments(cfg, db(), moment_ids, tag, add)
        except actions.ActionError as e:
            return fail(str(e), default)
        clean = actions.clean_tag(tag)
        message = f"{'Tagged' if add else 'Removed the tag from'} {n} moment{'' if n == 1 else 's'}: {clean}"
        if wants_json():
            return jsonify(ok=True, moments=n, tag=clean, message=message)
        flash(message, "ok")
        return back(default)

    @app.post("/folder/<path:key>/tag")
    def tag_folder_moments(key):
        shas = request.form.getlist("photo")
        ids = [r[0] for r in db().execute(
            f"SELECT DISTINCT moment_id FROM photos WHERE sha256 IN ({','.join('?' * len(shas)) or 'NULL'})", shas)]
        return tag_response(ids, url_for("folder", key=key))

    @app.post("/moment/<moment_id>/tag")
    def tag_moment(moment_id):
        return tag_response([moment_id], url_for("moment", moment_id=moment_id))

    @app.get("/tags")
    def tags_page():
        """Your tags: the fixed set (chips) to manage, every tag in use with how many moments, and one tag's moments
        (best shot of each, or only the favorites), by month, each linking to its moment and day."""
        conn = db()
        tag = request.args.get("tag", "").strip().lower()
        favorites_only = request.args.get("favorites") == "1"
        tag_counts = conn.execute(
            """SELECT t.tag, COUNT(DISTINCT p.moment_id) AS moments FROM tags t JOIN photos p ON p.sha256 = t.sha256
               WHERE p.library_path IS NOT NULL GROUP BY t.tag ORDER BY t.tag""").fetchall()
        months: dict[str, list] = {}
        if tag:
            if favorites_only:
                rows = conn.execute(
                    f"""SELECT {CARD_COLUMNS}, p.taken_at FROM photos p JOIN favorites fv ON fv.sha256 = p.sha256
                        WHERE p.library_path IS NOT NULL AND EXISTS (SELECT 1 FROM tags t WHERE t.sha256 = p.sha256 AND t.tag = ?)
                        ORDER BY p.taken_at, p.name""", (tag,)).fetchall()
            else:
                rows = conn.execute(
                    f"""SELECT {CARD_COLUMNS}, p.taken_at FROM photos p
                        WHERE p.is_best = 1 AND p.duplicate_of IS NULL AND p.library_path IS NOT NULL
                          AND EXISTS (SELECT 1 FROM tags t JOIN photos m ON m.sha256 = t.sha256
                                      WHERE t.tag = ? AND m.moment_id = p.moment_id)
                        ORDER BY p.taken_at, p.name""", (tag,)).fetchall()
            for r in rows:
                key = "Undated" if r["library_path"].startswith("_undated/") else month_label(r["library_path"].split("/")[1][:7])
                months.setdefault(key, []).append(r)
        choices = actions.tag_choices(conn)
        return render_template("tags.html", tag=tag, favorites_only=favorites_only, tag_counts=tag_counts, months=months,
                               choices=choices, suggested=[t for t in actions.SUGGESTED_TAGS if t not in choices],
                               folder_key=folder_key, pretty_folder=pretty_folder,
                               total=sum(len(v) for v in months.values()))

    @app.post("/tags/choices")
    def tag_choices_edit():
        """Add tags to your fixed set (one, or several separated by commas), or take one off."""
        def run():
            if request.form.get("remove"):
                actions.remove_tag_choice(db(), request.form["remove"])
            else:
                for t in request.form.get("add", "").split(","):
                    if t.strip():
                        actions.add_tag_choice(db(), t)
        return act(run, default=url_for("tags_page"))

    @app.post("/folder/<path:key>/combine")
    def combine_moments(key):
        shas = request.form.getlist("photo")
        if not shas:
            return fail("Select best shots from at least two moments to combine them.", url_for("folder", key=key))
        marks = ",".join("?" * len(set(shas)))
        rows = db().execute(
            f"SELECT sha256, library_path, is_best FROM photos WHERE sha256 IN ({marks})", sorted(set(shas))
        ).fetchall()
        prefix = key + "/"
        if len(rows) != len(set(shas)) or any(not r["is_best"] or not r["library_path"].startswith(prefix)
                                              for r in rows):
            return fail("Choose best-shot cards from this day only.", url_for("folder", key=key))
        if wants_json():
            # The day page offers Undo (a drag onto the wrong photo is easy), so send back what it needs.
            undo = actions.moments_snapshot(db(), shas)
            try:
                n = actions.combine_moments(cfg, db(), shas)
            except actions.ActionError as e:
                return fail(str(e), url_for("folder", key=key))
            return jsonify(ok=True, combined=n, undo=json.dumps(undo))
        return act(actions.combine_moments, cfg, db(), shas, default=url_for("folder", key=key))

    @app.post("/folder/<path:key>/uncombine")
    def uncombine_moments(key):
        try:
            snapshot = json.loads(request.form.get("undo", ""))
        except ValueError:
            return fail("Nothing to undo.", url_for("folder", key=key))
        return act(actions.restore_moments, cfg, db(), snapshot, default=url_for("folder", key=key))

    @app.post("/moment/<moment_id>/split")
    def split_moment(moment_id):
        return act(actions.split_moment, cfg, db(), moment_id, request.form.getlist("photo"),
                   default=url_for("moment", moment_id=moment_id))

    @app.post("/moment/<moment_id>/auto")
    def auto(moment_id):
        return act(actions.clear_pick, cfg, db(), moment_id)

    @app.post("/photos/delete")
    def delete_photos():
        def run():
            n = actions.delete_photos(cfg, db(), request.form.getlist("photo"))
            flash(f"Moved {n} photo(s) to the trash. Restore them from the Trash page if that was a mistake.", "ok")
        return act(run)

    @app.get("/trash")
    def trash_page():
        rows = db().execute("SELECT * FROM deleted_photos WHERE purged = 0 ORDER BY deleted_at DESC").fetchall()
        gone = db().execute("SELECT COUNT(*) FROM deleted_photos WHERE purged = 1").fetchone()[0]
        return render_template("trash.html", photos=rows, gone=gone, trash=windows_path(cfg.library / "_trash"))

    @app.post("/trash/<sha>/restore")
    def trash_restore(sha):
        return act(actions.restore_photo, cfg, db(), sha, default="/trash")

    @app.post("/trash/empty")
    def trash_empty():
        def run():
            flash(f"Deleted {actions.empty_trash(cfg, db())} photo(s) for good.", "ok")
        return act(run, default="/trash")

    @app.get("/backup")
    def backup_page():
        return render_template(
            "backup.html", config_dir=config_path.parent, state_dir=cfg.state_dir, out_dir=BACKUP_DIR,
            backups=backup_mod.list_backups(BACKUP_DIR),
        )

    @app.post("/backup")
    def backup_create():
        def run():
            archive = backup_mod.create_backup(config_path, cfg, BACKUP_DIR, bool(request.form.get("include_caches")))
            flash(f"Backed up to {archive}", "ok")
        return act(run, default=url_for("backup_page"))

    @app.get("/trash/thumb/<sha>.jpg")
    def trash_thumb(sha):
        row = db().execute("SELECT trash_path FROM deleted_photos WHERE sha256 = ?", (sha,)).fetchone()
        if row is None or not row["trash_path"] or not (cfg.library / row["trash_path"]).exists():
            abort(404)
        return send_file(_thumbnail(cfg, cfg.library / row["trash_path"], sha, 320), mimetype="image/jpeg")

    @app.post("/photo/<sha>/favorite")
    def favorite(sha):
        return act(actions.toggle_favorite, cfg, db(), sha)

    @app.post("/photo/<sha>/top")
    def top_pick(sha):
        return act(actions.toggle_top_pick, cfg, db(), sha)

    @app.post("/photo/<sha>/private")
    def private(sha):
        return act(actions.toggle_private, cfg, db(), sha)

    @app.get("/favorites")
    def favorites():
        year = request.args.get("year", "")
        person = request.args.get("person", "")
        top = request.args.get("top", "") == "1"
        rows = db().execute(
            f"""SELECT {CARD_COLUMNS}, p.taken_at, h.path AS highlight FROM photos p
                JOIN favorites fav ON fav.sha256 = p.sha256
                LEFT JOIN highlights h ON h.sha256 = p.sha256
                WHERE (? = 0 OR fav.top = 1) AND (? = '' OR substr(p.taken_at, 1, 4) = ?)
                  AND (? = '' OR EXISTS (SELECT 1 FROM faces f JOIN people pe ON pe.id = f.person_id
                                         WHERE f.sha256 = p.sha256 AND pe.name = ?))
                ORDER BY p.taken_at DESC, p.name""",
            (int(top), year, year, person, person),
        ).fetchall()
        years = [r[0] for r in db().execute(
            "SELECT DISTINCT substr(p.taken_at, 1, 4) FROM photos p JOIN favorites f ON f.sha256 = p.sha256 ORDER BY 1 DESC")]
        people = [r[0] for r in db().execute(
            """SELECT DISTINCT pe.name FROM favorites fav JOIN faces f ON f.sha256 = fav.sha256
               JOIN people pe ON pe.id = f.person_id ORDER BY pe.name""")]
        return render_template("favorites.html", photos=rows, years=years, people=people, year=year, person=person, top=top,
                               root=windows_path(cfg.highlights), library=windows_path(cfg.library))

    @app.post("/photo/<sha>/tray")
    def tray_toggle(sha):
        return act(actions.toggle_tray, db(), sha)

    @app.post("/photo/<sha>/tags")
    def tags(sha):
        return act(actions.set_tags, cfg, db(), sha, request.form.get("tags", ""))

    @app.post("/photo/<sha>/date")
    def date(sha):
        try:
            when = datetime.fromisoformat(request.form.get("when", ""))
        except ValueError:
            flash("Enter a date and time.", "error")
            return back("/undated")
        return act(actions.set_date, cfg, db(), sha, when, default="/undated")

    @app.post("/undated/set-day")
    def set_day():
        try:
            day = calendar_date.fromisoformat(request.form.get("day", ""))  # `date` is a route below
        except ValueError:
            flash("Pick a date.", "error")
            return back("/undated")

        def run():
            n = actions.set_day(cfg, db(), request.form.getlist("photo"), day)
            flash(f"Set {n} photo(s) to {day:%a %-d %b %Y}.", "ok")
        return act(run, default="/undated")

    @app.post("/day/<day>/reviewed")
    def reviewed(day):
        return act(actions.toggle_reviewed, db(), day)

    # ---- Events ----

    @app.get("/events")
    def events():
        """Suggested events one month at a time (there are thousands), each with a preview strip, its days and
        people, its name or a form to name it (within a named event it falls in), and See all."""
        conn = db()
        suggested = events_mod.suggest(conn, cfg.event_gap_hours)
        ranges = events_mod.named_ranges(conn)
        by_month = Counter(e.start[:7] for e in suggested)
        years = Counter(e.start[:4] for e in suggested)
        year = request.args.get("year", "")
        if year not in years:
            year = max(years) if years else ""
        months = sorted(m for m in by_month if m.startswith(year))
        month = request.args.get("month", "")
        if month not in months:
            month = months[-1] if months else ""
        rows = []
        for i, e in enumerate(suggested):
            if e.start[:7] != month:
                continue
            overlapping = [r for r in ranges if r["start"] <= e.end and e.start <= r["end"]]
            parent = next((r for r in overlapping if not r["parent"] and r["start"] <= e.start and e.end <= r["end"]), None)
            later = [x for x in suggested[i + 1:i + 16] if not parent or x.end <= parent["end"]]
            rows.append({"event": e, "preview": event_preview(conn, e.start, e.end), "parent": parent,
                         "named": [r for r in overlapping if not r["parent"]],
                         "within": [r for r in overlapping if r["parent"]], "later": later})
        return render_template(
            "events.html", rows=rows, year=year, month=month,
            years=[(y, years[y]) for y in sorted(years, reverse=True)],
            months=[(m, month_label(m), by_month[m]) for m in months],
            named=[{**dict(r), "label": events_mod.pretty(r["slug"])} for r in ranges],
            total=len(suggested))

    @app.get("/events/preview")
    def events_preview():
        """An event's preview strip for another range: the Events page shows the whole trip as you pick "through"."""
        preview = event_preview(db(), request.args.get("start", ""), request.args.get("end", ""))
        html = render_template_string('{% from "_event_strip.html" import strip %}{{ strip(p) }}', p=preview)
        return jsonify(html=html)

    @app.get("/events/range")
    def events_range():
        """Every best shot in a time range, to check they belong together and to name some of them: a new event
        (splitting a suggestion), or one within a named event."""
        conn = db()
        start, end = request.args.get("start", ""), request.args.get("end", "")
        if not start or not end:
            abort(404)
        shots = range_shots(conn, start, end, cards=True)
        ranges = events_mod.named_ranges(conn)
        overlapping = [r for r in ranges if r["start"] <= end and start <= r["end"]]
        days: dict[str, list] = {}
        for s in shots:
            days.setdefault(s["taken_at"][:10], []).append(s)
        slugs = {s["sha256"]: events_mod.slug_for(s["taken_at"], ranges) for s in shots}
        return render_template(
            "events_range.html", start=start, end=end, days=days, count=len(shots), slugs=slugs,
            tops=[r for r in overlapping if not r["parent"]], within=[r for r in overlapping if r["parent"]],
            parent=next((r for r in overlapping if not r["parent"] and r["start"] <= start and end <= r["end"]), None),
            pretty=events_mod.pretty, day_label=lambda d: datetime.strptime(d, "%Y-%m-%d").strftime("%a %-d %b %Y"))

    @app.post("/events/name")
    def events_name():
        def run():
            events_mod.name(db(), cfg.event_gap_hours, request.form["event"], request.form.get("name", ""),
                            request.form.get("through") or None, request.form.get("within") or None)
            actions.refresh(cfg, db())
        return act(run, default="/events")

    @app.post("/events/name-photos")
    def events_name_photos():
        """Name the time from the first to the last selected photo (best shots carry their moment's alternates)."""
        shas = request.form.getlist("photo")

        def run():
            if not shas:
                raise events_mod.EventError("Select the photos that belong to the event first.")
            rows = db().execute(f"SELECT taken_at, date_source FROM photos WHERE sha256 IN ({','.join('?' * len(shas))})",
                                shas).fetchall()
            times = [r["taken_at"] for r in rows if r["date_source"] not in NO_TIME]
            if not times:
                raise events_mod.EventError("Those photos have no exact time, so they can't be placed in an event.")
            events_mod.name_range(db(), request.form.get("name", ""), min(times), max(times),
                                  request.form.get("within") or None)
            actions.refresh(cfg, db())
        return act(run, default="/events")

    @app.post("/events/unname")
    def events_unname():
        def run():
            events_mod.unname(db(), request.form.get("name", ""))
            actions.refresh(cfg, db())
        return act(run, default="/events")

    # ---- Faces ----

    @app.get("/faces")
    def faces():
        people, groups = faces_mod.summary(db(), top=40)
        samples = {g["cluster"]: faces_mod.group_faces(db(), g["cluster"])[:8] for g in groups}
        ids = {r["name"]: r["id"] for r in db().execute("SELECT id, name FROM people")}
        return render_template("faces.html", people=people, groups=groups, samples=samples, person_ids=ids)

    @app.get("/faces/group/<int:cluster>")
    def face_group(cluster):
        ids = faces_mod.group_faces(db(), cluster)
        if not ids:
            flash("That group has changed (its faces were named or regrouped).", "ok")
            return redirect(url_for("faces"))
        shown = ids[:GROUP_PAGE_LIMIT]
        moments = {r["id"]: r["moment_id"] for r in db().execute(
            f"SELECT f.id, p.moment_id FROM faces f JOIN photos p ON p.sha256 = f.sha256 "
            f"WHERE f.id IN ({','.join('?' * len(shown))})", shown)}
        people = [r["name"] for r in db().execute("SELECT name FROM people ORDER BY name")]
        return render_template("face_group.html", cluster=cluster, faces=shown, total=len(ids),
                               moments=moments, people=people)

    @app.get("/faces/person/<int:person_id>")
    def person(person_id):
        p = db().execute("SELECT * FROM people WHERE id = ?", (person_id,)).fetchone()
        if p is None:
            abort(404)
        faces = db().execute(
            """SELECT f.id, f.label_source, f.similarity, ph.moment_id FROM faces f
               JOIN photos ph ON ph.sha256 = f.sha256 WHERE f.person_id = ?
               ORDER BY f.label_source = 'user', f.similarity, ph.taken_at""",
            (person_id,),
        ).fetchall()
        return render_template("person.html", person=p, faces=faces)

    @app.post("/faces/label")
    def faces_label():
        ticked = {int(i) for i in request.form.getlist("face")}
        group = request.form.get("group", type=int)
        if group is None:
            face_ids = sorted(ticked)
        else:
            # Whole group, minus any sample face you unticked because it isn't this person.
            unticked = {int(i) for i in request.form.getlist("shown")} - ticked
            face_ids = [r["id"] for r in db().execute("SELECT id FROM faces WHERE cluster = ?", (group,))
                        if r["id"] not in unticked]
        if not face_ids:
            flash("No faces selected.", "error")
            return back("/faces")
        # Unticked faces are "not this person", so they won't be auto-matched to the name.
        unticked = sorted({int(i) for i in request.form.getlist("shown")} - ticked)
        return act(faces_mod.label, cfg, db(), request.form.get("name", ""), None, face_ids, unticked,
                   default="/faces")

    @app.post("/faces/unlabel")
    def faces_unlabel():
        ticked = sorted({int(i) for i in request.form.getlist("face")})
        if not ticked:
            flash("No faces selected.", "error")
            return back("/faces")
        return act(faces_mod.unlabel, cfg, db(), ticked, default="/faces")

    @app.post("/faces/<int:face_id>/identify")
    def face_identify(face_id):
        return act(faces_mod.identify, cfg, db(), face_id, request.form.get("name", ""), default="/")

    @app.post("/faces/ignore")
    def faces_ignore():
        ticked = sorted({int(i) for i in request.form.getlist("face")})
        if not ticked:
            flash("No faces selected.", "error")
            return back("/faces")
        return act(faces_mod.ignore, cfg, db(), ticked, default="/faces")

    @app.get("/faces/ignored")
    def faces_ignored():
        ids = [r["id"] for r in faces_mod.ignored_faces(db())]
        moments = {r["id"]: r["moment_id"] for r in db().execute(
            f"SELECT f.id, p.moment_id FROM faces f JOIN photos p ON p.sha256 = f.sha256 "
            f"WHERE f.id IN ({','.join('?' * len(ids))})", ids)} if ids else {}
        return render_template("ignored.html", faces=ids, moments=moments)

    @app.post("/faces/unignore")
    def faces_unignore():
        return act(faces_mod.unignore, cfg, db(), [int(i) for i in request.form.getlist("face")],
                   default="/faces/ignored")

    # ---- Images ----

    @app.get("/thumb/<sha>/<int:size>.jpg")
    def thumb(sha, size):
        if size not in THUMB_SIZES:
            abort(404)
        row = db().execute("SELECT library_path FROM photos WHERE sha256 = ?", (sha,)).fetchone()
        if row is None or row["library_path"] is None:
            abort(404)
        out = cfg.state_dir / "thumbs" / f"{sha}_{size}.jpg"
        if not out.exists() and not (cfg.library / row["library_path"]).exists():
            abort(404)
        return send_file(_thumbnail(cfg, cfg.library / row["library_path"], sha, size), mimetype="image/jpeg",
                         max_age=86400)

    @app.get("/clip/<sha>")
    def live_clip(sha):
        row = db().execute("SELECT library_path FROM live_clips WHERE sha256 = ?", (sha,)).fetchone()
        if row is None or row["library_path"] is None or not (cfg.library / row["library_path"]).exists():
            abort(404)
        return send_file(cfg.library / row["library_path"], conditional=True, max_age=0)

    @app.get("/face/<int:face_id>.jpg")
    def face_thumb(face_id):
        row = db().execute(
            "SELECT f.*, p.library_path FROM faces f JOIN photos p ON p.sha256 = f.sha256 WHERE f.id = ?", (face_id,)
        ).fetchone()
        if row is None or row["library_path"] is None:
            abort(404)
        out = cfg.state_dir / "facethumbs" / f"{face_id}_{row['sha256'][:12]}.jpg"
        if not out.exists():
            crop = faces_mod.crop_face(cfg, row)
            if crop is None:
                abort(404)
            _save_atomic(crop, out)
        return send_file(out, mimetype="image/jpeg", max_age=86400)

    app.jinja_env.globals["pretty_folder"] = pretty_folder
    app.jinja_env.globals["crumbs"] = crumbs
    app.jinja_env.globals["video_path"] = lambda rel: windows_path(cfg.videos / rel)
    app.jinja_env.globals["library_path"] = lambda rel: windows_path(cfg.library / rel)
    app.jinja_env.globals["highlight_path"] = lambda rel: windows_path(cfg.highlights / rel)
    app.jinja_env.globals["playable"] = lambda ext: ext.lower() in videos_mod.PLAYABLE
    app.jinja_env.filters["duration"] = _duration
    return app


# Columns every photo card needs; `p` is photos.
CARD_COLUMNS = """p.sha256, p.name, p.library_path, p.moment_id, p.is_best, p.close_call, p.width, p.height, p.private,
    (SELECT COUNT(*) FROM photos m WHERE m.moment_id = p.moment_id AND m.duplicate_of IS NULL) AS shots,
    (SELECT COUNT(*) FROM photos m WHERE m.moment_id = p.moment_id AND m.duplicate_of IS NOT NULL) AS copies,
    p.duplicate_of,
    (SELECT d.name FROM photos d WHERE d.sha256 = p.duplicate_of) AS copy_of,
    EXISTS (SELECT 1 FROM tray t WHERE t.sha256 = p.sha256) AS in_tray,
    (SELECT group_concat(name, ', ') FROM (SELECT DISTINCT pe.name FROM faces f
        JOIN people pe ON pe.id = f.person_id WHERE f.sha256 = p.sha256 ORDER BY pe.name)) AS people,
    (SELECT group_concat(tag, ', ') FROM (SELECT tag FROM tags WHERE sha256 = p.sha256 ORDER BY tag)) AS tags,
    (SELECT group_concat(post, ', ') FROM (SELECT post FROM exports WHERE sha256 = p.sha256 ORDER BY post)) AS posts,
    (SELECT c.sha256 FROM live_clips c JOIN sources s ON s.path = c.photo_path
        WHERE s.sha256 = p.sha256 LIMIT 1) AS live_clip,
    EXISTS (SELECT 1 FROM favorites fv WHERE fv.sha256 = p.sha256) AS favorite,
    EXISTS (SELECT 1 FROM favorites fv WHERE fv.sha256 = p.sha256 AND fv.top = 1) AS top_pick,
    EXISTS (SELECT 1 FROM rich_packages r JOIN sources rs ON rs.path = r.photo_path
            WHERE rs.sha256 = p.sha256) AS rich,
    (SELECT COALESCE(d.label, d.member) FROM derived_frames d WHERE d.sha256 = p.sha256) AS rich_frame"""


def day_cards(conn: sqlite3.Connection, key: str, moment_ids: list[str] | None = None) -> tuple[list, dict]:
    """A day page's cards: each moment's best shot, plus favorite or private shots that aren't
    (shown only with their filter); all of the day's, or just those of `moment_ids`. Also each
    card's identified people."""
    # Prefix match, not LIKE: folder names contain '_', which LIKE treats as a wildcard.
    prefix = key + "/"
    only, params = "", []
    if moment_ids is not None:
        only = f"AND p.moment_id IN ({','.join('?' * len(moment_ids)) or 'NULL'})"
        params = list(moment_ids)
    photos = conn.execute(
        f"""SELECT {CARD_COLUMNS} FROM photos p
            WHERE substr(p.library_path, 1, ?) = ? AND p.duplicate_of IS NULL
              AND (p.is_best = 1 OR p.private = 1
                   OR EXISTS (SELECT 1 FROM favorites fav WHERE fav.sha256 = p.sha256)) {only}
            ORDER BY p.taken_at, p.name""",
        (len(prefix), prefix, *params),
    ).fetchall()
    photo_people = defaultdict(list)
    if photos:
        shas = [p["sha256"] for p in photos]
        marks = ",".join("?" * len(shas))
        for row in conn.execute(
            f"SELECT f.sha256, pe.name FROM faces f JOIN people pe ON pe.id = f.person_id "
            f"WHERE f.sha256 IN ({marks}) ORDER BY pe.name",
            shas,
        ):
            if row["name"] not in photo_people[row["sha256"]]:
                photo_people[row["sha256"]].append(row["name"])
    return photos, photo_people


def folder_key(library_path: str) -> str:
    parts = library_path.split("/")
    return "_undated" if parts[0] == "_undated" else "/".join(parts[:2])


def pretty_folder(key: str) -> tuple[str, str]:
    """'2026/2026-07-03_birthday-party' → ('Fri 3 Jul 2026', 'birthday party')."""
    if key == "_undated":
        return "Undated", ""
    name = key.split("/")[1]
    if name.endswith("_unknown-day"):
        return datetime.strptime(name[:7], "%Y-%m").strftime("%B %Y"), "day unknown"
    day, _, slug = name.partition("_")
    return datetime.strptime(day, "%Y-%m-%d").strftime("%a %-d %b %Y"), slug.replace("-", " ")


def range_shots(conn: sqlite3.Connection, start: str, end: str, cards: bool = False) -> list[sqlite3.Row]:
    """Each moment's best shot taken within [start, end] (real times only, like events), oldest first; with
    `cards`, everything a photo card shows."""
    cols = f"{CARD_COLUMNS}, p.taken_at" if cards else "p.sha256, p.name, p.moment_id, p.library_path, p.taken_at"
    return conn.execute(
        f"""SELECT {cols} FROM photos p WHERE p.is_best = 1 AND p.duplicate_of IS NULL AND p.library_path IS NOT NULL
              AND p.date_source NOT IN {sql_in(NO_TIME)} AND p.taken_at BETWEEN ? AND ?
            ORDER BY p.taken_at, p.name""",
        (start, end),
    ).fetchall()


def event_preview(conn: sqlite3.Connection, start: str, end: str, size: int = EVENT_PREVIEW) -> dict:
    """What an event looks like at a glance: up to `size` best shots spread evenly across it, how many photos and
    days it spans, and who's in it (most often first)."""
    shots = range_shots(conn, start, end)
    if len(shots) <= size:
        sample = list(shots)
    else:
        sample = [shots[round(i * (len(shots) - 1) / (size - 1))] for i in range(size)]
    photos = conn.execute(
        f"SELECT COUNT(*) FROM photos WHERE date_source NOT IN {sql_in(NO_TIME)} AND taken_at BETWEEN ? AND ?",
        (start, end),
    ).fetchone()[0]
    people: Counter = Counter()
    for r in conn.execute(
        f"""SELECT pe.name, COUNT(DISTINCT f.sha256) AS n FROM faces f JOIN people pe ON pe.id = f.person_id
            JOIN photos p ON p.sha256 = f.sha256
            WHERE p.date_source NOT IN {sql_in(NO_TIME)} AND p.taken_at BETWEEN ? AND ? GROUP BY pe.name""",
        (start, end),
    ):
        people[r["name"]] = r["n"]
    return {"start": start, "end": end, "sample": sample, "moments": len(shots), "photos": photos,
            "days": len({s["taken_at"][:10] for s in shots}), "people": [n for n, _ in people.most_common(6)]}


def picks_gallery(conn: sqlite3.Connection, which: str) -> dict:
    """Every favorite, top pick, or private photo (`which`), by year then month, each linking to
    its moment. Only those photos: no best-shot stand-ins for days that have none."""
    query = {
        "favorites": "SELECT p.sha256, p.name, p.moment_id, p.library_path, p.taken_at, fav.top, p.private "
                     "FROM favorites fav JOIN photos p ON p.sha256 = fav.sha256 WHERE p.library_path IS NOT NULL",
        "top": "SELECT p.sha256, p.name, p.moment_id, p.library_path, p.taken_at, fav.top, p.private "
               "FROM favorites fav JOIN photos p ON p.sha256 = fav.sha256 WHERE p.library_path IS NOT NULL "
               "AND fav.top = 1",
        "private": "SELECT p.sha256, p.name, p.moment_id, p.library_path, p.taken_at, "
                   "COALESCE((SELECT top FROM favorites fav WHERE fav.sha256 = p.sha256), 0) AS top, p.private "
                   "FROM photos p WHERE p.library_path IS NOT NULL AND p.private = 1",
    }[which]
    years: dict[str, dict[str, list[dict]]] = {}
    undated: list[dict] = []
    count = 0
    for r in conn.execute(query + " ORDER BY p.taken_at, p.name"):
        count += 1
        parts = r["library_path"].split("/")
        when = datetime.fromisoformat(r["taken_at"])
        item = {**dict(r), "label": f"{when:%a} {when.day} {when:%b %Y}"}
        if parts[0] == "_undated":
            undated.append(item)
        else:
            years.setdefault(parts[0], {}).setdefault(parts[1][:7], []).append(item)
    return {
        "count": count,
        "years": [{"year": y, "count": sum(len(v) for v in months.values()),
                   "months": [{"month": m, "label": month_label(m), "photos": photos} for m, photos in sorted(months.items())]}
                  for y, months in sorted(years.items(), reverse=True)],
        "undated": undated,
    }


def month_label(month: str) -> str:
    return datetime.strptime(month, "%Y-%m").strftime("%B %Y")


def crumbs(key: str) -> list[tuple[str, str]]:
    """Breadcrumb links (label, url) from the Library down to a folder's month."""
    out = [("Library", url_for("index"))]
    if key == "_undated":
        return out + [("Undated", url_for("index") + "#undated")]
    year, month = key[:4], key.split("/")[1][:7]
    return out + [(year, url_for("index") + f"#y{year}"), (month_label(month), url_for("index") + f"#m{month}")]


def _covers(conn: sqlite3.Connection) -> dict[str, list[sqlite3.Row]]:
    """Up to MONTH_COVER photos per month ('YYYY-MM'), one per moment: favorites first, then
    moments shown on the Library page, then the highest-scoring best shots."""
    pinned = {r[0] for r in conn.execute("SELECT moment_id FROM library_pins")}
    ranked = defaultdict(list)
    for r in conn.execute(
        """SELECT p.sha256, p.name, p.moment_id, p.library_path, p.score, p.is_best,
                  EXISTS (SELECT 1 FROM favorites f WHERE f.sha256 = p.sha256) AS fav
           FROM photos p WHERE p.library_path IS NOT NULL AND p.duplicate_of IS NULL
             AND (p.is_best = 1 OR EXISTS (SELECT 1 FROM favorites f WHERE f.sha256 = p.sha256))"""
    ):
        if r["library_path"].startswith("_undated/"):
            continue
        rank = (r["fav"], bool(r["is_best"] and r["moment_id"] in pinned), r["score"] or 0.0)
        ranked[r["library_path"].split("/")[1][:7]].append((rank, r))
    covers = {}
    for month, rows in ranked.items():
        rows.sort(key=lambda x: x[0], reverse=True)
        seen, picks = set(), []
        for _, r in rows:
            if r["moment_id"] not in seen:
                seen.add(r["moment_id"])
                picks.append(r)
                if len(picks) == MONTH_COVER:
                    break
        covers[month] = picks
    return covers


def library_overview(conn: sqlite3.Connection, all_folders: list[dict], with_calendar: bool = False) -> dict:
    """Folders grouped into years (newest first) and months, with review counts and cover photos."""
    covers = _covers(conn)
    years: dict[str, dict] = {}
    undated = None
    for f in all_folders:
        if f["key"] == "_undated":
            undated = f
            continue
        year, month = f["key"][:4], f["key"].split("/")[1][:7]
        y = years.setdefault(year, {"year": year, "months": {}})
        y["months"].setdefault(month, {"month": month, "label": month_label(month), "folders": []})["folders"].append(f)
    for y in years.values():
        months = [y["months"][k] for k in sorted(y["months"])]
        for m in months:
            days = [f for f in m["folders"] if f["day"]]
            m.update(photos=sum(f["photos"] for f in m["folders"]), days=len(days),
                     done=sum(1 for f in days if f["reviewed"]), cover=covers.get(m["month"], []))
            m["todo"] = m["days"] - m["done"]
        y.update(months=months, photos=sum(m["photos"] for m in months), days=sum(m["days"] for m in months),
                 done=sum(m["done"] for m in months), todo=sum(m["todo"] for m in months),
                 cover=[m["cover"][0] for m in months if m["cover"]][:12])
        if with_calendar:
            y["calendar"] = _calendar(y["year"], all_folders)
    return {"years": [years[k] for k in sorted(years, reverse=True)], "undated": undated}


def _calendar(year: str, all_folders: list[dict]) -> list[dict]:
    """12 month rows of day cells for the calendar view; a cell holds its day's first folder."""
    by_day, unknown = {}, {}
    for f in all_folders:
        if f["key"][:4] != year:
            continue
        if f["day"]:
            cell = by_day.setdefault(f["day"], {"key": f["key"], "photos": 0, "status": f["status"]})
            cell["photos"] += f["photos"]
        elif f["key"].endswith("_unknown-day"):
            unknown[f["key"].split("/")[1][:7]] = f
    rows = []
    for mo in range(1, 13):
        month = f"{year}-{mo:02d}"
        length = calendar_mod.monthrange(int(year), mo)[1]
        cells = [by_day.get(f"{month}-{d:02d}", {}) if d <= length else None for d in range(1, 32)]
        rows.append({"month": month, "short": calendar_mod.month_abbr[mo], "cells": cells,
                     "unknown": unknown.get(month)})
    return rows


def folders(conn: sqlite3.Connection) -> list[dict]:
    """One entry per library folder (day or day+event), with counts and review status."""
    status = daystatus.statuses(conn)
    acc: dict[str, dict] = {}
    def entry(key):
        return acc.setdefault(key, {"key": key, "photos": 0, "moments": set(), "close": set(), "videos": 0})

    for r in conn.execute("SELECT library_path FROM videos WHERE library_path IS NOT NULL"):
        entry(folder_key(r["library_path"]))["videos"] += 1
    for r in conn.execute(
        "SELECT library_path, moment_id, close_call FROM photos WHERE library_path IS NOT NULL ORDER BY taken_at"
    ):
        key = folder_key(r["library_path"])
        f = entry(key)
        f["photos"] += 1
        f["moments"].add(r["moment_id"])
        if r["close_call"]:
            f["close"].add(r["moment_id"])
    out = []
    for key, f in sorted(acc.items()):
        day = None if key == "_undated" or key.endswith("_unknown-day") else key.split("/")[1][:10]
        day_status = status.get(day, daystatus.NEW) if day else None
        out.append({
            "key": key, "year": "Undated" if key == "_undated" else key[:4], "day": day,
            "photos": f["photos"], "moments": len(f["moments"]), "close_calls": len(f["close"]),
            "videos": f["videos"],
            "status": day_status,
            "reviewed": day_status == daystatus.REVIEWED,
        })
    return out


def _thumbnail(cfg: Config, src: Path, sha: str, size: int) -> Path:
    """Cached JPEG thumbnail (HEIC included). Named by content, so it's never stale."""
    out = cfg.state_dir / "thumbs" / f"{sha}_{size}.jpg"
    if not out.exists():
        with Image.open(src) as im:
            im.draft("RGB", (size, size))
            img = to_rgb(upright(im))
        img.thumbnail((size, size), Image.LANCZOS)
        _save_atomic(img, out)
    return out


def _save_atomic(img: Image.Image, out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    partial = out.with_name(f"{out.name}.{secrets.token_hex(4)}.partial")  # unique per request thread
    img.save(partial, "JPEG", quality=82)
    os.replace(partial, out)


def _duration(seconds) -> str:
    if not seconds:
        return ""
    m, s = divmod(int(round(seconds)), 60)
    return f"{m // 60}:{m % 60:02}:{s:02}" if m >= 60 else f"{m}:{s:02}"
