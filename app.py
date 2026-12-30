"""Askiy utility data bot: interactive prototype.

Run:  streamlit run app.py
Starts a mock utility portal on http://127.0.0.1:5077 and a control room for the bot.
Nothing here touches a real utility website.
"""
import io
import json
import os
import time
import warnings
from pathlib import Path

import pandas as pd
import pyotp
import streamlit as st

warnings.filterwarnings("ignore")

from askiybot import auth, db, jobs, orchestrator as orc, vault, worker  # noqa: E402
from askiybot.config import (BACKFILL_MONTHS, CANARY, CUSTOMER, HOLD_SECONDS, MAX_CODE_ATTEMPTS,  # noqa: E402
                             MAX_HELD_PER_UTILITY, SELECTORS, USER_AGENT, UTILS)
from mock_portal import data as mock, server  # noqa: E402
from mock_portal.server import STATE  # noqa: E402

st.set_page_config(page_title="Askiy utility data bot", page_icon=":zap:", layout="wide")


@st.cache_resource
def portal():
    return server.start()


PORTAL = portal()
ICON = {"ok": ":green[OK]", "info": ":blue[..]", "warn": ":orange[WARN]", "error": ":red[FAIL]"}
BOT_UTILS = [u for u, s in UTILS.items() if s["automation_allowed"]]


def table(rows, **kw):
    if len(rows):
        st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True, **kw)
    else:
        st.caption("Nothing here yet.")


def uname(u):
    return UTILS[u]["name"]


def run_with_log(title, fn):
    """Runs a job and streams its log lines into the page."""
    lines = []
    with st.status(title, expanded=True) as box:
        def emit(level, msg):
            lines.append((level, msg))
            st.markdown(f"{ICON.get(level, level)} {msg}")
        result = fn(emit)
        box.update(label=f"{title}: finished", state="complete")
    st.session_state["last_run"] = dict(title=title, lines=lines, result=result)
    return result


def run_queue(title, job_id=None):
    """Lets the workers drain the queue, streaming their log. Returns the outcome of job_id if given."""
    res = run_with_log(title, lambda e: worker.drain(e))
    if job_id is not None:
        mine = [r for r in res if r["id"] == job_id]
        st.session_state["last_run"]["result"] = mine[-1] if mine else dict(
            jobs.get(job_id), stats={}, note="Already in the queue; nothing new to run.")
    return st.session_state["last_run"]["result"]


def show_result(job):
    if not job:
        return
    waiting = job.get("phase") == "awaiting_code"
    colour = "info" if waiting else {"DONE": "success", "PARTIAL": "warning", "RETRY_WAIT": "warning",
                                     "WAITING_CUSTOMER": "warning"}.get(job["status"], "error")
    label = "WAITING FOR CODE" if waiting else job["status"] + (f" ({job['reason']})" if job.get("reason") else "")
    getattr(st, colour)(f"**{uname(job['utility'])} / {job['tenant']} / {job['mode']}: {label}**  {job['note']}")
    stats = {k: v for k, v in job["stats"].items()}
    if stats:
        cols = st.columns(min(len(stats), 6))
        for i, (k, v) in enumerate(stats.items()):
            cols[i % len(cols)].metric(k.replace("_", " "), f"{v:,}")


def load_demo_setup():
    for u in BOT_UTILS:
        rec = mock.USERS[u]["acme"]
        if not db.one("SELECT 1 x FROM credentials WHERE tenant=? AND utility=?", (CUSTOMER, u)):
            orc.connect(CUSTOMER, u, "acme", rec["password"], rec["totp"], "J. Rivera (Controller, Acme Foods)",
                        "bill statements and interval usage data")
        c = mock.USERS[u]["canary"]
        if not db.one("SELECT 1 x FROM credentials WHERE tenant=? AND utility=?", (CANARY, u)):
            orc.connect(CANARY, u, "canary", c["password"], c["totp"], "Askiy bot-ops", "Askiy-owned test account")
    if not orc.active_consent(CUSTOMER, "harbour"):
        orc.record_consent_only(CUSTOMER, "harbour", "J. Rivera (Controller, Acme Foods)", "files uploaded by the customer")


# ================================================================ operator sign-in
def qr_png(uri):
    try:
        import segno
    except ImportError:
        return None
    buf = io.BytesIO()
    segno.make(uri).save(buf, kind="png", scale=5, border=2)
    return buf.getvalue()


def demo_helper(username):
    if os.environ.get("ASKIY_DEMO_AUTH") == "1":
        st.info(f"Demo helper (ASKIY_DEMO_AUTH=1): the authenticator app would show **{auth.demo_code(username)}**. "
                "Never enabled outside a demo.")


