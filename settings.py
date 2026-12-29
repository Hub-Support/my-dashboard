"""Settings: config.json merged over defaults, secrets from the environment only."""
import json
import os
from pathlib import Path

BASE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("DARB_DATA_DIR", BASE / "data"))
DATA.mkdir(parents=True, exist_ok=True)

DEFAULTS = json.loads((BASE / "config.example.json").read_text(encoding="utf-8"))


def load_config():
    cfg = {k: v for k, v in DEFAULTS.items() if not k.startswith("_")}
    path = BASE / "config.json"
    if path.exists():
        try:
            own = json.loads(path.read_text(encoding="utf-8") or "{}")
        except json.JSONDecodeError as e:
            raise SystemExit(f"config.json is not valid JSON: {e}")
        for k, v in own.items():
            if k.startswith("_"):
                continue
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k] = {**cfg[k], **v}
            else:
                cfg[k] = v
    # Hosted platforms (Railway) set these as environment variables instead of editing config.json.
    env = os.environ
    if env.get("DARB_DASHBOARD"):
        cfg["dashboards"] = [d.strip() for d in env["DARB_DASHBOARD"].split(",") if d.strip()]
    if env.get("DARB_AUTH_MODE"):
        cfg["auth_mode"] = env["DARB_AUTH_MODE"].strip()
    if env.get("CF_ACCESS_TEAM_DOMAIN"):
        cfg["cf_team_domain"] = env["CF_ACCESS_TEAM_DOMAIN"].strip()
    if env.get("CF_ACCESS_AUD"):
        cfg["cf_aud"] = env["CF_ACCESS_AUD"].strip()
    if env.get("DARB_ADMINS"):
        cfg["admins"] = [auth_norm(e) for e in env["DARB_ADMINS"].split(",") if e.strip()]
    if env.get("DARB_USE_USER_LIST"):
        cfg["use_user_list"] = env["DARB_USE_USER_LIST"].strip().lower() in ("1", "true", "yes")
    # what the stored data was pulled for, as before AI calling was added and Activation cadence retired (so no full re-pull)
    cfg["dashboards_scope"] = sorted(d for d in cfg.get("dashboards", ["sdr", "bdm", "csm", "mkt"]) if d in {"sdr", "bdm", "csm", "mkt", "cad", "adm", "sgn", "hsh"}) \
        or ["bdm", "csm", "mkt", "sdr"]
    known = {"sdr", "bdm", "csm", "mkt", "adm", "sgn", "hsh", "ai"}  # "cad" (Activation cadence) was retired
    cfg["dashboards"] = [d for d in cfg.get("dashboards", ["sdr", "bdm", "csm", "mkt"]) if d in known] or ["sdr", "bdm", "csm", "mkt"]
    if "sdr" in cfg["dashboards"] and "ai" not in cfg["dashboards"]:  # AI calling comes with SDR, no Railway change needed
        cfg["dashboards"].append("ai")
    if cfg["auth_mode"] not in ("password", "header", "cloudflare"):
        raise SystemExit("auth_mode must be password, header or cloudflare.")
    if cfg["auth_mode"] == "cloudflare" and not (cfg.get("cf_team_domain") and cfg.get("cf_aud")):
        raise SystemExit("auth_mode cloudflare needs CF_ACCESS_TEAM_DOMAIN and CF_ACCESS_AUD (from the Cloudflare Access application).")
    sched = load_schedule()  # the refresh schedule set in the admin panel wins over config.json
    cfg["sync_minutes"] = sched.get("sync_minutes", cfg.get("sync_minutes", 60))
    cfg["full_rebuild_at"] = sched.get("full_rebuild_at", cfg.get("full_rebuild_at", "02:00"))
    cfg["full_rebuild_on"] = sched.get("full_rebuild_on", True)
    return cfg


SCHEDULE = DATA / "schedule.json"
REFRESH_CHOICES = [15, 30, 60, 120, 240]


def load_schedule():
    try:
        s = json.loads(SCHEDULE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out = {}
    if s.get("sync_minutes") in REFRESH_CHOICES:
        out["sync_minutes"] = s["sync_minutes"]
    if isinstance(s.get("full_rebuild_at"), str) and len(s["full_rebuild_at"]) == 5 and s["full_rebuild_at"][2] == ":":
        out["full_rebuild_at"] = s["full_rebuild_at"]
    if isinstance(s.get("full_rebuild_on"), bool):
        out["full_rebuild_on"] = s["full_rebuild_on"]
    return out


def save_schedule(sync_minutes, full_rebuild_on, full_rebuild_at):
    tmp = SCHEDULE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"sync_minutes": sync_minutes, "full_rebuild_on": full_rebuild_on, "full_rebuild_at": full_rebuild_at}), encoding="utf-8")
    tmp.replace(SCHEDULE)


def auth_norm(email):
    return (email or "").strip().lower()


def hubspot_token():
    token = os.environ.get("HUBSPOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("Set the HUBSPOT_TOKEN environment variable to the read-only HubSpot key.")
    return token


def secret_key():
    key = os.environ.get("FLASK_SECRET_KEY", "").strip()
    if len(key) < 32:
        raise SystemExit("Set FLASK_SECRET_KEY to a random string of at least 32 characters, e.g. python -c \"import secrets; print(secrets.token_hex(32))\"")
    return key
