"""Storage for client requests: one row per intake form submission, in a SQLite file.

The web app adds requests and the worker builds them; both go through these functions so
neither has to write SQL. Statuses move like this:

    queued -> building -> ready_for_review -> approved or rejected
                       -> failed

Demo requests (kind 'demo', from the free demo form) skip the review:

    queued -> building -> demo_sent
                       -> failed

Each request names its industry. Industries have their own table: the common customer
questions for that industry, written by OpenAI as a draft, then approved by you before any
agent uses them.
"""

import json
import os
import sqlite3
import time
from contextlib import contextmanager

# data.db sits in the repository root, one folder up from this file.
DB_PATH = os.environ.get("DATABASE_PATH", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL,
    company       TEXT NOT NULL,
    website       TEXT NOT NULL,
    contact_email TEXT NOT NULL,
    facts         TEXT NOT NULL DEFAULT '{}',   -- form answers as JSON, such as {"pricing": "..."}
    files         TEXT NOT NULL DEFAULT '[]',   -- paths of uploaded files as JSON
    status        TEXT NOT NULL DEFAULT 'queued',
    progress      TEXT NOT NULL DEFAULT '',     -- latest message from the build
    error         TEXT,
    agent_id      TEXT,
    folder_id     TEXT,
    facts_doc_id  TEXT,
    file_doc_ids  TEXT NOT NULL DEFAULT '[]'
)
"""

# Columns added after the first version. CREATE TABLE IF NOT EXISTS skips a table that already
# exists, so on its own it would never add these to an older data.db. migrate() adds whichever
# are missing instead. To add a column later, add it here.
ADDED_COLUMNS = {
    "kind": "TEXT NOT NULL DEFAULT 'client'",   # 'client' (intake form) or 'demo' (demo form)
    "demo_token": "TEXT",                       # the secret part of the demo link
    "demo_expires_at": "REAL",
    "screenshot": "TEXT",                       # path of the homepage picture on the demo page
    "screenshot_mobile": "TEXT",                # separate portrait capture; NULL on older demos
    "industry_id": "INTEGER",                   # the industry the client typed in, from the industries table
    "first_name": "TEXT NOT NULL DEFAULT ''",
    "last_name": "TEXT NOT NULL DEFAULT ''",
    "phone": "TEXT NOT NULL DEFAULT ''",
    "keap_contact_id": "TEXT",
    "keap_sync_error": "TEXT",
    "keap_tag_id": "TEXT",                     # last campaign tag confirmed on the contact
    "reuse_demo_crawl": "INTEGER NOT NULL DEFAULT 1",
    "delivery_status": "TEXT NOT NULL DEFAULT ''",  # only explicitly pending emails are sent
    "delivery_attempts": "INTEGER NOT NULL DEFAULT 0",
    "delivery_next_at": "REAL NOT NULL DEFAULT 0",
    "delivery_error": "TEXT",
    "keap_subscription_id": "TEXT",            # the Keap trial subscription that paid for this intake
}

INDUSTRIES = """
CREATE TABLE IF NOT EXISTS industries (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    key        TEXT NOT NULL UNIQUE,           -- the name in lower case, so "HVAC" and "hvac" are one industry
    name       TEXT NOT NULL,                  -- as it was first typed, such as "HVAC"
    status     TEXT NOT NULL DEFAULT 'draft',  -- 'draft' until you approve the questions, then 'approved'
    questions  TEXT NOT NULL DEFAULT '',       -- the common questions and their answers, as Markdown
    error      TEXT,                           -- why writing the questions last failed
    doc_id     TEXT,                           -- the ElevenLabs document every agent in the industry shares
    updated_at REAL NOT NULL
)
"""
INDUSTRY_UPDATABLE = {"status", "questions", "error", "doc_id"}

JSON_COLUMNS = {"facts", "files", "file_doc_ids"}
# Columns update() may change. Column names cannot be passed as SQL parameters, so they are
# checked against this list instead of being trusted.
UPDATABLE = {"status", "progress", "error", "agent_id", "folder_id", "facts_doc_id", "file_doc_ids", "facts", "files",
             "demo_token", "demo_expires_at", "screenshot", "screenshot_mobile", "keap_contact_id", "keap_sync_error", "keap_tag_id",
             "website", "company", "reuse_demo_crawl", "delivery_status", "delivery_attempts",
             "delivery_next_at", "delivery_error"}


def migrate(db):
    existing = {row["name"] for row in db.execute("PRAGMA table_info(requests)")}
    for column, definition in ADDED_COLUMNS.items():
        if column not in existing:
            try:
                db.execute(f"ALTER TABLE requests ADD COLUMN {column} {definition}")
            except sqlite3.OperationalError as e:
                # The app and the worker can start at the same moment; if the other one just
                # added this column, there is nothing left to do.
                if "duplicate column" not in str(e):
                    raise
    # A unique index makes lookups by token fast and makes a repeated token impossible.
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS requests_demo_token ON requests (demo_token)")
    # One paid trial builds one agent. Requests without a subscription (NULL) don't clash.
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS requests_keap_subscription ON requests (keap_subscription_id)")


@contextmanager
def connect():
    """Open the database, save the changes if the block succeeds (or undo them if it raises),
    and always close it. Creates the table, and any missing columns, the first time."""
    db = sqlite3.connect(DB_PATH, timeout=30)  # wait up to 30 s if another process is writing
    db.row_factory = sqlite3.Row  # rows behave like dicts: row["company"]
    try:
        db.execute(SCHEMA)
        db.execute(INDUSTRIES)
        migrate(db)
        with db:  # commit on success, roll back on error
            yield db
    finally:
        db.close()


def to_dict(row):
    if row is None:
        return None
    request = dict(row)
    for column in JSON_COLUMNS:
        request[column] = json.loads(request[column])
    return request


def add_request(company, website, contact_email, facts=None, files=None, kind="client", folder_id=None,
                industry_id=None, first_name="", last_name="", phone="", reuse_demo_crawl=True,
                keap_subscription_id=None):
    """Save a new request with status 'queued' and return its id. folder_id is a crawl the
    build should reuse instead of crawling the site again. reuse_demo_crawl lets the worker
    look for a demo crawl of the same site when it builds. Raises sqlite3.IntegrityError if
    another request already has this keap_subscription_id."""
    now = time.time()
    with connect() as db:
        cursor = db.execute(
            "INSERT INTO requests (created_at, updated_at, company, website, contact_email, facts, files, kind,"
            " folder_id, industry_id, first_name, last_name, phone, reuse_demo_crawl, keap_subscription_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (now, now, company, website, contact_email, json.dumps(facts or {}), json.dumps(files or []), kind,
             folder_id, industry_id, first_name, last_name, phone, int(reuse_demo_crawl), keap_subscription_id),
        )
        return cursor.lastrowid


def subscription_used(subscription_id):
    """True if an intake was already submitted for this Keap subscription."""
    with connect() as db:
        return db.execute("SELECT 1 FROM requests WHERE keap_subscription_id = ?", (subscription_id,)).fetchone() is not None


def get_request(request_id):
    with connect() as db:
        return to_dict(db.execute("SELECT * FROM requests WHERE id = ?", (request_id,)).fetchone())


def get_demo(token):
    """The request whose demo link has this token, or None."""
    with connect() as db:
        return to_dict(db.execute("SELECT * FROM requests WHERE demo_token = ?", (token,)).fetchone())


def recent_demos(since):
    """Demo requests made since this time (seconds since 1970), for the demo form's limits."""
    with connect() as db:
        rows = db.execute("SELECT * FROM requests WHERE kind = 'demo' AND created_at >= ?", (since,))
        return [to_dict(row) for row in rows]