def gate():
    """Nothing below this call renders until an operator has passed both sign-in steps."""
    ss = st.session_state
    if ss.get("op"):
        if time.time() - ss.get("op_seen", 0) <= auth.IDLE_SECONDS:
            ss["op_seen"] = time.time()
            return ss["op"]
        db.audit(ss.pop("op"), "operator.signed_out", "idle timeout")
        ss["gate_msg"] = f"Signed out after {auth.IDLE_SECONDS // 60} minutes without activity."
    _, mid, _ = st.columns([1, 2, 1])
    with mid:
        st.title("Askiy utility data bot")
        st.caption("Control room sign-in. This console can run jobs against customer utility accounts and show "
                   "their bills, so it needs a password and an authenticator code.")
        if ss.get("gate_msg"):
            st.warning(ss.pop("gate_msg"))
        pending = ss.get("op_pending")
        row = auth.get(pending) if pending else None
        if row and not row["enrolled"]:
            st.subheader(f"Set up your authenticator, {row['username']}")
            st.markdown("Step 2 of 2. Scan this with an authenticator app (Google Authenticator, Microsoft "
                        "Authenticator, Authy, 1Password), then enter the 6-digit code it shows. "
                        "The account cannot be used until this is done.")
            secret, uri = auth.enrolment(row["username"])
            png = qr_png(uri)
            if png:
                st.image(png, width=220)
            st.caption("Or type this key into the app by hand (time-based, 6 digits):")
            st.code(" ".join(secret[i:i + 4] for i in range(0, len(secret), 4)), language=None)
            demo_helper(row["username"])
            code = st.text_input("6-digit code from the app", key="enroll_code", max_chars=7)
            b1, b2 = st.columns(2)
            if b1.button("Confirm authenticator", type="primary") and code:
                if auth.finish_enrolment(row["username"], code):
                    ss.pop("op_pending")
                    ss["op"], ss["op_seen"] = row["username"], time.time()
                    auth.signed_in(ss["op"], "first sign-in after enrolling an authenticator")
                    st.rerun()
                st.error("That code is not right. Check the phone's clock and try the next code.")
            if b2.button("Cancel"):
                ss.pop("op_pending")
                st.rerun()
            st.stop()
        if row:
            st.subheader("Enter your authenticator code")
            st.markdown(f"Step 2 of 2 for **{row['username']}**. Open your authenticator app and enter the current "
                        "code.")
            demo_helper(row["username"])
            code = st.text_input("6-digit code", key="login_code", max_chars=7)
            b1, b2 = st.columns(2)
            if b1.button("Verify", type="primary") and code:
                r = auth.check_code(row["username"], code)
                if r == "ok":
                    ss.pop("op_pending")
                    ss["op"], ss["op_seen"] = row["username"], time.time()
                    auth.signed_in(row["username"])
                    st.rerun()
                st.error("Too many failed attempts. This account is locked for a few minutes." if r == "locked"
                         else "That code was not accepted. A code can be used only once; wait for the next one.")
            if b2.button("Back"):
                ss.pop("op_pending")
                st.rerun()
            st.stop()
        if not auth.enrolled_count():
            st.subheader("Create the first operator")
            st.markdown("No operator exists yet. Step 1 of 2: choose a username and password. "
                        "Step 2 sets up the authenticator app.")
            with st.form("setup"):
                user = st.text_input("Username", key="su_user")
                p1 = st.text_input(f"Password (at least {auth.MIN_PASSWORD} characters)", type="password", key="su_pw")
                p2 = st.text_input("Repeat password", type="password", key="su_pw2")
                if st.form_submit_button("Create operator", type="primary"):
                    try:
                        if p1 != p2:
                            raise ValueError("The two passwords do not match.")
                        ss["op_pending"] = auth.create(user, p1, "first-run setup")
                        st.rerun()
                    except ValueError as e:
                        st.error(str(e))
            st.caption("To start over, stop the app and delete the data folder.")
            st.stop()
        st.subheader("Sign in")
        with st.form("signin"):
            user = st.text_input("Username", key="si_user")
            pw = st.text_input("Password", type="password", key="si_pw")
            if st.form_submit_button("Continue", type="primary"):
                r = auth.check_password(user, pw)
                if r == "ok":
                    ss["op_pending"] = user.strip().lower()
                    st.rerun()
                st.error("Too many failed attempts. This account is locked for a few minutes." if r == "locked"
                         else "Username or password is not right.")
    st.stop()


OP = gate()

# ================================================================ sidebar
with st.sidebar:
    st.title("Askiy utility data bot")
    st.caption("Design challenge prototype. Runs against a mock utility portal only.")
    c1, c2 = st.columns([3, 2])
    c1.markdown(f"Signed in: **{OP}**")
    if c2.button("Sign out"):
        db.audit(OP, "operator.signed_out", "")
        st.session_state.pop("op")
        st.rerun()
    page = st.radio("Screen", ["1 Overview", "2 Connect and consent", "3 Run the bot", "4 Break the utility site",
                               "5 Data and ledger", "6 Health and repair", "7 Security and audit"])
    st.divider()
    st.metric("Simulated date", STATE.today.isoformat())
    st.markdown(f"Mock portal: [{PORTAL}]({PORTAL})")
    orc.expire_holds()
    waiting = db.q("SELECT id FROM jobs WHERE status='WAITING_CUSTOMER' OR phase='awaiting_code'")
    if waiting:
        st.warning(f"{len(waiting)} job(s) waiting for the customer. See 'Run the bot'.")
    open_b = db.q("SELECT utility, capability, state FROM breakers WHERE state!='closed'")
    if open_b:
        st.error("Breakers not closed: " + ", ".join(f"{uname(b['utility'])} {b['capability']} ({b['state']})" for b in open_b))
    st.divider()
    if st.button("Reset everything"):
        auth.reset_keeping_operators(db.reset)
        STATE.reset()
        for k in [k for k in st.session_state if k not in ("op", "op_seen")]:
            del st.session_state[k]
        db.audit(OP, "system.reset", "all demo data wiped; operator accounts kept")
        st.rerun()

