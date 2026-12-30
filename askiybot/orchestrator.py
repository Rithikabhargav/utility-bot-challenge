"""Runs collection jobs: consent, login, 2FA, the coverage ledger, the data checks, failure handling.

Job progress lives only in the jobs table. The ledger tables (bills, usage_days, source_gaps) record
facts about data: what is held and what is missing. The planner compares the two to decide what to queue.
"""
import hashlib
import json
import os
import re
import time
import traceback
from collections import Counter
from datetime import date, timedelta

import pandas as pd
import pyotp
from bs4 import BeautifulSoup

from . import agent, db, jobs, parsers, vault
from .config import (AGENT, BACKFILL_MONTHS, CANARY, DATA, HISTORY_FACTOR, HISTORY_MIN_BILLS, HOLD_SECONDS, MAX_ATTEMPTS,
                     MAX_CODE_ATTEMPTS, MAX_HELD_PER_UTILITY, OUTAGE_BREAKER_THRESHOLD, RECON_TOLERANCE_PCT,
                     RETRY_DELAY, TZ, UTILS)
from .connector import BotError, PortalConnector, green_button_fetch

ACCT = "tenant=? AND utility=? AND account=?"

# Login sessions kept open while a customer finds their code: job id -> connector. This is the stand-in
# for a live browser. It is memory only on purpose: a half-finished login is never written to disk.
HELD = {}


def today():
    """The demo shares a simulated clock with the mock portal so months can be fast-forwarded."""
    from mock_portal.server import STATE
    return STATE.today


# ---------------------------------------------------------------- calendar helpers
def month_bounds(period):
    y, m = map(int, period.split("-"))
    return date(y, m, 1), date(y + (m == 12), m % 12 + 1, 1)


def month_add(period, n):
    y, m = map(int, period.split("-"))
    k = y * 12 + (m - 1) + n
    return f"{k // 12:04d}-{k % 12 + 1:02d}"


def expected_bill_periods(day, n):
    """Billing periods that should exist by now, newest first (bills arrive on the 5th)."""
    p, out = f"{day.year:04d}-{day.month:02d}", []
    while len(out) < n:
        p = month_add(p, -1)
        if month_bounds(p)[1] + timedelta(days=4) <= day:
            out.append(p)
    return out


def midnight(d):
    return int(pd.Timestamp(d, tz=TZ).timestamp())


# ---------------------------------------------------------------- consent and onboarding
def connect(tenant, utility, username, password, totp, granted_by, scope):
    """totp is the authenticator secret, or None when the customer prefers to type the code on each run."""
    text = (f"{granted_by} authorizes Askiy to sign in to the {UTILS[utility]['name']} customer portal on behalf of "
            f"{tenant} and to retrieve: {scope}. Access can be withdrawn at any time, which deletes the stored "
            f"sign-in details."
            + (" Askiy holds the authenticator secret and can generate sign-in codes itself." if totp else ""))
    db.x("UPDATE consents SET revoked_at=? WHERE tenant=? AND utility=? AND revoked_at IS NULL",
         (db.now(), tenant, utility))
    db.x("INSERT INTO consents(tenant, utility, granted_by, scope, text, granted_at) VALUES(?,?,?,?,?,?)",
         (tenant, utility, granted_by, scope, text, db.now()))
    db.audit(granted_by, "consent.granted", f"{tenant} / {utility}: {scope}")
    vault.put(tenant, utility, username, {"password": password, "totp": totp or None}, granted_by)


def record_consent_only(tenant, utility, granted_by, scope):
    """For utilities the bot may not automate: consent to hold data the customer uploads."""
    db.x("INSERT INTO consents(tenant, utility, granted_by, scope, text, granted_at) VALUES(?,?,?,?,?,?)",
         (tenant, utility, granted_by, scope, f"{granted_by} authorizes Askiy to store files uploaded for {tenant}.",
          db.now()))
    db.audit(granted_by, "consent.granted", f"{tenant} / {utility}: {scope}")


def active_consent(tenant, utility):
    return db.one("SELECT * FROM consents WHERE tenant=? AND utility=? AND revoked_at IS NULL "
                  "ORDER BY id DESC", (tenant, utility))


def revoke(tenant, utility, actor, erase=True):
    """Withdraws consent. Unfinished jobs are cancelled, and credentials and the saved session always go.
    With erase=True the bills and usage data collected under that consent go too. Returns a receipt."""
    db.x("UPDATE consents SET revoked_at=? WHERE tenant=? AND utility=? AND revoked_at IS NULL",
         (db.now(), tenant, utility))
    db.audit(actor, "consent.revoked", f"{tenant} / {utility}")
    vault.delete(tenant, utility, actor)
    live = db.q(f"SELECT id FROM jobs WHERE tenant=? AND utility=? AND status IN {jobs._ACTIVE_SQL}", (tenant, utility))
    for j in live:
        HELD.pop(j["id"], None)
        db.x("UPDATE jobs SET status='CANCELLED', reason='CONSENT_REVOKED', phase='', lease_until=0, finished_at=? "
             "WHERE id=?", (db.now(), j["id"]))
    receipt = {"credentials": "deleted", "jobs_cancelled": len(live)}
    if erase:
        receipt.update(erase_data(tenant, utility, actor))
    return receipt


DATA_TABLES = ("bills", "readings", "usage_days", "source_gaps", "recon", "quarantine")


def erase_data(tenant, utility, actor):
    """Deletes everything collected for this tenant at this utility: parsed rows, raw files and job logs.
    The consent history and the audit trail are kept, because they are the evidence of what was done."""
    who = (tenant, utility)
    n = Counter()
    n["accounts"] = db.one("SELECT COUNT(*) c FROM accounts WHERE tenant=? AND utility=?", who)["c"]
    for t in DATA_TABLES:
        n[t] = db.one(f"SELECT COUNT(*) c FROM {t} WHERE tenant=? AND utility=?", who)["c"]
        db.x(f"DELETE FROM {t} WHERE tenant=? AND utility=?", who)
    shas = {r["sha"] for r in db.q("SELECT sha FROM raw_refs WHERE tenant=? AND utility=?", who)}
    db.x("DELETE FROM raw_refs WHERE tenant=? AND utility=?", who)
    for sha in shas:
        if db.one("SELECT 1 x FROM raw_refs WHERE sha=?", (sha,)):
            continue                                   # an identical file is also held for someone else
        f = db.one("SELECT path FROM raw_files WHERE sha=?", (sha,))
        if f:
            try:
                os.remove(f["path"])
            except OSError:
                pass
            db.x("DELETE FROM raw_files WHERE sha=?", (sha,))   # the wrapped key goes with it
            n["raw_files"] += 1
    n["log_lines"] = db.one("SELECT COUNT(*) c FROM events WHERE job IN (SELECT id FROM jobs WHERE tenant=? AND utility=?)",
                            who)["c"]
    db.x("DELETE FROM events WHERE job IN (SELECT id FROM jobs WHERE tenant=? AND utility=?)", who)
    db.x("DELETE FROM accounts WHERE tenant=? AND utility=?", who)
    receipt = {k: n[k] for k in ("accounts", *DATA_TABLES, "raw_files", "log_lines")}
    db.audit(actor, "data.erased", f"{tenant} / {utility}: " + ", ".join(f"{v} {k}" for k, v in receipt.items()))
    return receipt


