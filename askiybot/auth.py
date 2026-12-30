"""Operator sign-in for the control room: a password plus a mandatory authenticator code.

This protects Askiy's own console, which is a different thing from the utility's 2FA that the
bot handles on a customer's behalf. Anyone who can open the console can run jobs against
customer accounts and read their bills, so a password alone is not enough.
"""
import hashlib
import hmac
import re
import secrets
import time

import pyotp

from . import db, vault
from .config import DATA

ISSUER = "Askiy bot control room"
MIN_PASSWORD = 12
MAX_FAILURES = 5          # wrong passwords or codes in a row before the account is locked
LOCK_SECONDS = 300
IDLE_SECONDS = 900        # signed out after 15 minutes without activity


def _hash(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)


def get(username):
    return db.one("SELECT * FROM operators WHERE username=?", ((username or "").strip().lower(),))


def enrolled_count():
    return db.one("SELECT COUNT(*) c FROM operators WHERE enrolled=1")["c"]


def list_operators():
    now = time.time()
    return [dict(username=r["username"], mfa="enrolled" if r["enrolled"] else "not yet enrolled",
                 locked="yes" if r["locked_until"] > now else "no", created_by=r["created_by"],
                 created_at=r["created_at"], last_login=r["last_login"] or "")
            for r in db.q("SELECT * FROM operators ORDER BY username")]


def create(username, password, actor):
    """Creates an operator who must enrol an authenticator at first sign-in. Raises ValueError with a reason."""
    username = (username or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9._-]{3,32}", username):
        raise ValueError("Username must be 3 to 32 characters: letters, digits, dot, dash or underscore.")
    if len(password or "") < MIN_PASSWORD:
        raise ValueError(f"Password must be at least {MIN_PASSWORD} characters.")
    if username in password.lower():
        raise ValueError("Password must not contain the username.")
    old = get(username)
    if old and old["enrolled"]:
        raise ValueError("That operator already exists.")
    salt = secrets.token_bytes(16)
    blob, key = vault.seal(pyotp.random_base32(32).encode())
    db.x("INSERT OR REPLACE INTO operators(username, salt, pw_hash, totp_blob, totp_key, enrolled, failed, "
         "locked_until, last_step, created_at, created_by) VALUES(?,?,?,?,?,0,0,0,0,?,?)",
         (username, salt, _hash(password, salt), blob, key, db.now(), actor))
    db.audit(actor, "operator.created", username)
    return username


def _secret(row):
    return vault.unseal(row["totp_blob"], row["totp_key"]).decode()


def enrolment(username):
    """The key and otpauth URI shown once, while the operator sets up their authenticator app."""
    row = get(username)
    secret = _secret(row)
    return secret, pyotp.TOTP(secret).provisioning_uri(name=row["username"], issuer_name=ISSUER)


def lock_remaining(row):
    return max(0, int(row["locked_until"] - time.time())) if row else 0


def _failed(row, what):
    n = row["failed"] + 1
    if n >= MAX_FAILURES:
        db.x("UPDATE operators SET failed=0, locked_until=? WHERE username=?", (time.time() + LOCK_SECONDS, row["username"]))
        db.audit(row["username"], "operator.locked", f"{MAX_FAILURES} failed attempts; locked for {LOCK_SECONDS // 60} minutes")
        db.alert("maintainers", "", "Operator account locked", f"{row['username']}: repeated failed sign-in attempts.")
    else:
        db.x("UPDATE operators SET failed=? WHERE username=?", (n, row["username"]))
    db.audit(row["username"], "operator.sign_in_failed", what)


def check_password(username, password):
    """Returns 'ok', 'bad' or 'locked'. Unknown usernames cost the same time and give the same answer as bad passwords."""
    row = get(username)
    if not row:
        _hash(password or "", b"\0" * 16)
        db.audit((username or "").strip().lower()[:32], "operator.sign_in_failed", "unknown username")
        return "bad"
    if lock_remaining(row):
        return "locked"
    if hmac.compare_digest(_hash(password or "", row["salt"]), row["pw_hash"]):
        return "ok"
    _failed(row, "wrong password")
    return "locked" if lock_remaining(get(username)) else "bad"


def _totp_ok(row, code):
    """Accepts the current 30 second step or one either side, and never the same step twice (no replay)."""
    totp = pyotp.TOTP(_secret(row))
    now_step = int(time.time()) // 30
    for step in (now_step - 1, now_step, now_step + 1):
        if step > row["last_step"] and hmac.compare_digest(totp.at(step * 30), code):
            db.x("UPDATE operators SET last_step=? WHERE username=?", (step, row["username"]))
            return True
    return False


def check_code(username, code):
    """Second step of sign-in. Returns 'ok', 'bad' or 'locked'."""
    row = get(username)
    if not row or not row["enrolled"]:
        return "bad"
    if lock_remaining(row):
        return "locked"
    digits = (code or "").replace(" ", "").strip()
    if re.fullmatch(r"\d{6}", digits) and _totp_ok(row, digits):
        return "ok"
    _failed(row, "wrong second factor")
    return "locked" if lock_remaining(get(username)) else "bad"


def finish_enrolment(username, code):
    """Enrolment only completes once the operator proves their app produces the right code."""
    row = get(username)
    if not row or row["enrolled"] or lock_remaining(row):
        return False
    digits = (code or "").replace(" ", "").strip()
    if not (re.fullmatch(r"\d{6}", digits) and _totp_ok(row, digits)):
        _failed(row, "wrong code during authenticator enrolment")
        return False
    db.x("UPDATE operators SET enrolled=1, failed=0 WHERE username=?", (row["username"],))
    db.audit(row["username"], "operator.mfa_enrolled", "authenticator app confirmed")
    return True


def signed_in(username, how="password and authenticator code"):
    db.x("UPDATE operators SET failed=0, last_login=? WHERE username=?", (db.now(), username))
    db.audit(username, "operator.signed_in", how)


def demo_code(username, steps_ahead=0):
    """For the automated tests and the optional demo helper only: what the authenticator app would show."""
    return pyotp.TOTP(_secret(get(username))).at((int(time.time()) // 30 + steps_ahead) * 30)


def reset_keeping_operators(reset_fn):
    """'Reset everything' wipes the data folder. Operator accounts and the key that protects them survive it."""
    key_file = DATA / "master.key"
    key = key_file.read_bytes() if key_file.exists() else None
    rows = db.q("SELECT * FROM operators")
    reset_fn()
    if key:
        DATA.mkdir(exist_ok=True)
        key_file.write_bytes(key)
    for r in rows:
        cols = list(r)
        db.x(f"INSERT INTO operators({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})", [r[c] for c in cols])