# ================================================================ 1 overview
if page.startswith("1"):
    st.header("What this prototype shows")
    st.markdown(
        "A bot that collects **utility bills (PDF)** and **interval usage data** on behalf of a consenting account "
        "holder. It runs against four made-up utilities served by a local mock portal, each chosen to exercise a "
        "different part of the design.")
    table([dict(Utility=s["name"], Interval=f"{s['freq_min']} min",
                Format={"espi": "Green Button XML", "csv_a": "CSV with UTC offsets", "csv_b": "CSV, local times, no offset"}[s["fmt"]],
                **{"2FA on customer login": mock.USERS[u]["acme"]["twofa"].upper()},
                **{"Access ladder rung": s["ladder"], "Terms of service": s["tos"]})
           for u, s in UTILS.items()])
    st.subheader("Architecture")
    st.markdown("One application, one database, two kinds of worker. The queue is a table in the database, "
                "so there is no separate message broker or workflow engine. The only AI is one maintenance agent. "
                "It proposes a fix when a utility's page changes and proposes better limits for data checks. "
                "A person approves both, and it is not on the path customer jobs take.")
    st.graphviz_chart("""
    digraph G { rankdir=LR; node [shape=box, style="rounded,filled", fillcolor="#eef5ee", fontname="Helvetica", fontsize=11];
      customer [label="Account holder\\n(consent, 2FA codes, uploads)", fillcolor="#fff4d6"];
      web [label="Web app\\n(this control room)"];
      sched [label="Scheduler and planner\\nexpected minus held\\ncanary first"];
      dbx [label="Database (tenant ID on every row)\\njobs table = the queue\\ncoverage ledger = facts only\\nbreakers, consent, audit", fillcolor="#dff0e8"];
      bw [label="Browser workers\\none portal session per job"]; gw [label="General workers\\nuploads, parsing, checks"];
      util [label="Utility API / portal", fillcolor="#e3ecfb"];
      raw [label="Encrypted file store\\noriginals by SHA-256"]; keys [label="Key service\\nwraps data keys", fillcolor="#fde2e2"];
      maint [label="Maintainer\\n(approves the fix)", fillcolor="#fff4d6"];
      agent [label="Maintenance agent (simulated)\\nproposes page repairs\\nand data-check rules", fillcolor="#f1e9f7", style="rounded,filled,dashed"];
      gw -> agent [label="runs as a light job", style=dashed]; agent -> maint [label="proposal", style=dashed];
      customer -> web; maint -> web; web -> dbx; sched -> dbx [label="queue jobs"];
      dbx -> bw [label="claim with a lease"]; dbx -> gw [label="claim with a lease"];
      bw -> util; bw -> raw; gw -> raw; bw -> keys; gw -> keys;
      bw -> customer [label="code prompt", style=dashed]; }""")
    st.subheader("A guided tour (about ten minutes)")
    st.markdown(f"""
0. You already did the first one: **operator sign-in with an authenticator code**.
1. **Connect and consent**: press *Load demo setup*. Look at what is stored: a consent record and ciphertext.
2. **Run the bot**: backfill **Maple Hydro**. The job goes into the queue, a worker claims it, signs in with the stored
   authenticator secret, finds 3 accounts and collects 24 months in one login.
3. Run the same backfill **again**. Nothing is downloaded: the ledger already has it.
4. Backfill **Northern Power**. The login session is **held for {HOLD_SECONDS} seconds** while the customer finds the SMS code.
   Enter it in time and the same session carries on. Or press *Let the window run out*: the session closes, and
   *I am ready* starts a fresh login with a new code. Note the 22 bill gaps: this portal only keeps 13 months.
5. **Break the utility site**: advance one month, then on *Run the bot* press **Run the scheduler**. Each utility's canary
   runs first; customer jobs are queued only where something is missing. Northern needs no SMS (trusted device).
   Run the scheduler again: no customer job is queued, because nothing is missing.
6. Switch Northern to the **redesigned layout** and advance a month. Run incremental: login self-heals, the bills page breaks,
   usage still flows, a breaker opens, and a general worker runs the **maintenance agent**. Go to **Health and repair**: the agent has
   proposed new selectors from the saved page. Approve the proposal (or type selectors by hand), run the canary, then run again.
7. Turn on **customer changed their password** and run three times: the bot tries once and stops. The account never locks.
8. Turn on **site is down** and run once: the job retries twice with a delay, then fails and the breaker opens.
9. Turn on **drop a day**, **bill disagrees with meter** and **reissue a bill**, advance a month, run incremental, then
   look at **Data and ledger**.
10. On **Health and repair**, under *Data checks: agent review*, ask the agent to review a utility. It proposes a limit for
    the history check from the bills already held, with a replay. Approve it and the limit changes for that utility only.
11. Upload a file for **Harbour Co-op**, the utility the bot is not allowed to automate. A general worker checks it.
12. On **Data and ledger**, open *Raw files* to see the ciphertext on disk. Then **revoke** a connection with erase ticked
    and watch its bills, readings and files disappear while the audit trail keeps the receipt.
""")
    st.subheader("Capacity estimate")
    st.markdown("The limit is not database rows. It is how many portal sessions can run at once, and how many each "
                "utility tolerates.")
    k1, k2, k3, k4, k5 = st.columns(5)
    n_acc = k1.number_input("Portal accounts", 1000, 5_000_000, 100_000, step=1000)
    every = k2.number_input("Days between visits", 1, 31, 7)
    secs = k3.number_input("Seconds per session", 10, 600, 60)
    hours = k4.number_input("Collection hours per day", 1, 24, 20)
    cap = k5.number_input("Sessions one utility tolerates", 1, 100, 5)
    per_day = n_acc / every
    m1, m2, m3 = st.columns(3)
    m1.metric("Sessions per day", f"{per_day:,.0f}")
    m2.metric("Browser workers needed", f"{max(1, round(per_day * secs / (hours * 3600))):,}")
    m3.metric("Accounts per day at one utility", f"{cap * hours * 3600 / secs:,.0f}")
    st.caption("These inputs are assumptions to replace with measurements. The last figure is the real ceiling: it "
               "does not grow when Askiy adds workers, which is why the design prefers official APIs, visits "
               "portals at billing pace and does all pending work in one login.")
    st.info("Honest limits of this prototype: SQLite stands in for PostgreSQL; the workers run inside this app "
            "instead of as separate processes; the bot uses HTTP requests and an HTML parser, not a real browser; "
            "the master key is a local file where the design calls for a key service; waits that would be seconds "
            "or minutes in production are compressed.")