# ---------------------------------------------------------------- circuit breakers
def breaker_state(utility, capability):
    r = db.one("SELECT state FROM breakers WHERE utility=? AND capability=?", (utility, capability))
    return r["state"] if r else "closed"


def set_breaker(utility, capability, state, reason="", failures=0):
    db.x("INSERT OR REPLACE INTO breakers(utility, capability, state, failures, reason, changed_at) VALUES(?,?,?,?,?,?)",
         (utility, capability, state, failures, reason, db.now()))


def check_selectors(incident_id, row, link):
    """Tries a maintainer's selectors against the saved page. Returns how many bill rows they find."""
    inc = db.one("SELECT * FROM incidents WHERE id=?", (incident_id,))
    try:
        soup = BeautifulSoup(open(inc["snapshot"], encoding="utf-8").read(), "lxml")
        rows = soup.select(row)
        good = [r for r in rows if (a := r.select_one(link)) is not None and a.get("href")
                and re.search(r"\b20\d{2}-\d{2}\b", r.get_text(" "))]
    except Exception as e:
        raise ValueError(f"Not a usable selector: {e}")
    if not rows or len(good) != len(rows):
        raise ValueError(f"On the saved page these selectors find {len(rows)} rows, {len(good)} of them with a "
                         f"billing period and a download link. Nothing was changed.")
    return len(rows)


def approve_repair(incident_id, approver, row, link):
    """A maintainer supplies the corrected selectors. They are checked against the saved page, then the
    breaker goes half-open: customers stay blocked until the canary account passes with the fix."""
    n = check_selectors(incident_id, row, link)
    inc = db.one("SELECT * FROM incidents WHERE id=?", (incident_id,))
    db.x("INSERT OR REPLACE INTO overrides(utility, capability, selectors, approved_by, approved_at) VALUES(?,?,?,?,?)",
         (inc["utility"], inc["capability"], json.dumps({"row": row, "link": link}), approver, db.now()))
    db.x("UPDATE incidents SET status='fix applied, waiting for canary' WHERE id=?", (incident_id,))
    set_breaker(inc["utility"], inc["capability"], "half_open", "fix applied; canary must pass before customers run")
    db.audit(approver, "repair.applied", f"incident {incident_id}: {row} / {link} ({n} rows on the saved page)")
    return n


def _run_repair(ctx):
    """General-worker job: the agent reads the saved page and proposes selectors. It only writes a
    proposal row. It does not touch the selectors in use or the breaker."""
    inc = db.one("SELECT * FROM incidents WHERE id=?", (ctx.state["incident"],))
    if not inc or inc["status"] != "open":
        return _finish(ctx, "DONE", "Incident already handled.")
    ctx.log("info", "Maintenance agent (simulated) is reading the saved page. It sees no credentials and no customer data.")
    proposal, note = agent.propose(open(inc["snapshot"], encoding="utf-8").read())
    rows = 0
    if proposal:
        try:
            rows = check_selectors(inc["id"], proposal["row"], proposal["link"])
        except ValueError as e:
            proposal, note = None, f"The proposal did not pass the test on the saved page. {e}"
    db.x("INSERT INTO proposals(ts, incident, row, link, rows, note, status) VALUES(?,?,?,?,?,?,?)",
         (db.now(), inc["id"], (proposal or {}).get("row", ""), (proposal or {}).get("link", ""), rows, note,
          "waiting for approval" if proposal else "no proposal"))
    if not proposal:
        db.audit("maintenance agent", "repair.no_proposal", f"incident {inc['id']}: {note}")
        return _finish(ctx, "PARTIAL", f"No proposal. A maintainer fixes this one by hand. {note}", "NO_PROPOSAL")
    db.audit("maintenance agent", "repair.proposed", f"incident {inc['id']}: {proposal['row']} / {proposal['link']} "
                                                f"({rows} rows on the saved page)")
    db.alert("maintainers", inc["utility"], f"{UTILS[inc['utility']]['name']}: repair proposal ready",
             f"Incident {inc['id']}. Nothing changes until a person approves it and the canary passes.")
    ctx.log("info", f"Proposal: rows '{proposal['row']}', link '{proposal['link']}'. It matches {rows} bills on the "
                    f"saved page. Waiting for a person to approve. The breaker stays open.")
    return _finish(ctx, "DONE", "Proposal ready for review.")


def proposal_for(incident_id):
    return db.one("SELECT * FROM proposals WHERE incident=? ORDER BY id DESC", (incident_id,))


def approve_proposal(proposal_id, approver):
    """A person accepts the agent's proposal. From here it is the same path as a fix typed by hand:
    tested on the saved page, breaker half-open, canary must pass."""
    p = db.one("SELECT * FROM proposals WHERE id=?", (proposal_id,))
    if not p or p["status"] != "waiting for approval":
        raise ValueError("This proposal is not waiting for approval.")
    n = approve_repair(p["incident"], approver, p["row"], p["link"])
    db.x("UPDATE proposals SET status='approved', decided_by=? WHERE id=?", (approver, proposal_id))
    db.audit(approver, "repair.proposal_approved", f"incident {p['incident']}: proposal {proposal_id} from the agent")
    return n


def reject_proposal(proposal_id, actor):
    p = db.one("SELECT * FROM proposals WHERE id=?", (proposal_id,))
    if not p or p["status"] != "waiting for approval":
        raise ValueError("This proposal is not waiting for approval.")
    db.x("UPDATE proposals SET status='rejected', decided_by=? WHERE id=?", (actor, proposal_id))
    db.audit(actor, "repair.proposal_rejected", f"incident {p['incident']}: proposal {proposal_id}")


