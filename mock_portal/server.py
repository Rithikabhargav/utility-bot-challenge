"""Mock utility customer portals: four fake utilities on one local web server.

This stands in for real utility websites so the bot never touches a real one.
It has logins, three kinds of 2FA, account lockout, two page layouts (to
simulate a redesign) and a set of fault switches the Streamlit app flips.
"""
import random
import secrets
import threading
from datetime import date, timedelta

import pyotp
from flask import Flask, Response, abort, make_response, redirect, request

from . import data

PORT = 5077
START_DATE = date(2026, 12, 3)


class UState:
    def __init__(self):
        self.layout = "v1"
        self.outage = False
        self.captcha = False
        self.password_changed = False
        self.drop_day = False
        self.bill_mismatch = False
        self.reissue = None          # (period, corrected_on)
        self.failed = {}             # user -> consecutive failed logins
        self.locked = set()
        self.sessions = {}           # sid -> user
        self.trusted = {}            # token -> user ("remember this device")
        self.pending = {}            # challenge -> (user, code)
        self.tokens = {}             # Green Button API token -> user
        self.requests = 0


class State:
    def __init__(self):
        self.reset()

    def reset(self):
        self.today = START_DATE
        self.u = {k: UState() for k in data.UTILITIES}
        self.outbox = []             # simulated SMS and email messages

    def advance_month(self):
        y, m = self.today.year, self.today.month
        self.today = date(y + (m == 12), m % 12 + 1, min(self.today.day, 28))
        for s in self.u.values():
            s.sessions.clear()       # login sessions expire; trusted devices stay

    def authorize_green_button(self, util, user):
        """Simulates the customer approving Askiy on the utility's Connect My Data page."""
        tok = secrets.token_urlsafe(24)
        self.u[util].tokens[tok] = user
        return tok


STATE = State()
app = Flask(__name__)


# ---------------------------------------------------------------- helpers
def page(util, title, body):
    s = STATE.u[util]
    name = data.UTILITIES[util]["name"]
    if s.layout == "v1":
        shell = (f"<header id='top'><h1>{name}</h1><nav id='nav'><a href='/{util}/accounts'>My accounts</a>"
                 f"</nav></header><main id='content'><h2>{title}</h2>{body}</main>")
    else:
        shell = (f"<div class='app-shell'><aside class='rail'><span class='brand'>{name}</span>"
                 f"<a href='/{util}/accounts'>Overview</a></aside>"
                 f"<div class='view'><div class='view-title'>{title}</div>{body}</div></div>")
    css = "body{font-family:Segoe UI,Arial;margin:2rem;max-width:760px}input{display:block;margin:.3rem 0 1rem;padding:.4rem}" \
          "table{border-collapse:collapse}td,th{border:1px solid #ccc;padding:.4rem .7rem}" \
          ".stmt-card,.acct-tile{border:1px solid #ccc;border-radius:8px;padding:.8rem;margin:.6rem 0}"
    return f"<!doctype html><html><head><title>{name}</title><style>{css}</style></head><body>{shell}</body></html>"


def current_user(util):
    return STATE.u[util].sessions.get(request.cookies.get(f"sid_{util}"))


def password_ok(util, user, pw):
    rec = data.USERS[util].get(user)
    if not rec:
        return False
    real = rec["password"] + ("-new" if STATE.u[util].password_changed and user != "canary" else "")
    return pw == real


def owns(util, user, account):
    if account not in data.USERS[util][user]["accounts"]:
        abort(403)


@app.before_request
def gate():
    util = request.path.strip("/").split("/")[0]
    if util in STATE.u:
        STATE.u[util].requests += 1
        if STATE.u[util].outage:
            return Response("<h1>503</h1><p>Scheduled maintenance. Please try again later.</p>", 503)


@app.get("/")
def index():
    links = "".join(f"<li><a href='/{k}/login'>{v['name']}</a></li>" for k, v in data.UTILITIES.items())
    return f"<h1>Mock utility portals</h1><p>Simulated date: {STATE.today}</p><ul>{links}</ul>"


# ---------------------------------------------------------------- login
def login_page(util, error=""):
    s = STATE.u[util]
    err = f"<p role='alert' class='error'>{error}</p>" if error else ""
    cap = "<div class='g-recaptcha' data-captcha='1'>[ I am not a robot ]</div>" if s.captcha else ""
    if s.layout == "v1":
        form = (f"<form id='login-form' method='post' action='/{util}/login'>"
                "<label for='username'>Username</label><input id='username' name='username'>"
                "<label for='password'>Password</label><input id='password' name='password' type='password'>"
                f"{cap}<button id='btn-login' type='submit'>Sign in</button></form>")
    else:
        form = (f"<form class='auth-card' method='post' action='/{util}/session/new'>"
                "<div class='f'><label for='uid'>User ID</label><input id='uid' name='userId'></div>"
                "<div class='f'><label for='pw'>Password</label><input id='pw' name='passwd' type='password'></div>"
                f"{cap}<button class='cta' type='submit'>Log in</button></form>")
    return page(util, "Sign in to your account", err + form)


