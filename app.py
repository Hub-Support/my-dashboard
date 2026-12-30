"""Darb RevOps dashboards: SDR, BDM and CSM, read live from a local cache of HubSpot data.

Run for development:   HUBSPOT_TOKEN=... FLASK_SECRET_KEY=... python app.py
Run in production:     gunicorn -w 1 --threads 4 -b 127.0.0.1:5005 'app:create_app()'
(one worker only: the sync scheduler lives in the app process)
"""
import logging
import secrets
from datetime import timedelta
from functools import wraps
from urllib.parse import urlparse

from flask import Response, Flask, abort, flash, g, jsonify, redirect, render_template, request, send_from_directory, session, url_for
from jinja2 import FileSystemLoader

import json
import threading
import time

import auth
import cf_access
import docs_store
from hubspot_client import HubSpot, HubSpotError
import cadence
from dashboards import DASHBOARDS, PAGE, adm_drill, cad_drill, sgn_drill, hsh_drill, csm_tpv_drill, csm_atx_drill, sdr_meet_drill, csm_meet_drill, sdr_ov_drill, sdr_team_drill, sdr_company_drill, sdr_effort_drill, sdr_incentive_drill, bd_ov_drill, csm_email_drill, csm_mcc_drill, csm_cards_drill, sdr_tasks_drill, ai_drill, bdm_qa_drill, compute, date_range, drill, email_drill
from settings import BASE, REFRESH_CHOICES, hubspot_token, load_config, save_schedule, secret_key
from sync import Scheduler, Store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

# Page and style files are found in templates/ and static/, or loose next to app.py (for uploads where the folders got lost).
TEMPLATE_DIRS = [str(BASE), str(BASE / "templates"), str(BASE / "templates ")]  # top-level copies win
STATIC_FILES = {"app.css", "app.js", "admin.js"}
STATIC_DIRS = [BASE / "static", BASE / "static ", BASE]


def asset_version():
    """A short fingerprint of app.css, app.js and admin.js, so browsers fetch new copies after every update."""
    import hashlib
    h = hashlib.sha1()
    for name in sorted(STATIC_FILES):
        for d in STATIC_DIRS:
            if (d / name).is_file():
                h.update((d / name).read_bytes())
                break
    return h.hexdigest()[:10]

# Finished dashboard data, kept until the next HubSpot pull (or the next day), so reopening a report is instant.
from collections import OrderedDict
from datetime import datetime, timezone
_results = OrderedDict()
_results_lock = threading.Lock()

# Record names are read live from HubSpot when someone opens a list, kept in memory for an hour, never written to disk.
_names = {}
_names_lock = threading.Lock()
_hs = None
OBJECT_TYPE = {"ai": ("contacts", "0-1"), "sdr": ("contacts", "0-1"), "mkt": ("contacts", "0-1"), "cad": ("contacts", "0-1"), "sgn": ("contacts", "0-1"), "hsh": ("contacts", "0-1"), "bdm": ("deals", "0-3")}


def record_names(dash, ids, meta, cfg):
    global _hs
    if dash == "csm":
        obj, props = cfg["csm_object"], [meta.get("csm_name_prop") or "company_name", "verified_company_name"]
    else:
        obj = OBJECT_TYPE[dash][0]
        props = ["firstname", "lastname", "email", "phone"] if dash in ("sdr", "mkt", "cad", "sgn", "hsh", "ai") else ["dealname"]
    now = time.time()
    with _names_lock:
        missing = [i for i in ids if (obj, i) not in _names or now - _names[(obj, i)][1] > 3600]
    if missing:
        try:
            if _hs is None:
                _hs = HubSpot(hubspot_token())
            got = _hs.batch_read(obj, missing, props)
        except (HubSpotError, SystemExit) as e:  # names are a nice-to-have: the list still shows IDs and links
            logging.getLogger("darb.names").warning("Could not read record names: %s", e)
            got = []
        with _names_lock:
            for rec in got:
                p = rec.get("properties") or {}
                if dash in ("sdr", "mkt", "cad", "sgn", "hsh", "ai"):
                    name = " ".join(x for x in (p.get("firstname"), p.get("lastname")) if x) or p.get("email") or p.get("phone") or ""  # no name: the email or phone
                else:
                    name = next((p.get(k) for k in props if p.get(k)), "")
                _names[(obj, str(rec["id"]))] = (name.strip(), now)
            if len(_names) > 20000:
                _names.clear()
    with _names_lock:
        return {i: (_names.get((obj, i)) or ("", 0))[0] for i in ids}