# ---------------------------------------------------------------- raw store and ingestion
def store_raw(b, kind, tenant, utility, account):
    """Original files are kept unmodified, addressed by the SHA-256 of their content, and encrypted on disk
    with a per-file data key (bills carry names, addresses and account numbers)."""
    sha = hashlib.sha256(b).hexdigest()
    path = DATA / "raw" / sha[:2] / sha
    if not path.exists() or not db.one("SELECT 1 x FROM raw_files WHERE sha=?", (sha,)):
        blob, wrapped = vault.seal(b)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(blob)
        db.x("INSERT OR REPLACE INTO raw_files(sha, kind, path, size, first_seen, wrapped_key) VALUES(?,?,?,?,?,?)",
             (sha, kind, str(path), len(b), db.now(), wrapped))
    db.x("INSERT OR IGNORE INTO raw_refs(sha, tenant, utility, account) VALUES(?,?,?,?)", (sha, tenant, utility, account))
    return sha


def read_raw(sha, actor):
    """Decrypts a stored file and checks it still matches its hash. Every read is audited."""
    r = db.one("SELECT * FROM raw_files WHERE sha=?", (sha,))
    if not r:
        return None
    data = vault.unseal(open(r["path"], "rb").read(), r["wrapped_key"])
    if hashlib.sha256(data).hexdigest() != sha:
        raise ValueError("stored file no longer matches its SHA-256")
    db.audit(actor, "raw.read", f"{r['kind']} {sha[:16]}")
    return data


def quarantine(tenant, utility, account, kind, ref, reason, sha):
    """The same file failing for the same reason is recorded once, however many runs meet it."""
    if db.one(f"SELECT 1 x FROM quarantine WHERE {ACCT} AND kind=? AND reason=? AND sha=?",
              (tenant, utility, account, kind, reason, sha)):
        return
    db.x("INSERT INTO quarantine(ts, tenant, utility, account, kind, ref, reason, sha) VALUES(?,?,?,?,?,?,?,?)",
         (db.now(), tenant, utility, account, kind, ref, reason, sha))


