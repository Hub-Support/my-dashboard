"""Who can sign in, which dashboards each person can open, and an audit log of what they did.

users.json: {"email": {"name", "role": "admin" | "viewer", "dashboards": ["sdr", "bdm", "csm"], "password": "<hash>", "active": true}}
Admins can open every dashboard and the admin panel. Viewers open only the dashboards listed for them.
"""
import json
import os
import threading
import time
from datetime import datetime, timezone

from werkzeug.security import check_password_hash, generate_password_hash

from settings import DATA

USERS = DATA / "users.json"
AUDIT = DATA / "audit.log"
_lock = threading.Lock()
_failures = {}  # email or ip -> [timestamps]


def _read():
    if not USERS.exists():
        return {}
    return json.loads(USERS.read_text(encoding="utf-8") or "{}")


def _write(users):
    tmp = USERS.with_suffix(".tmp")
    tmp.write_text(json.dumps(users, indent=2, sort_keys=True), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(USERS)


def norm(email):
    return (email or "").strip().lower()


def all_users():
    with _lock:
        return _read()


def get(email):
    u = all_users().get(norm(email))
    return u if u and u.get("active", True) else None


def save(email, name, role, dashboards, password=None, active=True, export=False):
    email = norm(email)
    if "@" not in email:
        raise ValueError("Enter a full email address.")
    if role not in ("admin", "viewer"):
        raise ValueError("Role must be admin or viewer.")
    with _lock:
        users = _read()
        u = users.get(email, {})
        u.update({"name": (name or "").strip() or email.split("@")[0], "role": role,
                  "dashboards": sorted(set(dashboards)), "active": bool(active), "export": bool(export)})
        if password:
            if len(password) < 12:
                raise ValueError("Passwords need at least 12 characters.")
            u["password"] = generate_password_hash(password)
        users[email] = u
        _write(users)


def delete(email):
    with _lock:
        users = _read()
        users.pop(norm(email), None)
        _write(users)


def admins_left(except_email=None):
    return sum(1 for e, u in all_users().items() if u.get("role") == "admin" and u.get("active", True) and e != norm(except_email))


def throttled(key, limit=5, window=900):
    now = time.time()
    hits = [t for t in _failures.get(key, []) if now - t < window]
    _failures[key] = hits
    return len(hits) >= limit


def check_password(email, password, ip):
    email = norm(email)
    if throttled(email) or throttled(ip, limit=20):
        return None, "Too many failed sign-ins. Wait 15 minutes and try again."
    u = get(email)
    if not u or not u.get("password") or not check_password_hash(u["password"], password or ""):
        _failures.setdefault(email, []).append(time.time())
        _failures.setdefault(ip, []).append(time.time())
        return None, "That email and password don’t match an active account."
    _failures.pop(email, None)
    return u, None


def can_export(user):
    """Admins can always export lists; viewers only when an admin ticked “Can export lists”."""
    return bool(user) and (user.get("role") == "admin" or bool(user.get("export")))


def can_open(user, dash):
    if dash == "adm":  # the admin audit shows users, logins and security events: admins only, whatever is ticked
        return bool(user) and user.get("role") == "admin"
    return bool(user) and (user.get("role") == "admin" or dash in user.get("dashboards", []))


def audit(email, action, detail=""):
    line = json.dumps({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "user": norm(email), "action": action, "detail": detail})
    with _lock:
        with AUDIT.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
        os.chmod(AUDIT, 0o600)


def recent_audit(limit=200):
    if not AUDIT.exists():
        return []
    lines = AUDIT.read_text(encoding="utf-8").splitlines()[-limit:]
    out = []
    for ln in reversed(lines):
        try:
            out.append(json.loads(ln))
        except json.JSONDecodeError:
            pass
    return out