# ================================================================ 2 connect
elif page.startswith("2"):
    st.header("Connect a utility and record consent")
    if st.button("Load demo setup (connect all mock utilities)", type="primary"):
        load_demo_setup()
        st.success("Connected. Consent recorded and credentials encrypted for Acme Foods and the Askiy canary accounts.")
    with st.expander("Demo sign-in details for the mock portal"):
        table([dict(Utility=uname(u), Username="acme", Password=mock.USERS[u]["acme"]["password"],
                    **{"2FA": mock.USERS[u]["acme"]["twofa"], "Authenticator secret": mock.USERS[u]["acme"]["totp"] or ""})
               for u in UTILS])
    c1, c2 = st.columns(2)
    with c1:
        st.subheader("Connect or update")
        with st.form("connect"):
            u = st.selectbox("Utility", BOT_UTILS, format_func=uname)
            who = st.text_input("Authorized by (name and role)", "J. Rivera (Controller, Acme Foods)")
            user = st.text_input("Portal username", "acme")
            pw = st.text_input("Portal password", type="password")
            totp = st.text_input("Authenticator secret (the customer's choice)",
                                 help="Stored: Askiy generates the codes and scheduled runs need nobody. "
                                      "Left empty: the customer types the code on every run, and runs wait for them.")
            scope = st.multiselect("Data the customer agrees to share", ["bill statements", "interval usage data"],
                                   default=["bill statements", "interval usage data"])
            agree = st.checkbox("I am an authorized user of this utility account and I allow Askiy to sign in on my "
                                "behalf to retrieve the data above. I can withdraw this at any time.")
            if st.form_submit_button("Save"):
                if not (agree and pw and scope):
                    st.error("Consent, a password and at least one data type are required. Nothing was stored.")
                else:
                    orc.connect(CUSTOMER, u, user, pw, totp.strip() or None, who, " and ".join(scope))
                    st.success("Stored. Any 'password rejected' hold on this connection is cleared.")
    with c2:
        st.subheader("Current connections")
        erase = st.checkbox("When revoking, also erase the bills and usage data collected under that consent", True)
        for r in db.q("SELECT c.tenant, c.utility, cr.username, cr.needs_reauth FROM consents c LEFT JOIN credentials cr "
                      "ON cr.tenant=c.tenant AND cr.utility=c.utility WHERE c.revoked_at IS NULL "
                      "GROUP BY c.tenant, c.utility ORDER BY c.tenant, c.utility"):
            cols = st.columns([3, 1])
            flag = "  :red[password rejected, waiting for customer]" if r["needs_reauth"] else ""
            how = f"as `{r['username']}`" if r["username"] else "(customer uploads only, no stored sign-in)"
            cols[0].markdown(f"**{r['tenant']}** at **{uname(r['utility'])}** {how}{flag}")
            if cols[1].button("Revoke", key=f"rv_{r['tenant']}_{r['utility']}"):
                rc = orc.revoke(r["tenant"], r["utility"], f"operator {OP}, at the customer's request", erase=erase)
                st.session_state["revoke_receipt"] = (f"{r['tenant']} at {uname(r['utility'])}", rc)
                st.rerun()
        if st.session_state.get("revoke_receipt"):
            who, rc = st.session_state.pop("revoke_receipt")
            st.success(f"Consent withdrawn for {who}. Removed: " + ", ".join(f"{v} {k.replace('_', ' ')}" for k, v in rc.items()))
        st.caption("Revoking always withdraws consent, deletes the stored sign-in details and session, and cancels any "
                   "unfinished job. Erasing also deletes parsed data, the encrypted original files and job "
                   "logs. The consent history and audit trail are kept as the record of what was done.")
    st.divider()
    c1, c2 = st.columns(2)
    with c1:
        st.subheader("Green Button Connect My Data (rung 1)")
        st.markdown("Where a utility offers the official API, the customer approves Askiy on the utility's own site "
                    "and Askiy receives a token. No password is involved for usage data.")
        if db.one("SELECT 1 x FROM credentials WHERE tenant=? AND utility='maple'", (CUSTOMER,)):
            has = bool(STATE.u["maple"].tokens)
            st.write("Maple Hydro authorization:", "**active**" if has else "not granted")
            b1, b2 = st.columns(2)
            if b1.button("Customer authorizes Askiy at Maple Hydro"):
                vault.update(CUSTOMER, "maple", "customer", gb_token=STATE.authorize_green_button("maple", "acme"))
                st.rerun()
            if b2.button("Withdraw authorization"):
                STATE.u["maple"].tokens.clear()
                vault.update(CUSTOMER, "maple", "customer", gb_token=None)
                st.rerun()
        else:
            st.caption("Connect Maple Hydro first.")
    with c2:
        st.subheader("Accounts in scope")
        st.markdown("One login often shows many accounts. The customer chooses which ones Askiy collects.")
        accts = db.q("SELECT utility, account, in_scope FROM accounts WHERE tenant=? ORDER BY utility, account", (CUSTOMER,))
        if not accts:
            st.caption("Accounts appear here after the first run discovers them.")
        for a in accts:
            on = st.checkbox(f"{uname(a['utility'])}  {a['account']}", value=bool(a["in_scope"]), key=f"sc_{a['account']}")
            if on != bool(a["in_scope"]):
                db.x("UPDATE accounts SET in_scope=? WHERE tenant=? AND utility=? AND account=?",
                     (int(on), CUSTOMER, a["utility"], a["account"]))
                db.audit("customer", "scope.changed", f"{a['account']} in_scope={on}")

# ================================================================ 3 run
elif page.startswith("3"):
    st.header("Run the bot")
    for w in db.q("SELECT * FROM jobs WHERE phase='awaiting_code' AND status='RUNNING' ORDER BY id"):
        ws = json.loads(w["state"] or "{}")
        left = max(0, int(ws.get("held_until", 0) - time.time()))
        with st.container(border=True):
            st.subheader(f"Job {w['id']}: {uname(w['utility'])} is asking {w['tenant']} for a code")
            c1, c2 = st.columns(2)
            with c1:
                st.markdown("**What the customer sees from Askiy**")
                st.write(f"The login session is held open for about **{left} more seconds**. "
                         f"Wrong codes so far: {ws.get('attempts', 0)} of {MAX_CODE_ATTEMPTS}.")
                code = st.text_input("Enter the 6-digit code", key=f"code_{w['id']}")
                b1, b2 = st.columns(2)
                if b1.button("Submit code", key=f"sub_{w['id']}", type="primary") and code:
                    run_with_log(f"Job {w['id']}: code submitted", lambda e: orc.submit_code(w["id"], code.strip(), e))
                    st.rerun()
                if b2.button("Let the window run out", key=f"exp_{w['id']}"):
                    orc.expire_holds(force_job=w["id"])
                    st.rerun()
            with c2:
                st.markdown("**Customer's phone, inbox or authenticator app (simulated)**")
                if ws.get("method") == "totp":
                    st.code("Authenticator app shows: " + pyotp.TOTP(mock.USERS[w["utility"]]["acme"]["totp"]).now(),
                            language=None)
                else:
                    msgs = [m for m in STATE.outbox if m["utility"] == w["utility"]]
                    st.code(msgs[-1]["text"] if msgs else "(no message)", language=None)
                st.caption(f"The code goes to the customer, not to Askiy. At most {MAX_HELD_PER_UTILITY} sessions per "
                           "utility are held like this, so waiting customers cannot use up the workers.")
    for w in db.q("SELECT * FROM jobs WHERE status='WAITING_CUSTOMER' ORDER BY id"):
        with st.container(border=True):
            st.subheader(f"Job {w['id']}: waiting for {w['tenant']} ({uname(w['utility'])})")
            st.write("No code arrived in time, so the login session was closed and nothing of it was kept. "
                     "When the customer is ready, a fresh login starts and the utility sends a new code.")
            if st.button("I am ready", key=f"rdy_{w['id']}", type="primary"):
                orc.customer_ready(w["id"])
                run_queue(f"Job {w['id']}: fresh login", w["id"])
                st.rerun()
    c1, c2, c3, c4 = st.columns([2, 2, 2, 1])
    tenant = c1.selectbox("On behalf of", [CUSTOMER, CANARY])
    u = c2.selectbox("Utility", list(UTILS), format_func=uname)
    mode = c3.selectbox("Mode", ["canary"] if tenant == CANARY else ["backfill", "incremental"],
                        help=f"backfill: the past {BACKFILL_MONTHS} months. incremental: the latest billing period. "
                             "Both use the same ledger; only the window differs.")
    c4.write("")
    c4.write("")
    go = c4.button("Run", type="primary", help="Adds the job to the queue, then lets the workers drain the queue.")
    fleet = st.button("Run the scheduler (each utility's canary first, then customers with something missing)")
    if go:
        job_id, new = jobs.enqueue(tenant, u, mode)
        run_queue(f"{mode} at {uname(u)} (job {job_id})", job_id)
        st.rerun()
    if fleet:
        def tick(e):
            orc.schedule(e)
            return worker.drain(e)
        run_with_log("Scheduled run", tick)
        st.rerun()
    last = st.session_state.get("last_run")
    if last:
        st.subheader(f"Last run: {last['title']}")
        res = last["result"]
        for job in (res if isinstance(res, list) else [res]):
            show_result(job)
        with st.expander("Log", expanded=True):
            for level, msg in last["lines"]:
                st.markdown(f"{ICON.get(level, level)} {msg}")
    st.subheader("The queue (jobs table)")
    st.caption("This table is the queue and the only record of job progress. A worker claims a row and holds a "
               "lease on it; if the worker dies the lease runs out and another worker takes the job.")
    table([dict(Job=j["id"], Tenant=j["tenant"], Utility=uname(j["utility"]), Mode=j["mode"], Worker=j["kind"],
                Status="RUNNING (waiting for code)" if j["phase"] else j["status"], Reason=j["reason"],
                Claims=j["attempts"], Queued=j["created_at"], Finished=j["finished_at"], Summary=j["summary"])
           for j in db.q("SELECT * FROM jobs ORDER BY id DESC LIMIT 30")])
    with st.expander("What the planner sees (expected minus held, read from the ledger)"):
        table([dict(Tenant=r["tenant"], Utility=uname(r["utility"]),
                    **{k.replace("_", " "): v for k, v in orc.missing(r["tenant"], r["utility"], STATE.today).items()})
               for r in db.q("SELECT tenant, utility FROM credentials WHERE tenant!=? ORDER BY utility", (CANARY,))])

