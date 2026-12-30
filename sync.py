"""Pulls the three datasets from HubSpot into data/cache.json and keeps them fresh.

What is kept per record: record ID, owner IDs, dates (as local days), picklist labels and two numbers.
No names, emails, phone numbers or company names are stored. Owner names come from the owners list.

A change-only sync runs every `sync_minutes` (at `sync_offset_minutes` past), a full rebuild daily at
`full_rebuild_at`. During a pull the previous data keeps being served. If no pull has succeeded for
`max_cache_age_hours`, the cache is deleted instead of served.
"""
import json
import re
import logging
import os
import threading

import requests
import time
import traceback
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import ad_spend
import admin_audit
import signup_data
import hs_health
import tpv
import cadence
import google_sheet
from hubspot_client import HubSpot, HubSpotError
from settings import DATA, hubspot_token, load_config

log = logging.getLogger("darb.sync")
CACHE = DATA / "cache.json"
PARTIAL = DATA / "partial.json"  # a full pull’s progress, so a restart continues instead of starting over
CACHE_VERSION = 1

# Each SDR's personal signup link: https://app.darbpay.com/client/signup?utm_source=<key>. Override with "sdr_signup_links" in the config.
SDR_SIGNUP_LINKS = {
    "Mohammad-AlBazi": "Mohammad Al Bazi", "Batool-BaniHamad": "Batool Bani Hamad", "AbdAlRahman-Atieh": "AbdAlRahman Atieh",
    "kamal-alolyan": "kamal alolyan", "amr-hussein": "amr hussein", "Danial-Wadi": "Danial Wadi", "Mirna-AlBattat": "Mirna Al Battat",
    "Malak-AlShatnawy": "Malak Al Shatnawy", "Nisreen-Al-daqqaq": "Nisreen Al-daqqaq",
}

SDR_PROPS = ["createdate", "hubspot_owner_assigneddate", "hubspot_owner_id", "hs_lead_status", "lead_source", "hs_time_to_first_engagement",
             "phone", "mobilephone", "email"]
BDM_PROPS = ["createdate", "hubspot_owner_assigneddate", "hubspot_owner_id", "lead_source", "contcat_owner", "dealstage", "pipeline", "client_tier", "closedate", "amount",
             "hubspot_team_id"]
MKT_PROPS = ["createdate", "hubspot_owner_assigneddate", "hubspot_owner_id", "hs_lead_status", "lead_source",
             "last_sms_campaign", "last_marketing_sms_click_date__time", "last_marketing_sms_open_date__time",
             "last_sms_sent_date", "sms_campaign_engagement", "sms_original_audience_file", "sms_delivery_status", "sms_campaign_id",
             "hs_latest_sequence_enrolled", "hs_latest_sequence_enrolled_date", "hs_sequences_enrolled_count", "hs_email_optout",
             "hs_email_optout_607797412"]
EMAIL_PROPS = ["hs_timestamp", "hs_sequence_id", "hs_email_status", "hs_email_open_count", "hs_email_click_count", "hs_email_reply_count", "hubspot_owner_id",
               "hs_email_to_email", "hs_template_id", "hs_email_subject", "hs_email_from_email"]
ONE_TO_ONE_OPTOUT = "hs_email_optout_607797412"  # "Opted out of email: One to One"
MEETING_PROPS = ["hs_createdate", "hs_meeting_start_time", "hs_meeting_outcome", "hs_meeting_source", "hubspot_owner_id", "hs_created_by_user_id",
                 "hs_created_by_scheduling_page", "hs_meeting_title"]
CSM_PROPS = ["hs_createdate", "hubspot_owner_assigneddate", "hubspot_owner_id", "csm_stage", "client_tier", "churn_reason", "monthly_tpv", "active_cards",
             "client_status", "first_transaction_date", "last_transaction_date", "capital_sar", "product_requests"]
# MCC adoption: per MCC group, five CSM fields (status, primary blocker, comment, potential monthly TPV, next follow-up date)
MCC_GROUPS = [("marketing_advertising", "Marketing & Advertising"), ("software_digital_services", "Software & Digital Services"),
              ("travel_lodging", "Travel & Lodging"), ("fuel", "Fuel"), ("government_services", "Government Services"),
              ("office_business_supplies", "Office & Business Supplies"), ("insurance_professional_services", "Insurance & Professional Services")]
MCC_FIELDS = ["adoption_status", "primary_adoption_blocker", "adoption_comment", "potential_monthly_tpv_sar", "next_follow_up_date"]
CSM_PROPS += [f"{g}_{f}" for g, _ in MCC_GROUPS for f in MCC_FIELDS]


def data_scope(cfg):
    """What the stored data was pulled for. When an update changes this, the next pull is a full one."""
    return [cfg["history_start"], cfg["teams"], cfg["csm_object"], cfg.get("dashboards_scope") or sorted(cfg["dashboards"]), "csm-activation-v3", cfg.get("marketing"),
            "mkt-unknown-v2", "mkt-sms-v4", "mkt-email-v5", "cad-v2"]


def recipient_key(address):
    """A one-way fingerprint of a recipient address, so enrollments can be counted without storing the address."""
    import hashlib
    a = (address or "").strip().lower().split(";")[0].strip()
    return hashlib.sha256(("darb-seq:" + a).encode()).hexdigest()[:16] if a else None


def now_ms():
    return int(time.time() * 1000)


def day_ms(iso_day, tz):
    return int(datetime.fromisoformat(iso_day).replace(tzinfo=tz).timestamp() * 1000)


def epoch_ms(value):
    """HubSpot date/datetime (ISO string or epoch ms) -> epoch ms, or None."""
    if not value:
        return None
    try:
        if str(value).isdigit():
            return int(value)
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except ValueError:
        return None


def local_day(value, tz):
    """HubSpot date/datetime (ISO string or epoch ms) -> 'YYYY-MM-DD' in the dashboard's time zone, or None."""
    if not value:
        return None
    try:
        if str(value).isdigit():
            dt = datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc)
        else:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                return dt.date().isoformat()
        return dt.astimezone(tz).date().isoformat()
    except (ValueError, OSError):
        return None


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def phone_kind(v):
    """"sa" for a Saudi number (+966, 00966, 05…), "other" for any other number, None for no number."""
    d = "".join(ch for ch in str(v or "") if ch.isdigit())
    if len(d) < 7:
        return None
    if d.startswith("00"):
        d = d[2:]
    if d.startswith("966") or (d.startswith("05") and len(d) == 10) or (d.startswith("5") and len(d) == 9):
        return "sa"
    return "other"


DEMO_STAGES = (("demo scheduled", "booked"), ("no show", "noshow"), ("demo delivered", "delivered"))


def demo_stage_props(stages):
    """HubSpot’s “date entered stage” property for every Demo Scheduled, No Show and Demo Delivered stage: {property: key}."""
    out = {}
    for sid, st in stages.items():
        lbl = (st.get("label") or "").strip().lower()
        for start, key in DEMO_STAGES:
            if lbl.startswith(start):
                out[f"hs_v2_date_entered_{sid}"] = key
    return out


