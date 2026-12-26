import sqlite3
import json
from datetime import date

import numpy as np

from psort.config import Config, load
from psort.db import connect
from psort.guided import annual_offset, queue
from psort.moments import cluster, score
from psort.imaging import visual_composition
from psort.models import semantic_similarity
from psort.library import write_manifest
from psort.ranking import recommendation_summary, summary, train, train_recommendation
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


def test_visual_composition_rewards_subject_margin_and_penalizes_edge_cuts():
    centered = np.zeros((300, 400), dtype=np.uint8)
    centered[100:200, 165:235] = 220
    edge = np.zeros((300, 400), dtype=np.uint8)
    edge[:, :20] = 220
    central_score, central_saliency, central_cut, _ = visual_composition(centered)
    edge_score, edge_saliency, edge_cut, _ = visual_composition(edge)

    assert 0 <= central_score <= 1 and central_saliency >= edge_saliency
    assert central_cut <= edge_cut
    assert central_score > edge_score


def test_semantic_fingerprints_compare_sparse_class_probabilities():
    a_indexes = np.asarray([1, 2, 3], dtype=np.uint16)
    a_values = np.asarray([.8, .5, .3], dtype=np.float16)
    b_indexes = np.asarray([1, 4, 5], dtype=np.uint16)
    b_values = np.asarray([.8, .5, .3], dtype=np.float16)
    a = (a_indexes.astype("<u2").tobytes().ljust(64, b"\0") +
         a_values.astype("<f2").tobytes().ljust(64, b"\0"))
    b = (b_indexes.astype("<u2").tobytes().ljust(64, b"\0") +
         b_values.astype("<f2").tobytes().ljust(64, b"\0"))
    assert semantic_similarity(a, a) > .9
    assert semantic_similarity(a, b) > .5
    assert semantic_similarity(a, b) < semantic_similarity(a, a)


def test_semantic_fingerprints_never_enter_library_manifest(psort, tmp_path):
    psort("run")
    cfg = load(tmp_path / "psort.toml")
    conn = connect(cfg.db_path)
    conn.execute("UPDATE photos SET semantic = X'0102' WHERE sha256 = (SELECT sha256 FROM photos LIMIT 1)")
    conn.commit()

    write_manifest(cfg, conn)

    manifest = json.loads((cfg.library / ".psort/manifest.json").read_text())
    assert all("semantic" not in photo for photo in manifest["photos"])


def test_cross_camera_moments_require_close_content_and_shared_person(tmp_path):
    conn = connect(tmp_path / "state.db")
    for sha, camera, person, when in (
        ("a", "camera-a", 1, "2026-01-01T10:00:00"),
        ("b", "camera-b", 1, "2026-01-01T10:00:01"),
        ("c", "camera-c", 2, "2026-01-01T10:00:02"),
    ):
        conn.execute(
            """INSERT INTO photos
               (sha256, ext, taken_at, date_source, camera, width, height, phash, sharpness, exposure)
               VALUES (?, '.jpg', ?, 'exif', ?, 1000, 800, '0000000000000000', 100, .8)""",
            (sha, when, camera),
        )
        conn.execute(
            "INSERT INTO faces (sha256, x, y, w, h, confidence, embedding, person_id) "
            "VALUES (?, .1, .1, .1, .1, .9, X'00', ?)",
            (sha, person),
        )
    conn.commit()

    cluster(Config(inbox=tmp_path, library=tmp_path / "library", outbox=tmp_path / "outbox",
                   cross_camera_gap_seconds=3, cross_camera_phash_threshold=1), conn)

    moments = {r["sha256"]: r["moment_id"] for r in conn.execute("SELECT sha256, moment_id FROM photos")}
    assert moments["a"] == moments["b"]
    assert moments["b"] != moments["c"]


def test_semantic_similarity_extends_same_camera_burst_conservatively(tmp_path):
    conn = connect(tmp_path / "state.db")
    indexes = np.asarray([42], dtype=np.uint16)
    values = np.asarray([1.0], dtype=np.float16)
    embedding = indexes.tobytes().ljust(64, b"\0") + values.tobytes().ljust(64, b"\0")
    for sha, when, phash in (
        ("a", "2026-01-01T10:00:00", "0000000000000000"),
        ("b", "2026-01-01T10:00:20", "ffffffffffffffff"),
    ):
        conn.execute(
            """INSERT INTO photos
               (sha256, ext, taken_at, date_source, camera, width, height, phash, sharpness,
                exposure, semantic)
               VALUES (?, '.jpg', ?, 'exif', 'same-camera', 1000, 800, ?, 100, .8, ?)""",
            (sha, when, phash, embedding),
        )
    conn.commit()

    cluster(Config(inbox=tmp_path, library=tmp_path / "library", outbox=tmp_path / "outbox",
                   burst_gap_seconds=10, semantic_gap_seconds=30, semantic_threshold=.94), conn)

    moments = {r["moment_id"] for r in conn.execute("SELECT moment_id FROM photos")}
    assert len(moments) == 1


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


