"""The job queue is a table, not a separate broker.

A worker claims one row at a time and holds a lease on it. If the worker dies, the lease runs out and
another worker takes the job. In PostgreSQL the claim is one statement:

    UPDATE jobs SET status='RUNNING', ... WHERE id = (
        SELECT id FROM jobs WHERE <claimable> ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1) RETURNING *;

SQLite has no SKIP LOCKED, so the same select-then-update runs inside one write transaction.
"""
import json
import sqlite3
import time
from contextlib import closing

from . import db
from .config import LEASE_SECONDS

ACTIVE = ("QUEUED", "RUNNING", "WAITING_CUSTOMER", "RETRY_WAIT")
_ACTIVE_SQL = "('" + "','".join(ACTIVE) + "')"


def enqueue(tenant, utility, mode, kind="browser", state=None, key=None):
    """Returns (job id, created). The key is unique among unfinished jobs, so asking twice for the same
    work returns the job that is already there instead of queueing a second login."""
    key = key or f"{tenant}|{utility}"
    try:
        return db.x("INSERT INTO jobs(tenant, utility, mode, kind, key, status, state, created_at) "
                    "VALUES(?,?,?,?,?,'QUEUED',?,?)",
                    (tenant, utility, mode, kind, key, json.dumps(state or {}), db.now())), True
    except sqlite3.IntegrityError:
        return db.one(f"SELECT id FROM jobs WHERE key=? AND status IN {_ACTIVE_SQL}", (key,))["id"], False


def claim(worker, kinds=("browser", "general")):
    """Takes the oldest job this worker may run. A job waiting for a customer's code is never claimable."""
    now = time.time()
    marks = ",".join("?" * len(kinds))
    with closing(db._conn()) as c:
        c.isolation_level = None
        c.execute("BEGIN IMMEDIATE")
        r = c.execute(
            f"SELECT id FROM jobs WHERE kind IN ({marks}) AND run_after<=? AND (status IN ('QUEUED','RETRY_WAIT') "
            f"OR (status='RUNNING' AND phase='' AND lease_until<?)) ORDER BY id LIMIT 1", (*kinds, now, now)).fetchone()
        if r:
            c.execute("UPDATE jobs SET status='RUNNING', reason='', lease_owner=?, lease_until=?, attempts=attempts+1, "
                      "started_at=COALESCE(started_at, ?) WHERE id=?", (worker, now + LEASE_SECONDS, db.now(), r["id"]))
            r = dict(c.execute("SELECT * FROM jobs WHERE id=?", (r["id"],)).fetchone())
        c.execute("COMMIT")
    return r


def heartbeat(job_id):
    db.x("UPDATE jobs SET lease_until=? WHERE id=? AND status='RUNNING' AND phase=''",
         (time.time() + LEASE_SECONDS, job_id))


def get(job_id):
    return db.one("SELECT * FROM jobs WHERE id=?", (job_id,))


def next_due(kinds=("browser", "general")):
    """Seconds until the next waiting retry may run, or None."""
    marks = ",".join("?" * len(kinds))
    r = db.one(f"SELECT MIN(run_after) t FROM jobs WHERE status='RETRY_WAIT' AND kind IN ({marks})", tuple(kinds))
    return None if not r or r["t"] is None else max(0.0, r["t"] - time.time())