def unknown_list(raw, args, page, cfg):
    """Contacts with no lead source in the create-date range, read live from HubSpot one page at a time."""
    global _hs
    from datetime import datetime as _dt
    from zoneinfo import ZoneInfo
    tz = ZoneInfo(cfg["timezone"])
    cpre = args.get("cpre") or "this_month"
    from dashboards import period
    rng = period(args, "cpre", cpre, _dt.now(tz).date(), cfg)
    filters = [{"propertyName": "lead_source", "operator": "NOT_HAS_PROPERTY"}]
    start = rng[0] if rng else _dt.fromisoformat(cfg["history_start"]).date()
    filters.append({"propertyName": "createdate", "operator": "GTE", "value": str(int(_dt(start.year, start.month, start.day, tzinfo=tz).timestamp() * 1000))})
    if rng:
        filters.append({"propertyName": "createdate", "operator": "LT", "value": str(int(_dt(rng[1].year, rng[1].month, rng[1].day, tzinfo=tz).timestamp() * 1000))})
    offset = max(0, page) * PAGE
    if offset >= 10_000:
        return jsonify(error="HubSpot lists at most the newest 10,000 of these. Narrow the dates to see older ones."), 400
    try:
        if _hs is None:
            _hs = HubSpot(hubspot_token())
        got, total = _hs.search_page("contacts", filters, ["firstname", "lastname", "createdate", "hubspot_owner_id", "hs_lead_status"],
                                     "createdate", PAGE, offset)
    except (HubSpotError, SystemExit) as e:
        return jsonify(error=f"HubSpot didn’t answer: {e}"), 502
    meta = raw["meta"]
    items = []
    for rec in got:
        p = rec.get("properties") or {}
        name = " ".join(x for x in (p.get("firstname"), p.get("lastname")) if x).strip()
        owner = p.get("hubspot_owner_id")
        created = (p.get("createdate") or "")[:10] or None
        status = p.get("hs_lead_status")
        items.append({"id": str(rec["id"]), "name": name or f"Contact {rec['id']}", "url": record_url("mkt", str(rec["id"]), meta, cfg),
                      "created": created, "owner": meta["owners"].get(owner, "Former owner") if owner else "No owner",
                      "kind": "Unknown", "source": "No lead source", "status": meta.get("contact_status", {}).get(status, status) if status else "No status"})
    shown_total = min(total, 10_000)
    return {"total": total, "page": page, "pages": (shown_total + PAGE - 1) // PAGE, "items": items}


def record_url(dash, rid, meta, cfg):
    portal = meta.get("portal") or str(cfg.get("portal_id") or "")
    type_id = meta.get("csm_type") or cfg.get("csm_type_id") if dash == "csm" else OBJECT_TYPE[dash][1]
    return f"https://app.hubspot.com/contacts/{portal}/record/{type_id}/{rid}" if portal and type_id else None


CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'")


EXPORT_LOCK = threading.Lock()
# The lists’ columns where the page supplies them (kept in step with COLS in static/app.js)
LIST_COLUMNS = {
    "mkt": [["created", "Created"], ["owner", "Owner"], ["kind", "Type"], ["source", "Lead source"], ["status", "Lead status"], ["sms", "Last SMS campaign"], ["sms_sent", "Last SMS sent"], ["sms_dlv", "Delivery status"]],
    "sdr": [["created", "Created"], ["owner", "SDR"], ["stage", "Stage"], ["status", "Lead status"], ["acts", "SDR activity"], ["source", "Lead source"], ["tier", "Tier"]],
    "bdm": [["created", "Created"], ["owner", "Deal owner"], ["stage", "Stage"], ["pipeline", "Pipeline"], ["source", "Lead source"], ["tier", "Tier"], ["amount", "Amount (SAR)"]],
    "csm": [["owner", "CSM"], ["stage", "Stage"], ["tier", "Tier"], ["client_status", "Client status"], ["first_tx", "First transaction"], ["last_tx", "Last transaction"], ["capital", "CR capital (SAR)"], ["tpv", "Monthly TPV (SAR)"]],
}


def create_app(start_sync=True):
    cfg = load_config()
    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = 21 * 1024 * 1024  # supporting documents are at most 20 MB
    app.jinja_loader = FileSystemLoader(TEMPLATE_DIRS)
    app.config.update(SECRET_KEY=secret_key(), SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Strict",
                      SESSION_COOKIE_SECURE=cfg.get("secure_cookies", True),
                      PERMANENT_SESSION_LIFETIME=timedelta(hours=int(cfg["session_hours"])))
    store = Store()
    app.extensions["store"] = store

    def prewarm(raw):
        """Builds the default view of every dashboard (and every Marketing tab) right after a pull, so first loads are instant."""
        cfg_now = load_config()
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        jobs = [(d, {}) for d in cfg_now["dashboards"]]
        if "mkt" in cfg_now["dashboards"]:
            jobs += [("mkt", {"_tab": t}) for t in ("overview", "inbound", "outbound", "sms", "email")]
        for d in cfg_now["dashboards"]:
            if d != "mkt":
                jobs.append((d, {"_tab": "overview"}))
        for d, args in jobs:
            out = compute(d, raw, args, cfg_now)
            with _results_lock:
                _results[(d, tuple(sorted(args.items())), raw.get("synced_at"), day)] = out
                while len(_results) > 40:
                    _results.popitem(last=False)
        logging.getLogger("darb").info("Pre-built %d dashboard views.", len(jobs))

    store.after_pull.append(prewarm)
    if store.raw:
        threading.Thread(target=prewarm, args=(store.raw,), daemon=True).start()
    asset_v = asset_version()
    if start_sync:
        Scheduler(store).start()

    # ------------------------------------------------------------------ request guards
    @app.before_request
    def load_user():
        cfg_now = load_config()
        g.cfg = cfg_now
        g.user, g.email = None, None
        if request.endpoint in ("healthz", "static"):
            return None
        if cfg_now["auth_mode"] == "cloudflare":
            token = request.headers.get("Cf-Access-Jwt-Assertion") or request.cookies.get("CF_Authorization")
            email = cf_access.verified_email(token, cfg_now["cf_team_domain"], cfg_now["cf_aud"])
            if not email:
                return render_template("denied.html", reason="cloudflare"), 403
            if cfg_now.get("use_user_list"):
                user = auth.get(email)
            else:
                admin = email in cfg_now.get("admins", [])
                user = {"name": email.split("@")[0], "role": "admin" if admin else "viewer", "dashboards": list(cfg_now["dashboards"])}
            if user:
                g.user, g.email = user, email
        elif cfg_now["auth_mode"] == "header":
            email = auth.norm(request.headers.get(cfg_now["sso_header"], ""))
            user = auth.get(email) if email else None
            if user:
                g.user, g.email = user, email
        elif session.get("email"):
            user = auth.get(session["email"])
            if user:
                g.user, g.email = user, session["email"]
            else:
                session.clear()
        if request.method == "POST":
            same_origin_or_403()
            if request.endpoint != "login" and request.headers.get("X-CSRF-Token", request.form.get("csrf")) != session.get("csrf"):
                abort(403)

    @app.after_request
    def headers(resp):
        resp.headers["Content-Security-Policy"] = CSP
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "same-origin"
        resp.headers["X-Frame-Options"] = "DENY"
        if request.path.startswith("/api/"):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.context_processor
    def inject():
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(32)
        allowed = [k for k in g.cfg["dashboards"] if auth.can_open(g.user, k)]
        return {"user": g.user, "email": g.email, "csrf": session["csrf"], "dashboards": DASHBOARDS, "allowed": allowed,
                "auth_mode": g.cfg["auth_mode"], "user_list": g.cfg["auth_mode"] != "cloudflare" or g.cfg.get("use_user_list"),
                "deployed": g.cfg["dashboards"], "v": asset_v}

    def login_required(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            if not g.user:
                if request.path.startswith("/api/"):
                    return jsonify(error="Sign in again."), 401
                if g.cfg["auth_mode"] in ("header", "cloudflare"):
                    return render_template("denied.html"), 403
                return redirect(url_for("login", next=request.path))
            return fn(*a, **kw)
        return wrapper

    def admin_required(fn):
        @wraps(fn)
        @login_required
        def wrapper(*a, **kw):
            if g.user.get("role") != "admin":
                abort(403)
            return fn(*a, **kw)
        return wrapper

    # ------------------------------------------------------------------ sign in
    @app.route("/login", methods=["GET", "POST"])
    def login():
        if g.cfg["auth_mode"] != "password":
            return redirect(url_for("home"))
        error = None
        if request.method == "POST":
            user, error = auth.check_password(request.form.get("email"), request.form.get("password"), request.remote_addr or "?")
            if user:
                email = auth.norm(request.form.get("email"))
                session.clear()
                session.permanent = True
                session["email"] = email
                session["csrf"] = secrets.token_urlsafe(32)
                auth.audit(email, "sign_in")
                nxt = request.args.get("next", "")
                return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("home"))
        return render_template("login.html", error=error), (401 if error else 200)

    @app.post("/logout")
    def logout():
        if g.email:
            auth.audit(g.email, "sign_out")
        session.clear()
        return redirect(url_for("login"))

    # ------------------------------------------------------------------ pages
    @app.get("/static/<path:filename>", endpoint="static")
    def static_file(filename):
        if filename not in STATIC_FILES:
            abort(404)
        for d in STATIC_DIRS:
            if (d / filename).is_file():
                resp = send_from_directory(d, filename, max_age=31536000 if request.args.get("v") else 0)
                return resp
        abort(404)

    @app.get("/healthz")
    def healthz():
        return "ok", 200, {"Content-Type": "text/plain"}

    @app.get("/")
    @login_required
    def home():
        allowed = [k for k in g.cfg["dashboards"] if auth.can_open(g.user, k)]
        if len(allowed) == 1 and g.user.get("role") != "admin":
            return redirect(url_for("dashboard", dash=allowed[0]))
        return render_template("home.html")

    @app.get("/docs/<doc_id>")
    @login_required
    def doc_open(doc_id):
        """Open a supporting document: PDFs and images in the browser, other files as a download."""
        doc = docs_store.get(doc_id)
        if not doc or not docs_store.path(doc).exists():
            abort(404)
        inline = doc["ext"] in ("pdf", "png", "jpg", "jpeg")
        resp = send_from_directory(str(docs_store.DIR), f"{doc['id']}.{doc['ext']}", mimetype=docs_store.ALLOWED[doc["ext"]],
                                   as_attachment=not inline, download_name=doc["file"])
        resp.headers["Cache-Control"] = "private, no-store"
        resp.headers["Content-Security-Policy"] = "default-src 'none'; img-src 'self'; object-src 'self'; plugin-types application/pdf; sandbox"
        return resp

    @app.post("/docs/upload")
    @admin_required
    def doc_upload():
        f = request.files.get("file")
        if not f or not f.filename:
            flash("Choose a file to add.")
            return redirect(url_for("definitions"))
        data = f.read(docs_store.MAX_BYTES + 1)
        doc, err = docs_store.add(request.form.get("title", ""), f.filename, data, g.email, request.form.get("section", ""))
        if err:
            flash(err)
        else:
            auth.audit(g.email, "doc_upload", f"{doc['title']} ({doc['file']}, {doc['size']:,} bytes)")
            flash(f"Added “{doc['title']}”.")
        return redirect(url_for("definitions") + (f"#docs-{doc['section']}" if not err and doc.get("section") else ""))

    @app.post("/docs/delete")
    @admin_required
    def doc_delete():
        doc = docs_store.delete(request.form.get("id", ""))
        if doc:
            auth.audit(g.email, "doc_delete", f"{doc['title']} ({doc['file']})")
            flash(f"Removed “{doc['title']}”.")
        return redirect(url_for("definitions"))

    @app.get("/definitions")
    @login_required
    def definitions():
        return render_template("definitions.html", docs=docs_store.by_section())

    @app.get("/d/<dash>")
    @login_required
    def dashboard(dash):
        if dash not in g.cfg["dashboards"]:
            abort(404)
        if not auth.can_open(g.user, dash):
            abort(403)
        auth.audit(g.email, "open_dashboard", dash)
        return render_template("dashboard.html", dash=dash, meta=DASHBOARDS[dash], can_export=auth.can_export(g.user))

    # ------------------------------------------------------------------ API
    @app.get("/api/data/<dash>")
    @login_required
    def data(dash):
        if dash not in g.cfg["dashboards"]:
            abort(404)
        if not auth.can_open(g.user, dash):
            return jsonify(error="You don’t have access to this dashboard."), 403
        raw = store.raw
        if not raw:
            return jsonify(error="No data yet. The first pull from HubSpot is running.", status=store.status()), 503
        args = {k: v for k, v in request.args.items() if len(v) <= 2000}
        key = (dash, tuple(sorted(args.items())), raw.get("synced_at"), datetime.now(timezone.utc).strftime("%Y-%m-%d"))
        with _results_lock:
            hit = _results.get(key)
            if hit is not None:
                _results.move_to_end(key)
        if hit is None:
            hit = compute(dash, raw, args, g.cfg)
            with _results_lock:
                _results[key] = hit
                while len(_results) > 40:
                    _results.popitem(last=False)
        if dash == "hsh" and (g.user or {}).get("role") != "admin":  # the Admin audit report is for admins only
            hit = {**hit, "sections": [s_ for s_ in hit["sections"] if s_.get("id") != "audit"]}
        return jsonify({**hit, "status": store.status()})

    def build_list(dash, raw, args, spec, page):
        """One page of a record list, with names and HubSpot links. Returns (dict, None) or (None, error response)."""
        if dash == "mkt" and str(spec.get("unknown")) == "yes":
            out = unknown_list(raw, args, page, g.cfg)
            return (None, out) if isinstance(out, tuple) else (out, None)
        if dash == "ai":  # AI calling: SAWT leads (contacts)
            out = ai_drill(raw, args, {str(k): str(v) for k, v in spec.items()}, page, g.cfg)
            names = record_names("ai", [i["id"] for i in out["items"]], raw["meta"], g.cfg)
            for i in out["items"]:
                i["name"] = names.get(i["id"]) or f"Contact {i['id']}"
                i["url"] = record_url("ai", i["id"], raw["meta"], g.cfg)
            return out, None
        if dash in ("bdm", "csm") and str(spec.get("qa")) == "1":  # Demo / Meeting QA: scored meetings, named after the client
            return bdm_qa_drill(raw, args, {str(k): str(v) for k, v in spec.items()}, page, g.cfg), None
        if dash == "adm":
            return adm_drill(raw, args, {str(k): str(v) for k, v in spec.items()}, page, g.cfg), None
        if dash == "sdr" and str(spec.get("tk")) == "1":  # SDR tasks: named after their contact, linked to it
            out = sdr_tasks_drill(raw, args, {str(k): str(v) for k, v in spec.items()}, page, g.cfg)
            names = record_names("sdr", list({i["id"] for i in out["items"] if i["_contact"]}), raw["meta"], g.cfg)
            for i in out["items"]:
                i["name"] = (names.get(i["id"]) or f"Contact {i['id']}") if i["_contact"] else f"Task {i['task']} (no contact)"
                i["url"] = record_url("sdr", i["id"], raw["meta"], g.cfg) if i["_contact"] else None
            return out, None
        if dash == "sdr" and str(spec.get("bt")) == "1":
            out = sdr_team_drill(raw, args, {str(k): str(v) for k, v in spec.items()}, page, g.cfg)
            names = record_names("sdr", list({i["id"] for i in out["items"]}), raw["meta"], g.cfg)
            for i in out["items"]:
                i["name"] = names.get(i["id"]) or f"Contact {i['id']}"
                i["url"] = record_url("sdr", i["id"], raw["meta"], g.cfg)
            return out, None
        if dash == "sdr" and str(spec.get("ov")) == "1":
            out = sdr_ov_drill(raw, args, {str(k): str(v) for k, v in spec.items()}, page, g.cfg)
            portal = raw["meta"].get("portal") or str(g.cfg.get("portal_id") or "")
            for i in out["items"]:
                if i["kind"] == "company":
                    i["name"] = i.get("name") or f"Company {i['id']}"
                    i["url"] = f"https://app.hubspot.com/contacts/{portal}/record/0-2/{i['id']}" if portal else None
            for kind, d2 in (("contact", "sdr"), ("deal", "bdm")):
                its = [i for i in out["items"] if i["kind"] == kind]
                names = record_names(d2, list({i["id"] for i in its}), raw["meta"], g.cfg) if its else {}
                for i in its:
                    i["name"] = names.get(i["id"]) or (f"Deal {i['id']}" if kind == "deal" else f"Contact {i['id']}")
                    i["url"] = record_url(d2, i["id"], raw["meta"], g.cfg)
            return out, None
        if dash == "bdm" and str(spec.get("bov")) == "1":  # BD Overview: deals
            out = bd_ov_drill(raw, args, {str(k): str(v) for k, v in spec.items()}, page, g.cfg)
            names = record_names("bdm", list({i["id"] for i in out["items"]}), raw["meta"], g.cfg) if out["items"] else {}
            for i in out["items"]:
                i["name"] = names.get(i["id"]) or f"Deal {i['id']}"
                i["url"] = record_url("bdm", i["id"], raw["meta"], g.cfg)
            return out, None
        if dash == "sdr" and str(spec.get("ef")) == "1" or dash == "sdr" and str(spec.get("inc")) == "1":  # deals / companies from SDR effort
            sp = {str(k): str(v) for k, v in spec.items()}
            out = sdr_incentive_drill(raw, args, sp, page, g.cfg) if sp.get("inc") == "1" else sdr_effort_drill(raw, args, sp, page, g.cfg)
            portal = raw["meta"].get("portal") or str(g.cfg.get("portal_id") or "")
            for i in out["items"]:
                if i["kind"] == "company":
                    i["url"] = f"https://app.hubspot.com/contacts/{portal}/record/0-2/{i['id']}" if portal else None
            for kind, d2 in (("contact", "sdr"), ("deal", "bdm")):
                its = [i for i in out["items"] if i["kind"] == kind]
                names = record_names(d2, list({i["id"] for i in its}), raw["meta"], g.cfg) if its else {}
                for i in its:
                    i["name"] = names.get(i["id"]) or (f"Deal {i['id']}" if kind == "deal" else f"Contact {i['id']}")
                    i["url"] = record_url(d2, i["id"], raw["meta"], g.cfg)
            return out, None
        if dash == "sdr" and str(spec.get("mtg")) == "1" and str(spec.get("co")) == "1":  # companies, as in the HubSpot SDR reports
            out = sdr_company_drill(raw, args, {str(k): str(v) for k, v in spec.items()}, page, g.cfg)
            portal = raw["meta"].get("portal") or str(g.cfg.get("portal_id") or "")
            contacts = [i for i in out["items"] if i.get("kind") == "contact"]
            names = record_names("sdr", list({i["id"] for i in contacts}), raw["meta"], g.cfg) if contacts else {}
            for i in out["items"]:
                if i.get("kind") == "contact":
                    i["name"] = names.get(i["id"]) or f"Contact {i['id']}"
                    i["url"] = record_url("sdr", i["id"], raw["meta"], g.cfg)
                else:
                    i["url"] = f"https://app.hubspot.com/contacts/{portal}/record/0-2/{i['id']}" if portal else None
            return out, None
        if dash == "sdr" and str(spec.get("mtg")) == "1":
            out = sdr_meet_drill(raw, args, {str(k): str(v) for k, v in spec.items()}, page, g.cfg)
            names = record_names(dash, list({i["id"] for i in out["items"]}), raw["meta"], g.cfg)
            for i in out["items"]:
                i["name"] = names.get(i["id"]) or f"Contact {i['id']}"
                i["url"] = record_url(dash, i["id"], raw["meta"], g.cfg)
            return out, None
        if dash == "csm" and str(spec.get("cmtg")) == "1" and str(spec.get("ce")) == "1":  # CSM records: kick-off email or not
            out = csm_email_drill(raw, args, {str(k): str(v) for k, v in spec.items()}, page, g.cfg)
            names = record_names("csm", list({i["id"] for i in out["items"]}), raw["meta"], g.cfg)
            for i in out["items"]:
                i["name"] = names.get(i["id"]) or f"CSM {i['id']}"
                i["url"] = record_url("csm", i["id"], raw["meta"], g.cfg)
            return out, None
        if dash == "csm" and str(spec.get("cards")) == "1":  # Card policy: cards, with their own names and links
            return csm_cards_drill(raw, args, {str(k): str(v) for k, v in spec.items()}, page, g.cfg), None
        if dash == "csm" and str(spec.get("mcc")) == "1":  # MCC adoption: CSM records
            out = csm_mcc_drill(raw, args, {str(k): str(v) for k, v in spec.items()}, page, g.cfg)
            names = record_names("csm", list({i["id"] for i in out["items"]}), raw["meta"], g.cfg)
            for i in out["items"]:
                i["name"] = names.get(i["id"]) or f"CSM {i['id']}"
                i["url"] = record_url("csm", i["id"], raw["meta"], g.cfg)
            return out, None
        if dash == "csm" and str(spec.get("cmtg")) == "1":
            out = csm_meet_drill(raw, args, {str(k): str(v) for k, v in spec.items()}, page, g.cfg)
            names = record_names("sdr", list({i["id"] for i in out["items"]}), raw["meta"], g.cfg)  # contacts
            for i in out["items"]:
                i["name"] = names.get(i["id"]) or f"Contact {i['id']}"
                i["url"] = record_url("sdr", i["id"], raw["meta"], g.cfg)
            return out, None
        if dash == "csm" and spec.get("tpv"):
            return csm_tpv_drill(raw, args, {str(k): str(v) for k, v in spec.items()}, page, g.cfg), None
        if dash == "csm" and spec.get("atx"):
            return csm_atx_drill(raw, args, {str(k): str(v) for k, v in spec.items()}, page, g.cfg), None
        if dash == "hsh":
            if str(spec.get("adm")) == "1" and (g.user or {}).get("role") != "admin":
                return None, (jsonify(error="The Admin audit is for admins only."), 403)
            out = hsh_drill(raw, args, {str(k): str(v) for k, v in spec.items()}, page, g.cfg)
            if out.pop("_adm", False):
                return out, None
            if out.get("named"):
                return out, None
        elif dash == "sgn":
            out = sgn_drill(raw, args, {str(k): str(v) for k, v in spec.items()}, page, g.cfg)
            if out.get("named"):
                return out, None
        elif dash == "cad":
            out = cad_drill(raw, args, {str(k): str(v) for k, v in spec.items()}, page, g.cfg)
        elif dash == "mkt" and args.get("_tab") == "email":
            out = email_drill(raw, args, {str(k): str(v) for k, v in spec.items()}, page, g.cfg)
            if out.get("named"):  # companies (CSM records) with their own names and links
                return out, None
        else:
            out = drill(dash, raw, args, {str(k): str(v) for k, v in spec.items()}, page, g.cfg)
        names = record_names(dash, [i["id"] for i in out["items"]], raw["meta"], g.cfg)
        fallback = {"sdr": "Contact", "mkt": "Contact", "cad": "Contact", "sgn": "Contact", "hsh": "Contact", "bdm": "Deal", "csm": "Account"}.get(dash, "Record")
        for i in out["items"]:
            i["name"] = names.get(i["id"]) or f"{fallback} {i['id']}"
            i["url"] = record_url(dash, i["id"], raw["meta"], g.cfg)
        return out, None

    def list_request(dash):
        """Checks access and reads the list’s filters. Returns (raw, args, spec, page, None) or an error response."""
        if dash not in g.cfg["dashboards"]:
            abort(404)
        if not auth.can_open(g.user, dash):
            return None, None, None, None, (jsonify(error="You don’t have access to this dashboard."), 403)
        raw = store.raw
        if not raw:
            return None, None, None, None, (jsonify(error="No data yet."), 503)
        try:
            spec = json.loads(request.args.get("d", "{}")[:1000])
            page = int(request.args.get("page", "0"))
        except (ValueError, TypeError):
            return None, None, None, None, (jsonify(error="That list link is broken."), 400)
        if not isinstance(spec, dict):
            return None, None, None, None, (jsonify(error="That list link is broken."), 400)
        args = {k: v for k, v in request.args.items() if k not in ("d", "page", "title") and len(v) <= 200}
        return raw, args, spec, page, None

    @app.get("/api/drill/<dash>")
    @login_required
    def drill_list(dash):
        raw, args, spec, page, err = list_request(dash)
        if err:
            return err
        out, err = build_list(dash, raw, args, spec, page)
        if err:
            return err
        if page == 0:
            auth.audit(g.email, "open_list", f"{dash} {json.dumps(spec, sort_keys=True)[:200]}")
        return jsonify(out)

    @app.post("/api/hs-list/<dash>")
    @login_required
    def hs_list(dash):
        """Creates or refreshes the HubSpot list behind a HubSpot health or CSM number, and returns its link."""
        import dashboards as dmod
        import hs_lists
        if dash not in ("hsh", "csm", "sdr", "bdm", "mkt", "ai"):
            abort(404)
        if not auth.can_export(g.user):
            return jsonify(error="You don’t have permission to create HubSpot lists. Ask an admin for list access."), 403
        raw, args, spec, _, err = list_request(dash)
        if err:
            return err
        if str(spec.get("adm")) == "1":
            return jsonify(error="Admin audit numbers can’t become HubSpot lists."), 400
        if str(spec.get("qa")) == "1":
            return jsonify(error="Demo QA lists meetings, which can’t become a HubSpot list."), 400
        with EXPORT_LOCK:
            saved, dmod.PAGE = dmod.PAGE, 10 ** 7
            try:
                if dash == "ai":
                    out = dmod.ai_drill(raw, args, {str(k): str(v) for k, v in spec.items()}, 0, g.cfg)
                elif dash == "mkt":  # Email sequences: the contacts, or the companies (CSM records) behind a TPV number
                    if args.get("_tab") != "email":
                        return jsonify(error="Only Email sequences lists can be opened in HubSpot here."), 400
                    out = dmod.email_drill(raw, args, {str(k): str(v) for k, v in spec.items()}, 0, g.cfg)
                elif dash == "hsh":
                    out = dmod.hsh_drill(raw, args, {str(k): str(v) for k, v in spec.items()}, 0, g.cfg)
                elif dash == "sdr":  # SDR: the contacts (or companies) behind the number, as a static list
                    sp = {str(k): str(v) for k, v in spec.items()}
                    out = (sdr_tasks_drill(raw, args, sp, 0, g.cfg) if sp.get("tk") == "1" else
                           sdr_incentive_drill(raw, args, sp, 0, g.cfg) if sp.get("inc") == "1" else
                           sdr_effort_drill(raw, args, sp, 0, g.cfg) if sp.get("ef") == "1" else
                           sdr_team_drill(raw, args, sp, 0, g.cfg) if sp.get("bt") == "1" else
                           sdr_ov_drill(raw, args, sp, 0, g.cfg) if sp.get("ov") == "1" else
                           sdr_company_drill(raw, args, sp, 0, g.cfg) if sp.get("mtg") == "1" and sp.get("co") == "1" else
                           sdr_meet_drill(raw, args, sp, 0, g.cfg) if sp.get("mtg") == "1" else drill(dash, raw, args, sp, 0, g.cfg))
                elif dash == "bdm":  # BD: the deals behind the number
                    sp = {str(k): str(v) for k, v in spec.items()}
                    out = bd_ov_drill(raw, args, sp, 0, g.cfg) if sp.get("bov") == "1" else drill(dash, raw, args, sp, 0, g.cfg)
                elif str(spec.get("cmtg")) == "1":
                    return jsonify(error="Meeting lists can’t be opened as a HubSpot list."), 400
                else:  # CSM: exactly the CSM records behind the number, as a static list (no names needed)
                    sp = {str(k): str(v) for k, v in spec.items()}
                    out = (csm_cards_drill(raw, args, sp, 0, g.cfg) if sp.get("cards") == "1" else
                           csm_mcc_drill(raw, args, sp, 0, g.cfg) if sp.get("mcc") == "1" else
                           csm_tpv_drill(raw, args, sp, 0, g.cfg) if spec.get("tpv") else
                           csm_atx_drill(raw, args, sp, 0, g.cfg) if spec.get("atx") else drill(dash, raw, args, sp, 0, g.cfg))
            finally:
                dmod.PAGE = saved
        ids = [i["id"] for i in out["items"]]
        if dash == "ai":
            import re as _re
            ids = list(dict.fromkeys(str(i) for i in ids if i))
            label = _re.sub(r"\s+", " ", request.args.get("title", "") or "")[:150].strip() or "leads"
            type_id, title, filters = "0-1", f"AI calling – {label}", None
            if not ids:
                return jsonify(error="There are no records in this list."), 400
        elif dash == "mkt":
            import re as _re
            ids = list(dict.fromkeys(str(i) for i in ids if i))
            label = _re.sub(r"\s+", " ", request.args.get("title", "") or "")[:150].strip() or "records"
            if out.get("co"):
                type_id, title, filters = "0-2", f"Email marketing – {label}", None
            elif out.get("csm"):
                type_id, title, filters = raw["meta"].get("csm_type") or g.cfg.get("csm_type_id"), f"Email marketing – {label}", None
            else:
                type_id, title, filters = "0-1", f"Email marketing – {label}", None
            if not ids:
                return jsonify(error="There are no records in this list."), 400
        elif dash == "bdm":
            import re as _re
            ids = list(dict.fromkeys(str(i) for i in ids))
            label = _re.sub(r"\s+", " ", request.args.get("title", "") or "")[:150].strip() or "deals"
            tab = "Overview" if (args.get("_tab") or "overview") == "overview" else "Pipeline"
            type_id, title, filters = "0-3", f"BD {tab} – {label}", None
            if not ids:
                return jsonify(error="There are no records in this list."), 400
        elif dash == "hsh":
            type_id, title, filters = dmod.hsh_list_plan(raw, args, {str(k): str(v) for k, v in spec.items()}, g.cfg, ids)
        elif dash == "sdr":
            import re as _re
            items = out["items"]
            dflt = "company" if str(spec.get("co")) == "1" else "contact"
            kinds = {i.get("kind", dflt) for i in items}
            want_kind = kinds.pop() if len(kinds) == 1 else "contact"  # a mixed list keeps its contacts
            is_co = want_kind == "company"
            ids = list(dict.fromkeys(str(i["id"]) for i in items if i.get("kind", dflt) == want_kind))
            label = _re.sub(r"\s+", " ", request.args.get("title", "") or "")[:150].strip() or "records"
            tab = {"overview": "Overview", "team": "By SDR", "steam": "SDR Team", "created": "By create date", "meetings": "Meetings", "incentive": "Incentive", "tasks": "Tasks"}.get(args.get("_tab") or "", "")
            type_id, title, filters = {"company": "0-2", "deal": "0-3"}.get(want_kind, "0-1"), f"SDR {tab} – {label}".replace("  ", " "), None
            if not ids:
                return jsonify(error="There are no records in this list."), 400
        else:
            import re as _re
            label = _re.sub(r"\s+", " ", request.args.get("title", "") or "")[:150].strip() or "records"
            type_id = str(g.cfg.get("cards_object") or "2-75283519") if str(spec.get("cards")) == "1" else None
            type_id, title, filters = type_id or raw["meta"].get("csm_type") or g.cfg.get("csm_type_id"), f"CSM {({'tpv': 'TPV', 'atx': 'Auth & Transactions'}.get(args.get('_tab')) or (args.get('_tab') or '').capitalize())} – {label}".replace("  ", " "), None
            if not ids:
                return jsonify(error="There are no records in this list."), 400
        if filters is None and len(ids) > 100_000:
            return jsonify(error="That’s more than 100,000 records, too many for a static list. Narrow it with the filters first."), 400
        try:
            hs = _hs or HubSpot(hubspot_token())
            url, kind, size = hs_lists.open_list(hs, raw["meta"].get("portal") or str(g.cfg.get("portal_id") or ""), type_id, title, filters, ids)
        except HubSpotError as e:
            msg = str(e)
            if "403" in msg:
                detail = msg.split("(403):", 1)[-1].strip() if "(403):" in msg else ""
                msg = ("HubSpot refused the list (403). " + (f"HubSpot says: {detail}. " if detail else "") +
                       "Check that the token in Railway (HUBSPOT_TOKEN) belongs to the private app that has crm.lists.write, and that its changes were committed.")
            return jsonify(error=msg), 502
        auth.audit(g.email, "hubspot_list", f"{kind} {title[:150]} ({len(ids)} records)")
        return jsonify(url=url, kind=kind, size=size, title=title)

    @app.get("/api/drill-export/<dash>")
    @login_required
    def drill_export(dash):
        """The whole list as a CSV file (every page), with the HubSpot link and record ID of each row."""
        import csv, io, re as _re
        import dashboards as dmod
        if not auth.can_export(g.user):
            return jsonify(error="You don’t have permission to export lists. Ask an admin."), 403
        raw, args, spec, _, err = list_request(dash)
        if err:
            return err
        rows, columns, page, limit = [], None, 0, 20000
        with EXPORT_LOCK:  # bigger pages for the export only
            saved, dmod.PAGE = dmod.PAGE, 500
            try:
                while True:
                    out, err = build_list(dash, raw, args, spec, page)
                    if err:
                        return err
                    columns = columns or out.get("columns") or LIST_COLUMNS.get(dash) or [["created", "Date"], ["owner", "Owner"]]
                    rows += out["items"]
                    page += 1
                    if page >= out.get("pages", 1) or len(rows) >= limit:
                        break
            finally:
                dmod.PAGE = saved
        buf = io.StringIO()
        w = csv.writer(buf)
        linked = [c[0] for c in columns if any(isinstance(it.get(c[0]), dict) and it[c[0]].get("url") for it in rows)]  # e.g. Sheet row
        w.writerow(["Name"] + [c[1] for c in columns] + [f"{c[1]} link" for c in columns if c[0] in linked] + ["Link", "Record ID"])
        cell = lambda v: (v.get("text") if isinstance(v, dict) else ("" if v is None else v))
        for it in rows[:limit]:
            w.writerow([it.get("name") or ""] + [cell(it.get(c[0])) for c in columns]
                       + [(it.get(k) or {}).get("url", "") if isinstance(it.get(k), dict) else "" for k in linked]
                       + [it.get("url") or "", it.get("id") or ""])
        title = _re.sub(r"[^\w\- ]+", "", request.args.get("title", "") or dash)[:60].strip().replace(" ", "-") or dash
        auth.audit(g.email, "export_list", f"{dash} {len(rows)} rows {json.dumps(spec, sort_keys=True)[:150]}")
        return Response("\ufeff" + buf.getvalue(), mimetype="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{title}.csv"', "Cache-Control": "no-store"})

    @app.get("/api/status")
    @login_required
    def status():
        return jsonify(store.status())

    @app.post("/api/refresh")
    @admin_required
    def refresh():
        started = store.start(full=False)
        auth.audit(g.email, "refresh", "started" if started else "already running")
        return jsonify(started=started, status=store.status())

    @app.post("/api/clear-cache")
    @admin_required
    def clear_cache():
        if store.busy():
            return jsonify(error="A pull is running. Wait for it to finish before clearing the cache."), 409
        store.wipe()
        store.start(full=True)
        auth.audit(g.email, "clear_cache")
        return jsonify(started=True, status=store.status())

    # ------------------------------------------------------------------ admin
    @app.get("/admin")
    @admin_required
    def admin():
        meta = (store.raw or {}).get("meta", {})
        raw = store.raw or {}
        cset = cadence.load_settings()
        groups = sorted(((gid, g) for gid, g in raw.get("wa_groups", {}).items()), key=lambda kv: -kv[1].get("count", 0))[:80]
        seq_ids = sorted({v[1] for v in raw.get("seq_emails", {}).values() if v[1]})
        seq_names = meta.get("seq_names", {})
        seqs = sorted(((sid, seq_names.get(sid) or f"Sequence {sid}") for sid in seq_ids), key=lambda x: x[1].lower())
        eff = cadence.effective_labels(cset, raw.get("wa_groups", {}))
        cset = {**cset, "templates": {**{k: v for k, v in eff.items()}, **{k: v for k, v in cset.get("templates", {}).items() if v.get("name") or v.get("cadence")}},
                "sequences": cadence.effective_sequences(cset, meta.get("seq_names", {}))}
        cfg_now = load_config()
        schedule = {"sync_minutes": cfg_now["sync_minutes"], "full_rebuild_at": cfg_now["full_rebuild_at"], "full_rebuild_on": cfg_now.get("full_rebuild_on", True)}
        return render_template("admin.html", schedule=schedule, refresh_choices=REFRESH_CHOICES, cad_on="cad" in g.cfg["dashboards"], cad_settings=cset, cad_groups=groups, cad_seqs=seqs, users=sorted(auth.all_users().items()), log=auth.recent_audit(), status=store.status(),
                               ads=meta.get("ads") or {}, sheet=meta.get("sheet") or {"status": "off"})

    @app.post("/admin/users")
    @admin_required
    def admin_save_user():
        if not (g.cfg["auth_mode"] != "cloudflare" or g.cfg.get("use_user_list")):
            abort(404)
        email = auth.norm(request.form.get("email"))
        role = request.form.get("role", "viewer")
        active = request.form.get("active") == "on"
        if auth.get(email) and auth.get(email).get("role") == "admin" and (role != "admin" or not active) and auth.admins_left(email) == 0:
            flash("Keep at least one active admin.", "error")
            return redirect(url_for("admin"))
        try:
            auth.save(email, request.form.get("name"), role, [d for d in request.form.getlist("dashboards") if d in DASHBOARDS],
                      password=request.form.get("password") or None, active=active, export=request.form.get("export") == "on")
        except ValueError as e:
            flash(str(e), "error")
            return redirect(url_for("admin"))
        auth.audit(g.email, "save_user", f"{email} role={role} dashboards={','.join(request.form.getlist('dashboards'))} export={request.form.get('export') == 'on'} active={active}")
        flash(f"Saved {email}.", "ok")
        return redirect(url_for("admin"))

    @app.post("/admin/schedule")
    @admin_required
    def admin_schedule():
        try:
            minutes = int(request.form.get("sync_minutes", "60"))
        except ValueError:
            minutes = 60
        if minutes not in REFRESH_CHOICES:
            minutes = 60
        at = request.form.get("full_rebuild_at", "02:00")
        on = at != "off"
        if not on or not (len(at) == 5 and at[2] == ":" and at[:2].isdigit() and int(at[:2]) < 24):
            at = "02:00"
        save_schedule(minutes, on, at)
        auth.audit(g.email, "schedule", f"every {minutes} min; full rebuild {'at ' + at if on else 'off'}")
        flash(f"Refresh schedule saved: changes every {minutes} minutes" + (f", full rebuild daily at {at}." if on else ", no daily full rebuild."))
        return redirect(url_for("admin") + "#schedule")

    @app.post("/admin/cadence")
    @admin_required
    def admin_cadence():
        cset = cadence.load_settings()
        templates = {}
        for k, v in request.form.items():
            if k.startswith("tname_"):
                gid = k[6:]
                name = v.strip()[:80]
                cad = request.form.get("tcad_" + gid, "").strip()
                if name or cad:
                    templates[gid] = {"name": name, "cadence": cad if cad in cset["cadences"] else ""}
        cset["templates"] = templates
        cset["sequences"] = {c: request.form.getlist("seq_" + str(i)) for i, c in enumerate(cset["cadences"])}
        cadence.save_settings(cset)
        with _results_lock:
            _results.clear()
        auth.audit(g.email, "cadence_setup", f"{len(templates)} templates, {sum(len(v) for v in cset['sequences'].values())} sequences")
        flash("Activation cadence setup saved.")
        return redirect(url_for("admin") + "#cadence")

    @app.post("/admin/users/delete")
    @admin_required
    def admin_delete_user():
        if not (g.cfg["auth_mode"] != "cloudflare" or g.cfg.get("use_user_list")):
            abort(404)
        email = auth.norm(request.form.get("email"))
        if email == g.email:
            flash("You can’t remove your own account.", "error")
        elif auth.get(email) and auth.get(email).get("role") == "admin" and auth.admins_left(email) == 0:
            flash("Keep at least one active admin.", "error")
        else:
            auth.delete(email)
            auth.audit(g.email, "delete_user", email)
            flash(f"Removed {email}.", "ok")
        return redirect(url_for("admin"))

    @app.errorhandler(403)
    def forbidden(_):
        if request.path.startswith("/api/"):
            return jsonify(error="Not allowed."), 403
        return render_template("denied.html"), 403

    return app


def same_origin_or_403():
    """Refuse POSTs whose Origin (or Referer) is another site."""
    src = request.headers.get("Origin") or request.headers.get("Referer")
    if not src or urlparse(src).netloc != request.host:
        abort(403)


if __name__ == "__main__":
    c = load_config()
    create_app().run(host=c["bind"], port=int(c["port"]), debug=False)