def list_requests():
    """All requests, newest first."""
    with connect() as db:
        return [to_dict(row) for row in db.execute("SELECT * FROM requests ORDER BY id DESC")]


def claim_next():
    """Mark the oldest queued request as 'building' and return it, or None if nothing is waiting.

    BEGIN IMMEDIATE locks the database for writing before reading, so if two workers ever run
    at once they cannot both pick the same request."""
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM requests WHERE status = 'queued' ORDER BY id LIMIT 1").fetchone()
        if row is None:
            return None
        db.execute("UPDATE requests SET status = 'building', updated_at = ? WHERE id = ?", (time.time(), row["id"]))
    return get_request(row["id"])


def recover_deliveries():
    """Hold interrupted sends for review; SMTP may have accepted the email already.

    Called once at worker startup, with no other worker running. Do not reset
    these to pending: automatically retrying an unknown outcome can email twice.
    Pending emails, completed deliveries, and build/Keap state stay unchanged.
    """
    with connect() as db:
        db.execute(
            "UPDATE requests SET delivery_status = 'uncertain', delivery_error = ?, updated_at = ? "
            "WHERE delivery_status = 'sending'",
            ("The worker stopped during email delivery. Check whether it was received before retrying.", time.time()),
        )


def claim_delivery():
    """Atomically claim one due, live demo email and count this send attempt."""
    now = time.time()
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT * FROM requests WHERE kind = 'demo' AND status IN ('demo_ready', 'demo_sent') "
            "AND delivery_status = 'pending' AND delivery_next_at <= ? "
            "AND demo_expires_at > ? AND demo_token IS NOT NULL AND demo_token != '' "
            "AND agent_id IS NOT NULL AND agent_id != '' ORDER BY delivery_next_at, id LIMIT 1",
            (now, now),
        ).fetchone()
        if row is None:
            return None
        db.execute(
            "UPDATE requests SET delivery_status = 'sending', delivery_attempts = delivery_attempts + 1, "
            "updated_at = ? WHERE id = ?", (now, row["id"]),
        )
        return to_dict(db.execute("SELECT * FROM requests WHERE id = ?", (row["id"],)).fetchone())

