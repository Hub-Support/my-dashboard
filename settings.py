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
    known = {"sdr", "bdm", "csm", "mkt", "cad"}
    cfg["dashboards"] = [d for d in cfg.get("dashboards", ["sdr", "bdm", "csm", "mkt"]) if d in known] or ["sdr", "bdm", "csm", "mkt"]
    if cfg["auth_mode"] not in ("password", "header", "cloudflare"):
        raise SystemExit("auth_mode must be password, header or cloudflare.")
    if cfg["auth_mode"] == "cloudflare" and not (cfg.get("cf_team_domain") and cfg.get("cf_aud")):
        raise SystemExit("auth_mode cloudflare needs CF_ACCESS_TEAM_DOMAIN and CF_ACCESS_AUD (from the Cloudflare Access application).")
    return cfg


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