# ================================================================ 4 break things
elif page.startswith("4"):
    st.header("Break the utility site")
    st.markdown("These switches change the **mock utility**, not the bot. Flip one, then run the bot and watch how it responds.")
    c1, c2 = st.columns([1, 2])
    if c1.button("Advance the simulated date by one month", type="primary"):
        STATE.advance_month()
        st.rerun()
    c2.caption(f"Today is {STATE.today}. Advancing publishes a new bill (on the 5th) and expires login sessions. "
               f"Latest bill on the portals: {mock.bill_periods('maple', STATE.today)[0]}.")
    u = st.selectbox("Utility", list(UTILS), format_func=uname)
    s = STATE.u[u]
    c1, c2 = st.columns(2)
    with c1:
        st.subheader("Interface and availability")
        s.layout = "v2" if st.toggle("Redesigned website (fields renamed, bills page rebuilt)", s.layout == "v2", key=f"{u}l") else "v1"
        s.outage = st.toggle("Site is down (HTTP 503)", s.outage, key=f"{u}o")
        s.captcha = st.toggle("Login shows a CAPTCHA", s.captcha, key=f"{u}c")
        s.password_changed = st.toggle("Customer changed their password without telling Askiy", s.password_changed, key=f"{u}p")
        st.markdown(f"[Open this portal in a browser]({PORTAL}/{u}/login) to see what the bot sees.")
    with c2:
        st.subheader("Data problems")
        s.drop_day = st.toggle("Latest month's usage export is missing a day", s.drop_day, key=f"{u}d")
        s.bill_mismatch = st.toggle("Latest bill's kWh disagrees with the meter data", s.bill_mismatch, key=f"{u}m")
        periods = mock.bill_periods(u, STATE.today)
        p = st.selectbox("Reissue a corrected bill for period", periods[1:6])
        b1, b2 = st.columns(2)
        if b1.button("Reissue it"):
            s.reissue = (p, STATE.today)
        if b2.button("Undo reissue"):
            s.reissue = None
        st.caption(f"Currently reissued: {s.reissue[0] if s.reissue else 'none'}. Data switches apply to the latest "
                   f"billing period, so set them, advance a month, then run incremental.")
    st.divider()
    c1, c2, c3 = st.columns(3)
    with c1:
        st.subheader("Lockout counter")
        table([dict(User=k, **{"Failed logins in a row": v, "Locked": k in s.locked}) for k, v in s.failed.items()])
        st.caption("This portal locks an account after 3 failed logins in a row.")
        if st.button("Unlock and clear counters"):
            s.failed.clear()
            s.locked.clear()
            st.rerun()
    with c2:
        st.subheader("Sessions")
        st.write(f"Active sessions: {len(s.sessions)}. Trusted devices: {len(s.trusted)}.")
        if st.button("Forget trusted devices (forces 2FA again)"):
            s.trusted.clear()
            s.sessions.clear()
            st.rerun()
        st.metric("Requests received by this portal", s.requests)
    with c3:
        st.subheader("Messages the utility sent")
        table([dict(Channel=m["channel"], To=m["to"], Text=m["text"]) for m in STATE.outbox if m["utility"] == u][-5:])

