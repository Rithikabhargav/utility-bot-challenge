"""Credential vault with envelope encryption.

Each credential is encrypted with its own data key. The data key is itself
encrypted ("wrapped") with a master key. In production the master key lives in
a cloud KMS or HSM and never leaves it; here it is a local file as a stand-in.
"""
import json
import re

from cryptography.fernet import Fernet

from . import db
from .config import DATA

_SECRETS = set()      # values that must never reach a log line


def _kek():
    DATA.mkdir(exist_ok=True)
    f = DATA / "master.key"
    if not f.exists():
        f.write_bytes(Fernet.generate_key())
    return Fernet(f.read_bytes())


def put(tenant, utility, username, secret, actor):
    dek = Fernet.generate_key()
    blob = Fernet(dek).encrypt(json.dumps(secret).encode())
    db.x("INSERT OR REPLACE INTO credentials(tenant, utility, username, blob, wrapped_key, session_blob, "
         "needs_reauth, updated_at) VALUES(?,?,?,?,?,NULL,0,?)",
         (tenant, utility, username, blob, _kek().encrypt(dek), db.now()))
    db.audit(actor, "credential.stored", f"{tenant} / {utility} (username {username})")


def _row(tenant, utility):
    return db.one("SELECT * FROM credentials WHERE tenant=? AND utility=?", (tenant, utility))


def get(tenant, utility, actor):
    """Decrypts in memory for the caller. Every read is written to the audit log."""
    r = _row(tenant, utility)
    if not r:
        return None
    f = Fernet(_kek().decrypt(r["wrapped_key"]))
    secret = json.loads(f.decrypt(r["blob"]))
    for k in ("password", "totp", "gb_token"):
        if secret.get(k):
            _SECRETS.add(secret[k])
    db.audit(actor, "credential.read", f"{tenant} / {utility}")
    secret["username"] = r["username"]
    secret["needs_reauth"] = r["needs_reauth"]
    return secret


def update(tenant, utility, actor, **fields):
    r = _row(tenant, utility)
    f = Fernet(_kek().decrypt(r["wrapped_key"]))
    secret = json.loads(f.decrypt(r["blob"]))
    secret.update(fields)
    db.x("UPDATE credentials SET blob=?, updated_at=? WHERE tenant=? AND utility=?",
         (f.encrypt(json.dumps(secret).encode()), db.now(), tenant, utility))
    db.audit(actor, "credential.updated", f"{tenant} / {utility}: {', '.join(fields)}")


def save_session(tenant, utility, cookies):
    r = _row(tenant, utility)
    f = Fernet(_kek().decrypt(r["wrapped_key"]))
    db.x("UPDATE credentials SET session_blob=? WHERE tenant=? AND utility=?",
         (f.encrypt(json.dumps(cookies).encode()), tenant, utility))


def load_session(tenant, utility):
    r = _row(tenant, utility)
    if not r or not r["session_blob"]:
        return {}
    return json.loads(Fernet(_kek().decrypt(r["wrapped_key"])).decrypt(r["session_blob"]))


def flag_reauth(tenant, utility, flag=1):
    db.x("UPDATE credentials SET needs_reauth=? WHERE tenant=? AND utility=?", (flag, tenant, utility))


def delete(tenant, utility, actor):
    db.x("DELETE FROM credentials WHERE tenant=? AND utility=?", (tenant, utility))
    db.audit(actor, "credential.deleted", f"{tenant} / {utility}")


def seal(data):
    """Encrypts bytes with a fresh data key. Returns (ciphertext, wrapped data key)."""
    dek = Fernet.generate_key()
    return Fernet(dek).encrypt(data), _kek().encrypt(dek)


def unseal(blob, wrapped_key):
    return Fernet(_kek().decrypt(wrapped_key)).decrypt(blob)


def register_secret(value):
    if value:
        _SECRETS.add(str(value))


def redact(msg, patterns=True):
    """Applied to every log line before it is stored. patterns=False only removes known secret values."""
    msg = str(msg)
    for s in _SECRETS:
        msg = msg.replace(s, "[REDACTED]")
    if not patterns:
        return msg
    return re.sub(r"(?i)\b(code|otp|password|secret|token)(\s*(?:is|=|:)\s*)\S+", r"\1\2[REDACTED]", msg)
