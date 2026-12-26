import sqlite3

from psort.config import Config, load
from psort.db import connect
from psort.moments import cluster, score
from psort.review import create_app
from psort.suggestions import refresh


def add_photo(conn, sha, when, phash, source="exif"):
    conn.execute(
        """INSERT INTO photos
           (sha256, ext, taken_at, date_source, camera, width, height, phash, sharpness, exposure)
           VALUES (?, '.jpg', ?, ?, 'test', 1000, 800, ?, 100, .8)""",
        (sha, when, source, phash),
    )


def test_clustering_does_not_chain_different_scenes(tmp_path):
    conn = connect(tmp_path / "state.db")
    # A-B and B-C are each within threshold 10, while A-C are 20 bits apart.
    add_photo(conn, "a", "2026-01-01T10:00:00", f"{0:016x}")
    add_photo(conn, "b", "2026-01-01T10:00:01", f"{(1 << 10) - 1:016x}")
    add_photo(conn, "c", "2026-01-01T10:00:02", f"{((1 << 20) - 1) ^ ((1 << 10) - 1):016x}")
    conn.commit()

    cluster(Config(inbox=tmp_path, library=tmp_path / "library", outbox=tmp_path / "outbox"), conn)

    moments = {r["sha256"]: r["moment_id"] for r in conn.execute("SELECT sha256, moment_id FROM photos")}
    assert moments["a"] == moments["b"]
    assert moments["b"] != moments["c"]


def test_folder_dated_bursts_are_grouped_but_different_scenes_stay_apart(tmp_path):
    conn = connect(tmp_path / "state.db")
    same = f"{123:016x}"
    add_photo(conn, "a", "2026-01-01T12:00:00", same, "folder")
    add_photo(conn, "b", "2026-01-01T12:00:00", same, "folder")
    add_photo(conn, "c", "2026-01-01T12:00:00", f"{(123 << 20):016x}", "folder")
    conn.commit()

    cluster(Config(inbox=tmp_path, library=tmp_path / "library", outbox=tmp_path / "outbox"), conn)

    moments = {r["sha256"]: r["moment_id"] for r in conn.execute("SELECT sha256, moment_id FROM photos")}
    assert moments["a"] == moments["b"]
    assert moments["b"] != moments["c"]


def test_existing_face_boxes_backfill_composition_without_reopening_photos(tmp_path):
    conn = connect(tmp_path / "state.db")
    add_photo(conn, "a", "2026-01-01T10:00:00", f"{1:016x}")
    add_photo(conn, "b", "2026-01-01T10:00:01", f"{1:016x}")
    conn.execute("UPDATE photos SET moment_id = 'a'")
    conn.execute(
        "INSERT INTO faces (sha256, x, y, w, h, confidence, embedding) VALUES "
        "('a', .3, .2, .15, .2, .9, X'00')",
    )
    conn.commit()

    score(Config(inbox=tmp_path, library=tmp_path / "library", outbox=tmp_path / "outbox"), conn)

    photo = conn.execute("SELECT subject_sharpness, composition, face_quality FROM photos WHERE sha256 = 'a'").fetchone()
    assert photo["subject_sharpness"] == 100
    assert photo["composition"] > 0.5
    assert photo["face_quality"] == 0.9


def test_suggestions_are_review_only_and_accept_or_dismiss_explicitly(psort, tmp_path):
    psort("run")
    conn = connect(tmp_path / "state/psort.db")
    target = conn.execute(
        "SELECT sha256, moment_id FROM photos "
        "WHERE is_best = 1 AND library_path LIKE '2026/%' ORDER BY taken_at LIMIT 1"
    ).fetchone()
    conn.execute(
        """UPDATE photos SET sharpness = 10000, subject_sharpness = 10000, exposure = 1,
           composition = 1, face_quality = 1, width = 10000, height = 8000, score = 1
           WHERE sha256 = ?""",
        (target["sha256"],),
    )
    conn.execute(
        """UPDATE photos SET sharpness = 1, subject_sharpness = 1, exposure = .1,
           composition = .1, face_quality = .1, width = 100, height = 80, score = .1
           WHERE sha256 != ?""",
        (target["sha256"],),
    )
    conn.commit()
    refresh(conn)

    assert not conn.execute("SELECT 1 FROM favorites WHERE sha256 = ?", (target["sha256"],)).fetchone()
    assert not conn.execute("SELECT 1 FROM library_pins WHERE moment_id = ?", (target["moment_id"],)).fetchone()
    kinds = {r[0] for r in conn.execute(
        "SELECT kind FROM photo_suggestions WHERE sha256 = ? AND status = 'pending'", (target["sha256"],))}
    assert {"day", "favorite", "top"} <= kinds
    conn.close()

    cfg = load(tmp_path / "psort.toml")
    app = create_app(cfg)
    client = app.test_client()
    page = client.get("/suggestions").get_data(as_text=True)
    import re
    token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    assert "Daily timeline" in page and "Suggested favorites" in page and "Suggested top picks" in page

    response = client.post(
        f"/suggestions/{target['sha256']}/day/dismiss",
        data={"csrf": token, "next": "/suggestions"},
    )
    assert response.status_code == 302
    conn = connect(tmp_path / "state/psort.db")
    refresh(conn)
    assert conn.execute(
        "SELECT status FROM photo_suggestions WHERE sha256 = ? AND kind = 'day'",
        (target["sha256"],),
    ).fetchone()[0] == "dismissed"
    assert not conn.execute("SELECT 1 FROM library_pins WHERE moment_id = ?", (target["moment_id"],)).fetchone()

    response = client.post(
        f"/suggestions/{target['sha256']}/favorite/accept",
        data={"csrf": token, "next": "/suggestions"},
    )
    assert response.status_code == 302
    assert conn.execute("SELECT 1 FROM favorites WHERE sha256 = ?", (target["sha256"],)).fetchone()
    assert conn.execute(
        "SELECT status FROM photo_suggestions WHERE sha256 = ? AND kind = 'favorite'",
        (target["sha256"],),
    ).fetchone()[0] == "accepted"