# ================================================================ 5 data
elif page.startswith("5"):
    st.header("Data and ledger")
    c1, c2, c3 = st.columns(3)
    u = c1.selectbox("Utility", list(UTILS), format_func=uname)
    T = c3.selectbox("Tenant", [CUSTOMER, CANARY], help="Every data row carries its tenant. Nothing on this "
                                                         "screen is read without it.")
    who = "canary" if T == CANARY else "acme"
    accts = sorted({r["account"] for r in db.q("SELECT account FROM accounts WHERE utility=? AND tenant=?", (u, T))}
                   | set(mock.USERS[u].get(who, {}).get("accounts", {})))
    a = c2.selectbox("Account", accts or ["(none)"])
    t_cov, t_bill, t_use, t_chk, t_q, t_raw, t_up = st.tabs(
        ["Coverage ledger", "Bills", "Interval data", "Validation", "Quarantine and gaps", "Raw files", "Customer upload"])
    with t_cov:
        st.markdown("One row per billing period that should exist by now. Backfill and incremental both work by "
                    "filling the empty cells of this table, which is why running twice downloads nothing.")
        bills = {r["period"]: r for r in db.q("SELECT * FROM bills WHERE tenant=? AND utility=? AND account=? AND is_current=1", (T, u, a))}
        gaps = {r["period"]: r["reason"] for r in db.q("SELECT * FROM source_gaps WHERE tenant=? AND utility=? AND account=?", (T, u, a))}
        rec = {r["period"]: r for r in db.q("SELECT * FROM recon WHERE tenant=? AND utility=? AND account=?", (T, u, a))}
        days = {r["m"]: r for r in db.q("SELECT substr(day,1,7) m, SUM(status='ok') ok, COUNT(*) n FROM usage_days "
                                        "WHERE tenant=? AND utility=? AND account=? GROUP BY m", (T, u, a))}
        rows = []
        for p in orc.expected_bill_periods(STATE.today, BACKFILL_MONTHS):
            first, nxt = orc.month_bounds(p)
            b, d, r = bills.get(p), days.get(p), rec.get(p)
            rows.append({"Period": p,
                         "Bill": f"held (v{b['version']}, {b['source']})" if b else ("GAP: " + gaps[p] if p in gaps else "missing"),
                         "Bill kWh": b["kwh"] if b else None, "Amount due": b["total"] if b else None,
                         "Interval days": f"{d['ok']} of {(nxt - first).days} complete" if d else "none",
                         "Bill vs meter": f"{r['status']} ({r['diff_pct']}%)" if r else ""})
        table(rows, height=500)
    with t_bill:
        rows = db.q("SELECT period, version, is_current, issued, kwh, peak_kw, total, source, sha, items, fetched_at FROM bills "
                    "WHERE tenant=? AND utility=? AND account=? ORDER BY period DESC, version DESC", (T, u, a))
        table([{**{k: r[k] for k in ("period", "version", "issued", "kwh", "peak_kw", "total", "source")},
                "current": "yes" if r["is_current"] else "superseded", "sha256": r["sha"][:16]} for r in rows])
        if rows:
            pick = st.selectbox("Line items for", [f"{r['period']} v{r['version']}" for r in rows])
            r = next(r for r in rows if f"{r['period']} v{r['version']}" == pick)
            table([dict(Item=n, Amount=v) for n, v in json.loads(r["items"])])
            st.caption("Line items are extracted because Askiy's product needs them (rates, demand charges, power "
                       "factor penalties). Reissued bills are stored as a new version; the old one is never overwritten.")
    with t_use:
        daily = db.q("SELECT day, n, expected, status, source FROM usage_days WHERE tenant=? AND utility=? AND account=? ORDER BY day DESC", (T, u, a))
        if daily:
            day = st.selectbox("Day", [r["day"] for r in daily])
            lo = orc.midnight(pd.Timestamp(day).date())
            hi = orc.midnight((pd.Timestamp(day) + pd.Timedelta(days=1)).date())
            rd = pd.DataFrame(db.q("SELECT ts, kwh, quality FROM readings WHERE tenant=? AND utility=? AND account=? AND ts>=? AND ts<? ORDER BY ts",
                                   (T, u, a, lo, hi)))
            if len(rd):
                rd["local time"] = pd.to_datetime(rd["ts"], unit="s", utc=True).dt.tz_convert("America/Toronto").dt.tz_localize(None)
                st.line_chart(rd, x="local time", y="kwh", height=260)
                st.caption(f"{len(rd)} readings, {rd['kwh'].sum():.1f} kWh, {(rd['quality'] == 'E').sum()} flagged estimated "
                           f"by the utility. Stored in UTC; shown in local time.")
            total = db.one("SELECT COUNT(*) c FROM readings WHERE tenant=? AND utility=? AND account=?", (T, u, a))["c"]
            st.metric("Readings held for this account", f"{total:,}")
        else:
            st.caption("No interval data yet.")
    with t_chk:
        st.subheader("Completeness per day")
        std = 24 * 60 // UTILS[u]["freq_min"]
        st.markdown(f"A normal day has **{std}** readings. Daylight saving days do not, and the check knows that.")
        table(db.q("SELECT day, n AS readings, expected, status FROM usage_days WHERE tenant=? AND utility=? AND account=? AND "
                   "(expected!=? OR status!='ok') ORDER BY day DESC", (T, u, a, std)))
        st.subheader("Bill versus meter reconciliation")
        st.markdown("The interval readings inside a billing period should add up to the consumption printed on the bill.")
        table(db.q("SELECT period, bill_kwh, interval_kwh, diff_pct, status FROM recon WHERE tenant=? AND utility=? AND account=? "
                   "ORDER BY period DESC", (T, u, a)), height=300)
    with t_q:
        st.subheader("Quarantine")
        held = db.q("SELECT id, ts, account, kind, ref, reason, substr(sha,1,16) sha256 FROM quarantine WHERE tenant=? AND utility=? ORDER BY id DESC", (T, u))
        table(held)
        for h in [h for h in held if h["kind"] == "history"]:
            if st.button(f"Reviewed: the {h['account']} bill for {h['ref']} is genuine, release it", key=f"rel_{h['id']}"):
                orc.release(h["id"], f"operator {OP}")
                st.rerun()
        st.caption("Kinds: bill (wrong account, wrong period or bad arithmetic), usage (unreadable or wrong shape), "
                   "reconciliation (bill and meter disagree), history (far from the account's own past).")
        st.subheader("Gaps")
        table(db.q("SELECT account, period, reason FROM source_gaps WHERE tenant=? AND utility=? ORDER BY account, period", (T, u)))
        table(db.q("SELECT account, day, n AS readings, expected, 'incomplete day, retried each run' AS note FROM usage_days "
                   "WHERE tenant=? AND utility=? AND status='gap'", (T, u)))
    with t_raw:
        st.markdown("Every file is kept exactly as downloaded, named by the SHA-256 of its content, and **encrypted on "
                    "disk** with its own data key. Everything else can be rebuilt from these.")
        n = db.one("SELECT COUNT(*) c, COALESCE(SUM(size),0) s FROM raw_files")
        st.write(f"{n['c']:,} files, {n['s'] / 1e6:.1f} MB in total (all utilities).")
        mine = db.q("SELECT f.kind, f.size, f.first_seen, f.sha, f.path FROM raw_files f JOIN raw_refs r ON r.sha=f.sha "
                    "WHERE r.tenant=? AND r.utility=? AND r.account=? ORDER BY f.first_seen DESC LIMIT 15", (T, u, a))
        table([dict(kind=r["kind"], size=r["size"], first_seen=r["first_seen"], sha256=r["sha"][:24]) for r in mine])
        if mine:
            pick = st.selectbox("Inspect a file", [f"{r['kind']} {r['sha'][:16]}" for r in mine])
            r = next(r for r in mine if f"{r['kind']} {r['sha'][:16]}" == pick)
            c1, c2 = st.columns(2)
            c1.markdown("**What is on disk**")
            c1.code(Path(r["path"]).read_bytes()[:160].decode("ascii", "replace") + "...", language=None)
            if c2.button("Decrypt and verify (audited)"):
                plain = orc.read_raw(r["sha"], f"operator {OP}")
                c2.success(f"Decrypted {len(plain):,} bytes; content matches its SHA-256.")
                c2.code(plain[:160].decode("latin-1", "replace"), language=None)
    with t_up:
        st.markdown("Rung 4 of the ladder. Used when a utility's terms prohibit automation, when a portal no longer "
                    "offers an old bill, or when the bot is blocked. Uploads go through the same checks as bot downloads.")
        month = st.selectbox("Sample month", [orc.month_add(f"{STATE.today:%Y-%m}", -i) for i in range(1, 7)])
        b1, b2 = st.columns(2)
        body, _ = mock.usage_file(u, a, *mock.month_bounds(month))
        b1.download_button("Get a sample usage file", body, f"{a}-{month}-usage.{'xml' if UTILS[u]['fmt'] == 'espi' else 'csv'}")
        addr = mock.USERS[u].get(who, {}).get("accounts", {}).get(a, "")
        b2.download_button("Get a sample bill PDF", mock.bill_pdf(mock.bill_data(u, a, month), addr), f"{a}-{month}-bill.pdf")
        st.caption("These stand in for files the customer downloads from the utility themselves.")
        up = st.file_uploader("Upload a bill (PDF) or usage file (CSV or Green Button XML)", key=f"up_{u}_{a}")
        if not orc.active_consent(T, u):
            st.error("No active consent for this utility, so uploads are not accepted. Record consent on "
                     "'Connect and consent' first.")
        elif up is not None and st.button("Ingest upload"):
            job_id, _ = orc.submit_upload(T, u, a, up.getvalue(), up.name)
            st.session_state["upload_result"] = run_with_log("Upload check (general worker)",
                                                             lambda e: worker.drain(e, kinds=("general",)))
        for r in st.session_state.pop("upload_result", []):
            show_result(r)