def _history_problem(who, period, kwh):
    """History check: a bill far outside this account's own past is probably the wrong data, even though
    the page loaded and the file parsed."""
    past = sorted(r["kwh"] for r in db.q(f"SELECT kwh FROM bills WHERE {ACCT} AND is_current=1 AND period!=?",
                                         (*who, period)))
    if len(past) < HISTORY_MIN_BILLS:
        return None
    usual, limit = past[len(past) // 2], history_limit(who[1])
    if usual > 0 and (kwh <= 0 or kwh > usual * limit or kwh < usual / limit):
        return (f"{kwh:.1f} kWh is far from this account's usual {usual:.1f} kWh "
                f"(more than {limit:g} times apart). Held for review.")
    return None


# ---------------------------------------------------------------- rule review by the agent
def history_limit(utility):
    """The history-check limit for a utility: the approved rule if there is one, otherwise the default."""
    r = db.one("SELECT value FROM rules WHERE utility=? AND name='history_limit'", (utility,))
    return r["value"] if r else float(HISTORY_FACTOR)


def _bill_ratios(utility):
    """How many times each accepted bill differs from its account's usual. Numbers only: this list is all
    the agent is given, so it never sees a customer, an account or a bill."""
    out = []
    for a in db.q("SELECT DISTINCT tenant, account FROM bills WHERE utility=? AND is_current=1", (utility,)):
        kwh = [r["kwh"] for r in db.q(f"SELECT kwh FROM bills WHERE {ACCT} AND is_current=1",
                                      (a["tenant"], utility, a["account"]))]
        if len(kwh) <= HISTORY_MIN_BILLS:
            continue
        for i, k in enumerate(kwh):
            rest = sorted(kwh[:i] + kwh[i + 1:])
            usual = rest[len(rest) // 2]
            if k > 0 and usual > 0:
                out.append(max(k / usual, usual / k))
    return out


def request_rule_review(utility):
    return jobs.enqueue(AGENT, utility, "rule_review", kind="general", key=f"rule_review|{utility}")


def _run_rule_review(ctx):
    """General-worker job: the agent proposes a history-check limit for one utility. The proposal is
    replayed over the bills already held. It only writes a proposal row."""
    u, current, ratios = ctx.utility, history_limit(ctx.utility), _bill_ratios(ctx.utility)
    ctx.log("info", f"Maintenance agent (simulated) is reviewing the history check for {UTILS[u]['name']}. "
                    f"It is given {len(ratios)} numbers and nothing else.")
    limit, note = agent.propose_rule(ratios, current)
    if limit is None or limit == current:
        status, replay = ("no proposal" if limit is None else "no change needed"), ""
    else:
        status = "waiting for approval"
        replay = (f"Replayed over {len(ratios)} accepted bills: {sum(r > limit for r in ratios)} would be held at "
                  f"{limit:g} times, {sum(r > current for r in ratios)} at today's {current:g} times.")
    db.x("INSERT INTO rule_proposals(ts, utility, name, current, proposed, note, replay, status) VALUES(?,?,?,?,?,?,?,?)",
         (db.now(), u, "history_limit", current, limit, note, replay, status))
    db.audit("maintenance agent", "rule.proposed" if replay else "rule.no_proposal", f"{u}: {note}")
    ctx.log("info", f"{note} {replay}".strip())
    return _finish(ctx, "DONE", "Rule proposal ready for review." if replay else f"No rule change proposed. {note}")


def decide_rule(proposal_id, actor, approve):
    """A person approves or rejects. Only approval changes the rule the history check uses."""
    p = db.one("SELECT * FROM rule_proposals WHERE id=?", (proposal_id,))
    if not p or p["status"] != "waiting for approval":
        raise ValueError("This proposal is not waiting for approval.")
    if approve:
        if not agent.safe_limit(p["proposed"]):
            raise ValueError("The proposed limit is outside the allowed bounds.")
        db.x("INSERT OR REPLACE INTO rules(utility, name, value, approved_by, approved_at) VALUES(?,?,?,?,?)",
             (p["utility"], p["name"], p["proposed"], actor, db.now()))
    db.x("UPDATE rule_proposals SET status=?, decided_by=? WHERE id=?",
         ("approved" if approve else "rejected", actor, proposal_id))
    db.audit(actor, "rule.approved" if approve else "rule.rejected",
             f"{p['utility']} {p['name']}: {p['current']:g} to {p['proposed']:g}")


def ingest_bill(tenant, utility, account, b, source, period=None, history=True):
    """Returns (outcome, detail). outcome: new, new_version, duplicate, quarantined."""
    who = (tenant, utility, account)
    sha = store_raw(b, "bill", *who)
    try:
        p = parsers.parse_bill(b)
    except Exception as e:
        quarantine(*who, "bill", period or "?", str(e), sha)
        return "quarantined", str(e)
    kind, problem = "bill", None
    if p["account"] != account:                                      # identity check inside the file
        problem = f"bill is for account {p['account']}, expected {account}"
    elif period and p["period"] != period:
        problem = f"bill is for period {p['period']}, expected {period}"
    elif abs(round(sum(v for _, v in p["items"]), 2) - p["total"]) > 0.02:
        problem = "line items do not add up to the total"
    elif history and (problem := _history_problem(who, p["period"], p["kwh"])):
        kind = "history"
    if problem:
        quarantine(*who, kind, p["period"], problem, sha)
        return "quarantined", problem
    cur = db.one(f"SELECT * FROM bills WHERE {ACCT} AND period=? AND is_current=1", (*who, p["period"]))
    if cur and cur["sha"] == sha:
        return "duplicate", p["period"]
    version = cur["version"] + 1 if cur else 1
    if cur:
        db.x(f"UPDATE bills SET is_current=0 WHERE {ACCT} AND period=?", (*who, p["period"]))
    db.x("INSERT INTO bills(tenant, utility, account, period, version, issued, sha, kwh, peak_kw, total, items, "
         "is_current, source, fetched_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,1,?,?)",
         (*who, p["period"], version, p["issued"], sha, p["kwh"], p["peak_kw"], p["total"],
          json.dumps(p["items"]), source, db.now()))
    db.x(f"DELETE FROM source_gaps WHERE {ACCT} AND period=?", (*who, p["period"]))
    return ("new_version" if cur else "new"), p["period"]


def release(quarantine_id, actor):
    """An operator has reviewed a bill held by the history check and confirms it is genuine."""
    q = db.one("SELECT * FROM quarantine WHERE id=? AND kind='history'", (quarantine_id,))
    if not q:
        raise ValueError("Only bills held by the history check can be released.")
    out = ingest_bill(q["tenant"], q["utility"], q["account"], read_raw(q["sha"], actor), "released after review",
                      q["ref"], history=False)
    db.x("DELETE FROM quarantine WHERE id=?", (quarantine_id,))
    db.audit(actor, "quarantine.released", f"{q['tenant']} / {q['utility']} / {q['account']} {q['ref']}: {out[0]}")
    return out


def ingest_usage(tenant, utility, account, b, source, fmt=None):
    who = (tenant, utility, account)
    spec = UTILS[utility]
    dur = spec["freq_min"] * 60
    sha = store_raw(b, "usage", *who)
    try:
        df = parsers.parse_usage(b, fmt or spec["fmt"], spec["freq_min"])
        if df.empty:
            raise parsers.ParseError("file has no readings")
        if (df["kwh"] < 0).any():
            raise parsers.ParseError("file contains negative consumption")
        if (df["dur"] != dur).any():
            raise parsers.ParseError(f"interval length is not the expected {spec['freq_min']} minutes")
    except Exception as e:
        quarantine(*who, "usage", source, str(e), sha)
        return dict(status="quarantined", reason=str(e))
    df = df.drop_duplicates("ts")
    # Insert-or-ignore on (tenant, utility, account, interval start): a job that runs twice writes nothing twice.
    written = db.xmany("INSERT OR IGNORE INTO readings(tenant, utility, account, ts, dur, kwh, quality) VALUES(?,?,?,?,?,?,?)",
                       [(*who, int(t), int(d), float(k), q)
                        for t, d, k, q in zip(df["ts"], df["dur"], df["kwh"], df["quality"])])
    # Completeness per local day, counted from what is now in the store (not just this file).
    local = pd.to_datetime(df["ts"], unit="s", utc=True).dt.tz_convert(TZ)
    first, last = local.min().date(), local.max().date()
    have = db.q(f"SELECT ts FROM readings WHERE {ACCT} AND ts>=? AND ts<?",
                (*who, midnight(first), midnight(last + timedelta(days=1))))
    counts = Counter(pd.to_datetime([r["ts"] for r in have], unit="s", utc=True).tz_convert(TZ).date)
    gaps, d = [], first
    while d <= last:
        expected = (midnight(d + timedelta(days=1)) - midnight(d)) // dur     # 92 or 100 on DST days
        n = counts.get(d, 0)
        if n != expected:
            gaps.append(d.isoformat())
        db.x("INSERT OR REPLACE INTO usage_days(tenant, utility, account, day, n, expected, status, source) "
             "VALUES(?,?,?,?,?,?,?,?)", (*who, d.isoformat(), n, expected, "ok" if n == expected else "gap", source))
        d += timedelta(days=1)
    return dict(status="ok", new=written, dup=len(df) - written, gap_days=gaps, days=(last - first).days + 1,
                estimated=int((df["quality"] == "E").sum()))


def month_complete(tenant, utility, account, month, day):
    first, nxt = month_bounds(month)
    end = min(nxt, day)
    need = (end - first).days
    if need <= 0:
        return True
    r = db.one(f"SELECT COUNT(*) c FROM usage_days WHERE {ACCT} AND day>=? AND day<? AND status='ok'",
               (tenant, utility, account, first.isoformat(), end.isoformat()))
    return r["c"] == need


def reconcile(tenant, utility, account, period, day):
    """Interval readings for a billing period should add up to the consumption printed on the bill."""
    who = (tenant, utility, account)
    bill = db.one(f"SELECT * FROM bills WHERE {ACCT} AND period=? AND is_current=1", (*who, period))
    first, nxt = month_bounds(period)
    if not bill or nxt > day or not month_complete(*who, period, day):
        return None
    s = db.one(f"SELECT SUM(kwh) s FROM readings WHERE {ACCT} AND ts>=? AND ts<?",
               (*who, midnight(first), midnight(nxt)))["s"] or 0.0
    diff = abs(s - bill["kwh"]) / bill["kwh"] * 100 if bill["kwh"] else 100.0
    status = "ok" if diff <= RECON_TOLERANCE_PCT else "mismatch"
    db.x("INSERT OR REPLACE INTO recon(tenant, utility, account, period, bill_kwh, interval_kwh, diff_pct, status) "
         "VALUES(?,?,?,?,?,?,?,?)", (*who, period, bill["kwh"], round(s, 1), round(diff, 2), status))
    if status == "mismatch":
        quarantine(*who, "reconciliation", period,
                   f"bill says {bill['kwh']:.1f} kWh, meter data adds up to {s:.1f} kWh ({diff:.1f}% apart)", bill["sha"])
    return status


# ---------------------------------------------------------------- planner and scheduler
def missing(tenant, utility, day):
    """Expected minus held, read from the ledger. Nothing here contacts the utility."""
    accts = [r["account"] for r in db.q("SELECT account FROM accounts WHERE tenant=? AND utility=? AND in_scope=1",
                                        (tenant, utility))]
    if not accts:
        return dict(first_run=True, bills=0, usage_months=0)
    cur, latest = f"{day.year:04d}-{day.month:02d}", expected_bill_periods(day, 1)[0]
    bills = usage = 0
    for a in accts:
        who = (tenant, utility, a)
        held = db.one(f"SELECT 1 x FROM bills WHERE {ACCT} AND period=? AND is_current=1", (*who, latest))
        gap = db.one(f"SELECT 1 x FROM source_gaps WHERE {ACCT} AND period=?", (*who, latest))
        bills += not (held or gap)
        months = {month_add(cur, -1), latest} | ({cur} if day.day > 1 else set())
        months |= {r["m"] for r in db.q(f"SELECT DISTINCT substr(day,1,7) m FROM usage_days WHERE {ACCT} AND status='gap'", who)}
        usage += sum(not month_complete(*who, m, day) for m in months)
    return dict(first_run=False, bills=bills, usage_months=usage)


def _queue_customers(utility, log):
    for r in db.q("SELECT tenant FROM credentials WHERE utility=? AND tenant!=?", (utility, CANARY)):
        m = missing(r["tenant"], utility, today())
        if not (m["first_run"] or m["bills"] or m["usage_months"]):
            log("ok", f"{r['tenant']} at {UTILS[utility]['name']}: nothing is missing, so no job is queued and no login is made.")
            continue
        job_id, new = jobs.enqueue(r["tenant"], utility, "backfill" if m["first_run"] else "incremental")
        log("info", f"{r['tenant']} at {UTILS[utility]['name']}: " +
            ("first collection" if m["first_run"] else f"{m['bills']} bills and {m['usage_months']} usage months missing") +
            (f". Queued as job {job_id}." if new else f". Job {job_id} is already in the queue."))


def schedule(emit=None):
    """The scheduled tick. Each utility's canary is queued first; customers of that utility are queued
    only when its canary passes."""
    log = emit or (lambda level, msg: None)
    out = []
    for u, spec in UTILS.items():
        if not spec["automation_allowed"]:
            continue
        if db.one("SELECT 1 x FROM credentials WHERE tenant=? AND utility=?", (CANARY, u)):
            out.append(jobs.enqueue(CANARY, u, "canary", state={"scheduled": True})[0])
        else:
            _queue_customers(u, log)
    log("info", f"Scheduler queued {len(out)} canary jobs. Customer jobs follow each canary that passes.")
    return out


def submit_upload(tenant, utility, account, raw, name, actor="customer"):
    """Customer upload: the file is stored encrypted, then a light job checks it like any download."""
    if not active_consent(tenant, utility):
        raise ValueError("No active consent for this utility, so uploads are not accepted.")
    sha = store_raw(raw, "bill" if raw.startswith(b"%PDF") else "usage", tenant, utility, account)
    db.x("INSERT OR IGNORE INTO accounts(tenant, utility, account, in_scope, discovered_at) VALUES(?,?,?,1,?)",
         (tenant, utility, account, db.now()))
    db.audit(actor, "file.uploaded", f"{tenant} / {utility} / {account} / {name}")
    return jobs.enqueue(tenant, utility, "upload", kind="general", key=f"{tenant}|{utility}|upload|{sha}",
                        state={"sha": sha, "account": account, "name": name})


# ---------------------------------------------------------------- running one job
class Ctx:
    def __init__(self, job, emit):
        self.job, self.tenant, self.utility, self.mode = job["id"], job["tenant"], job["utility"], job["mode"]
        self.state = json.loads(job["state"] or "{}")
        self.emit = emit
        self.stats = Counter()

    def log(self, level, msg):
        msg = vault.redact(msg)
        db.x("INSERT INTO events(ts, job, utility, level, msg) VALUES(?,?,?,?,?)",
             (db.now(), self.job, self.utility, level, msg))
        jobs.heartbeat(self.job)                       # a working job keeps renewing its lease
        if self.emit:
            self.emit(level, msg)

    def result(self, status, note="", reason="", phase=""):
        return dict(id=self.job, tenant=self.tenant, utility=self.utility, mode=self.mode, status=status,
                    reason=reason, phase=phase, note=note, stats=dict(self.stats))


def _finish(ctx, status, note="", reason=""):
    HELD.pop(ctx.job, None)
    db.x("UPDATE jobs SET status=?, reason=?, phase='', summary=?, finished_at=?, lease_owner=NULL, lease_until=0 "
         "WHERE id=?", (status, reason, json.dumps({"note": note, **ctx.stats}), db.now(), ctx.job))
    ctx.log("ok" if status == "DONE" else "warn",
            f"Job {ctx.job} finished: {status}{' (' + reason + ')' if reason else ''}. {note}".strip())
    return ctx.result(status, note, reason)


def _retry(ctx, note, reason, delay, counts=True):
    db.x("UPDATE jobs SET status='RETRY_WAIT', reason=?, run_after=?, lease_owner=NULL, lease_until=0, "
         "attempts=attempts-? WHERE id=?", (reason, time.time() + delay, 0 if counts else 1, ctx.job))
    ctx.log("warn", f"Job {ctx.job} will be tried again later ({reason}). {note}")
    return ctx.result("RETRY_WAIT", note, reason)


def _guard(ctx, fn):
    try:
        return fn()
    except BotError as e:
        return _fail(ctx, e)
    except Exception as e:
        ctx.log("error", f"Unexpected error: {e}")
        ctx.log("error", traceback.format_exc(limit=3))
        return _finish(ctx, "FAILED", str(e), "ERROR")


def run_job(job, emit=None):
    """Called by a worker with a job it has just claimed."""
    ctx = Ctx(job, emit)
    if job["attempts"] > MAX_ATTEMPTS:
        return _finish(ctx, "FAILED", f"Claimed {job['attempts']} times without finishing.", "ATTEMPTS")
    step = {"upload": _run_upload, "repair": _run_repair, "rule_review": _run_rule_review}.get(ctx.mode, _begin)
    return _guard(ctx, lambda: step(ctx))


def _run_upload(ctx):
    s, day = ctx.state, today()
    who = (ctx.tenant, ctx.utility, s["account"])
    if not active_consent(ctx.tenant, ctx.utility):
        return _finish(ctx, "FAILED", "No active consent on record.", "NO_CONSENT")
    raw = read_raw(s["sha"], f"job {ctx.job}")
    if raw.startswith(b"%PDF"):
        outcome, detail = ingest_bill(*who, raw, "customer upload")
        ctx.stats[f"bills_{outcome}"] += 1
        bad = detail if outcome == "quarantined" else ""
    else:
        r = ingest_usage(*who, raw, "customer upload", parsers.sniff_format(raw))
        bad = r.get("reason", "")
        ctx.stats["readings_new"] += r.get("new", 0)
        ctx.stats["gap_days"] += len(r.get("gap_days", []))
    for p in expected_bill_periods(day, BACKFILL_MONTHS):
        reconcile(*who, p, day)
    ctx.log("info", f"Upload '{s['name']}' for {s['account']} went through the same checks as a bot download.")
    return _finish(ctx, "PARTIAL", f"Upload quarantined: {bad}", "QUARANTINED") if bad else _finish(ctx, "DONE")


def _begin(ctx):
    spec, u = UTILS[ctx.utility], ctx.utility
    ctx.log("info", f"Job {ctx.job}: {ctx.mode} for {ctx.tenant} at {spec['name']} (simulated date {today()})")
    if not spec["automation_allowed"]:
        return _finish(ctx, "FAILED", "This utility's terms prohibit automated access. Use customer upload instead.",
                       "TERMS_PROHIBIT")
    if not active_consent(ctx.tenant, u):
        return _finish(ctx, "FAILED", "No active consent on record. The bot does not run without it.", "NO_CONSENT")
    state = breaker_state(u, "login")
    if state != "closed" and ctx.mode != "canary":
        return _finish(ctx, "CANCELLED", f"Circuit breaker for {spec['name']} sign-in is {state}. "
                                         f"No request was sent, so no customer account can be locked.", "BREAKER_OPEN")
    creds = vault.get(ctx.tenant, u, f"job {ctx.job}")
    if creds is None:
        return _finish(ctx, "FAILED", "No stored credentials.", "NO_CREDENTIALS")
    if creds["needs_reauth"]:
        return _finish(ctx, "CANCELLED", "Waiting for the customer to update their password. The bot does not retry "
                                         "a rejected password.", "AWAITING_PASSWORD")
    conn = PortalConnector(u, ctx.log, cookies=vault.load_session(ctx.tenant, u))
    if conn.cookies and conn.session_valid():
        ctx.log("ok", "Saved session is still valid. No password sent, no 2FA needed.")
        return _collect(ctx, conn, creds)
    # A first login with no authenticator secret will need the customer. Do not start one if this
    # utility already has as many sessions waiting for customers as it is allowed.
    if not creds.get("totp") and not conn.cookies and _held_count(u) >= MAX_HELD_PER_UTILITY:
        return _retry(ctx, f"{MAX_HELD_PER_UTILITY} sessions at {spec['name']} are already waiting for customer codes.",
                      "HELD_CAP", 30, counts=False)
    result = conn.login(creds["username"], creds["password"])
    if result == "ok":
        ctx.log("ok", "Signed in. The utility recognised this device, so it did not ask for a code.")
        return _collect(ctx, conn, creds)
    method = conn.twofa_method
    ctx.log("info", f"The utility is asking for a second factor: {method}.")
    if method == "totp" and creds.get("totp"):
        code = pyotp.TOTP(creds["totp"]).now()
        vault.register_secret(code)
        conn.submit_code(code)
        ctx.log("ok", "Generated the code from the authenticator secret the customer chose to store (held in the vault).")
        return _collect(ctx, conn, creds)
    return _hold(ctx, conn, method)


# ---------------------------------------------------------------- 2FA codes typed by the customer
def _held_count(utility):
    return db.one("SELECT COUNT(*) c FROM jobs WHERE utility=? AND status='RUNNING' AND phase='awaiting_code'",
                  (utility,))["c"]


def _hold(ctx, conn, method):
    """Keeps the login session open for a short window while the customer finds the code."""
    until = time.time() + HOLD_SECONDS
    HELD[ctx.job] = conn
    db.x("UPDATE jobs SET phase='awaiting_code', state=?, lease_until=? WHERE id=?",
         (json.dumps({**ctx.state, "attempts": 0, "held_until": until, "method": method}), until, ctx.job))
    where = {"sms": "by text message", "email": "by email", "totp": "in their authenticator app"}[method]
    db.alert("customer", ctx.utility, "Verification code needed",
             f"{UTILS[ctx.utility]['name']} is asking for a code the account holder has {where}. "
             f"Enter it within {HOLD_SECONDS} seconds to let job {ctx.job} continue.")
    ctx.log("info", f"Waiting for the customer's code. The login session is held open for {HOLD_SECONDS} seconds; "
                    f"after that it is closed and a fresh login starts when the customer is ready.")
    return ctx.result("RUNNING", "Waiting for the account holder to enter the code", phase="awaiting_code")


def expire_holds(force_job=None):
    """Closes held sessions whose window has passed. Called before every claim and every code submission."""
    out = []
    for j in db.q("SELECT * FROM jobs WHERE status='RUNNING' AND phase='awaiting_code'"):
        st = json.loads(j["state"] or "{}")
        if j["id"] != force_job and j["id"] in HELD and st.get("held_until", 0) > time.time():
            continue
        HELD.pop(j["id"], None)                        # the browser is closed; nothing of the login is kept
        db.x("UPDATE jobs SET status='WAITING_CUSTOMER', phase='', reason='CODE_WINDOW_PASSED', lease_owner=NULL, "
             "lease_until=0 WHERE id=?", (j["id"],))
        db.x("INSERT INTO events(ts, job, utility, level, msg) VALUES(?,?,?,?,?)",
             (db.now(), j["id"], j["utility"], "warn", f"Job {j['id']}: no code arrived in time. Session closed. "
                                                        f"Waiting for the customer to say they are ready."))
        db.alert("customer", j["utility"], "Ready to verify?",
                 f"The code window for job {j['id']} passed. Tell us when you are ready and a new code will be sent.")
        out.append(j["id"])
    return out


def customer_ready(job_id):
    """The customer says they can answer now. The job goes back in the queue and starts a fresh login."""
    db.x("UPDATE jobs SET status='QUEUED', reason='', attempts=0, run_after=0 WHERE id=? AND status='WAITING_CUSTOMER'",
         (job_id,))


def submit_code(job_id, code, emit=None):
    expire_holds()
    job = jobs.get(job_id)
    ctx = Ctx(job, emit)
    if job["status"] != "RUNNING" or job["phase"] != "awaiting_code":
        return ctx.result(job["status"], "The code window has passed. Press 'I am ready' for a new code.", job["reason"])
    vault.register_secret(code)
    conn = HELD[job_id]

    def go():
        if not active_consent(ctx.tenant, ctx.utility):
            return _finish(ctx, "CANCELLED", "Consent was withdrawn while waiting.", "CONSENT_REVOKED")
        try:
            conn.submit_code(code)
        except BotError as e:
            if e.kind != "BAD_CODE":
                raise
            attempts = ctx.state.get("attempts", 0) + 1
            if attempts >= MAX_CODE_ATTEMPTS:
                return _finish(ctx, "FAILED", f"{MAX_CODE_ATTEMPTS} wrong codes. Stopped here so the account is not locked.",
                               "BAD_CODES")
            db.x("UPDATE jobs SET state=? WHERE id=?", (json.dumps({**ctx.state, "attempts": attempts}), job_id))
            ctx.log("warn", f"The utility rejected that code. Attempt {attempts} of {MAX_CODE_ATTEMPTS}.")
            return ctx.result("RUNNING", "Code rejected, try again", phase="awaiting_code")
        HELD.pop(job_id, None)
        db.x("UPDATE jobs SET phase='' WHERE id=?", (job_id,))
        ctx.log("ok", "Code accepted in the same session. 'Remember this device' was ticked, so later runs should "
                      "not need a code.")
        return _collect(ctx, conn, vault.get(ctx.tenant, ctx.utility, f"job {job_id}"))

    return _guard(ctx, go)


# ---------------------------------------------------------------- collection
def _collect(ctx, conn, creds):
    """One login does all the pending work for every account on the connection."""
    u, spec, day = ctx.utility, UTILS[ctx.utility], today()
    if not active_consent(ctx.tenant, u):              # checked again before anything is written
        return _finish(ctx, "CANCELLED", "Consent was withdrawn before data was stored.", "CONSENT_REVOKED")
    vault.save_session(ctx.tenant, u, conn.cookies)
    found = conn.discover_accounts()
    known = {r["account"]: r["in_scope"] for r in db.q("SELECT account, in_scope FROM accounts WHERE tenant=? AND utility=?",
                                                       (ctx.tenant, u))}
    for a in found:
        if a not in known:
            db.x("INSERT INTO accounts(tenant, utility, account, in_scope, discovered_at) VALUES(?,?,?,1,?)",
                 (ctx.tenant, u, a, db.now()))
            known[a] = 1
            ctx.log("info", f"Discovered account {a} on this login.")
    scope = [a for a in found if known[a]]
    ctx.log("info", f"{len(found)} accounts on this login, {len(scope)} in scope.")
    clean = True
    for a in scope:
        clean &= _collect_bills(ctx, conn, a, day)
        clean &= _collect_usage(ctx, conn, creds, a, day)
        for p in expected_bill_periods(day, BACKFILL_MONTHS):
            if reconcile(ctx.tenant, u, a, p, day) == "mismatch":
                ctx.stats["recon_mismatch"] += 1
                ctx.log("warn", f"{a} {p}: the bill and the meter data disagree. Bill held for review.")
    ctx.stats["requests"] = conn.requests
    ctx.log("info", f"{conn.requests} requests sent this run, spaced at least {spec['min_interval']} s apart "
                    f"(stands in for 2 s in production).")
    if clean:
        fails = db.one("SELECT failures FROM breakers WHERE utility=? AND capability='login'", (u,))
        if fails and fails["failures"]:
            set_breaker(u, "login", "closed", "recovered")
    if ctx.mode == "canary" and clean:
        wrong = _canary_answers(ctx, found, day)
        if wrong:
            clean = False
            ctx.log("error", "Canary reached the site but its known answers do not match: " + "; ".join(wrong))
        else:
            for b in db.q("SELECT capability FROM breakers WHERE utility=? AND state!='closed'", (u,)):
                set_breaker(u, b["capability"], "closed", "canary passed")
                ctx.log("ok", f"Canary passed. Circuit breaker for {b['capability']} is closed again.")
            db.x("UPDATE incidents SET status='resolved' WHERE utility=? AND status!='resolved'", (u,))
            if ctx.state.get("scheduled"):
                _queue_customers(u, ctx.log)
    if ctx.mode == "canary" and not clean and ctx.state.get("scheduled"):
        ctx.log("warn", f"Canary did not pass at {spec['name']}. Customer jobs for this utility are not queued.")
    return _finish(ctx, "DONE" if clean else "PARTIAL",
                   "" if clean else "Some data was not collected. See the Health page.")


def _canary_answers(ctx, found, day):
    """The canary is Askiy's own account, so the right answers are known in advance."""
    u, want, p = ctx.utility, UTILS[ctx.utility]["canary_account"], expected_bill_periods(day, 1)[0]
    who, wrong = (ctx.tenant, u, want), []
    if found != [want]:
        wrong.append(f"expected exactly account {want}, the site showed {found}")
    if not db.one(f"SELECT 1 x FROM bills WHERE {ACCT} AND period=? AND is_current=1", (*who, p)):
        wrong.append(f"the bill for {p} is not held")
    rec = db.one(f"SELECT status FROM recon WHERE {ACCT} AND period=?", (*who, p))
    if not rec or rec["status"] != "ok":
        wrong.append(f"the bill for {p} does not add up to the meter data")
    return wrong


def _blocked(ctx, capability):
    state = breaker_state(ctx.utility, capability)
    if state != "closed" and ctx.mode != "canary":
        ctx.log("warn", f"Skipping {capability}: circuit breaker is {state}. Other data still flows.")
        return True
    return False


def _collect_bills(ctx, conn, account, day):
    u, who = ctx.utility, (ctx.tenant, ctx.utility, account)
    if _blocked(ctx, "bills"):
        return False
    try:
        listed = conn.list_bills(account)
        held = {r["period"]: r for r in db.q(f"SELECT period, issued FROM bills WHERE {ACCT} AND is_current=1", who)}
        window = expected_bill_periods(day, BACKFILL_MONTHS if ctx.mode == "backfill" else 1)
        todo, skipped = [], 0
        for b in listed:
            h = held.get(b["period"])
            if h is None:
                if b["period"] in window:
                    todo.append((b, "new"))
            elif h["issued"] != b["issued"]:
                todo.append((b, "reissued by the utility"))      # checked for every listed bill, the list is one request
            elif b["period"] in window:
                skipped += 1
        listed_periods = {b["period"] for b in listed}
        for p in window:
            if p not in listed_periods and p not in held:
                db.x("INSERT OR IGNORE INTO source_gaps(tenant, utility, account, period, reason) VALUES(?,?,?,?,?)",
                     (*who, p, "not offered by the portal (outside its retention window)"))
                ctx.stats["source_gaps"] += 1
        ctx.stats["bills_already_held"] += skipped
        ctx.log("info", f"{account} bills: portal lists {len(listed)}, wanted {len(window)}, already held {skipped}, "
                        f"to download {len(todo)}.")
        if not todo and ctx.mode != "backfill" and not skipped:
            ctx.log("info", f"{account}: no new bill yet. That is a normal outcome, not a failure.")
        for b, why in todo:
            outcome, detail = ingest_bill(*who, conn.download(b["url"], "bills", "pdf"), "portal bot", b["period"])
            ctx.stats[f"bills_{outcome}"] += 1
            if outcome == "new_version":
                ctx.log("warn", f"{account} {b['period']}: {why}. Stored as a new version; the old one is kept.")
            elif outcome == "quarantined":
                ctx.log("warn", f"{account} {b['period']}: quarantined ({detail}).")
    except BotError as e:
        if e.kind != "SITE_CHANGED":
            raise
        _incident(ctx, e)
        return False
    return True


def _collect_usage(ctx, conn, creds, account, day):
    u, spec, who = ctx.utility, UTILS[ctx.utility], (ctx.tenant, ctx.utility, account)
    if _blocked(ctx, "usage"):
        return False
    cur = f"{day.year:04d}-{day.month:02d}"
    n = BACKFILL_MONTHS if ctx.mode == "backfill" else 1
    months = {month_add(cur, -i) for i in range(1, n + 1)}
    oldest = expected_bill_periods(day, n)[-1]         # cover every month a wanted bill covers, so they can be reconciled
    while oldest < cur:
        months.add(oldest)
        oldest = month_add(oldest, 1)
    if day.day > 1:
        months.add(cur)
    months |= {r["m"] for r in db.q(f"SELECT DISTINCT substr(day,1,7) m FROM usage_days WHERE {ACCT} AND status='gap'",
                                    who)}              # known gaps are always retried
    use_api = bool(spec["green_button_api"] and creds.get("gb_token"))
    fetched = 0
    for m in sorted(months):
        if month_complete(*who, m, day):
            ctx.stats["usage_months_already_held"] += 1
            continue
        source, body = "portal export", None
        if use_api:
            try:
                body, source = green_button_fetch(u, creds["gb_token"], account, m), "Green Button API"
            except BotError as e:
                ctx.log("warn", f"Green Button API unavailable ({e}). Falling back to the portal export.")
                use_api = False
        if body is None:
            try:
                body = conn.usage_export(account, m)
            except BotError as e:
                if e.kind != "SITE_CHANGED":
                    raise
                _incident(ctx, e)
                return False
        r = ingest_usage(*who, body, source)
        fetched += 1
        if r["status"] == "quarantined":
            ctx.stats["usage_quarantined"] += 1
            ctx.log("warn", f"{account} usage {m}: quarantined ({r['reason']}).")
            continue
        ctx.stats["readings_new"] += r["new"]
        ctx.stats["readings_duplicate"] += r["dup"]
        if r["gap_days"]:
            ctx.stats["gap_days"] += len(r["gap_days"])
            ctx.log("warn", f"{account} usage {m}: incomplete days {', '.join(r['gap_days'])}. Kept the good days; "
                            f"the gap is recorded and will be retried on the next run.")
    ctx.stats["usage_files"] += fetched
    rung = "rung 1, official Green Button API" if use_api else "rung 2, the portal's own export"
    ctx.log("info", f"{account} usage: {fetched} month files fetched via {rung}; "
                    f"{ctx.stats['usage_months_already_held']} months already complete so far this run.")
    return True


# ---------------------------------------------------------------- failures
def _incident(ctx, e):
    u, cap = ctx.utility, e.capability
    open_inc = db.one("SELECT id FROM incidents WHERE utility=? AND capability=? AND status!='resolved'", (u, cap))
    if open_inc:
        ctx.log("warn", f"{cap} still failing at {UTILS[u]['name']} (incident {open_inc['id']}).")
        set_breaker(u, cap, "open", str(e))
        return
    snap = ""
    if e.html:
        d = DATA / "snapshots"
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{u}-{cap}-job{ctx.job}.html"
        # Snapshots are for fixing selectors, so customer identifiers are scrubbed before saving.
        f.write_text(re.sub(UTILS[u]["account_re"], "[ACCOUNT]", vault.redact(e.html, patterns=False)), encoding="utf-8")
        snap = str(f)
    inc = db.x("INSERT INTO incidents(ts, utility, capability, step, detail, snapshot, status) "
               "VALUES(?,?,?,?,?,?,'open')", (db.now(), u, cap, e.step or "", str(e), snap))
    set_breaker(u, cap, "open", str(e))
    db.alert("maintainers", u, f"{UTILS[u]['name']}: {cap} page changed",
             f"Incident {inc}. Step '{e.step}': {e}. Breaker opened for every customer on this utility. "
             f"Page snapshot saved for the maintainer.")
    ctx.log("error", f"SITE CHANGED at step '{e.step}': {e}. Circuit breaker opened for {cap}; snapshot saved; "
                     f"maintainers alerted (incident {inc}).")
    if cap == "bills" and snap:                        # the agent works off the customer path, as a light job
        jobs.enqueue(AGENT, u, "repair", kind="general", key=f"repair|{inc}", state={"incident": inc})
        ctx.log("info", "Queued a repair job for the maintenance agent (general worker).")


def _fail(ctx, e):
    u, name = ctx.utility, UTILS[ctx.utility]["name"]
    if e.kind == "AUTH_FAILED":
        vault.flag_reauth(ctx.tenant, u)
        db.alert("customer", u, "Please update your utility password", f"{name} rejected the stored password.")
        return _finish(ctx, "FAILED", "Password rejected once. The bot will not try again until the customer "
                                      "updates it, so retries can never lock the account.", "AUTH")
    if e.kind == "LOCKED":
        vault.flag_reauth(ctx.tenant, u)
        db.alert("customer", u, "Utility account is locked", f"{name} reports the account is locked.")
        return _finish(ctx, "FAILED", "The utility reports the account is locked. Stopped.", "LOCKED")
    if e.kind == "CAPTCHA":
        db.alert("maintainers", u, f"{name} is showing a CAPTCHA", "The bot stopped. It does not solve or bypass CAPTCHAs.")
        return _finish(ctx, "FAILED", "CAPTCHA shown. The bot stops and hands over; it does not try to get past it.",
                       "CAPTCHA")
    if e.kind == "OUTAGE":
        r = db.one("SELECT failures FROM breakers WHERE utility=? AND capability='login'", (u,))
        n = (r["failures"] if r else 0) + 1
        opened = n >= OUTAGE_BREAKER_THRESHOLD
        set_breaker(u, "login", "open" if opened else "closed", f"{n} consecutive outage failures", n)
        attempts = jobs.get(ctx.job)["attempts"]
        if opened:
            db.alert("maintainers", u, f"{name} unreachable", f"{n} attempts in a row failed. Breaker opened.")
        if opened or attempts >= MAX_ATTEMPTS:
            return _finish(ctx, "FAILED", f"Utility unreachable on {attempts} attempts. Stopped.", "OUTAGE")
        return _retry(ctx, f"Utility unreachable (attempt {attempts} of {MAX_ATTEMPTS}).", "OUTAGE", RETRY_DELAY * attempts)
    if e.kind == "SITE_CHANGED":
        _incident(ctx, e)
        return _finish(ctx, "FAILED", str(e), "SITE_CHANGED")
    return _finish(ctx, "PARTIAL", str(e), e.kind)
