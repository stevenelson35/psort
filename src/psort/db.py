"""SQLite state (DESIGN.md §2). Photos are keyed by content hash."""

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS photos (
    sha256         TEXT PRIMARY KEY,
    ext            TEXT NOT NULL,          -- normalized: .jpg .heic .png
    taken_at       TEXT NOT NULL,          -- local capture time, ISO 'YYYY-MM-DDTHH:MM:SS'
    tz_offset      TEXT,                   -- e.g. '-05:00' when EXIF has it
    date_source    TEXT NOT NULL,          -- exif | filename | mtime (mtime = uncertain)
    camera         TEXT,
    width          INTEGER,
    height         INTEGER,
    is_screenshot  INTEGER NOT NULL DEFAULT 0,
    phash          TEXT NOT NULL,
    sharpness      REAL NOT NULL,
    exposure       REAL NOT NULL,
    faces          INTEGER,                -- NULL when face detection unavailable
    face_sharpness REAL,
    subject_sharpness REAL,                -- sharpness in important face/subject regions
    composition    REAL,                   -- framing, face margins and placement (0..1)
    face_quality   REAL,                   -- weakest detected face, combining confidence and focus
    saliency       REAL,                   -- visual subject placement (0..1)
    edge_truncation REAL,                  -- strong subject edges cut by the frame (lower is better)
    horizon_tilt   REAL,                   -- absolute detected horizon tilt in degrees
    smile          REAL,                   -- minimum happy-expression probability among faces
    expression_confidence REAL,            -- minimum top-class expression confidence
    semantic       BLOB,                   -- sparse MobileNetV2 semantic fingerprint
    semantic_version INTEGER,
    moment_id      TEXT,                   -- sha256 of the moment's earliest photo
    score          REAL,
    score_reasons  TEXT,                   -- plain-language explanation of the automatic ranking
    is_best        INTEGER NOT NULL DEFAULT 0,
    close_call     INTEGER NOT NULL DEFAULT 0,  -- runner-up nearly as good: worth a look
    duplicate_of   TEXT,                   -- visual copy of this sha256 (same picture saved twice)
    user_best      INTEGER NOT NULL DEFAULT 0,  -- review UI override
    name           TEXT UNIQUE,            -- library stem, assigned once: YYYYMMDD_HHMMSS[_n]
    library_path   TEXT,                   -- relative to library root
    faces_scanned  INTEGER NOT NULL DEFAULT 0,  -- face recognition has run on the library copy
    private        INTEGER NOT NULL DEFAULT 0,  -- never published (blog, export, browse page)
    first_seen     TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Manual moment membership overrides, reapplied after each automatic clustering pass.
CREATE TABLE IF NOT EXISTS moment_overrides (
    sha256    TEXT PRIMARY KEY,
    moment_id TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS videos (
    sha256       TEXT PRIMARY KEY,
    ext          TEXT NOT NULL,
    taken_at     TEXT NOT NULL,
    date_source  TEXT NOT NULL,            -- meta | filename | folder | folder-month | mtime | user
    duration     REAL,                     -- seconds
    width        INTEGER,
    height       INTEGER,
    name         TEXT UNIQUE,
    library_path TEXT,                     -- relative to the videos root
    first_seen   TEXT NOT NULL DEFAULT (datetime('now'))
);

-- iPhone Live Photo clips, kept beside their photo in the library (same name, video extension).
CREATE TABLE IF NOT EXISTS live_clips (
    sha256       TEXT PRIMARY KEY,
    ext          TEXT NOT NULL,
    photo_path   TEXT NOT NULL,            -- inbox-relative path of the paired photo
    library_path TEXT                      -- relative to the library root
);

-- Nokia Lumia "Rich Capture" packages (.nar: a ZIP of the frames behind a _Rich.jpg). The package
-- is kept beside its finished photo in the library; its frames become photos (alternates) too.
CREATE TABLE IF NOT EXISTS rich_packages (
    sha256       TEXT PRIMARY KEY,
    photo_path   TEXT,                     -- inbox-relative path of the finished photo (NULL if missing)
    library_path TEXT                      -- relative to the library root
);

-- Photos that came out of a Rich Capture package rather than straight from the inbox.
CREATE TABLE IF NOT EXISTS derived_frames (
    sha256       TEXT PRIMARY KEY,         -- the frame's photo
    package_sha  TEXT NOT NULL,
    member       TEXT NOT NULL,            -- file name inside the package, e.g. Reference.jpg
    label        TEXT                      -- what the camera called it: flash, no flash, ...
);

-- Everything that isn't a photo or video (helper files, documents, unreadable files), copied
-- to unsorted_files/ under its original folder path so nothing from the inbox is ever lost.
CREATE TABLE IF NOT EXISTS other_files (
    sha256       TEXT PRIMARY KEY,
    library_path TEXT                      -- relative to the unsorted_files root
);

-- Every file seen in the inbox, including duplicates and skipped files.
CREATE TABLE IF NOT EXISTS sources (
    path    TEXT PRIMARY KEY,              -- relative to inbox
    batch   TEXT NOT NULL,
    size    INTEGER NOT NULL,
    mtime   REAL NOT NULL,
    status  TEXT NOT NULL,                 -- image | video | livephoto | rich | sidecar | other | error | junk
    reason  TEXT,
    sha256  TEXT REFERENCES photos(sha256)
);

-- Events you've named. Any photo taken within [start, end] belongs to the event. One level of nesting: an event
-- within another (a museum trip during a vacation) has `parent` set and the slug '<parent>/<name>', so its photos
-- go in a sub-folder of the parent's day folders.
CREATE TABLE IF NOT EXISTS named_events (
    slug   TEXT PRIMARY KEY,               -- lowercase-hyphenated, used in folder names
    start  TEXT NOT NULL,
    end    TEXT NOT NULL,
    parent TEXT                            -- the event it's within, or NULL
);

CREATE TABLE IF NOT EXISTS people (
    id    INTEGER PRIMARY KEY,
    name  TEXT UNIQUE NOT NULL
);

-- Face embeddings are biometric data: they stay in this database and never go in the manifest.
CREATE TABLE IF NOT EXISTS faces (
    id            INTEGER PRIMARY KEY,
    sha256        TEXT NOT NULL REFERENCES photos(sha256),
    x REAL, y REAL, w REAL, h REAL,        -- fractions of the upright image
    confidence    REAL,
    embedding     BLOB NOT NULL,           -- 128 float32, L2-normalized
    person_id     INTEGER REFERENCES people(id),
    label_source  TEXT,                    -- user | auto
    similarity    REAL,                    -- for auto labels
    sharpness     REAL,                    -- Laplacian sharpness of this face crop
    expression    TEXT,
    expression_confidence REAL,
    smile         REAL,
    cluster       INTEGER,                 -- unnamed-face group: smallest face id in the group
    ignored       INTEGER NOT NULL DEFAULT 0  -- "not a person to identify" (e.g. a stranger): never grouped or shown again
);

-- "This face is not that person": auto-matching never re-applies a rejected name.
CREATE TABLE IF NOT EXISTS face_rejections (
    face_id    INTEGER NOT NULL REFERENCES faces(id),
    person_id  INTEGER NOT NULL REFERENCES people(id),
    PRIMARY KEY (face_id, person_id)
);

CREATE TABLE IF NOT EXISTS tags (
    sha256  TEXT NOT NULL REFERENCES photos(sha256),
    tag     TEXT NOT NULL,
    PRIMARY KEY (sha256, tag)
);
CREATE INDEX IF NOT EXISTS tags_tag ON tags(tag);

-- Your fixed set of tags: the one-tap chips on day and moment pages (managed on the Tags page).
CREATE TABLE IF NOT EXISTS tag_list (
    tag      TEXT PRIMARY KEY,
    position INTEGER NOT NULL DEFAULT 0
);

-- Photos you deleted. Kept out of `photos` so nothing else sees them; remembered so the inbox copy
-- is never copied back. trash_path is set while the file is in library/_trash (restorable);
-- purged means the trash was emptied (or the file was deleted by hand) and it's gone for good.
CREATE TABLE IF NOT EXISTS deleted_photos (
    sha256      TEXT PRIMARY KEY,
    name        TEXT,
    ext         TEXT,
    taken_at    TEXT,
    data        TEXT NOT NULL,             -- the photo's row as JSON, for restoring
    trash_path  TEXT,                      -- relative to the library root
    purged      INTEGER NOT NULL DEFAULT 0,
    deleted_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Your favorites: the best of the best.
CREATE TABLE IF NOT EXISTS favorites (
    sha256    TEXT PRIMARY KEY REFERENCES photos(sha256),
    added_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- What `psort publish-browse` has put on the server, so each run uploads only what changed.
-- One row per published photo (all its responsive sizes are up there), per remote folder.
CREATE TABLE IF NOT EXISTS browse_published (
    remote_dir   TEXT NOT NULL,
    name         TEXT NOT NULL,           -- the photo's library name; files are <size>/<name>-<size>.jpg
    sha256       TEXT NOT NULL,
    version      INTEGER NOT NULL,        -- browse.RENDER_VERSION it was rendered with
    uploaded_at  TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (remote_dir, name)
);

-- The other published files (manifest, .htaccess, index.html) and a digest of what was uploaded.
CREATE TABLE IF NOT EXISTS browse_files (
    remote_dir   TEXT NOT NULL,
    path         TEXT NOT NULL,
    digest       TEXT NOT NULL,
    PRIMARY KEY (remote_dir, path)
);

-- Web-size copies of favorites that psort has written to highlights/ (so it only ever touches its own files).
CREATE TABLE IF NOT EXISTS highlights (
    sha256    TEXT PRIMARY KEY,
    path      TEXT NOT NULL,           -- relative to the highlights root
    stamp     TEXT NOT NULL            -- what it was rendered from; re-rendered when this changes
);

-- Web-size copies of top picks that psort has written, flat, to top_picks/ (same idea as highlights).
CREATE TABLE IF NOT EXISTS top_picks (
    sha256    TEXT PRIMARY KEY,
    path      TEXT NOT NULL,           -- relative to the top_picks root (just a file name)
    stamp     TEXT NOT NULL
);

-- Photos picked for the next blog post, in post order.
CREATE TABLE IF NOT EXISTS tray (
    sha256    TEXT PRIMARY KEY REFERENCES photos(sha256),
    added_at  TEXT NOT NULL DEFAULT (datetime('now')),
    position  INTEGER NOT NULL DEFAULT 0
);

-- The post being composed (title, captions, ...), as JSON. One at a time.
CREATE TABLE IF NOT EXISTS post_draft (
    id    INTEGER PRIMARY KEY CHECK (id = 1),
    data  TEXT NOT NULL
);

-- Which photos went into which post (by outbox folder name).
CREATE TABLE IF NOT EXISTS exports (
    sha256       TEXT NOT NULL REFERENCES photos(sha256),
    post         TEXT NOT NULL,
    exported_at  TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (sha256, post)
);

-- Days you've finished reviewing, 'YYYY-MM-DD', with a fingerprint of the day at that time
-- (see daystatus.py) so later added photos or re-clustering can be detected.
CREATE TABLE IF NOT EXISTS reviewed (
    day          TEXT PRIMARY KEY,
    reviewed_at  TEXT NOT NULL DEFAULT (datetime('now')),
    photos_sig   TEXT,
    moments_sig  TEXT,
    photo_count  INTEGER
);

-- Moments whose best shot is shown as a thumbnail beside its day on the Library page.
CREATE TABLE IF NOT EXISTS library_pins (
    moment_id  TEXT PRIMARY KEY,
    pinned_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Review-only recommendations. Nothing here changes favorites, top picks, highlights, publishing
-- or day thumbnails until the user accepts it.
CREATE TABLE IF NOT EXISTS photo_suggestions (
    sha256       TEXT NOT NULL REFERENCES photos(sha256),
    kind         TEXT NOT NULL CHECK (kind IN ('day', 'favorite', 'top')),
    confidence   REAL NOT NULL,
    reasons      TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'accepted', 'dismissed')),
    model_version INTEGER NOT NULL DEFAULT 1,
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    reviewed_at  TEXT,
    PRIMARY KEY (sha256, kind)
);
CREATE INDEX IF NOT EXISTS photo_suggestions_pending
    ON photo_suggestions(status, kind, confidence);

-- Explainable local preference models. Weights are JSON, small, and stay in the private state DB.
CREATE TABLE IF NOT EXISTS ranking_models (
    purpose         TEXT PRIMARY KEY,
    version         INTEGER NOT NULL DEFAULT 1,
    weights         TEXT NOT NULL,
    training_pairs  INTEGER NOT NULL,
    validation      REAL,
    trained_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Unreadable images psort tried to recover by re-saving the part it could read (recover.py).
CREATE TABLE IF NOT EXISTS recoveries (
    source_path  TEXT PRIMARY KEY,         -- sources.path of the damaged original
    sha256       TEXT,                     -- the recovered photo; NULL when nothing could be read
    note         TEXT,
    tried_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS sources_sha ON sources(sha256);
CREATE INDEX IF NOT EXISTS photos_moment ON photos(moment_id);
-- Events, previews and their See-all pages look photos up by time range.
CREATE INDEX IF NOT EXISTS photos_taken ON photos(taken_at);
CREATE INDEX IF NOT EXISTS faces_sha ON faces(sha256);
CREATE INDEX IF NOT EXISTS faces_person ON faces(person_id);
"""

# Columns added after the first release, for databases created before them.
_ADDED_COLUMNS = [
    ("photos", "close_call", "INTEGER NOT NULL DEFAULT 0"),
    ("photos", "faces_scanned", "INTEGER NOT NULL DEFAULT 0"),
    ("photos", "duplicate_of", "TEXT"),
    ("photos", "private", "INTEGER NOT NULL DEFAULT 0"),  # kept off the blog and the browse page
    ("photos", "subject_sharpness", "REAL"),
    ("photos", "composition", "REAL"),
    ("photos", "face_quality", "REAL"),
    ("photos", "saliency", "REAL"),
    ("photos", "edge_truncation", "REAL"),
    ("photos", "horizon_tilt", "REAL"),
    ("photos", "smile", "REAL"),
    ("photos", "expression_confidence", "REAL"),
    ("photos", "semantic", "BLOB"),
    ("photos", "semantic_version", "INTEGER"),
    ("photos", "score_reasons", "TEXT"),
    ("tray", "position", "INTEGER NOT NULL DEFAULT 0"),
    ("faces", "ignored", "INTEGER NOT NULL DEFAULT 0"),
    ("faces", "sharpness", "REAL"),
    ("faces", "expression", "TEXT"),
    ("faces", "expression_confidence", "REAL"),
    ("faces", "smile", "REAL"),
    ("favorites", "top", "INTEGER NOT NULL DEFAULT 0"),  # a top pick is always a favorite too
    ("reviewed", "photos_sig", "TEXT"),
    ("reviewed", "moments_sig", "TEXT"),
    ("reviewed", "photo_count", "INTEGER"),
    ("named_events", "parent", "TEXT"),  # one level of events within events
]


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    for table, column, decl in _ADDED_COLUMNS:
        if column not in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    return conn