# ================================================================ 6 health
elif page.startswith("6"):
    st.header("Health and repair")
    st.subheader("Circuit breakers")
    st.markdown("One breaker per utility and capability. When one opens, the bot stops sending that kind of request "
                "to that utility for **every** customer, so a broken page cannot turn into locked accounts. "
                "Other utilities, and other capabilities at the same utility, keep running.")
    br = {(b["utility"], b["capability"]): b for b in db.q("SELECT * FROM breakers")}
    table([dict(Utility=uname(u), **{cap: br.get((u, cap), {}).get("state", "closed") for cap in ("login", "bills", "usage")})
           for u in BOT_UTILS])
    st.subheader("Incidents")
    incs = db.q("SELECT * FROM incidents ORDER BY id DESC")
    if not incs:
        st.caption("No incidents. Try the redesign switch on 'Break the utility site'.")
    for inc in incs:
        with st.container(border=True):
            st.markdown(f"**Incident {inc['id']}: {uname(inc['utility'])}, {inc['capability']}**  ({inc['status']})")
            st.write(f"Step: {inc['step']}. {inc['detail']}")
            prop = orc.proposal_for(inc["id"])
            if prop:
                with st.container(border=True):
                    st.markdown(f"**Agent proposal: page repair** ({prop['status']})")
                    if prop["row"]:
                        st.markdown(f"Rows `{prop['row']}`, link `{prop['link']}`. Tested on the saved page: "
                                    f"**{prop['rows']} bills found**, each with a period and a PDF link.")
                    st.caption(f"Agent's note: {prop['note']}")
                    st.caption("Simulated agent: a rule-based stand-in, no model call. It read only the saved page "
                               "below (account numbers removed). It cannot change the selectors in use or the "
                               "breaker; approving sends its proposal down the same path as a fix typed by hand.")
                    if prop["status"] == "waiting for approval" and inc["status"] == "open":
                        b1, b2, _ = st.columns([1, 1, 3])
                        if b1.button("Approve proposal", key=f"ap_{prop['id']}", type="primary"):
                            n = orc.approve_proposal(prop["id"], f"operator {OP}")
                            st.session_state["fix_msg"] = f"Agent proposal approved; it matched {n} bill rows on the saved page."
                            st.rerun()
                        if b2.button("Reject proposal", key=f"rj_{prop['id']}"):
                            orc.reject_proposal(prop["id"], f"operator {OP}")
                            st.rerun()
            if inc["capability"] == "bills" and inc["status"] == "open":
                st.markdown(f"**Or fix it by hand.** Selectors in use: rows `{SELECTORS['bill_row']}`, link `{SELECTORS['bill_link']}`. "
                            "Read the saved page below and enter the selectors that match the new layout.")
                with st.form(f"fix_{inc['id']}"):
                    c1, c2 = st.columns(2)
                    row_sel = c1.text_input("Selector for one bill row", key=f"row_{inc['id']}")
                    link_sel = c2.text_input("Selector for the PDF link inside a row", "a[href$='.pdf']", key=f"link_{inc['id']}")
                    if st.form_submit_button("Check against the saved page and apply", type="primary"):
                        try:
                            n = orc.approve_repair(inc["id"], f"operator {OP}", row_sel.strip(), link_sel.strip())
                            st.session_state["fix_msg"] = f"Selectors matched {n} bill rows on the saved page."
                            st.rerun()
                        except ValueError as e:
                            st.error(str(e))
            elif inc["status"] == "open":
                st.caption("Sign-in page changes are fixed in the utility's connector entry and redeployed; "
                           "the canary must pass before the breaker closes.")
            elif inc["status"] != "resolved":
                st.info(st.session_state.pop("fix_msg", "") + " The breaker is half-open: customers stay blocked "
                        "until the canary account passes.")
                if st.button("Run the canary now", key=f"cn_{inc['id']}", type="primary"):
                    run_queue("Canary", jobs.enqueue(CANARY, inc["utility"], "canary")[0])
                    st.rerun()
            if inc["snapshot"] and Path(inc["snapshot"]).exists():
                with st.expander("Saved page snapshot (what the maintainer gets)"):
                    st.code(Path(inc["snapshot"]).read_text(encoding="utf-8")[:3000], language="html")
    st.subheader("Data checks: agent review")
    st.markdown("The checks themselves are fixed rules. The same agent can propose a better limit for the "
                "**history check** (how far a bill may be from the account's usual before it is held). It is given "
                "a list of numbers and nothing else, the proposal is replayed over the bills already held, and "
                "nothing changes until an operator approves.")
    table([dict(Utility=uname(x), **{"History check limit (times the usual)": f"{orc.history_limit(x):g}",
                                     "Set by": (db.one("SELECT approved_by FROM rules WHERE utility=? AND name='history_limit'", (x,))
                                                or {"approved_by": "default"})["approved_by"]}) for x in BOT_UTILS])
    r1, r2 = st.columns([2, 3])
    ru = r1.selectbox("Utility to review", BOT_UTILS, format_func=uname, key="rule_u")
    if r1.button("Ask the agent to review this check"):
        run_queue("Rule review (general worker)", orc.request_rule_review(ru)[0])
        st.rerun()
    for rp in db.q("SELECT * FROM rule_proposals ORDER BY id DESC LIMIT 6"):
        with st.container(border=True):
            st.markdown(f"**Agent proposal: data check, {uname(rp['utility'])}** ({rp['status']})"
                        + (f": limit {rp['current']:g} to **{rp['proposed']:g}** times the usual" if rp["replay"] else ""))
            st.caption(f"Agent's note: {rp['note']} {rp['replay']}")
            if rp["status"] == "waiting for approval":
                b1, b2, _ = st.columns([1, 1, 3])
                if b1.button("Approve rule", key=f"ra_{rp['id']}", type="primary"):
                    orc.decide_rule(rp["id"], f"operator {OP}", True)
                    st.rerun()
                if b2.button("Reject rule", key=f"rr_{rp['id']}"):
                    orc.decide_rule(rp["id"], f"operator {OP}", False)
                    st.rerun()
    c1, c2 = st.columns(2)
    with c1:
        st.subheader("Early warnings")
        st.caption("A field moved, and the bot found it by its label instead. The step still worked.")
        table(db.q("SELECT ts, utility, step, detail FROM drift ORDER BY id DESC LIMIT 12"))
    with c2:
        st.subheader("Alerts sent")
        table(db.q("SELECT ts, audience, utility, title, detail FROM alerts ORDER BY id DESC LIMIT 12"))
    st.subheader("Run outcomes by utility")
    table(db.q("SELECT utility, COUNT(*) jobs, SUM(status='DONE') done, SUM(status='PARTIAL') partial, "
               "SUM(status IN ('QUEUED','RUNNING','WAITING_CUSTOMER','RETRY_WAIT')) unfinished, "
               "SUM(status='FAILED') failed, SUM(status='CANCELLED') cancelled FROM jobs GROUP BY utility"))
    st.subheader("Event log")
    table(db.q("SELECT ts, job, utility, level, msg FROM events ORDER BY id DESC LIMIT 200"), height=320)

