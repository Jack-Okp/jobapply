import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone

from . import config

_lock = threading.RLock()
DB_PATH = config.DB_PATH  # tests monkeypatch this to a temporary file

SCHEMA = """
CREATE TABLE IF NOT EXISTS profile (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    data TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    uid TEXT UNIQUE NOT NULL,
    source TEXT NOT NULL,
    title TEXT NOT NULL,
    company TEXT,
    location TEXT,
    remote INTEGER DEFAULT 0,
    url TEXT NOT NULL,
    apply_url TEXT,
    description TEXT,
    posted_at TEXT,
    score REAL DEFAULT 0,
    found_at TEXT DEFAULT CURRENT_TIMESTAMP,
    status TEXT DEFAULT 'new'
);
CREATE TABLE IF NOT EXISTS applications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    status TEXT NOT NULL,   -- queued|tailoring|awaiting_review|applying|submitted|dry_run|needs_manual|failed|cancelled
    detail TEXT,
    cv_path TEXT,
    screenshot TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (job_id) REFERENCES jobs(id)
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""

# Columns added after the first release. Added automatically to existing databases.
MIGRATIONS = {
    "jobs": {
        "heur_score": "REAL",          # explainable rule-based score
        "ai_score": "REAL",            # Claude's fit score (null until analysed)
        "match_json": "TEXT",          # breakdown + AI strengths/gaps
        "query_tag": "TEXT DEFAULT ''",  # '' = saved roles; otherwise the one-off search that found it
    },
    "applications": {
        "review_required": "INTEGER DEFAULT 0",
        "review_json": "TEXT",         # tailored CV + cover letter waiting for approval
    },
}


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def init():
    with connect() as c:
        c.executescript(SCHEMA)
        for table, cols in MIGRATIONS.items():
            have = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
            for name, decl in cols.items():
                if name not in have:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
        c.execute("INSERT OR IGNORE INTO profile (id, data) VALUES (1, '{}')")
        c.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status_score ON jobs(status, score DESC)")


@contextmanager
def connect():
    with _lock:
        conn = sqlite3.connect(DB_PATH, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()


def get_profile() -> dict:
    with connect() as c:
        row = c.execute("SELECT data FROM profile WHERE id = 1").fetchone()
    return json.loads(row["data"]) if row else {}


def save_profile(data: dict):
    with connect() as c:
        c.execute("UPDATE profile SET data = ? WHERE id = 1", (json.dumps(data),))


def update_profile(patch: dict) -> dict:
    with _lock:
        p = get_profile()
        p.update(patch)
        save_profile(p)
    return p


def get_meta(key: str, default=None):
    with connect() as c:
        row = c.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(key: str, value: str):
    with connect() as c:
        c.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )


def incr_meta(key: str, by: int = 1) -> int:
    with _lock:
        n = int(get_meta(key, 0) or 0) + by
        set_meta(key, n)
    return n


def usage_keys():
    d = datetime.now(timezone.utc)
    return f"serpapi_used:{d:%Y-%m}", f"jooble_used:{d:%Y-%m-%d}"
