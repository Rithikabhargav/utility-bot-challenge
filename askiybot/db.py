"""SQLite storage: the job queue, the coverage ledger, logs, audit trail.

SQLite stands in for PostgreSQL. The schema and the queries are written so they carry over.
"""
import shutil
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

from .config import DATA

DB = DATA / "askiy.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS consents(id INTEGER PRIMARY KEY, tenant TEXT, utility TEXT, granted_by TEXT,
  scope TEXT, text TEXT, granted_at TEXT, revoked_at TEXT);
CREATE TABLE IF NOT EXISTS credentials(tenant TEXT, utility TEXT, username TEXT, blob BLOB, wrapped_key BLOB,
  session_blob BLOB, needs_reauth INTEGER DEFAULT 0, updated_at TEXT, PRIMARY KEY(tenant, utility));
CREATE TABLE IF NOT EXISTS accounts(tenant TEXT, utility TEXT, account TEXT, in_scope INTEGER DEFAULT 1,
  discovered_at TEXT, PRIMARY KEY(tenant, utility, account));
CREATE TABLE IF NOT EXISTS raw_files(sha TEXT PRIMARY KEY, kind TEXT, path TEXT, size INTEGER, first_seen TEXT,
  wrapped_key BLOB);
CREATE TABLE IF NOT EXISTS operators(username TEXT PRIMARY KEY, salt BLOB, pw_hash BLOB, totp_blob BLOB, totp_key BLOB,
  enrolled INTEGER DEFAULT 0, failed INTEGER DEFAULT 0, locked_until REAL DEFAULT 0,
  last_step INTEGER DEFAULT 0, created_at TEXT, created_by TEXT, last_login TEXT);

-- Customer data. Every table carries the tenant, and the tenant is part of every key: a utility's account
-- number is not unique across customers.
CREATE TABLE IF NOT EXISTS raw_refs(sha TEXT, tenant TEXT, utility TEXT, account TEXT,
  PRIMARY KEY(sha, tenant, utility, account));
CREATE TABLE IF NOT EXISTS bills(tenant TEXT, utility TEXT, account TEXT, period TEXT, version INTEGER, issued TEXT,
  sha TEXT, kwh REAL, peak_kw REAL, total REAL, items TEXT, is_current INTEGER, source TEXT, fetched_at TEXT,
  PRIMARY KEY(tenant, utility, account, period, version));
CREATE TABLE IF NOT EXISTS readings(tenant TEXT, utility TEXT, account TEXT, ts INTEGER, dur INTEGER, kwh REAL,
  quality TEXT, PRIMARY KEY(tenant, utility, account, ts)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS usage_days(tenant TEXT, utility TEXT, account TEXT, day TEXT, n INTEGER, expected INTEGER,
  status TEXT, source TEXT, PRIMARY KEY(tenant, utility, account, day));
CREATE TABLE IF NOT EXISTS source_gaps(tenant TEXT, utility TEXT, account TEXT, period TEXT, reason TEXT,
  PRIMARY KEY(tenant, utility, account, period));
CREATE TABLE IF NOT EXISTS recon(tenant TEXT, utility TEXT, account TEXT, period TEXT, bill_kwh REAL,
  interval_kwh REAL, diff_pct REAL, status TEXT, PRIMARY KEY(tenant, utility, account, period));
CREATE TABLE IF NOT EXISTS quarantine(id INTEGER PRIMARY KEY, ts TEXT, tenant TEXT, utility TEXT, account TEXT,
  kind TEXT, ref TEXT, reason TEXT, sha TEXT);

-- The job queue. This table is the only place job progress is recorded.
CREATE TABLE IF NOT EXISTS jobs(id INTEGER PRIMARY KEY, tenant TEXT, utility TEXT, mode TEXT, kind TEXT, key TEXT,
  status TEXT, reason TEXT DEFAULT '', phase TEXT DEFAULT '', state TEXT, summary TEXT,
  attempts INTEGER DEFAULT 0, run_after REAL DEFAULT 0, lease_owner TEXT, lease_until REAL DEFAULT 0,
  created_at TEXT, started_at TEXT, finished_at TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS jobs_one_active ON jobs(key)
  WHERE status IN ('QUEUED','RUNNING','WAITING_CUSTOMER','RETRY_WAIT');

CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, ts TEXT, job INTEGER, utility TEXT, level TEXT, msg TEXT);
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, ts TEXT, actor TEXT, action TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS breakers(utility TEXT, capability TEXT, state TEXT, failures INTEGER, reason TEXT,
  changed_at TEXT, PRIMARY KEY(utility, capability));
CREATE TABLE IF NOT EXISTS incidents(id INTEGER PRIMARY KEY, ts TEXT, utility TEXT, capability TEXT, step TEXT,
  detail TEXT, snapshot TEXT, status TEXT);
CREATE TABLE IF NOT EXISTS proposals(id INTEGER PRIMARY KEY, ts TEXT, incident INTEGER, row TEXT, link TEXT,
  rows INTEGER, note TEXT, status TEXT, decided_by TEXT);
CREATE TABLE IF NOT EXISTS rules(utility TEXT, name TEXT, value REAL, approved_by TEXT, approved_at TEXT,
  PRIMARY KEY(utility, name));
CREATE TABLE IF NOT EXISTS rule_proposals(id INTEGER PRIMARY KEY, ts TEXT, utility TEXT, name TEXT, current REAL,
  proposed REAL, note TEXT, replay TEXT, status TEXT, decided_by TEXT);
CREATE TABLE IF NOT EXISTS alerts(id INTEGER PRIMARY KEY, ts TEXT, audience TEXT, utility TEXT, title TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS overrides(utility TEXT, capability TEXT, selectors TEXT, approved_by TEXT, approved_at TEXT,
  PRIMARY KEY(utility, capability));
CREATE TABLE IF NOT EXISTS drift(id INTEGER PRIMARY KEY, ts TEXT, utility TEXT, step TEXT, detail TEXT);
"""


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _conn():
    DATA.mkdir(exist_ok=True)
    c = sqlite3.connect(DB, timeout=30)
    c.row_factory = sqlite3.Row
    return c


def init():
    with closing(_conn()) as c:
        c.executescript(SCHEMA)
        c.commit()


def q(sql, p=()):
    with closing(_conn()) as c:
        return [dict(r) for r in c.execute(sql, p)]


def one(sql, p=()):
    rows = q(sql, p)
    return rows[0] if rows else None


def x(sql, p=()):
    with closing(_conn()) as c:
        cur = c.execute(sql, p)
        c.commit()
        return cur.lastrowid


def xmany(sql, rows):
    """Returns how many rows were actually written (INSERT OR IGNORE skips are not counted)."""
    with closing(_conn()) as c:
        before = c.total_changes
        c.executemany(sql, rows)
        c.commit()
        return c.total_changes - before


def audit(actor, action, detail=""):
    x("INSERT INTO audit(ts, actor, action, detail) VALUES(?,?,?,?)", (now(), actor, action, detail))


def alert(audience, utility, title, detail=""):
    x("INSERT INTO alerts(ts, audience, utility, title, detail) VALUES(?,?,?,?,?)",
      (now(), audience, utility, title, detail))


def reset():
    if DATA.exists():
        shutil.rmtree(DATA, ignore_errors=True)
    init()


init()