def test_personal_ranker_learns_from_confirmed_best_choices(tmp_path):
    conn = connect(tmp_path / "state.db")
    for i in range(24):
        for part, composition, subject in ((0, .95, 120), (1, .25, 60)):
            sha = f"{i}-{part}"
            conn.execute(
                """INSERT INTO photos
                   (sha256, ext, taken_at, date_source, phash, sharpness, exposure, faces,
                    face_sharpness, subject_sharpness, composition, face_quality, width, height,
                    moment_id, user_best)
                   VALUES (?, '.jpg', ?, 'exif', '1234', 100, .8, 1, 100, ?, ?, .8, 1000, 800, ?, ?)""",
                (sha, f"2026-01-{i + 1:02d}T10:00:0{part}", subject, composition, str(i), int(part == 0)),
            )
    conn.commit()

    model = train(conn)
    assert model is not None and model.training_pairs == 24
    assert model.validation is not None and model.validation >= 0.75
    learned = summary(conn)
    assert learned["enabled"]
    assert learned["top"][0]["name"] == "composition"


def test_guided_queue_prioritizes_today_and_upcoming_annual_dates(tmp_path):
    conn = connect(tmp_path / "state.db")
    days = ["2020-12-26", "2021-12-27", "2022-12-28", "2019-06-01"]
    for i, day in enumerate(days):
        conn.execute(
            """INSERT INTO photos
               (sha256, ext, taken_at, date_source, camera, width, height, phash, sharpness, exposure,
                moment_id, score, is_best, library_path)
               VALUES (?, '.jpg', ?, 'exif', 'test', 1000, 800, ?, 100, .8, ?, 1, 1, ?)""",
            (str(i), day + "T10:00:00", f"{i:016x}", str(i),
             f"{day[:4]}/{day}/photo.jpg"),
        )
    conn.commit()
    folders = [
        {"key": f"{day[:4]}/{day}", "day": day, "reviewed": False, "status": "new",
         "close_calls": 0, "moments": 1, "photos": 1}
        for day in days
    ]

    items = queue(conn, folders, date(2026, 12, 26))

    assert [item["day"] for item in items] == days
    assert items[0]["annual_distance"] == 0 and items[0]["upcoming"]
    assert annual_offset("2026-12-27", date(2026, 12, 26)) == (1, False)


def test_guided_review_walks_to_next_day(psort, tmp_path):
    psort("run")
    ui = create_app(load(tmp_path / "psort.toml")).test_client()
    page = ui.get("/guided?today=2026-07-03").get_data(as_text=True)
    assert "Guided review" in page and "2026-07-03" in page
    assert ui.get("/guided/start?today=2026-07-03").status_code == 302
    day = ui.get("/folder/2026/2026-07-03?guided=1&today=2026-07-03")
    assert "Finish &amp; continue" in day.get_data(as_text=True)


def test_reanalyze_quality_backfills_existing_photos(psort, tmp_path):
    psort("run")
    conn = connect(tmp_path / "state/psort.db")
    conn.execute(
        "UPDATE photos SET saliency = NULL, edge_truncation = NULL, horizon_tilt = NULL"
    )
    conn.commit()

    psort("reanalyze-quality")

    conn = connect(tmp_path / "state/psort.db")
    count = conn.execute(
        """SELECT COUNT(*) FROM photos
           WHERE saliency IS NOT NULL AND edge_truncation IS NOT NULL AND horizon_tilt IS NOT NULL"""
    ).fetchone()[0]
    assert count == conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0]


def test_favorite_model_learns_from_accepted_and_dismissed_suggestions(tmp_path):
    conn = connect(tmp_path / "state.db")
    for i in range(24):
        sha = f"p-{i}"
        accepted = i % 2 == 0
        conn.execute(
            """INSERT INTO photos
               (sha256, ext, taken_at, date_source, phash, sharpness, exposure, faces,
                face_sharpness, subject_sharpness, composition, face_quality, width, height,
                moment_id, library_path, is_best)
               VALUES (?, '.jpg', ?, 'exif', ?, 100, .8, 1, 100, 100, ?, .8, 1000, 800,
                       ?, ?, 1)""",
            (sha, f"2026-01-{i + 1:02d}T10:00:00", f"{i:016x}", .95 if accepted else .15, sha,
             f"2026/2026-01-{i + 1:02d}/{sha}.jpg"),
        )
        conn.execute(
            """INSERT INTO photo_suggestions
               (sha256, kind, confidence, reasons, status, reviewed_at)
               VALUES (?, 'favorite', .8, 'test', ?, ?)""",
            (sha, "accepted" if accepted else "dismissed", f"2026-02-{i + 1:02d}T10:00:00"),
        )
    conn.commit()

    model = train_recommendation(conn, "favorite")

    assert model is not None and model.training_pairs == 24
    assert model.validation is not None and model.validation >= 0.75
    learned = recommendation_summary(conn, "favorite")
    assert learned["enabled"] and learned["top"][0]["name"] == "composition"