@app.get("/<util>/login")
def login_get(util):
    if util not in STATE.u:
        abort(404)
    return login_page(util)


@app.post("/<util>/login")
@app.post("/<util>/session/new")
def login_post(util):
    s = STATE.u[util]
    user = request.form.get("username") or request.form.get("userId") or ""
    pw = request.form.get("password") or request.form.get("passwd") or ""
    if user in s.locked:
        return login_page(util, "Your account has been locked after too many failed attempts. "
                                "Call customer service to unlock it.")
    if s.captcha and not request.form.get("captcha_token"):
        return login_page(util, "Please complete the security check.")
    if not password_ok(util, user, pw):
        s.failed[user] = s.failed.get(user, 0) + 1
        if s.failed[user] >= 3:
            s.locked.add(user)
            return login_page(util, "Your account has been locked after too many failed attempts. "
                                    "Call customer service to unlock it.")
        return login_page(util, "Incorrect username or password.")
    s.failed[user] = 0
    if s.trusted.get(request.cookies.get(f"td_{util}")) == user:
        return start_session(util, user)
    rec = data.USERS[util][user]
    chal = secrets.token_urlsafe(12)
    code = None
    if rec["twofa"] in ("sms", "email"):
        code = f"{random.randint(0, 999999):06d}"
        to = rec["phone"] if rec["twofa"] == "sms" else rec["email"]
        STATE.outbox.append(dict(utility=util, channel=rec["twofa"], to=to, user=user, code=code,
                                 subject=f"{data.UTILITIES[util]['name']} verification code",
                                 text=f"Your {data.UTILITIES[util]['name']} verification code is {code}."))
    s.pending[chal] = (user, code)
    resp = redirect(f"/{util}/verify")
    resp.set_cookie(f"chal_{util}", chal)
    return resp


def verify_page(util, user, error=""):
    rec = data.USERS[util][user]
    how = {"sms": f"We sent a code by text message to {rec['phone']}.",
           "email": f"We sent a code by email to {rec['email']}.",
           "totp": "Enter the 6-digit code from your authenticator app."}[rec["twofa"]]
    err = f"<p role='alert' class='error'>{error}</p>" if error else ""
    form = (f"<p class='hint'>{how}</p><form method='post' action='/{util}/verify'>"
            "<label for='otp'>Verification code</label><input id='otp' name='code' autocomplete='one-time-code'>"
            "<label for='rem'><input id='rem' name='remember' type='checkbox' style='display:inline'> "
            "Remember this device for 90 days</label><br><br>"
            "<button type='submit'>Verify</button></form>")
    return page(util, "Two-step verification", err + form)


@app.get("/<util>/verify")
def verify_get(util):
    pend = STATE.u[util].pending.get(request.cookies.get(f"chal_{util}"))
    if not pend:
        return redirect(f"/{util}/login")
    return verify_page(util, pend[0])


@app.post("/<util>/verify")
def verify_post(util):
    s = STATE.u[util]
    chal = request.cookies.get(f"chal_{util}")
    pend = s.pending.get(chal)
    if not pend:
        return redirect(f"/{util}/login")
    user, code = pend
    given = (request.form.get("code") or "").strip()
    rec = data.USERS[util][user]
    ok = pyotp.TOTP(rec["totp"]).verify(given, valid_window=1) if rec["twofa"] == "totp" else given == code
    if not ok:
        return verify_page(util, user, "Incorrect code. Please try again.")
    del s.pending[chal]
    return start_session(util, user, remember=bool(request.form.get("remember")))


def start_session(util, user, remember=False):
    s = STATE.u[util]
    sid = secrets.token_urlsafe(16)
    s.sessions[sid] = user
    resp = redirect(f"/{util}/accounts")
    resp.set_cookie(f"sid_{util}", sid)
    if remember:
        td = secrets.token_urlsafe(16)
        s.trusted[td] = user
        resp.set_cookie(f"td_{util}", td)
    return resp


# ---------------------------------------------------------------- pages behind login
@app.get("/<util>/accounts")
def accounts(util):
    user = current_user(util)
    if not user:
        return redirect(f"/{util}/login")
    accts = data.USERS[util][user]["accounts"]
    if STATE.u[util].layout == "v1":
        body = "<ul id='accounts'>" + "".join(
            f"<li data-account='{a}'><a href='/{util}/bills?account={a}'>{a}</a> {addr} "
            f"(<a href='/{util}/usage?account={a}'>usage</a>)</li>" for a, addr in accts.items()) + "</ul>"
    else:
        body = "".join(
            f"<div class='acct-tile' data-acct-no='{a}'><strong>{addr}</strong><br>Account {a}<br>"
            f"<a href='/{util}/bills?account={a}'>Statements</a> | <a href='/{util}/usage?account={a}'>Energy use</a></div>"
            for a, addr in accts.items())
    return page(util, "Your accounts", body)