class Store:
    def __init__(self):
        self.lock = threading.Lock()
        self.thread = None
        self.raw = None
        self.state = {"status": "idle", "message": "", "error": None}
        self.after_pull = []  # functions called with the new data after every successful pull
        self.failed_at = 0.0
        self._load()

    # ------------------------------------------------------------------ cache file
    def _load(self):
        for leftover in (CACHE.with_suffix(".tmp"), PARTIAL.with_suffix(".tmp")):  # from a save that was interrupted
            try:
                leftover.unlink(missing_ok=True)
            except OSError:
                pass
        if not CACHE.exists():
            return
        try:
            raw = json.loads(CACHE.read_text(encoding="utf-8"))
            if raw.get("version") == CACHE_VERSION:
                self.raw = raw
        except (OSError, json.JSONDecodeError):
            log.warning("Cache file unreadable; it will be rebuilt.")

    def _save_partial(self, scope, started, data, prog):
        try:
            tmp = PARTIAL.with_suffix(".tmp")
            with tmp.open("w", encoding="utf-8") as f:
                json.dump({"scope": scope, "started": started, "saved_at": now_ms(), "prog": prog, "data": data}, f, separators=(",", ":"))
            os.replace(tmp, PARTIAL)
        except OSError as e:
            tmp.unlink(missing_ok=True)
            log.warning("Couldn’t save the pull’s progress: %s", e)

    def _load_partial(self, scope):
        """The last checkpoint of an unfinished full pull for the same version, if it’s less than a day old."""
        try:
            with PARTIAL.open(encoding="utf-8") as f:
                p = json.load(f)
        except (OSError, ValueError):
            return None
        if p.get("scope") != json.loads(json.dumps(scope)) or now_ms() - p.get("saved_at", 0) > 24 * 3_600_000:
            PARTIAL.unlink(missing_ok=True)
            return None
        return p

    def _save(self):
        tmp = CACHE.with_suffix(".tmp")
        try:
            with tmp.open("w", encoding="utf-8") as f:
                json.dump(self.raw, f, separators=(",", ":"))
            os.chmod(tmp, 0o600)
            tmp.replace(CACHE)
        except OSError:
            tmp.unlink(missing_ok=True)  # never leave a half-written copy taking up space
            raise

    def wipe(self):
        with self.lock:
            self.raw = None
            CACHE.unlink(missing_ok=True)

    def synced_at(self):
        return (self.raw or {}).get("synced_at", 0)

    def busy(self):
        return bool(self.thread and self.thread.is_alive())

    def expire_stale(self, cfg):
        if self.raw and now_ms() - self.synced_at() > cfg["max_cache_age_hours"] * 3_600_000:
            log.error("No successful pull for %s hours; deleting the cache.", cfg["max_cache_age_hours"])
            self.wipe()

    def set(self, **kw):
        self.state.update(kw)

    def status(self):
        return {**self.state, "synced_at": self.synced_at(), "full_at": (self.raw or {}).get("full_at", 0), "busy": self.busy()}

    # ------------------------------------------------------------------ pulls
    def start(self, full=False):
        with self.lock:
            if self.busy():
                return False
            self.thread = threading.Thread(target=self._run, args=(full,), daemon=True)
            self.thread.start()
            return True

    def _run(self, full):
        cfg = load_config()
        tz = ZoneInfo(cfg["timezone"])
        try:
            hs = HubSpot(hubspot_token())
            scope = data_scope(cfg)
            full = full or not self.raw or self.raw.get("scope") != json.loads(json.dumps(scope))
            started = now_ms()
            self.set(status="syncing", error=None, message="Reading owners, pipelines and picklists")
            meta = self._meta(hs, cfg)

            prog = {"done": [], "after": {}}
            if full:
                since = {"sdr": day_ms(cfg["history_start"], tz)}
                since["bdm"] = since["csm"] = since["sdr"]
                dates = {"sdr": "createdate", "bdm": "createdate", "csm": "hs_createdate"}
                data = {"sdr": {}, "bdm": {}, "csm": {}, "mkt": {}, "company_tier": {}, "unknown_daily": {}, "seq_emails": {}, "meetings": {}, "deal_contacts": {}, "tpl_subject": {},
                        "wa_threads": {}, "wa_groups": {}, "sdr_acts": {}, "sdr_co": {}, "csm_contacts": {}, "bd_acts": {}, "dataset": {}, "em_co": {}, "cards": {}, "sdr_tasks": {}, "sawt": {}, "demo_qa": {}, "bd_mtg": {}, "csm_mtg": {}}
                resumed = self._load_partial(scope)
                if resumed:
                    data, prog, started = resumed["data"], resumed["prog"], resumed["started"]
                    log.info("Resuming the full pull from its last checkpoint (done: %s).", ", ".join(prog["done"]) or "nothing yet")
            else:
                cutoff = self.synced_at() - 10 * 60_000
                since = {"sdr": cutoff, "bdm": cutoff, "csm": cutoff}
                dates = {"sdr": "lastmodifieddate", "bdm": "hs_lastmodifieddate", "csm": "hs_lastmodifieddate"}
                data = {k: dict(self.raw.get(k, {})) for k in ("sdr", "bdm", "csm", "mkt", "company_tier", "unknown_daily", "seq_emails", "meetings", "deal_contacts", "tpl_subject", "wa_threads", "wa_groups", "adm", "signups", "hsh", "tpv", "sdr_acts", "sdr_co", "csm_contacts", "bd_acts", "dataset", "em_co", "cards", "sdr_tasks", "sawt", "demo_qa", "bd_mtg", "csm_mtg")}
                data["sdr_acts_v"] = self.raw.get("sdr_acts_v")
                data["bd_acts_v"] = self.raw.get("bd_acts_v")
                data["meetings_v"] = self.raw.get("meetings_v")
                data["bdm_v"] = self.raw.get("bdm_v")
                data["sdr_v"] = self.raw.get("sdr_v")
                data["sdr_co_v"] = self.raw.get("sdr_co_v")
                data["lead_co_v"] = self.raw.get("lead_co_v")
                data["csm_v"] = self.raw.get("csm_v")
                data["dataset_v"] = self.raw.get("dataset_v")
                data["sdr_tasks_v"] = self.raw.get("sdr_tasks_v")
                data["em_co_v"] = self.raw.get("em_co_v")

            team = cfg["teams"]
            want = set(cfg["dashboards"])
            changed = []

            def todo(stage):
                return not (full and stage in prog["done"])

            def finished(stage):
                if full:
                    prog["done"].append(stage)
                    prog["after"].pop(stage, None)
                    self._save_partial(scope, started, data, prog)

            def resumable(stage, every=100):
                """A page handler wrapper that checkpoints every `every` pages of a big full-pull stage."""
                count = [0]

                def wrap(handler):
                    def h(page):
                        handler(page)
                        if full and page:
                            count[0] += 1
                            prog["after"][stage] = str(page[-1]["id"])
                            if count[0] % every == 0:
                                self._save_partial(scope, started, data, prog)
                    return h
                return wrap, (prog["after"].get(stage) if full else None)

            if "sdr" in want and todo("sdr"):
                self.set(message="Pulling SDR leads")
                again = data.get("sdr_v") != 3  # phone, email and assign time are new: read every lead once more from the start date
                hs.search_each("contacts", [{"propertyName": "hubspot_team_id", "operator": "EQ", "value": team["sdr"]}], SDR_PROPS,
                               "createdate" if again else dates["sdr"], day_ms(cfg["history_start"], tz) if again else since["sdr"],
                               lambda page: changed.extend(self._sdr(page, data, meta, tz, cfg)))
                data["sdr_v"] = 3
            if "sdr" in want and data.get("lead_co_v") != 1:  # each lead now keeps its company: link every lead once
                changed = sorted(set(changed) | set(data.get("sdr") or {}))
                data["lead_co_v"] = 1
            if changed:
                self.set(message=f"Linking {len(changed):,} leads to their companies")
                links = hs.associations("contacts", "companies", changed)
                need = {cids[0] for cids in links.values() if cids} - set(data["company_tier"]) if full else {cids[0] for cids in links.values() if cids}
                for c in hs.batch_read("companies", need, ["client_tier"]):
                    data["company_tier"][str(c["id"])] = (c.get("properties") or {}).get("client_tier") or None
                for cid in changed:
                    comp = (links.get(cid) or [None])[0]
                    data["sdr"][cid]["tier"] = data["company_tier"].get(comp) if comp else None
                    data["sdr"][cid]["co"] = str(comp) if comp else None
            if "sdr" in want:
                finished("sdr")

            if "mkt" in want:
                values = sorted(meta["mkt_values"])
                mdate = "createdate" if full else "lastmodifieddate"
                if values and todo("mkt_known"):
                    self.set(message="Pulling marketing leads")
                    wrap, after = resumable("mkt_known")
                    hs.search_each("contacts", [{"propertyName": "lead_source", "operator": "IN", "values": values}], MKT_PROPS, mdate, since["sdr"],
                                   wrap(lambda page: self._mkt(page, data, meta, tz, cfg)), start_after=after)
                    finished("mkt_known")
                if todo("sequences"):
                    try:
                        wrap, after = resumable("sequences", every=int(os.environ.get("DARB_CKPT_EVERY", "50")))
                        self._sequences(hs, data, meta, tz, cfg, full, since["sdr"], wrap, after)
                        meta["email_error"] = None
                    except HubSpotError as e:  # a missing scope must not stop the rest of the pull
                        log.error("Sequence emails: %s", e)
                        meta["email_error"] = str(e)
                    finished("sequences")
                if todo("dataset"):  # each contact’s Data Set type (only contacts that have one), for the email breakdown
                    self.set(message="Reading contacts’ Data Set type")
                    first = data.get("dataset_v") != 1
                    if first:
                        data["dataset"] = {}
                    ds_opts = hs.property_options("contacts", "data_set_type")

                    def ds_page(page):
                        for c in page:
                            v = (c.get("properties") or {}).get("data_set_type")
                            if v:
                                data["dataset"][str(c["id"])] = ds_opts.get(v, v)
                            else:
                                data["dataset"].pop(str(c["id"]), None)
                    try:
                        hs.search_each("contacts", [{"propertyName": "data_set_type", "operator": "HAS_PROPERTY"}], ["data_set_type"],
                                       "createdate" if (full or first) else "lastmodifieddate", 0 if (full or first) else since["sdr"], ds_page)
                        data["dataset_v"] = 1
                    except HubSpotError as e:
                        log.error("Data Set type: %s", e)
                    finished("dataset")
                if todo("em_co"):  # companies from email marketing (company Lead source), with their own TPV fields
                    try:
                        self._em_companies(hs, data, tz, cfg, full or data.get("em_co_v") != 2, since["sdr"])  # v2: Account created, client status, KYB approved
                        data["em_co_v"] = 2
                        meta["em_co_error"] = None
                    except HubSpotError as e:
                        log.error("Email marketing companies: %s", e)
                        meta["em_co_error"] = str(e)
                    finished("em_co")
                if todo("mkt_unknown"):
                    self.set(message="Pulling contacts with no lead source")
                    wrap, after = resumable("mkt_unknown")
                    hs.search_each("contacts", [{"propertyName": "lead_source", "operator": "NOT_HAS_PROPERTY"}], MKT_PROPS, mdate, since["sdr"],
                                   wrap(lambda page: self._mkt(page, data, meta, tz, cfg)), start_after=after)
                    finished("mkt_unknown")

            if ("cad" in want or "mkt" in want) and todo("whatsapp"):
                self.set(message="Reading WhatsApp threads")
                since_iso = datetime.fromtimestamp(since["sdr"] / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                try:
                    cadence.pull_whatsapp(hs, data, tz, local_day, since_iso, cfg["history_start"],
                                          progress=lambda m: self.set(message=f"Reading WhatsApp threads: {m}"))
                    meta["wa_error"] = None
                except HubSpotError as e:  # e.g. the conversations.read scope is missing; the rest carries on
                    log.error("WhatsApp: %s", e)
                    meta["wa_error"] = str(e)
                finished("whatsapp")

            if "sdr" in want and todo("sdr_co"):  # SDR companies: first demo delivered, KYB approved, inbound/outbound
                try:
                    self._sdr_companies(hs, data, meta, tz, cfg, full or data.get("sdr_co_v") != 7, since["sdr"])  # v3 Company type, v4 First Deal Created Date, v5 Deal Stage + Lead source
                    data["sdr_co_v"] = 7  # v7: with the history of SDR Total Activities; v6: the company's SDR Total Activities / SDR Last Activity Date
                    meta["sdr_co_error"] = None
                except HubSpotError as e:
                    log.error("SDR companies: %s", e)
                    meta["sdr_co_error"] = str(e)
                finished("sdr_co")
            if "sdr" in want and todo("sdr_links"):  # sign-ups through an SDR's own signup link (utm_source = the SDR)
                data["sdr_links"] = dict(self.raw.get("sdr_links") or {})
                try:
                    data["sdr_links"] = self._sdr_links(hs, tz, cfg)
                    meta["sdr_links_error"] = None
                except HubSpotError as e:
                    log.error("SDR signup links: %s", e)
                    meta["sdr_links_error"] = str(e)
                finished("sdr_links")
            if "sdr" in want and todo("sdr_tasks"):  # tasks assigned to SDRs
                try:
                    first = data.get("sdr_tasks_v") != 3 or not data.get("sdr_tasks")
                    if first:
                        data["sdr_tasks"] = {}
                    self._sdr_tasks(hs, data, meta, tz, cfg, full or first, day_ms(cfg["history_start"], tz) if first else since["sdr"])
                    data["sdr_tasks_v"] = 3
                    meta["sdr_task_error"] = None
                except HubSpotError as e:
                    log.error("SDR tasks: %s", e)
                    meta["sdr_task_error"] = str(e)
                finished("sdr_tasks")
            if "sdr" in want and todo("sdr_acts"):  # calls, emails, notes and WhatsApp logged by the SDR team, per contact
                try:
                    if data.get("sdr_acts_v") != 5:  # v3 SMS, v4 exact time, v5 deactivated SDRs' activity: read again from the start date
                        data["sdr_acts"] = {}
                    first = not data.get("sdr_acts")  # never read yet: read every activity since the start date, even in a changes-only pull
                    self._sdr_acts(hs, data, meta, tz, cfg, full or first, day_ms(cfg["history_start"], tz) if first else since["sdr"])
                    data["sdr_acts_v"] = 5
                    meta["sdr_act_error"] = None
                except HubSpotError as e:  # a missing scope must not stop the rest of the pull
                    log.error("SDR activities: %s", e)
                    meta["sdr_act_error"] = str(e)
                finished("sdr_acts")
            if ("sdr" in want or "bdm" in want) and ("mkt" not in want or data.get("meetings_v") != 4):  # SDR and BD meetings (Marketing usually pulls them)
                try:
                    self._meetings(hs, data, meta, tz, cfg, full, since["sdr"])
                except HubSpotError as e:
                    log.error("Meetings: %s", e)
            if "sdr" in want and "mkt" not in want and data["bdm"]:  # the SDR overview needs each lead's deals
                need = [d for d in data["bdm"] if full or d not in data["deal_contacts"]]
                try:
                    for did, cids in hs.associations("deals", "contacts", need).items():
                        data["deal_contacts"][did] = cids[:5]
                except HubSpotError as e:
                    log.error("Deal contacts: %s", e)

            if "sgn" in want:  # the signup sheet: a published tab, read in full at every pull
                self.set(message="Reading the signup sheet")
                old = data.get("signups") or {}
                if signup_data.configured():
                    try:
                        data["signups"] = {**signup_data.read(), "read_at": now_ms(), "error": None}
                        try:  # is each signup really in HubSpot? (deleted and merged records show up here)
                            self.set(message="Checking signups against HubSpot")
                            data["signups"]["hs_check"] = signup_data.check_in_hubspot(hs, data["signups"]["rows"])
                            data["signups"]["checked_at"] = now_ms()
                        except HubSpotError as e:
                            log.error("Signup check in HubSpot: %s", e)
                            data["signups"]["hs_check"] = old.get("hs_check") or {}
                            data["signups"]["check_error"] = str(e)
                    except (signup_data.SheetError, requests.RequestException) as e:
                        log.error("Signup sheet: %s", e)
                        data["signups"] = {**old, "error": str(e)}
                else:
                    data["signups"] = {**old, "error": None, "unset": True}

            if "hsh" in want:  # HubSpot health: the synced contacts with their links, read in full every pull
                old = data.get("hsh") or {}
                try:
                    say = lambda m: self.set(message=m)
                    allr = hs_health.pull_all(hs, cfg, old, full, (since.get("sdr") if not full else 0), day_ms(cfg["history_start"], tz), say)
                    data["hsh"] = {**allr, "contacts": hs_health.pull_synced(hs, say), "read_at": now_ms(), "error": None}
                except HubSpotError as e:
                    log.error("HubSpot health: %s", e)
                    data["hsh"] = {**old, "error": str(e)}

            if "adm" in want or "hsh" in want:  # small and quick, so it’s read in full at every pull; each part fails on its own
                admin_audit.pull_admin(hs, data, now_ms(), progress=lambda m: self.set(message=m))

            if "bdm" in want and todo("bdm"):
                self.set(message="Pulling BDM deals")
                entered = demo_stage_props(meta["stages"])
                again = data.get("bdm_v") != 3  # v3: every deal in every pipeline (not only the BD team's), with its team: read all once more
                hs.search_each("deals", [], BDM_PROPS + sorted(entered),
                               "createdate" if again else dates["bdm"], day_ms(cfg["history_start"], tz) if again else since["bdm"],
                               lambda page: self._bdm(page, data, meta, tz, cfg, entered))
                data["bdm_v"] = 3
                finished("bdm")
            if "bdm" in want and todo("bd_acts"):  # calls, emails, notes, WhatsApp and SMS logged by the BD team
                try:
                    if data.get("bd_acts_v") != 1:
                        data["bd_acts"] = {}
                    first = not data.get("bd_acts")
                    self._sdr_acts(hs, data, meta, tz, cfg, full or first, day_ms(cfg["history_start"], tz) if first else since["bdm"], team_key="bdm", store="bd_acts")
                    data["bd_acts_v"] = 1
                    meta["bd_act_error"] = None
                except HubSpotError as e:
                    log.error("BD activities: %s", e)
                    meta["bd_act_error"] = str(e)
                finished("bd_acts")

            if "csm" in want and todo("csm"):
                self.set(message="Pulling CSM accounts")
                again = data.get("csm_v") != 3  # MCC adoption fields are new: read every CSM record once more
                hs.search_each(cfg["csm_object"], [{"propertyName": "hubspot_team_id", "operator": "EQ", "value": team["csm"]}], CSM_PROPS,
                               "hs_createdate" if again else dates["csm"], day_ms(cfg["history_start"], tz) if again else since["csm"],
                               lambda page: self._csm(page, data, meta, tz, cfg))
                data["csm_v"] = 3
                try:  # each CSM record’s contacts (for the kick-off email breakdown); only records not linked yet, or all on a full pull
                    links = data.setdefault("csm_contacts", {})
                    need = [i for i in data["csm"] if full or i not in links]
                    if need:
                        self.set(message="Linking CSM accounts to contacts")
                        got = hs.associations(cfg["csm_object"], "contacts", need)
                        for i in need:
                            links[i] = (got.get(i) or [])[:10]
                except HubSpotError as e:
                    log.error("CSM contacts: %s", e)
                finished("csm")

            if "csm" in want and todo("cards"):  # every card and its policy, from the Cards object
                try:
                    data["cards"] = self._cards(hs, cfg)
                    meta["cards_error"] = None
                except HubSpotError as e:
                    log.error("Cards: %s", e)
                    data["cards"] = (self.raw or {}).get("cards") or {}
                    meta["cards_error"] = str(e)
                finished("cards")

            if "ai" in want and todo("sawt"):  # leads from SAWT (AI calling), read whole every pull
                try:
                    data["sawt"] = self._sawt(hs, meta, tz)
                    meta["sawt_error"] = None
                except HubSpotError as e:
                    log.error("SAWT leads: %s", e)
                    data["sawt"] = (self.raw or {}).get("sawt") or {}
                    meta["sawt_error"] = str(e)
                finished("sawt")

            if ("bdm" in want or "csm" in want) and todo("demo_qa"):  # Demo QA scores on BD meetings, and every BD meeting with its transcript flag
                try:
                    data["demo_qa"], data["bd_mtg"], data["csm_mtg"] = self._demo_qa(hs, meta, tz, cfg)
                    meta["demo_qa_error"] = None
                except HubSpotError as e:
                    log.error("Demo QA: %s", e)
                    data["demo_qa"] = (self.raw or {}).get("demo_qa") or {}
                    data["bd_mtg"] = (self.raw or {}).get("bd_mtg") or {}
                    data["csm_mtg"] = (self.raw or {}).get("csm_mtg") or {}
                    meta["demo_qa_error"] = str(e)
                finished("demo_qa")

            if "csm" in want and todo("tpv"):  # TPV of the CSM accounts, from their companies
                old_tpv = (self.raw or {}).get("tpv") or data.get("tpv") or {}
                try:
                    data["tpv"] = tpv.pull(hs, cfg["csm_object"], list(data["csm"]), old_tpv, full, tz, cfg["week_starts_on"], lambda m: self.set(message=m))
                except HubSpotError as e:
                    log.error("TPV: %s", e)
                    data["tpv"] = {**old_tpv, "error": str(e)}
                finished("tpv")

            if "mkt" in want and data["bdm"]:
                self.set(message="Linking deals to contacts")
                need = [d for d in data["bdm"] if full or d not in data["deal_contacts"]]
                try:
                    for did, cids in hs.associations("deals", "contacts", need).items():
                        data["deal_contacts"][did] = cids[:5]
                except HubSpotError as e:
                    log.error("Deal contacts: %s", e)

            spend, sheet, ads, ad_days = self._spend(full, cfg, tz, meta)
            meta["sheet"], meta["ads"] = sheet, ads
            with self.lock:
                self.raw = {"version": CACHE_VERSION, "synced_at": started, "full_at": started if full else self.raw.get("full_at", 0),
                            "scope": scope, "meta": meta, **data, "spend": spend, "ad_spend": ad_days}
                self._save()
            if full:
                PARTIAL.unlink(missing_ok=True)
            self.set(status="ready", message="")
            for fn in self.after_pull:
                try:
                    fn(self.raw)
                except Exception as e:  # pre-building views must never break a pull
                    log.warning("After-pull task failed: %s", type(e).__name__)
            log.info("%s pull done: %s SDR leads, %s deals, %s CSM accounts", "Full" if full else "Change-only",
                     len(data["sdr"]), len(data["bdm"]), len(data["csm"]))
        except HubSpotError as e:
            log.error("Pull failed: %s", e)
            self.failed_at = time.time()
            self.set(status="error", error=str(e), message="")
        except Exception as e:  # keep serving the previous data and show the problem
            log.error("Pull failed: %s\n%s", type(e).__name__, traceback.format_exc(limit=3))
            self.failed_at = time.time()
            why = str(e) if isinstance(e, OSError) else ""
            if isinstance(e, OSError) and getattr(e, "errno", None) == 28:
                why = "the data volume is full (no space left on /data). Make the volume bigger in Railway, then pull again"
            self.set(status="error", error=f"{type(e).__name__}: {why or 'the pull stopped; see the server log.'}", message="")

    def _spend(self, full, cfg, tz, meta):
        """Spend rows for cost per lead: daily spend from the ad platforms' APIs, plus the Google Sheet for every channel
        no API covers. Neither source can stop the HubSpot pull; on a failure the last good figures are kept."""
        prev = self.raw or {}
        # 1) ad platform APIs: all history on a full pull, the last 30 days otherwise (platforms revise recent days)
        ad_days = {k: dict(v) for k, v in prev.get("ad_spend", {}).items()}
        ads = {}
        if ad_spend.enabled():
            self.set(message="Reading spend from the ad platforms")
            today = datetime.now(tz).date()
            start = datetime.fromisoformat(cfg["history_start"]).date() if full or not ad_days else today - timedelta(days=30)
            fresh, ads = ad_spend.pull(start, today)
            for chan, days in fresh.items():
                kept = {d: v for d, v in ad_days.get(chan, {}).items() if d < start.isoformat()}
                ad_days[chan] = {**kept, **days}
            live = {s["channel"] for s in ads.values()}
            ad_days = {c: v for c, v in ad_days.items() if c in live}
        else:
            ad_days = {}
        # 2) Google Sheet
        sheet_rows = [r for r in prev.get("spend", []) if r.get("via") != "api"]
        sheet = {"status": "off"}
        if google_sheet.configured():
            self.set(message="Reading marketing spend from Google Sheets")
            try:
                sheet_rows, skipped = google_sheet.read_spend()
                sheet = {"status": "ok", "rows": len(sheet_rows), "skipped": skipped, "read_at": now_ms()}
            except google_sheet.SheetError as e:
                log.error("Google Sheet: %s", e)
                sheet = {"status": "error", "error": str(e), "read_at": now_ms()}
            except Exception as e:
                log.error("Google Sheet: %s", type(e).__name__)
                sheet = {"status": "error", "error": "Couldn’t reach Google Sheets; see the server log.", "read_at": now_ms()}
        else:
            sheet_rows = []
        # 3) an API-connected channel ignores its sheet rows, so nothing is counted twice
        alias = meta.get("source_alias", {})
        canon = lambda c: alias.get(c.strip().lower(), c.strip())
        api_chans = {canon(c) for c in ad_days}
        rows = [{**r, "via": "sheet"} for r in sheet_rows if canon(r["channel"]) not in api_chans]
        rows += [{"from": d, "to": d, "channel": c, "spend": v, "via": "api"} for c, days in ad_days.items() for d, v in days.items()]
        return rows, sheet, ads, ad_days

    # ------------------------------------------------------------------ shaping
    def _meta(self, hs, cfg):
        owners = hs.owners()
        stages, pipes = hs.pipelines("deals") if "bdm" in cfg["dashboards"] else ({}, {})
        won, lost = set(cfg.get("won_stage_ids") or []), set(cfg.get("lost_stage_ids") or [])
        for sid, s in stages.items():
            if sid in won:
                s.update(closed=True, won=True)
            elif sid in lost:
                s.update(closed=True, won=False)
        csm_type, csm_name = hs.custom_schema(cfg["csm_object"]) if "csm" in cfg["dashboards"] else ("", "")
        need_contacts = "sdr" in cfg["dashboards"] or "mkt" in cfg["dashboards"]
        c_status = hs.property_options("contacts", "hs_lead_status") if need_contacts else {}
        c_source = hs.property_options("contacts", "lead_source") if need_contacts else {}
        mkt_values, mkt_kind = [], {}
        lists = cfg.get("marketing") or {}
        for kind in ("inbound", "outbound"):
            for name in lists.get(kind, []):
                n = name.strip().lower()
                for value, label in c_source.items():
                    if label not in mkt_kind and n in (value.lower(), label.lower(), f"{label} ({value})".lower()):
                        mkt_values.append(value)
                        mkt_kind[label] = kind
        for kind in ("inbound", "outbound"):  # "*": every lead source not already placed
            if "*" in lists.get(kind, []):
                for value, label in c_source.items():
                    if label not in mkt_kind:
                        mkt_values.append(value)
                        mkt_kind[label] = kind
        seq_names = hs.sequence_names([o.get("user") for o in owners.values()]) if "mkt" in cfg["dashboards"] else {}
        return {
            "seq_names": seq_names,
            "portal": hs.portal_id() or str(cfg.get("portal_id") or ""),
            "csm_type": csm_type or cfg.get("csm_type_id", ""),
            "csm_name_prop": csm_name or "company_name",
            "owners": {k: v["name"] for k, v in owners.items()},
            "owner_teams": {k: v.get("teams") or [] for k, v in owners.items()},
            "team_ids": {k: str(v) for k, v in (cfg.get("teams") or {}).items()},
            "signup_links": {k.lower(): v for k, v in (cfg.get("sdr_signup_links") or SDR_SIGNUP_LINKS).items()},
            "owner_users": {v["user"]: k for k, v in owners.items() if v.get("user")},
            "owner_domains": {k: v["email"].rsplit("@", 1)[-1] for k, v in owners.items() if "@" in (v.get("email") or "")},
            "csm_teams": sorted({str(cfg["teams"].get("csm") or ""), *[str(t) for t in cfg.get("csm_admin_teams", ["94826426"])]} - {""}),
            "stages": stages,
            "pipelines": pipes,
            "contact_status": c_status,
            "contact_source": c_source,
            "mkt_values": mkt_values,
            "mkt_kind": mkt_kind,
            "sms_campaign": hs.property_options("contacts", "last_sms_campaign") if "mkt" in cfg["dashboards"] else {},
            "sms_engagement": hs.property_options("contacts", "sms_campaign_engagement") if "mkt" in cfg["dashboards"] else {},
            "sms_file": hs.property_options("contacts", "sms_original_audience_file") if "mkt" in cfg["dashboards"] else {},
            "sms_delivery": hs.property_options("contacts", "sms_delivery_status") if "mkt" in cfg["dashboards"] else {},
            "sms_cid": hs.property_options("contacts", "sms_campaign_id") if "mkt" in cfg["dashboards"] else {},
            "source_alias": {a.lower(): label for value, label in c_source.items() for a in (value, label, f"{label} ({value})")},
            "deal_source": hs.property_options("deals", "lead_source") if "bdm" in cfg["dashboards"] or "mkt" in cfg["dashboards"] else {},
            "csm_stage": hs.property_options(cfg["csm_object"], "csm_stage") if "csm" in cfg["dashboards"] else {},
            "csm_churn": hs.property_options(cfg["csm_object"], "churn_reason") if "csm" in cfg["dashboards"] else {},
        }

    @staticmethod
    def _multi(options, value):
        """A multi-select value (“a;b;c”) -> list of labels."""
        if not value:
            return []
        return [options.get(v.strip(), v.strip()) for v in str(value).split(";") if v.strip()]

    @staticmethod
    def _label(options, value):
        if value in (None, ""):
            return None
        return options.get(value, value)

    def _sdr(self, got, data, meta, tz, cfg):
        changed = []
        for c in got:
            p = c.get("properties") or {}
            cid = str(c["id"])
            created = local_day(p.get("createdate"), tz)
            if not created or created < cfg["history_start"]:
                continue
            data["sdr"][cid] = {
                "created": created,
                "assigned": local_day(p.get("hubspot_owner_assigneddate"), tz),
                "owner": p.get("hubspot_owner_id") or None,
                "status": self._label(meta["contact_status"], p.get("hs_lead_status")),
                "source": self._label(meta["contact_source"], p.get("lead_source")),
                "resp_ms": int(num(p.get("hs_time_to_first_engagement"))) or None,
                "tier": data["sdr"].get(cid, {}).get("tier"),
                "co": data["sdr"].get(cid, {}).get("co"),
                "assigned_ms": epoch_ms(p.get("hubspot_owner_assigneddate")) or epoch_ms(p.get("createdate")),
                "ph": phone_kind(p.get("mobilephone") or p.get("phone")),
                "em": bool((p.get("email") or "").strip()),
            }
            changed.append(cid)
        return changed

    def _sequences(self, hs, data, meta, tz, cfg, full, since_ms, wrap=None, after=None):
        """Sequence emails (outgoing, with a sequence ID) and meetings, compact, with their contacts."""
        self.set(message="Pulling sequence emails")
        date = "hs_timestamp" if full else "hs_lastmodifieddate"
        seen = [0]

        def handle(page):
            fresh = {}
            for e in page:
                p = e.get("properties") or {}
                day = local_day(p.get("hs_timestamp"), tz)
                if not day or day < cfg["history_start"]:
                    continue
                old = data["seq_emails"].get(str(e["id"]))
                fresh[str(e["id"])] = [day, str(p.get("hs_sequence_id") or ""), (p.get("hs_email_status") or "").upper(), int(num(p.get("hs_email_open_count"))),
                                       int(num(p.get("hs_email_click_count"))), int(num(p.get("hs_email_reply_count"))), old[6] if old else None, p.get("hubspot_owner_id") or None,
                                       recipient_key(p.get("hs_email_to_email")), str(p.get("hs_template_id") or ""),
                                       ((p.get("hs_email_from_email") or "").strip().lower().rsplit("@", 1)[-1] or None) if "@" in (p.get("hs_email_from_email") or "") else None]
                tid = str(p.get("hs_template_id") or "")
                if tid and tid not in data["tpl_subject"] and p.get("hs_email_subject"):
                    data["tpl_subject"][tid] = str(p["hs_email_subject"])[:120]  # the template’s subject line, kept once per template
            need = [i for i, v in fresh.items() if not v[6]]
            if need:
                for eid, cids in hs.associations("emails", "contacts", need).items():
                    if eid in fresh and cids:
                        fresh[eid][6] = cids[0]
            data["seq_emails"].update(fresh)
            seen[0] += len(page)
            if seen[0] % 10_000 < 200:
                self.set(message=f"Pulling sequence emails: {seen[0]:,} so far")

        hs.search_each("emails", [{"propertyName": "hs_sequence_id", "operator": "HAS_PROPERTY"},
                                  {"propertyName": "hs_email_direction", "operator": "EQ", "value": "EMAIL"}], EMAIL_PROPS, date, since_ms,
                       wrap(handle) if wrap else handle, start_after=after)
        self._meetings(hs, data, meta, tz, cfg, full, since_ms)

    def _meetings(self, hs, data, meta, tz, cfg, full, since_ms):
        """Meetings, compact: [booked day, start day, outcome, contacts, source, owner, created by (owner id), meeting link id, title, booked ms].
        The first pull after the owner fields were added reads every meeting again from the start date."""
        first = data.get("meetings_v") != 4
        if first:
            full, since_ms = True, day_ms(cfg["history_start"], tz)
        users = meta.get("owner_users") or {}
        self.set(message="Pulling meetings")

        def mhandle(page):
            mfresh = {}
            for m in page:
                p = m.get("properties") or {}
                created = local_day(p.get("hs_createdate"), tz)
                if not created or created < cfg["history_start"]:
                    continue
                mfresh[str(m["id"])] = [created, local_day(p.get("hs_meeting_start_time"), tz), (p.get("hs_meeting_outcome") or "").upper() or None, [],
                                        (p.get("hs_meeting_source") or "").upper() or None, p.get("hubspot_owner_id") or None,
                                        users.get(str(p.get("hs_created_by_user_id") or "")) or None,
                                        str(p.get("hs_created_by_scheduling_page") or "") or None, (p.get("hs_meeting_title") or "")[:80] or None,
                                        epoch_ms(p.get("hs_createdate"))]
            if mfresh:
                for mid, cids in hs.associations("meetings", "contacts", list(mfresh)).items():
                    if mid in mfresh:
                        mfresh[mid][3] = cids[:5]
                data["meetings"].update(mfresh)

        hs.search_each("meetings", [], MEETING_PROPS, "hs_createdate" if full else "hs_lastmodifieddate", since_ms, mhandle)
        data["meetings_v"] = 4
        try:  # which link is round robin; a deleted link is missing here
            meta["meeting_links"] = hs.meeting_links()
            meta["meeting_links_error"] = None
        except HubSpotError as e:
            log.error("Meeting links: %s", e)
            meta["meeting_links_error"] = str(e)

    # Cards object: our short key -> the field's label in HubSpot (the internal names are looked up by label at every pull)
    CARD_FIELDS = {"label": "card", "last4": "last 4", "holder": "cardholder", "name": "card name", "client": "client id", "type": "card type",
                   "form": "form factor", "status": "status", "frozen": "card frozen", "atm": "atm withdrawals", "foreign": "foreign transactions",
                   "online": "online transactions", "pos": "point of sale transactions", "limit": "spending limit", "period": "limit period",
                   "used": "limit used", "used_pct": "limit used %", "ptx": "per-transaction limit", "cats": "allowed categories", "wallet": "wallet",
                   "created": "card created", "card_id": "card id"}

    def _cards(self, hs, cfg):
        """Every card on the Cards object, read whole at each pull: {card record id: {short key: value (picklists as labels)}}."""
        obj = str(cfg.get("cards_object") or "2-75283519")
        self.set(message="Reading the Cards object")
        props = hs.call("GET", f"/crm/v3/properties/{obj}").get("results") or []
        by_label = {}
        for p in props:
            by_label.setdefault((p.get("label") or "").strip().lower(), p)
        names = {k: by_label[v]["name"] for k, v in self.CARD_FIELDS.items() if v in by_label}
        opts = {k: {o.get("value"): o.get("label") for o in (by_label[self.CARD_FIELDS[k]].get("options") or [])} for k in names}
        nums = {k for k in names if by_label[self.CARD_FIELDS[k]].get("type") == "number"}
        out = {}

        def handle(page):
            for r in page:
                p = r.get("properties") or {}
                c = {}
                for k, n in names.items():
                    v = p.get(n)
                    if v in (None, ""):
                        continue
                    if k in nums:
                        v = num(v)
                    elif k == "created":
                        v = str(v)[:10]
                    else:
                        v = opts[k].get(v, v) if opts.get(k) else str(v)[:120]
                    c[k] = v
                out[str(r["id"])] = c
            if len(out) % 2000 < 200:
                self.set(message=f"Reading the Cards object: {len(out):,} cards")
        hs.search_each(obj, [], sorted(set(names.values())), "hs_createdate", 0, handle)
        return out

    EM_CO_SOURCES = ["Email marketing", "Hub Marketing"]
    EM_CO_PROPS = ["name", "lead_source", "hubspot_owner_id", "client_tier", "darb_first_transaction_date", "createdate",
                   "all_time_tpv", "all_time_transactions", "this_month_tpv", "this_month_transactions", "last_30_days_tpv",
                   "this_week_tpv", "this_week_transactions", "last_week_tpv", "last_week_transactions",
                   "account_created", "client_status", "kyb_approved"]

    def _em_companies(self, hs, data, tz, cfg, full, since_ms):
        """Companies whose Lead source is Email marketing or Hub Marketing: data["em_co"][id] = {name, src, owner (company owner),
        tier, ftx (First Transaction Date), tpv fields, csm (the linked CSM record)}."""
        self.set(message="Pulling email marketing companies")
        cos = {} if full else dict(data.get("em_co") or {})
        changed = []
        n = lambda v: num(v) if v not in (None, "") else None

        def handle(page):
            for c in page:
                p = c.get("properties") or {}
                cid = str(c["id"])
                if p.get("lead_source") not in self.EM_CO_SOURCES:
                    cos.pop(cid, None)
                    continue
                cos[cid] = {"name": p.get("name"), "src": p.get("lead_source"), "owner": p.get("hubspot_owner_id") or None, "tier": p.get("client_tier") or None,
                            "ftx": local_day(p.get("darb_first_transaction_date"), tz), "created": local_day(p.get("createdate"), tz),
                            "all": n(p.get("all_time_tpv")), "all_tx": n(p.get("all_time_transactions")), "mon": n(p.get("this_month_tpv")),
                            "mon_tx": n(p.get("this_month_transactions")), "d30": n(p.get("last_30_days_tpv")),
                            "wk": n(p.get("this_week_tpv")), "wk_tx": n(p.get("this_week_transactions")),
                            "lwk": n(p.get("last_week_tpv")), "lwk_tx": n(p.get("last_week_transactions")),
                            "acct": local_day(p.get("account_created"), tz), "status": (p.get("client_status") or "").strip() or None,
                            "kyb": local_day(p.get("kyb_approved"), tz),
                            "csm": (cos.get(cid) or {}).get("csm")}
                changed.append(cid)
        # every company with one of the sources on a full read, the changed ones otherwise (a source taken away drops out at the daily full pull)
        hs.search_each("companies", [{"propertyName": "lead_source", "operator": "IN", "values": self.EM_CO_SOURCES}],
                       self.EM_CO_PROPS, "hs_lastmodifieddate", 0 if full else since_ms, handle)
        if changed and cfg.get("csm_object"):
            try:  # each company’s CSM record, for the CSM name
                links = hs.associations("companies", cfg["csm_object"], changed)
                for cid in changed:
                    cos[cid]["csm"] = (links.get(cid) or [None])[0]
            except HubSpotError as e:
                log.error("Email marketing companies → CSM: %s", e)
        data["em_co"] = cos

    def _sdr_links(self, hs, tz, cfg):
        """Contacts who signed up through an SDR's personal signup link (…/client/signup?utm_source=<SDR>), read from
        Signup First URL / Signup Last URL, with their first company's name, KYB approved and first demo dates:
        {contact id: {slug, created, co, co_name, kyb, ds, dd}}. Small, so read whole on every pull."""
        links = {k.lower(): v for k, v in (cfg.get("sdr_signup_links") or SDR_SIGNUP_LINKS).items()}
        got = {}
        props = ["createdate", "signup_first_url", "signup_last_url"]
        for slug in links:
            for prop in ("signup_first_url", "signup_last_url"):
                def handle(page):
                    for c in page:
                        p = c.get("properties") or {}
                        found = None
                        for u in (p.get("signup_first_url"), p.get("signup_last_url")):  # the first URL wins
                            m = re.search(r"[?&]utm_source=([^&#]+)", u or "")
                            if m and m.group(1).strip().lower() in links:
                                found = m.group(1).strip().lower()
                                break
                        if found:
                            got[str(c["id"])] = {"slug": found, "created": local_day(p.get("createdate"), tz)}
                hs.search_each("contacts", [{"propertyName": prop, "operator": "CONTAINS_TOKEN", "value": f"*{slug}*"}], props, "createdate", 0, handle)
        if got:
            co = hs.associations("contacts", "companies", list(got))
            cids = sorted({v[0] for v in co.values() if v})
            info = {}
            for c in hs.batch_read("companies", cids, ["name", "kyb_approved", "first_demo_schedule", "first_demo_delivered"]):
                p = c.get("properties") or {}
                info[str(c["id"])] = {"co_name": p.get("name"), "kyb": local_day(p.get("kyb_approved"), tz),
                                      "ds": local_day(p.get("first_demo_schedule"), tz), "dd": local_day(p.get("first_demo_delivered"), tz)}
            # every deal on those companies and on the contacts themselves, with its create day (to tell if it came after the sign-up)
            cdeals = hs.associations("companies", "deals", cids) if cids else {}
            kdeals = hs.associations("contacts", "deals", list(got))
            dids = sorted({d for ds in list(cdeals.values()) + list(kdeals.values()) for d in ds})
            dday = {}
            for d in hs.batch_read("deals", dids, ["createdate"]):
                dday[str(d["id"])] = local_day((d.get("properties") or {}).get("createdate"), tz)
            for k, v in got.items():
                comp = (co.get(k) or [None])[0]
                v["co"] = str(comp) if comp else None
                v.update(info.get(str(comp), {}) if comp else {})
                ds = set(kdeals.get(k) or []) | set(cdeals.get(comp) or [] if comp else [])
                v["deals"] = sorted([[str(d), dday.get(str(d))] for d in ds if dday.get(str(d))], key=lambda x: x[1])
        return got

    def _sdr_companies(self, hs, data, meta, tz, cfg, full, since_ms):
        """Companies whose HubSpot team is the SDR team (as in the HubSpot “SDR - Companies …” reports):
        data["sdr_co"][id] = {name, owner, ds / dns (First Demo schedule / no show day), dd (First Demo Delivered day), kyb (KYB Approved day), io (Lead Source Type),
        pdd (first day an associated deal entered Demo Delivered (Partners))}."""
        cos = {} if full else dict(data.get("sdr_co") or {})
        team = str(cfg["teams"].get("sdr") or "")
        if not team:
            return
        partner_dd = [sid for sid, st in (meta.get("stages") or {}).items()
                      if (st.get("label") or "").strip().lower().startswith("demo delivered") and "partner" in (st.get("pipeline") or "").lower()]
        partner_dd = partner_dd or ["1445446832"]
        props = ["name", "hubspot_owner_id", "first_demo_schedule", "first_demo_no_show", "first_demo_delivered", "kyb_approved", "lead_source_type", "hubspot_team_id",
                 "first_deal_created_date", "deal_stage", "lead_source", "sdr_total_activities", "sdr_last_activity_date"]
        changed = []
        self.set(message="Pulling SDR companies")

        def handle(page):
            for c in page:
                p = c.get("properties") or {}
                cid = str(c["id"])
                if str(p.get("hubspot_team_id") or "") != team:
                    cos.pop(cid, None)
                    continue
                cos[cid] = {"name": p.get("name"), "owner": p.get("hubspot_owner_id") or None, "ds": local_day(p.get("first_demo_schedule"), tz),
                            "dns": local_day(p.get("first_demo_no_show"), tz), "dd": local_day(p.get("first_demo_delivered"), tz),
                            "kyb": local_day(p.get("kyb_approved"), tz), "io": p.get("lead_source_type") or None, "pdd": (cos.get(cid) or {}).get("pdd"),
                            "fdc": local_day(p.get("first_deal_created_date"), tz),
                            "dstage": p.get("deal_stage") or None, "src": p.get("lead_source") or None,
                            # the company's own SDR activity fields: all-time count, the latest one, and (below) the count when the first deal was created
                            "sacts": int(num(p.get("sdr_total_activities"))), "slast": local_day(p.get("sdr_last_activity_date"), tz),
                            "slast_ms": epoch_ms(p.get("sdr_last_activity_date")), "fdc_ms": epoch_ms(p.get("first_deal_created_date"))}
                cos[cid]["sacts_pre"] = self._acts_pre(cos[cid], None)
                changed.append(cid)
        hs.search_each("companies", [{"propertyName": "hubspot_team_id", "operator": "EQ", "value": team}], props,
                       "hs_lastmodifieddate", 0 if full else since_ms, handle)
        # the history of SDR Total Activities ([[day, count]]), so a report can tell the count on any day (before the deal, the demo, KYB approval)
        need = [c for c in changed if cos[c]["sacts"]]
        for i in range(0, len(need), 50):
            self.set(message=f"Reading SDR activity history: {i:,} of {len(need):,} companies")
            try:
                j = hs.call("POST", "/crm/v3/objects/companies/batch/read",
                            body={"inputs": [{"id": x} for x in need[i:i + 50]], "properties": [], "propertiesWithHistory": ["sdr_total_activities"]})
            except HubSpotError as e:
                log.error("SDR activity history: %s", e)
                break
            for r in j.get("results", []):
                cid = str(r["id"])
                if cid in cos:
                    hist = (r.get("propertiesWithHistory") or {}).get("sdr_total_activities") or []
                    cos[cid]["sacts_pre"] = self._acts_pre(cos[cid], hist)
                    days = {}
                    for h in sorted(hist, key=lambda h: epoch_ms(h.get("timestamp")) or 0):  # oldest first: the day's last value wins
                        d = local_day(h.get("timestamp"), tz)
                        if d:
                            days[d] = int(num(h.get("value")))
                    cos[cid]["sh"] = sorted([d, v] for d, v in days.items())
        if changed:  # the OR in the report: an associated deal entered Demo Delivered (Partners)
            links = hs.associations("companies", "deals", changed)
            deal_ids = sorted({d for ds in links.values() for d in ds})
            entered = {}
            for d in hs.batch_read("deals", deal_ids, [f"hs_v2_date_entered_{sid}" for sid in partner_dd]):
                p = d.get("properties") or {}
                days = [local_day(p.get(f"hs_v2_date_entered_{sid}"), tz) for sid in partner_dd]
                days = [x for x in days if x]
                if days:
                    entered[str(d["id"])] = min(days)
            for cid in changed:
                days = [entered[d] for d in links.get(cid, []) if d in entered]
                cos[cid]["pdd"] = min(days) if days else None
        data["sdr_co"] = cos

    @staticmethod
    def _acts_pre(c, hist):
        """The company's SDR Total Activities when its first deal was created. Without a deal, or when the latest SDR activity came
        before the deal, that's the count now. Otherwise it's read from the field's history (None: not known)."""
        if not c.get("fdc_ms") or not c.get("slast_ms") or c["slast_ms"] <= c["fdc_ms"]:
            return c.get("sacts") or 0
        if hist is None:
            return None
        before = [h for h in hist if (epoch_ms(h.get("timestamp")) or 0) <= c["fdc_ms"]]
        if before:
            return int(num(max(before, key=lambda h: epoch_ms(h.get("timestamp")) or 0).get("value")))
        oldest = min(hist, key=lambda h: epoch_ms(h.get("timestamp")) or 0) if hist else None
        return 0 if not oldest or int(num(oldest.get("value"))) <= 1 else None  # the history starts after the deal: 0 only if it starts at the first activity

    ACT_OBJECTS = (("calls", "c"), ("emails", "e"), ("notes", "n"), ("communications", "w"))

    def _sdr_tasks(self, hs, data, meta, tz, cfg, full, since_ms):
        """Tasks owned by SDRs: data["sdr_tasks"][id] = [created day, due day, status, type, owner, completed day, contact, priority, created ms, creation source]."""
        team_id = str(cfg["teams"].get("sdr") or "")
        owners = {o for o, teams in meta["owner_teams"].items() if team_id in [str(t) for t in teams]}
        owners |= {r.get("owner") for r in (data.get("sdr") or {}).values() if r.get("owner")}
        owners = sorted(o for o in owners if o)
        if not owners:
            return
        tasks = data.setdefault("sdr_tasks", {})
        self.set(message="Pulling SDR tasks")
        props = ["hs_createdate", "hs_timestamp", "hs_task_status", "hs_task_type", "hubspot_owner_id", "hs_task_completion_date", "hs_task_priority", "hs_object_source_label", "hs_object_source_detail_1"]

        def handle(page):
            fresh = {}
            for t in page:
                p = t.get("properties") or {}
                created = local_day(p.get("hs_createdate"), tz)
                if not created or created < cfg["history_start"]:
                    continue
                old = tasks.get(str(t["id"]))
                fresh[str(t["id"])] = [created, local_day(p.get("hs_timestamp"), tz), (p.get("hs_task_status") or "").upper() or None,
                                       (p.get("hs_task_type") or "").upper() or None, p.get("hubspot_owner_id") or None,
                                       local_day(p.get("hs_task_completion_date"), tz), old[6] if old else None, (p.get("hs_task_priority") or "").upper() or None,
                                       epoch_ms(p.get("hs_createdate")), self._task_source(p)]
            need = [i for i, v in fresh.items() if not v[6]]
            if need:
                for tid, cids in hs.associations("tasks", "contacts", need).items():
                    if tid in fresh and cids:
                        fresh[tid][6] = cids[0]
            tasks.update(fresh)
            for i in [i for i, v in tasks.items() if v[4] and v[4] not in owners_set]:  # reassigned away from the SDRs
                tasks.pop(i, None)
        owners_set = set(owners)
        for i in range(0, len(owners), 100):
            hs.search_each("tasks", [{"propertyName": "hubspot_owner_id", "operator": "IN", "values": owners[i:i + 100]}], props,
                           "hs_createdate" if full else "hs_lastmodifieddate", since_ms, handle)

    SAWT_PROPS = ["createdate", "hubspot_owner_id", "hs_lead_status", "sawt_last_call_outcome", "sawt_last_call_direction", "last_call_status",
                  "total_call_attempts", "first_time_called", "last_time_called", "sawt_call_requested", "date_of_kyb_approved", "date_of_account_creation"]

    def _sawt(self, hs, meta, tz):
        """Contacts whose Lead source is SAWT - AI: {id: {created, owner, status, outcome, dir, call (last call status), tries,
        first_ms, last_ms, req, kyb, acct}}."""
        self.set(message="Reading SAWT leads")
        vals = [v for v, l in (meta.get("contact_source") or {}).items() if "sawt" in (v + " " + (l or "")).lower()] or ["SAWT - AI"]
        out = {}

        def handle(page):
            for c in page:
                p = c.get("properties") or {}
                out[str(c["id"])] = {"created": local_day(p.get("createdate"), tz), "owner": p.get("hubspot_owner_id") or None,
                                     "status": self._label(meta.get("contact_status") or {}, p.get("hs_lead_status")),
                                     "outcome": (p.get("sawt_last_call_outcome") or "").strip() or None, "dir": (p.get("sawt_last_call_direction") or "").strip() or None,
                                     "call": (p.get("last_call_status") or "").strip().upper() or None, "tries": int(num(p.get("total_call_attempts"))),
                                     "first_ms": epoch_ms(p.get("first_time_called")), "last_ms": epoch_ms(p.get("last_time_called")),
                                     "req": str(p.get("sawt_call_requested") or "").lower() == "true",
                                     "kyb": local_day(p.get("date_of_kyb_approved"), tz), "acct": local_day(p.get("date_of_account_creation"), tz)}
        hs.search_each("contacts", [{"propertyName": "lead_source", "operator": "IN", "values": vals}], self.SAWT_PROPS, "createdate", 0, handle)
        return out

    QA_AREAS = ["opening_and_agenda", "discovery", "talk_ratio", "fit_to_the_customer", "product_demo", "pricing", "question_handling", "next_step"]

    def _demo_qa(self, hs, meta, tz, cfg):
        """Scored meetings ({meeting id: {...}}), and every BD- and CSM-owned meeting since the start date ({id: [day, owner, transcript, outcome]})."""
        self.set(message="Reading Demo QA scores")
        props = ["demo_qa_status", "demo_qa_score", "demo_qa_presenter", "demo_qa_date", "demo_qa_compliance_flag", "demo_qa_coaching_point",
                 "demo_qa__compliance_flag", "hs_meeting_start_time", "hubspot_owner_id", "hs_meeting_title", "hubspot_team_id"] + [f"demo_qa__{a}" for a in self.QA_AREAS]
        qa = {}

        def h1(page):
            for m in page:
                p = m.get("properties") or {}
                qa[str(m["id"])] = {"status": p.get("demo_qa_status"), "score": num(p.get("demo_qa_score")) if p.get("demo_qa_score") not in (None, "") else None,
                                    "presenter": (p.get("demo_qa_presenter") or "").strip() or None, "day": local_day(p.get("hs_meeting_start_time"), tz),
                                    "qa_day": str(p.get("demo_qa_date") or "")[:10] or None, "flag": str(p.get("demo_qa_compliance_flag") or "").strip().lower() == "yes",
                                    "coach": (p.get("demo_qa_coaching_point") or "")[:400] or None, "flag_text": (p.get("demo_qa__compliance_flag") or "")[:500] or None,
                                    "owner": p.get("hubspot_owner_id") or None, "title": (p.get("hs_meeting_title") or "")[:120] or None,
                                    "team": str(p.get("hubspot_team_id") or "") or None,
                                    "areas": {a: (p.get(f"demo_qa__{a}") or "")[:400] for a in self.QA_AREAS}}
        hs.search_each("meetings", [{"propertyName": "demo_qa_status", "operator": "HAS_PROPERTY"}], props, "hs_createdate", 0, h1)
        if qa:  # the client’s name: the meeting’s company
            links = hs.associations("meetings", "companies", list(qa))
            cids = sorted({v[0] for v in links.values() if v})
            names = {str(c["id"]): (c.get("properties") or {}).get("name") for c in hs.batch_read("companies", cids, ["name"])}
            for mid, v in qa.items():
                co = (links.get(mid) or [None])[0]
                v["co"], v["co_name"] = (str(co) if co else None), (names.get(str(co)) if co else None)
            ct = hs.associations("meetings", "contacts", list(qa))  # for meetings without a company
            for mid, v in qa.items():
                c0 = (ct.get(mid) or [None])[0]
                v["ct"] = str(c0) if c0 else None
        def team_meetings(key):
            team_id = str(cfg["teams"].get(key) or "")
            owners = sorted(o for o, teams in meta["owner_teams"].items() if team_id in [str(t) for t in teams])
            mt = {}

            def h2(page):
                for m in page:
                    p = m.get("properties") or {}
                    day = local_day(p.get("hs_meeting_start_time"), tz)
                    if day and day >= cfg["history_start"]:
                        mt[str(m["id"])] = [day, p.get("hubspot_owner_id") or None, str(p.get("hs_has_meeting_transcript") or "").lower() == "true",
                                            (p.get("hs_meeting_outcome") or "").upper() or None]
            for i in range(0, len(owners), 100):
                hs.search_each("meetings", [{"propertyName": "hubspot_owner_id", "operator": "IN", "values": owners[i:i + 100]}],
                               ["hs_meeting_start_time", "hubspot_owner_id", "hs_has_meeting_transcript", "hs_meeting_outcome"], "hs_createdate",
                               day_ms(cfg["history_start"], tz), h2)
            return mt
        want = set(cfg["dashboards"])
        return qa, (team_meetings("bdm") if "bdm" in want else {}), (team_meetings("csm") if "csm" in want else {})

    @staticmethod
    def _task_source(p):
        """Where the task came from: the workflow's or integration's name, or Created manually."""
        lab, det = (p.get("hs_object_source_label") or "").upper(), (p.get("hs_object_source_detail_1") or "").strip()
        det = "" if det.lower() == "unassigned" else " ".join(det.split())
        if lab == "AUTOMATION_PLATFORM":
            return f"Workflow: {det}" if det else "Workflow"
        if lab == "INTEGRATION":
            return f"Integration: {det}" if det else "Integration"
        if lab == "CRM_UI":
            return "Created manually"
        if lab == "TASK":
            return "Follow-up / repeat task"
        return (lab.replace("_", " ").capitalize() + (f": {det}" if det else "")) if lab else "Unknown"

    def _sdr_acts(self, hs, data, meta, tz, cfg, full, since_ms, team_key="sdr", store="sdr_acts"):
        """Every call, email, note and logged WhatsApp or SMS message whose owner is in the SDR team, with its contacts:
        data["sdr_acts"][type + id] = [type, owner, day, [contact ids], epoch ms]. Type: c call, e email, n note, w WhatsApp, s SMS."""
        team_id = str(cfg["teams"].get(team_key) or "")
        owners = {o for o, teams in meta["owner_teams"].items() if team_id in [str(t) for t in teams]}
        if team_key == "sdr":  # a deactivated SDR drops out of the team in HubSpot: still read the activity of anyone who owns SDR leads
            owners |= {r.get("owner") for r in (data.get("sdr") or {}).values() if r.get("owner")}
        else:  # the same for BDs: anyone who owns a BD-team deal
            owners |= {r.get("owner") for r in (data.get("bdm") or {}).values() if r.get("owner") and r.get("team") == team_id}
        owners = sorted(o for o in owners if o)
        if not owners:
            return
        acts = data.setdefault(store, {})
        # SDR activity is kept per contact; BD activity per deal (and BDs' meetings too), so every BD number is a deal
        target = "contacts" if team_key == "sdr" else "deals"
        objects = self.ACT_OBJECTS if team_key == "sdr" else self.ACT_OBJECTS + (("meetings", "m"),)
        for obj, key in objects:
            self.set(message=f"Pulling {'SDR' if team_key == 'sdr' else 'BD'} {obj}")
            props = ["hs_createdate", "hs_timestamp", "hubspot_owner_id"] + (["hs_communication_channel_type"] if obj == "communications" else []) + \
                    (["hs_email_from_email", "hs_sequence_id"] if obj == "emails" else [])

            def handle(page, obj=obj, key=key):
                fresh = {}
                for a in page:
                    p = a.get("properties") or {}
                    chan = (p.get("hs_communication_channel_type") or "").upper()
                    if obj == "communications" and chan not in ("WHATS_APP", "SMS"):
                        continue
                    if obj == "emails":  # one-to-one only: no sequence, and sent from the SDR’s own email domain (not an automation)
                        frm = (p.get("hs_email_from_email") or "").strip().lower()
                        dom = (meta.get("owner_domains") or {}).get(p.get("hubspot_owner_id") or "")
                        if p.get("hs_sequence_id") or "@" not in frm or (dom and frm.rsplit("@", 1)[-1] != dom):
                            continue
                    day = local_day(p.get("hs_timestamp") or p.get("hs_createdate"), tz)
                    if not day or day < cfg["history_start"]:
                        continue
                    fresh[str(a["id"])] = ["s" if obj == "communications" and chan == "SMS" else key, p.get("hubspot_owner_id") or None, day, [],
                                           epoch_ms(p.get("hs_timestamp") or p.get("hs_createdate"))]
                if fresh:
                    for aid, cids in hs.associations(obj, target, list(fresh)).items():
                        if aid in fresh:
                            fresh[aid][3] = cids[:3]
                    acts.update({key + aid: v for aid, v in fresh.items() if v[3]})

            for i in range(0, len(owners), 100):  # HubSpot takes up to 100 values in one IN filter
                extra = [{"propertyName": "hs_email_direction", "operator": "EQ", "value": "EMAIL"},  # sent, not received
                         {"propertyName": "hs_sequence_id", "operator": "NOT_HAS_PROPERTY"}] if obj == "emails" else []  # not a sequence step
                hs.search_each(obj, [{"propertyName": "hubspot_owner_id", "operator": "IN", "values": owners[i:i + 100]}] + extra, props,
                               "hs_createdate" if full else "hs_lastmodifieddate", since_ms, handle)

    def _unknown(self, hs, data, tz, cfg, full):
        """Contacts with an empty Lead source, counted per created day (counts only, no records downloaded).
        Every day since history_start on a full pull; the last 3 days otherwise."""
        today = datetime.now(tz).date()
        first = datetime.fromisoformat(cfg["history_start"]).date() if full or not data["unknown_daily"] else today - timedelta(days=2)
        d = first
        while d <= today:
            a = int(datetime(d.year, d.month, d.day, tzinfo=tz).timestamp() * 1000)
            b = a + 86_400_000
            data["unknown_daily"][d.isoformat()] = hs.count("contacts", [
                {"propertyName": "lead_source", "operator": "NOT_HAS_PROPERTY"},
                {"propertyName": "createdate", "operator": "GTE", "value": str(a)},
                {"propertyName": "createdate", "operator": "LT", "value": str(b)}])
            d += timedelta(days=1)

    def _mkt(self, got, data, meta, tz, cfg):
        for c in got:
            p = c.get("properties") or {}
            created = local_day(p.get("createdate"), tz)
            source = self._label(meta["contact_source"], p.get("lead_source"))
            if not created or created < cfg["history_start"] or (source is not None and source not in meta["mkt_kind"]):
                data["mkt"].pop(str(c["id"]), None)
                continue
            data["mkt"][str(c["id"])] = {
                "created": created,
                "assigned": local_day(p.get("hubspot_owner_assigneddate"), tz),
                "owner": p.get("hubspot_owner_id") or None,
                "status": self._label(meta["contact_status"], p.get("hs_lead_status")),
                "source": source,
                "kind": meta["mkt_kind"][source] if source else "unknown",
                "sms": self._label(meta.get("sms_campaign", {}), p.get("last_sms_campaign")),
                "sms_click": local_day(p.get("last_marketing_sms_click_date__time"), tz),
                "sms_open": local_day(p.get("last_marketing_sms_open_date__time"), tz),
                "sms_sent": local_day(p.get("last_sms_sent_date"), tz),
                "sms_eng": self._multi(meta.get("sms_engagement", {}), p.get("sms_campaign_engagement")),
                "sms_file": self._multi(meta.get("sms_file", {}), p.get("sms_original_audience_file")),
                "sms_dlv": self._label(meta.get("sms_delivery", {}), p.get("sms_delivery_status")),
                "sms_cid": self._multi(meta.get("sms_cid", {}), p.get("sms_campaign_id")),
                "seq_last": p.get("hs_latest_sequence_enrolled") or None,
                "seq_last_on": local_day(p.get("hs_latest_sequence_enrolled_date"), tz),
                "seq_count": int(num(p.get("hs_sequences_enrolled_count"))),
                "optout": str(p.get("hs_email_optout") or "").lower() == "true",
                "optout11": str(p.get(ONE_TO_ONE_OPTOUT) or "").lower() == "true",
            }

    def _bdm(self, got, data, meta, tz, cfg, entered=None):
        for d in got:
            p = d.get("properties") or {}
            created = local_day(p.get("createdate"), tz)
            if not created or created < cfg["history_start"]:
                continue
            stage = meta["stages"].get(p.get("dealstage") or "", {})
            co = p.get("contcat_owner") or None
            data["bdm"][str(d["id"])] = {
                "created": created,
                "assigned": local_day(p.get("hubspot_owner_assigneddate"), tz),
                "closed_on": local_day(p.get("closedate"), tz),
                "owner": p.get("hubspot_owner_id") or None,
                "contact_owner": meta["owners"].get(co, co) if co else None,
                "source": self._label(meta["deal_source"], p.get("lead_source")),
                "stage_id": p.get("dealstage") or None,
                "pipeline": meta["pipelines"].get(p.get("pipeline") or "", p.get("pipeline")),
                "pipe_id": p.get("pipeline") or None,
                "team": str(p.get("hubspot_team_id") or "") or None,
                "tier": p.get("client_tier") or None,
                "amount": num(p.get("amount")) if cfg["include_amounts"] else 0,
                "won": bool(stage.get("won")),
                "lost": bool(stage.get("closed")) and not stage.get("won"),
                "co_id": co,
                "entered": self._entered(p, entered or {}, tz),
            }

    @staticmethod
    def _entered(p, entered, tz):
        """{"booked" | "noshow" | "delivered": first day the deal entered Demo Scheduled / No Show / Demo Delivered}."""
        out = {}
        for prop, key in entered.items():
            day = local_day(p.get(prop), tz)
            if day and (key not in out or day < out[key]):
                out[key] = day
        return out

    def _csm(self, got, data, meta, tz, cfg):
        for r in got:
            p = r.get("properties") or {}
            created = local_day(p.get("hs_createdate"), tz)
            if not created or created < cfg["history_start"]:
                continue
            data["csm"][str(r["id"])] = {
                "created": created,
                "assigned": local_day(p.get("hubspot_owner_assigneddate"), tz),
                "owner": p.get("hubspot_owner_id") or None,
                "stage": self._label(meta["csm_stage"], p.get("csm_stage")),
                "tier": p.get("client_tier") or None,
                "churn": self._label(meta["csm_churn"], p.get("churn_reason")),
                "tpv": num(p.get("monthly_tpv")),
                "cards": int(num(p.get("active_cards"))),
                "client_status": (p.get("client_status") or "").strip() or None,
                "first_tx": local_day(p.get("first_transaction_date"), tz),
                "last_tx": local_day(p.get("last_transaction_date"), tz),
                "capital": num(p.get("capital_sar")) if p.get("capital_sar") not in (None, "") else None,
                "requests": [x.strip() for x in (p.get("product_requests") or "").split(";") if x.strip()],
                "mcc": self._mcc(p),
            }

    @staticmethod
    def _mcc(p):
        """{MCC group: [status, blocker, comment, potential monthly TPV, next follow-up day]} for the groups with anything filled in."""
        out = {}
        for g, _ in MCC_GROUPS:
            v = [p.get(f"{g}_{f}") for f in MCC_FIELDS]
            if not any(x not in (None, "") for x in v):
                continue
            fu = str(v[4] or "")
            if fu.isdigit():  # epoch ms
                fu = datetime.fromtimestamp(int(fu) / 1000, timezone.utc).date().isoformat()
            out[g] = [(v[0] or "").strip() or None, (v[1] or "").strip() or None, (v[2] or "").strip()[:300] or None,
                      num(v[3]) if v[3] not in (None, "") else None, fu[:10] or None]
        return out


class Scheduler:
    """Change-only pull every sync_minutes (on a fixed grid from midnight + offset), full rebuild daily."""

    def __init__(self, store):
        self.store = store
        self.stop = threading.Event()

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        cfg = load_config()
        tz = ZoneInfo(cfg["timezone"])
        if not self.store.raw or self.store.raw.get("scope") != json.loads(json.dumps(data_scope(cfg))):
            log.info("Stored data is missing or was pulled for an older version; starting a full pull now.")
            self.store.start(full=True)
        next_change = self._next(datetime.now(tz), cfg)
        every = cfg["sync_minutes"]
        while not self.stop.wait(30):
            cfg = load_config()
            now = datetime.now(tz)
            if cfg["sync_minutes"] != every:  # the schedule was changed in the admin panel
                every = cfg["sync_minutes"]
                next_change = self._next(now, cfg)
                log.info("Refresh schedule changed: changes every %s minutes.", every)
            self.store.expire_stale(cfg)
            if time.time() - self.store.failed_at < 15 * 60:
                continue  # after a failed pull, wait 15 minutes before trying again
            if self._full_due(now, cfg):
                self.store.start(full=True)
            elif now >= next_change:
                self.store.start(full=False)
                next_change = self._next(now, cfg)

    @staticmethod
    def _next(now, cfg):
        step = timedelta(minutes=max(5, int(cfg["sync_minutes"])))
        every = int(step.total_seconds() // 60)
        t = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(minutes=int(cfg["sync_offset_minutes"]) % every)
        while t <= now:
            t += step
        return t

    def _full_due(self, now, cfg):
        if not cfg.get("full_rebuild_on", True):
            return False
        h, m = (int(x) for x in cfg["full_rebuild_at"].split(":"))
        slot = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if now < slot:
            slot -= timedelta(days=1)
        last_full = (self.store.raw or {}).get("full_at", 0)
        return last_full < slot.timestamp() * 1000 and not self.store.busy()