def retry_delivery(request_id):
    """Queue a live demo's email to be sent again, and return whether it was queued.

    Refuses an expired or unbuilt demo, and one whose email is already pending or sending,
    so the admin's Resend button can never send two copies at once."""
    now = time.time()
    with connect() as db:
        cursor = db.execute(
            "UPDATE requests SET delivery_status = 'pending', delivery_attempts = 0, delivery_next_at = 0, "
            "delivery_error = NULL, updated_at = ? WHERE id = ? AND kind = 'demo' "
            "AND status IN ('demo_ready', 'demo_sent') AND delivery_status NOT IN ('pending', 'sending') "
            "AND demo_expires_at > ? AND demo_token IS NOT NULL AND demo_token != '' "
            "AND agent_id IS NOT NULL AND agent_id != ''",
            (now, request_id, now),
        )
        return cursor.rowcount == 1

def delete_request(request_id):
    with connect() as db:
        db.execute("DELETE FROM requests WHERE id = ?", (request_id,))


def update(request_id, **fields):
    """Change some columns of one request, for example update(3, status="failed", error="...")."""
    unknown = set(fields) - UPDATABLE
    if unknown:
        raise ValueError(f"Cannot update {', '.join(sorted(unknown))}")
    values = {k: json.dumps(v) if k in JSON_COLUMNS else v for k, v in fields.items()}
    values["updated_at"] = time.time()
    assignments = ", ".join(f"{column} = ?" for column in values)
    with connect() as db:
        db.execute(f"UPDATE requests SET {assignments} WHERE id = ?", (*values.values(), request_id))


# ---------------------------------------------------------------- Industries


def add_industry(name):
    """The id of the industry with this name, adding it as a draft with no questions if it's new.
    Case and extra spaces don't matter: "Real  estate" and "real estate" are one industry."""
    name = " ".join(name.split())
    with connect() as db:
        db.execute("INSERT OR IGNORE INTO industries (key, name, updated_at) VALUES (?, ?, ?)",
                   (name.lower(), name, time.time()))
        return db.execute("SELECT id FROM industries WHERE key = ?", (name.lower(),)).fetchone()["id"]


def get_industry(industry_id):
    with connect() as db:
        row = db.execute("SELECT * FROM industries WHERE id = ?", (industry_id,)).fetchone()
        return dict(row) if row else None


def list_industries():
    """All industries, drafts first, each with how many requests name it."""
    with connect() as db:
        rows = db.execute("SELECT industries.*, (SELECT COUNT(*) FROM requests WHERE industry_id = industries.id)"
                          " AS requests FROM industries ORDER BY status = 'approved', name COLLATE NOCASE")
        return [dict(row) for row in rows]


def industry_requests(industry_id):
    """The requests that name this industry, newest first."""
    with connect() as db:
        rows = db.execute("SELECT * FROM requests WHERE industry_id = ? ORDER BY id DESC", (industry_id,))
        return [to_dict(row) for row in rows]


def delete_industry(industry_id):
    """Delete an industry. Its requests stay, with no industry."""
    with connect() as db:
        db.execute("UPDATE requests SET industry_id = NULL WHERE industry_id = ?", (industry_id,))
        db.execute("DELETE FROM industries WHERE id = ?", (industry_id,))


def update_industry(industry_id, **fields):
    unknown = set(fields) - INDUSTRY_UPDATABLE
    if unknown:
        raise ValueError(f"Cannot update {', '.join(sorted(unknown))}")
    fields["updated_at"] = time.time()
    assignments = ", ".join(f"{column} = ?" for column in fields)
    with connect() as db:
        db.execute(f"UPDATE industries SET {assignments} WHERE id = ?", (*fields.values(), industry_id))