def bill_for(util, account, period):
    s = STATE.u[util]
    latest = data.bill_periods(util, STATE.today)[0]
    corrected = s.reissue[1] if s.reissue and s.reissue[0] == period else None
    return data.bill_data(util, account, period, mismatch=s.bill_mismatch and period == latest,
                          corrected_on=corrected)


@app.get("/<util>/bills")
def bills(util):
    user = current_user(util)
    if not user:
        return redirect(f"/{util}/login")
    account = request.args.get("account", "")
    owns(util, user, account)
    rows = [bill_for(util, account, p) for p in data.bill_periods(util, STATE.today)]
    if STATE.u[util].layout == "v1":
        body = ("<table id='bills'><thead><tr><th>Period</th><th>Status</th><th>Amount</th><th></th></tr></thead><tbody>"
                + "".join(f"<tr><td class='period'>{b['period']}</td><td class='issued'>{b['status']}</td>"
                          f"<td>{data.money(b['total'])}</td>"
                          f"<td><a class='download' href='/{util}/bills/{account}/{b['period']}.pdf'>Download PDF</a></td></tr>"
                          for b in rows) + "</tbody></table>")
    else:
        body = "<section class='stmt-list'>" + "".join(
            f"<article class='stmt-card'><h3>Statement {b['period']}</h3><span class='meta'>{b['status']}</span> "
            f"<span class='amt'>{data.money(b['total'])}</span><br>"
            f"<a class='btn' href='/{util}/documents/{account}/{b['period']}.pdf'>View statement</a></article>"
            for b in rows) + "</section>"
    return page(util, f"Billing history for {account}", body)


@app.get("/<util>/bills/<account>/<period>.pdf")
@app.get("/<util>/documents/<account>/<period>.pdf")
def bill_pdf(util, account, period):
    user = current_user(util)
    if not user:
        return redirect(f"/{util}/login")
    owns(util, user, account)
    if period not in data.bill_periods(util, STATE.today):
        abort(404)
    pdf = data.bill_pdf(bill_for(util, account, period), data.USERS[util][user]["accounts"][account])
    return Response(pdf, mimetype="application/pdf")


@app.get("/<util>/usage")
def usage_page(util):
    user = current_user(util)
    if not user:
        return redirect(f"/{util}/login")
    account = request.args.get("account", "")
    owns(util, user, account)
    months = [f"{STATE.today.year:04d}-{STATE.today.month:02d}"] + data.bill_periods(util, STATE.today)
    body = "<p>Download your interval data.</p><ul>" + "".join(
        f"<li><a href='/{util}/usage/export?account={account}&month={m}'>Export {m}</a></li>" for m in months) + "</ul>"
    return page(util, f"Energy use for {account}", body)


def usage_bytes(util, account, month):
    first, nxt = data.month_bounds(month)
    end = min(nxt, STATE.today)          # data is available up to yesterday
    if end <= first:
        abort(404)
    s = STATE.u[util]
    drop = first + timedelta(days=14) if s.drop_day and month == data.bill_periods(util, STATE.today)[0] else None
    return data.usage_file(util, account, first, end, drop_day=drop)


@app.get("/<util>/usage/export")
def usage_export(util):
    user = current_user(util)
    if not user:
        return redirect(f"/{util}/login")
    account, month = request.args.get("account", ""), request.args.get("month", "")
    owns(util, user, account)
    body, ctype = usage_bytes(util, account, month)
    resp = make_response(body)
    resp.headers["Content-Type"] = ctype
    resp.headers["Content-Disposition"] = f"attachment; filename={account}-{month}"
    return resp


# ---------------------------------------------------------------- Green Button Connect My Data (official API)
@app.get("/<util>/api/espi/1_1/resource/Batch/Subscription/<account>")
def green_button_api(util, account):
    tok = (request.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
    user = STATE.u[util].tokens.get(tok)
    if not user:
        return Response("unauthorized", 401)
    owns(util, user, account)
    body, ctype = usage_bytes(util, account, request.args.get("month", ""))
    return Response(body, mimetype=ctype)


# ---------------------------------------------------------------- run in a background thread
_server = None


def start():
    global _server
    if _server is None:
        import logging
        from werkzeug.serving import make_server
        logging.getLogger("werkzeug").setLevel(logging.ERROR)
        _server = make_server("127.0.0.1", PORT, app, threaded=True)
        threading.Thread(target=_server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{PORT}"