# ================================================================ 7 security
else:
    st.header("Security and audit")
    c1, c2 = st.columns(2)
    with c1:
        st.subheader("Consent records")
        table(db.q("SELECT tenant, utility, granted_by, scope, granted_at, revoked_at FROM consents ORDER BY id DESC"))
        with st.expander("Wording the customer agreed to"):
            for r in db.q("SELECT text FROM consents WHERE revoked_at IS NULL"):
                st.write(r["text"])
    with c2:
        st.subheader("What the vault table actually contains")
        table([dict(tenant=r["tenant"], utility=r["utility"], username=r["username"],
                    encrypted_secret=r["blob"][:28].decode() + "...", wrapped_data_key=r["wrapped_key"][:28].decode() + "...")
               for r in db.q("SELECT * FROM credentials")])
        st.caption("Envelope encryption: each credential has its own data key, and that key is itself encrypted by a "
                   "master key. Here the master key is a local file; in production it stays inside a cloud KMS. "
                   "Passwords are decrypted only in the worker's memory for the length of a login.")
    st.subheader("Operator access to this console")
    c1, c2 = st.columns([3, 2])
    with c1:
        table(auth.list_operators())
        st.markdown(f"""
- Sign-in needs a password **and** an authenticator code. There is no way to skip the second step.
- A new operator cannot use the account until their authenticator app is confirmed with a live code.
- Passwords are stored as salted scrypt hashes; the authenticator key is encrypted like a customer credential.
- A code works once (no replay). {auth.MAX_FAILURES} wrong attempts lock the account for {auth.LOCK_SECONDS // 60} minutes.
- Sessions end after {auth.IDLE_SECONDS // 60} minutes without activity. Every sign-in, failure and lock is in the audit trail.
- There is no bypass code. In production, sign-in and lost devices are handled by the company identity provider.""")
    with c2:
        with st.form("add_op", clear_on_submit=True):
            st.markdown("**Add an operator**")
            nu = st.text_input("Username", key="new_op_user")
            npw = st.text_input(f"Temporary password (at least {auth.MIN_PASSWORD} characters)", type="password", key="new_op_pw")
            if st.form_submit_button("Add"):
                try:
                    auth.create(nu, npw, f"operator {OP}")
                    st.success("Created. They set up their authenticator the first time they sign in.")
                except ValueError as e:
                    st.error(str(e))
        st.caption("Not in the prototype, in the design: sign-in through the company identity provider, roles "
                   "(viewer, operator, maintainer), and database row-level security on top of the tenant ID that "
                   "every data row here already carries.")
    st.subheader("Data at rest and deletion")
    rf = db.one("SELECT COUNT(*) c, SUM(wrapped_key IS NOT NULL) enc FROM raw_files")
    er = db.one("SELECT COUNT(*) c FROM audit WHERE action='data.erased'")["c"]
    c1, c2, c3 = st.columns(3)
    c1.metric("Original files held", f"{rf['c']:,}")
    c2.metric("Of which encrypted on disk", f"{rf['enc'] or 0:,}")
    c3.metric("Erasure requests completed", er)
    st.caption("Bills contain names, addresses and account numbers, so the original files are encrypted with a "
               "per-file key. Deleting a file deletes its key. Withdrawing consent can erase everything collected "
               "under it; see the receipt in the audit trail. Page snapshots saved for repairs have account "
               "numbers removed before they are written.")
    st.subheader("Log redaction")
    probe = st.text_input("Try to get a secret into the log", "Logging in as acme, password is Tr0ub4dor&3 and code: 493817")
    st.code(vault.redact(probe), language=None)
    hits = db.one("SELECT COUNT(*) c FROM events WHERE msg LIKE '%Tr0ub4dor%' OR msg LIKE '%canary-pass%'")["c"]
    st.write(f"Stored log lines containing a demo password: **{hits}**")
    c1, c2 = st.columns(2)
    with c1:
        st.subheader("Responsible access")
        st.markdown(f"""
- The bot identifies itself honestly: `{USER_AGENT}`
- Requests to one utility are spaced out and capped per run.
- A rejected password is never retried. A CAPTCHA stops the bot; it is not bypassed.
- The planner queues a job only when the ledger shows something missing, and one login does all pending work.
- Where a utility's terms prohibit automation, the bot refuses and the customer uploads instead.""")
        table([dict(Utility=s["name"], **{"Bot allowed": "yes" if s["automation_allowed"] else "NO", "Terms summary": s["tos"]})
               for s in UTILS.values()])
    with c2:
        st.subheader("Audit trail")
        table(db.q("SELECT ts, actor, action, detail FROM audit ORDER BY id DESC LIMIT 200"), height=420)
