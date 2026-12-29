"""HubSpot health, part 1: contacts.

Reads every contact the BigQuery → HubSpot sync manages (the ones with a KYC ID), with their companies, deals and CSM
records, and checks them against the CRM rules:

  * one contact per KYC ID; every contact has an owner;
  * a contact with an account has exactly one company and one deal;
  * a CSM record exists once KYB is approved or the client is ACTIVE, and never while the client is PENDING;
  * the company has the same owner as the contact and carries the contact's verified company name;
  * what HubSpot holds matches the client data sheet.

Read in full at every pull (about 9,000 contacts: a minute or so), so associations are always current.
"""
import re
from collections import Counter
from datetime import datetime, timezone

CONTACT_PROPS = ["kyc_id", "client_id", "national_unified_number", "verified_company_name", "firstname", "lastname", "email",
                 "client_email", "hubspot_owner_id", "createdate", "client_status", "client_status_reason", "user_role",
                 "business_type", "funnel_stage", "cr_capital", "capital", "expected_monthly_spend", "product_adoption",
                 "mcc_categories", "code_used_at_signup", "referring_partner_name", "assigned_partner_code",
                 "date_of_account_creation", "date_of_owner_nafath_verified", "date_of_kyb_approved", "date_of_amb_rejected",
                 "date_of_card_order", "expense_card_order_date", "date_of_wallet_top_up", "wallet_top_up_approved_date",
                 "date_of_first_transaction", "last_transaction_date", "registration_date", "client_status_changed_at", "num_contacted_notes"]

COMPANY_PROPS = ["name", "hubspot_owner_id", "client_id", "crn__commercial_registration_number", "funnel_stage", "createdate",
                 "client_tier", "cr_capital_sar", "num_associated_deals", "num_associated_contacts", "num_contacted_notes", "notes_last_updated"]
DEAL_PROPS = ["dealname", "dealstage", "hubspot_owner_id", "client_id", "crn", "createdate"]
CSM_PROPS = ["company_name", "verified_company_name", "csm_stage", "hubspot_owner_id", "client_id", "crn__commercial_registration_number", "hs_createdate",
             "client_tier", "cr_capital_sar", "capital_sar", "monthly_tpv", "expected_monthly_spend", "client_status", "first_transaction_date",
             "last_transaction_date", "client", "kyb_approved", "first_card_order_date", "first_wallet_top_up", "company_tier"]
ENGAGEMENTS = ["calls", "emails", "meetings", "notes", "tasks"]

# The BD pipeline and its stages (from HubSpot)
BD_PIPELINE = "906548633"
DEAL_STAGES = {"1373178436": "Demo Scheduled", "1373178437": "No Show", "1373178438": "Demo Delivered", "1373178439": "Negotiation",
               "1373178440": "Long-Term Nurture", "1373178442": "Demo Lost", "1373178441": "Demo Won", "1432144527": "Account Created",
               "1420434249": "KYB Complete/Pending Approval", "1373178446": "KYB Approved (old stage)", "1373178448": "KYB approved",
               "1373178447": "Wallet Top Up", "1373178449": "Active Customer / First Transaction made", "1373178451": "Close lost",
               "1373178452": "ANB/AML/KYB Rejected", "1425273529": "KYB Suspended"}
CSM_STAGES = {"KYB Completed": "KYB Approved", "First Card Ordered": "First Card Ordered", "Wallet Funded": "Wallet Funded",
              "Active/Healthy": "Active/Healthy", "Churn Risk (3+ Days)": "Churn Risk (3+ Days)", "Churn Risk (14+ Days)": "Churn Risk (14+ Days)",
              "Churned (30+ Days)": "Churned (30+ Days)", "Customer Lost": "Customer Lost"}
# BD stages a client reaches once it has an account (client ID, CRN and a KYC contact expected from here on)
CLIENT_DEAL_STAGES = {"1432144527", "1420434249", "1373178446", "1373178448", "1373178447", "1373178449", "1373178452", "1425273529"}
ACTIVE_CSM = {"Active/Healthy", "Churn Risk (3+ Days)", "Churn Risk (14+ Days)", "Churned (30+ Days)"}


def _id(v):
    s = str(v or "").strip()
    if not s:
        return None
    s = s[:-2] if s.endswith(".0") else s
    return re.sub(r"\s+", "", s) or None


# BD pipeline: the old “KYB Approved” stage (1373178446) was removed and “Card Order” (1373178448) renamed “KYB approved”,
# so a client with KYB approved or a card ordered belongs in 1373178448 (1373178446 still accepted for old deals).
def expected(c):
    """What the contact's situation says its deal, CSM record and company should show.
    deal: allowed BD stage IDs (None = any); csm: allowed CSM stages, "none" = no CSM record yet, None = any."""
    st = (c.get("client_status") or "").upper()
    if st == "REJECTED" or c.get("date_of_amb_rejected"):
        return {"key": "rejected", "label": "Rejected", "deal": {"1373178452"}, "csm": {"Customer Lost"}, "csm_needed": False}
    if st == "SUSPENDED":
        return {"key": "suspended", "label": "Suspended", "deal": {"1425273529"}, "csm": None, "csm_needed": False}
    if st == "PENDING":
        return {"key": "pending", "label": "KYB pending", "deal": {"1420434249"}, "csm": "none", "csm_needed": False}
    if c.get("date_of_first_transaction"):
        return {"key": "active", "label": "First transaction made", "deal": {"1373178449"}, "csm": ACTIVE_CSM, "csm_needed": True}
    if c.get("wallet_top_up_approved_date"):
        return {"key": "wallet", "label": "Wallet topped up", "deal": {"1373178447"}, "csm": {"Wallet Funded"}, "csm_needed": True}
    if c.get("date_of_card_order"):
        return {"key": "card", "label": "Card ordered", "deal": {"1373178448", "1373178446"}, "csm": {"First Card Ordered"}, "csm_needed": True}
    if c.get("date_of_kyb_approved") or st == "ACTIVE":
        return {"key": "kyb", "label": "KYB approved", "deal": {"1373178448", "1373178446"}, "csm": {"KYB Completed"}, "csm_needed": True}
    if c.get("date_of_account_creation"):
        return {"key": "account", "label": "Account created", "deal": {"1432144527"}, "csm": "none", "csm_needed": False}
    return {"key": "lead", "label": "Before an account", "deal": None, "csm": "none", "csm_needed": False}


OBJECT_CHECKS = {
    "companies": [
        ("no_owner", "No owner", "Every company needs an owner, the same person as its contact’s owner."),
        ("owner_mismatch", "Owner differs from the contact’s", "The company owner should be the contact owner."),
        ("name_mismatch", "Name ≠ verified company name", "The company should carry its contact’s verified company name."),
        ("stage_mismatch", "Funnel stage behind its contacts", "The company’s funnel stage should be the furthest stage any of its contacts has reached."),
        ("no_client_id", "No client ID", "A client company (it has a CRN, or its contact has an account) without its client ID."),
        ("no_crn", "No CRN", "A client company (it has a client ID, or its contact has an account) without its CRN."),
        ("dup_client", "Same client ID as another company", "Each client ID should be on exactly one company."),
        ("dup_crn", "Same CRN as another company", "Each CRN should be on exactly one company."),
        ("no_contact", "No contact", "No contact is linked to the company."),
        ("no_csm", "ACTIVE and KYB approved, no CSM record", "The “CSM creation” workflow should have created a CSM record for this company."),
        ("tier_ka", "Client tier SMB, should be KA", "CR Capital (SAR) is 15M or more, or Expected Monthly Spend is more than SAR 200,000, so the Client Tier should be KA."),
        ("tier_smb", "Client tier KA, should be SMB", "CR Capital (SAR) is under 15M (or empty) and Expected Monthly Spend is SAR 200,000 or less, so the Client Tier should be SMB."),
        ("tier_none", "No client tier", "The company has a CR Capital or an Expected Monthly Spend, so it should have a Client Tier (KA or SMB)."),
    ],
    "deals": [
        ("no_owner", "No owner", "Every deal should be assigned to a BD team member."),
        ("stage_mismatch", "Wrong stage for the client", "A BD-pipeline deal whose stage doesn’t match the client: a KYB-rejected client’s deal not in ANB/AML/KYB Rejected, or an ACTIVE client’s deal not in the stage its progress calls for (see the stage rules). Deals marked Close lost, and clients with any other KYB status, aren’t checked."),
        ("no_client_id", "No client ID", "From Account Created on, every deal should have its client ID (demo-stage deals aren’t checked)."),
        ("no_crn", "No CRN", "From Account Created on, every deal should have its CRN (demo-stage deals aren’t checked)."),
        ("dup_client", "Same client ID as another deal", "Each client should have exactly one BD deal."),
        ("dup_crn", "Same CRN as another deal", "Each CRN should have exactly one BD deal."),
        ("no_contact", "No contact", "No contact is linked to the deal."),
        ("no_company", "No company", "Every deal should be linked to its company."),
    ],
    "csms": [
        ("no_owner", "No owner", "Every CSM record should be assigned to a CSM team member."),
        ("stage_mismatch", "Wrong stage for the client", "The CSM stage isn’t what the CSM workflows would set (Set CSM Status, CSM - Active - Churn, kyb non active). Records marked Customer Lost are counted separately."),
        ("lost_but_active", "Marked Customer Lost, but the client is active", "The CSM record is in Customer Lost, yet the client is ACTIVE and its data points to another stage (see the breakdown)."),
        ("lost_owner", "Not ACTIVE, not owned by CSM Darbpay", "“kyb non active CSM”: a client whose KYB status isn’t ACTIVE should be owned by CSM Darbpay (and in Customer Lost)."),
        ("not_csm_team", "Owner isn’t in the CSM team", "The CSM record is owned by someone outside the CSMs and CSM Admin teams in HubSpot."),
        ("no_deal", "No deal", "“CSM ASSo”: every CSM record should be linked to the client’s deal."),
        ("no_company", "No company", "“CSM ASSo”: every CSM record should be linked to its company."),
        ("no_contact", "No contact", "“CSM ASSo”: every CSM record should be linked to the client’s contact."),
        ("name_mismatch", "Client ≠ verified company name", "“Set Verified company name on CSM”: Client should be the Verified company name."),
        ("no_first_csm", "Company has no First CSM", "“Set on company level - First CSM”: the company’s First CSM should be set to the CSM record’s owner."),
        ("no_client_id", "No client ID", "Every CSM record should have its client ID."),
        ("no_crn", "No CRN", "Every CSM record should have its CRN."),
        ("dup_client", "Same client ID as another CSM record", "Each client should have exactly one CSM record."),
        ("dup_crn", "Same CRN as another CSM record", "Each CRN should have exactly one CSM record."),
        ("dup_name", "Same name as another CSM record", "Two or more CSM records carry the same client name (case, spaces and punctuation ignored)."),
    ],
}


def evaluate_objects(hsh):
    """Per company, deal and CSM record: the checks it fails, the contact it belongs to and what was expected."""
    contacts = hsh.get("contacts") or {}
    link = {"companies": {}, "deals": {}, "csms": {}}
    n_contacts = Counter()
    for cid, c in sorted(contacts.items()):
        for x in set(c.get("companies") or []):
            link["companies"].setdefault(x, cid)
            n_contacts[x] += 1
        for x in c.get("deals") or []:
            link["deals"].setdefault(x, cid)
        for x in c.get("csm") or []:
            link["csms"].setdefault(x, cid)
    out = {}
    for obj in ("companies", "deals", "csms"):
        recs = hsh.get(obj) or {}
        by_client, by_crn = Counter(r.get("client_id") for r in recs.values() if r.get("client_id")), Counter(r.get("crn") for r in recs.values() if r.get("crn"))
        res = {}
        for rid, r in recs.items():
            fails, cid = set(), link[obj].get(rid)
            c = contacts.get(cid) if cid else None
            exp = expected(c) if c else None
            # a deal still in a demo stage comes before the account: no client ID, CRN or KYC contact expected yet
            client_stage = obj != "deals" or r.get("stage") in CLIENT_DEAL_STAGES
            if not r.get("owner"):
                fails.add("no_owner")
            if client_stage and not r.get("client_id"):
                fails.add("no_client_id")
            if client_stage and not r.get("crn"):
                fails.add("no_crn")
            if r.get("client_id") and by_client[r["client_id"]] > 1:
                fails.add("dup_client")
            if r.get("crn") and by_crn[r["crn"]] > 1:
                fails.add("dup_crn")
            if not c and client_stage:
                fails.add("no_contact")
            if obj == "companies" and c:
                if c.get("hubspot_owner_id") and r.get("owner") and str(r["owner"]) != str(c["hubspot_owner_id"]):
                    fails.add("owner_mismatch")
                if c.get("verified_company_name") and _norm(r.get("name")) != _norm(c["verified_company_name"]):
                    fails.add("name_mismatch")
                if c.get("funnel_stage") and (r.get("funnel_stage") or "") != c["funnel_stage"]:
                    fails.add("stage_mismatch")
            if obj == "deals":
                if exp and exp["deal"] and r.get("stage") not in exp["deal"]:
                    fails.add("stage_mismatch")
                if not r.get("companies"):
                    fails.add("no_company")
            if obj == "csms" and exp:
                if exp["csm"] == "none":
                    fails.add("too_early")
                elif exp["csm"] and r.get("stage") not in exp["csm"]:
                    fails.add("stage_mismatch")
            res[rid] = {"fails": fails, "contact": cid, "expected": exp, "n_contacts": n_contacts[rid] if obj == "companies" else None}
        out[obj] = res
    return out


CLOSE_LOST = "1373178451"


def deal_stage_checked(r, lv, exp):
    """Which deals the wrong-stage check looks at: never a deal a BD marked Close lost; a KYB-rejected client’s deal
    (it belongs in ANB/AML/KYB Rejected); and a client whose KYB status is ACTIVE (by the stage rules). Every other deal is left out."""
    if r.get("stage") == CLOSE_LOST:
        return False
    status = str((lv or {}).get("client_status") or "").upper()
    if exp.get("key") == "rejected":
        return True
    return status == "ACTIVE"


def expected_text(obj, exp):
    if not exp:
        return "—"
    if obj == "csms" and exp.get("key") == "lost":
        return "Customer Lost (owner CSM Darbpay)"
    if obj == "csms" and exp.get("last_tx") and isinstance(exp.get("csm"), set):
        return " or ".join(sorted(exp["csm"], key=lambda x: [s for _, s in CHURN_STEPS].index(x) if x in [s for _, s in CHURN_STEPS] else 9)) + f" (last transaction {exp['last_tx']})"
    if obj == "deals":
        if not exp["deal"]:
            return "Any sales stage"
        shown = [x for x in sorted(exp["deal"]) if not (x == "1373178446" and "1373178448" in exp["deal"])]  # the old stage isn’t suggested
        return " or ".join(DEAL_STAGES.get(x, x) for x in shown)
    if obj == "csms":
        if exp["csm"] == "none":
            return "No CSM record yet"
        return " or ".join(CSM_STAGES.get(x, x) for x in sorted(exp["csm"])) if exp["csm"] else "Any"
    return "—"


# Fields compared with the client data sheet: (field, label, kind)
COMPARE = [("client_status", "Client status", "text"), ("client_status_reason", "Status reason", "text"), ("user_role", "User role", "text"),
           ("business_type", "Business type", "text"), ("funnel_stage", "Funnel stage", "text"), ("expected_monthly_spend", "Expected monthly spend", "band"),
           ("cr_capital", "CR capital", "number"), ("capital", "Capital", "number"), ("product_adoption", "Product adoption", "set"),
           ("mcc_categories", "MCC categories", "set"), ("code_used_at_signup", "Signup code", "text"),
           ("referring_partner_name", "Referring partner", "text"), ("assigned_partner_code", "Assigned partner code", "text"),
           ("date_of_account_creation", "Account created", "date"), ("date_of_owner_nafath_verified", "Nafath verified", "date"),
           ("date_of_kyb_approved", "KYB approved", "date"), ("date_of_amb_rejected", "AML rejected", "date"),
           ("date_of_card_order", "Card ordered", "date"), ("wallet_top_up_approved_date", "Top-up approved", "date"),
           ("date_of_first_transaction", "First transaction", "date"), ("last_transaction_date", "Last transaction", "date"),
           ("registration_date", "Registration date", "date"), ("client_status_changed_at", "Status changed", "date")]


def _day(v):
    """A HubSpot date or datetime value → YYYY-MM-DD (UTC), or None."""
    if v in (None, ""):
        return None
    s = str(v).strip()
    if re.fullmatch(r"\d{11,}", s):
        return datetime.fromtimestamp(int(s) / 1000, tz=timezone.utc).date().isoformat()
    m = re.match(r"(\d{4}-\d{2}-\d{2})", s)
    return m[1] if m else None


def pull(hs, cfg, progress=None):
    """Everything the contact checks need, as one dict to keep in the data store."""
    say = progress or (lambda m: None)
    say("HubSpot health: reading contacts")
    got = hs.search("contacts", [{"propertyName": "kyc_id", "operator": "HAS_PROPERTY"}], CONTACT_PROPS, "createdate", 0)
    contacts = {}
    for r in got:
        p = r.get("properties") or {}
        rec = {k: p.get(k) for k in CONTACT_PROPS if p.get(k) not in (None, "") and k not in ("email", "client_email", "firstname", "lastname")}
        for k in list(rec):
            if k.startswith("date_") or k.endswith("_date") or k.endswith("_at") or k == "createdate":
                rec[k] = _day(rec[k])
        contacts[str(r["id"])] = rec
    ids = list(contacts)
    say(f"HubSpot health: linking {len(ids):,} contacts to companies, deals and CSM records")
    to_company = hs.associations("contacts", "companies", ids)
    to_deal = hs.associations("contacts", "deals", ids)
    csm_obj = cfg.get("csm_object")
    to_csm = {}
    if csm_obj:
        try:
            to_csm = hs.associations("contacts", csm_obj, ids)
        except Exception:  # no CSM object or no access: that check shows as unavailable
            to_csm = None
    for cid, rec in contacts.items():
        rec["companies"] = to_company.get(cid, [])
        rec["deals"] = to_deal.get(cid, [])
        rec["csm"] = None if to_csm is None else to_csm.get(cid, [])
    # companies: those linked to synced contacts, plus every company with a client ID or CRN
    def comp_rec(p):
        def num(k):
            try:
                return float(p.get(k)) if p.get(k) not in (None, "") else None
            except ValueError:
                return None
        return {"name": p.get("name"), "owner": p.get("hubspot_owner_id"), "client_id": _id(p.get("client_id")),
                "crn": _id(p.get("crn__commercial_registration_number")), "funnel_stage": p.get("funnel_stage"), "created": _day(p.get("createdate")),
                "tier": p.get("client_tier") or None, "capital": num("cr_capital_sar"), "n_deals": int(num("num_associated_deals") or 0),
                "n_contacts": int(num("num_associated_contacts") or 0), "n_activities": int(num("num_contacted_notes") or 0),
                "last_activity": _day(p.get("notes_last_updated"))}
    say("HubSpot health: reading companies")
    companies = {}
    for flt in ("client_id", "crn__commercial_registration_number"):
        for r in hs.search("companies", [{"propertyName": flt, "operator": "HAS_PROPERTY"}], COMPANY_PROPS, "createdate", 0):
            companies[str(r["id"])] = comp_rec(r.get("properties") or {})
    missing = sorted({x for rec in contacts.values() for x in rec["companies"]} - set(companies))
    for r in hs.batch_read("companies", missing, COMPANY_PROPS):
        companies[str(r["id"])] = comp_rec(r.get("properties") or {})
    say("HubSpot health: reading BD deals")
    deals = {}
    for r in hs.search("deals", [{"propertyName": "pipeline", "operator": "EQ", "value": BD_PIPELINE}], DEAL_PROPS, "createdate", 0):
        p = r.get("properties") or {}
        deals[str(r["id"])] = {"name": p.get("dealname"), "stage": p.get("dealstage"), "owner": p.get("hubspot_owner_id"),
                               "client_id": _id(p.get("client_id")), "crn": _id(p.get("crn")), "created": _day(p.get("createdate"))}
    if deals:
        d2c = hs.associations("deals", "companies", list(deals))
        for did, d in deals.items():
            d["companies"] = d2c.get(did, [])
    csms = {}
    if csm_obj and to_csm is not None:
        say("HubSpot health: reading CSM records")
        try:
            for r in hs.search(csm_obj, [], CSM_PROPS, "hs_createdate", 0):
                p = r.get("properties") or {}
                def num(k):
                    try:
                        return float(p.get(k)) if p.get(k) not in (None, "") else None
                    except ValueError:
                        return None
                csms[str(r["id"])] = {"name": p.get("verified_company_name") or p.get("company_name"), "stage": p.get("csm_stage"),
                                      "owner": p.get("hubspot_owner_id"), "client_id": _id(p.get("client_id")),
                                      "crn": _id(p.get("crn__commercial_registration_number")), "created": _day(p.get("hs_createdate")),
                                      "tier": p.get("client_tier") or None, "capital": num("cr_capital_sar") if num("cr_capital_sar") is not None else num("capital_sar"),
                                      "tpv": num("monthly_tpv"), "spend_band": p.get("expected_monthly_spend") or None, "kyb": p.get("client_status") or None}
        except Exception:
            csms = {}
        if csms:  # links and activities of each CSM record; each part can fail on its own
            say(f"HubSpot health: linking {len(csms):,} CSM records")
            cids = list(csms)
            for key, to in (("n_companies", "companies"), ("n_deals", "deals"), ("n_contacts", "contacts")):
                try:
                    got = hs.associations(csm_obj, to, cids)
                    for x in cids:
                        csms[x][key] = len(got.get(x, []))
                except Exception:
                    pass
            acts = Counter()
            ok = False
            for to in ENGAGEMENTS:
                try:
                    got = hs.associations(csm_obj, to, cids)
                    ok = True
                    for x, lst in got.items():
                        acts[x] += len(lst)
                except Exception:
                    pass
            if ok:
                for x in cids:
                    csms[x]["n_activities"] = acts.get(x, 0)
    return {"contacts": contacts, "companies": companies, "deals": deals, "csms": csms, "csm_available": to_csm is not None}


# ---------------------------------------------------------------- the rules
def _norm(s):
    return re.sub(r"[^\w]+", " ", str(s or "")).strip().casefold()


def _kyc_ok(k):
    return bool(re.fullmatch(r"c[a-z0-9]{20,30}", str(k or "").strip()))


def expects_deal(c):
    return bool(c.get("date_of_account_creation") or c.get("client_id"))


def expects_csm(c):
    return expected(c)["csm_needed"]


CHECKS = [  # key, label, what it means / what to do
    ("no_owner", "No contact owner", "Every contact needs an owner (an SDR or BD team member). Assign one."),
    ("no_company", "No company", "A contact with a KYC ID should be linked to exactly one company. Link or create the company."),
    ("many_companies", "More than one company", "Each contact should have one company. Remove the wrong links."),
    ("no_deal", "No deal (has an account)", "A contact with an account (account created date or client ID) needs one deal, assigned to BD."),
    ("many_deals", "More than one deal", "Each client should have one deal. Merge or remove the extra deals."),
    ("no_csm", "No CSM record (KYB approved or ACTIVE)", "Once KYB is approved or the client is ACTIVE, a CSM record should exist and be assigned to the CSM team."),
    ("csm_pending", "CSM record while PENDING", "A PENDING client shouldn’t be in CSM yet; the deal should be in KYB pending."),
    ("many_csm", "More than one CSM record", "Each client should have one CSM record."),
    ("owner_mismatch", "Company owner differs", "The contact owner and the company owner should be the same person."),
    ("name_mismatch", "Company name ≠ verified name", "The company should carry the contact’s verified company name."),
    ("dup_kyc", "Same KYC ID on several contacts", "Each KYC record should have exactly one contact. Merge the duplicates."),
    ("dup_client", "Same client ID on several contacts", "Several contacts share a client ID: usually a resubmitted KYC (new KYC ID, same client). Check they’re all needed."),
    ("bad_kyc", "KYC ID looks wrong", "The KYC ID isn’t in the platform’s format (it starts with c and has about 25 letters and digits)."),
]


def compare_value(kind, sheet_v, hs_v):
    """True when the sheet and HubSpot disagree. Blank in the sheet is not compared (the sync never clears a value)."""
    if sheet_v in (None, "", []):
        return False
    if kind == "date":
        if not hs_v:
            return True
        try:
            a, b = datetime.fromisoformat(sheet_v).date(), datetime.fromisoformat(hs_v).date()
        except ValueError:
            return str(sheet_v) != str(hs_v)
        return abs((a - b).days) > 1  # a day either way is the time zone, not a difference
    if kind == "number":
        try:
            return abs(float(sheet_v) - float(hs_v or 0)) > 0.5
        except (TypeError, ValueError):
            return True
    if kind == "set":
        a = {x.strip().casefold() for x in (sheet_v if isinstance(sheet_v, list) else str(sheet_v).split(";")) if x.strip()}
        b = {x.strip().casefold() for x in str(hs_v or "").split(";") if x.strip()}
        return a != b
    if kind == "band":
        return re.sub(r"[\s_]+", "_", str(sheet_v)).upper() != re.sub(r"[\s_]+", "_", str(hs_v or "")).upper()
    return str(sheet_v).strip().casefold() != str(hs_v or "").strip().casefold()


def sheet_value(row, field):
    if field == "expected_monthly_spend":
        return row.get("expected_monthly_spend_band") or row.get(field)
    return row.get(field)


def evaluate(hsh, sheet_rows):
    """Per contact: the checks it fails and the sheet fields that differ."""
    contacts, companies = hsh.get("contacts") or {}, hsh.get("companies") or {}
    by_kyc, by_client = {}, {}
    for cid, c in contacts.items():
        if c.get("kyc_id"):
            by_kyc.setdefault(str(c["kyc_id"]).strip(), []).append(cid)
        if c.get("client_id"):
            by_client.setdefault(str(c["client_id"]).split(".")[0], []).append(cid)
    sheet_by_hs = {}
    for r in sheet_rows or []:
        if r.get("hs_id"):
            sheet_by_hs.setdefault(r["hs_id"], r)
    out = {}
    for cid, c in contacts.items():
        fails, diffs = set(), {}
        if not c.get("hubspot_owner_id"):
            fails.add("no_owner")
        comps = c.get("companies") or []
        if not comps:
            fails.add("no_company")
        elif len(comps) > 1:
            fails.add("many_companies")
        deals = c.get("deals") or []
        if expects_deal(c) and not deals:
            fails.add("no_deal")
        if len(deals) > 1:
            fails.add("many_deals")
        csm = c.get("csm")
        if csm is not None:
            st = (c.get("client_status") or "").upper()
            if expects_csm(c) and not csm:
                fails.add("no_csm")
            if st == "PENDING" and csm:
                fails.add("csm_pending")
            if len(csm) > 1:
                fails.add("many_csm")
        if len(comps) == 1:
            comp = companies.get(comps[0]) or {}
            if c.get("hubspot_owner_id") and comp.get("owner") and str(comp["owner"]) != str(c["hubspot_owner_id"]):
                fails.add("owner_mismatch")
            if c.get("verified_company_name") and _norm(comp.get("name")) != _norm(c["verified_company_name"]):
                fails.add("name_mismatch")
        if c.get("kyc_id") and len(by_kyc.get(str(c["kyc_id"]).strip(), [])) > 1:
            fails.add("dup_kyc")
        if c.get("client_id") and len(by_client.get(str(c["client_id"]).split(".")[0], [])) > 1:
            fails.add("dup_client")
        if c.get("kyc_id") and not _kyc_ok(c["kyc_id"]):
            fails.add("bad_kyc")
        row = sheet_by_hs.get(cid)  # the sheet comparison is reported on Signups & activation, not as a HubSpot check
        if row is not None:
            for f, _, kind in COMPARE:
                sv = sheet_value(row, f)
                if compare_value(kind, sv, c.get(f)):
                    diffs[f] = (sv, c.get(f))
        out[cid] = {"fails": fails, "diffs": diffs, "row": row.get("row") if row else None}
    return out


# ================================================================ all HubSpot records (HubSpot health)
# Contacts are kept with short keys to keep the saved data small: about 280,000 of them.
C_KEYS = {"hubspot_owner_id": "o", "createdate": "c", "lifecyclestage": "lc", "hs_lead_status": "ls", "client_status": "st",
          "funnel_stage": "fs", "client_id": "cid", "verified_company_name": "vn", "associatedcompanyid": "co",
          "num_associated_deals": "nd", "num_contacted_notes": "na", "expected_monthly_spend": "sp", "cr_capital": "cap",
          "date_of_account_creation": "acct", "date_of_kyb_approved": "kyb", "date_of_amb_rejected": "aml", "date_of_card_order": "card",
          "wallet_top_up_approved_date": "wal", "date_of_first_transaction": "ftx", "lead_source": "src", "kyc_id": "kyc"}
LONG = {v: k for k, v in C_KEYS.items()}
HSH_VERSION = 6  # bump when new fields are read, so the next pull reads every record again (6: companies’ Expected Monthly Spend)
ALL_DEAL_PROPS = ["dealname", "dealstage", "pipeline", "hubspot_owner_id", "client_id", "crn", "createdate", "amount",
                  "first_transaction_date", "kyb_status_client_status"]


def long_view(c):
    """A short-key contact as the long property names expected() reads."""
    return {LONG.get(k, k): v for k, v in c.items()}


def _contact_short(p):
    out = {}
    for k, short in C_KEYS.items():
        v = p.get(k)
        if v in (None, ""):
            continue
        if k in ("num_associated_deals", "num_contacted_notes"):
            try:
                v = int(float(v))
            except ValueError:
                continue
            if not v:
                continue
        elif k == "createdate" or k.startswith("date_") or k.endswith("_date"):
            v = _day(v)
        elif k in ("client_id", "associatedcompanyid"):
            v = _id(v)
        elif k == "kyc_id":
            v = 1  # only whether the contact is the client’s own (KYC) contact
        out[short] = v
    return out


def pull_all(hs, cfg, old, full, since_ms, history_ms, progress=None):
    """Every contact (created since the dashboards’ start), company, deal and CSM record, with their links.
    A full read rebuilds everything; otherwise only records changed since since_ms are read and merged into old."""
    say = progress or (lambda m: None)
    old = old or {}
    full = full or not old.get("all_contacts") or old.get("ver") != HSH_VERSION  # new fields: read everything once
    contacts = {} if full else dict(old.get("all_contacts") or {})
    companies = {} if full else dict(old.get("all_companies") or {})
    deals = {} if full else dict(old.get("all_deals") or {})
    n = [0]

    def page_c(results):
        for r in results:
            contacts[str(r["id"])] = _contact_short(r.get("properties") or {})
        n[0] += len(results)
        say(f"HubSpot health: contacts, {n[0]:,} read")
    say("HubSpot health: reading contacts" + ("" if full else " that changed"))
    hs.search_each("contacts", [], list(C_KEYS), "createdate" if full else "lastmodifieddate", history_ms if full else since_ms, page_c)
    say("HubSpot health: reading companies" + ("" if full else " that changed"))
    for r in hs.search("companies", [], COMPANY_PROPS + ["expected_monthly_spend", "lifecyclestage", "client_status", "darb_first_transaction_date", "first_wallet_top_up", "first_card_order_date",
                                       "kyb_approved", "kyb_rejected", "last_transaction_date", "business_type", "number_of_active_cards", "first_csm"],
                       "createdate" if full else "hs_lastmodifieddate", 0 if full else since_ms):
        p = r.get("properties") or {}

        def num(k):
            try:
                return float(p.get(k)) if p.get(k) not in (None, "") else None
            except ValueError:
                return None
        companies[str(r["id"])] = {"name": p.get("name"), "owner": p.get("hubspot_owner_id"), "client_id": _id(p.get("client_id")),
                                   "crn": _id(p.get("crn__commercial_registration_number")), "funnel_stage": p.get("funnel_stage"),
                                   "created": _day(p.get("createdate")), "tier": p.get("client_tier") or None, "capital": num("cr_capital_sar"),
                                   "n_deals": int(num("num_associated_deals") or 0), "n_contacts": int(num("num_associated_contacts") or 0),
                                   "n_activities": int(num("num_contacted_notes") or 0), "last_activity": _day(p.get("notes_last_updated")),
                                   "lifecycle": p.get("lifecyclestage") or None, "kyb": p.get("client_status") or None,
                                   "ftx": _day(p.get("darb_first_transaction_date")), "wal": _day(p.get("first_wallet_top_up")),
                                   "card": _day(p.get("first_card_order_date")), "kyb_ok": _day(p.get("kyb_approved")),
                                   "kyb_no": _day(p.get("kyb_rejected")), "ltx": _day(p.get("last_transaction_date")),
                                   "btype": p.get("business_type") or None, "cards": int(num("number_of_active_cards") or 0),
                                   "first_csm": p.get("first_csm") or None, "spend": p.get("expected_monthly_spend") or None}
    say("HubSpot health: reading deals" + ("" if full else " that changed"))
    changed = []
    for r in hs.search("deals", [], ALL_DEAL_PROPS, "createdate" if full else "hs_lastmodifieddate", 0 if full else since_ms):
        p = r.get("properties") or {}
        did = str(r["id"])
        prev = deals.get(did) or {}
        deals[did] = {"name": p.get("dealname"), "stage": p.get("dealstage"), "pipeline": p.get("pipeline"), "owner": p.get("hubspot_owner_id"),
                      "client_id": _id(p.get("client_id")), "crn": _id(p.get("crn")), "created": _day(p.get("createdate")),
                      "ftx": _day(p.get("first_transaction_date")), "kyb": p.get("kyb_status_client_status") or None,
                      "companies": prev.get("companies", []), "contacts": prev.get("contacts", [])}
        changed.append(did)
    if changed:
        say(f"HubSpot health: linking {len(changed):,} deals")
        d2c, d2p = hs.associations("deals", "companies", changed), hs.associations("deals", "contacts", changed)
        for did in changed:
            deals[did]["companies"], deals[did]["contacts"] = d2c.get(did, []), d2p.get(did, [])
    # CSM records: few, so read in full with their links every time
    csms, csm_ok = {}, True
    csm_obj = cfg.get("csm_object")
    if csm_obj:
        say("HubSpot health: reading CSM records")
        try:
            for r in hs.search(csm_obj, [], CSM_PROPS, "hs_createdate", 0):
                p = r.get("properties") or {}

                def num(k):
                    try:
                        return float(p.get(k)) if p.get(k) not in (None, "") else None
                    except ValueError:
                        return None
                csms[str(r["id"])] = {"name": p.get("verified_company_name") or p.get("company_name"), "stage": p.get("csm_stage"),
                                      "owner": p.get("hubspot_owner_id"), "client_id": _id(p.get("client_id")),
                                      "crn": _id(p.get("crn__commercial_registration_number")), "created": _day(p.get("hs_createdate")),
                                      "tier": p.get("client_tier") or None, "capital": num("cr_capital_sar") if num("cr_capital_sar") is not None else num("capital_sar"),
                                      "tpv": num("monthly_tpv"), "spend_band": p.get("expected_monthly_spend") or None, "kyb": p.get("client_status") or None,
                                      "ftx": _day(p.get("first_transaction_date")), "ltx": _day(p.get("last_transaction_date")),
                                      "client_name": p.get("client") or None, "vname": p.get("verified_company_name") or None,
                                      "kyb_ok": _day(p.get("kyb_approved")), "card": _day(p.get("first_card_order_date")),
                                      "wal": _day(p.get("first_wallet_top_up")), "ctier": p.get("company_tier") or None}
            cids = list(csms)
            if cids:
                say(f"HubSpot health: linking {len(cids):,} CSM records")
                for key, to in (("companies", "companies"), ("deals", "deals"), ("contacts", "contacts")):
                    try:
                        got = hs.associations(csm_obj, to, cids)
                        for x in cids:
                            csms[x][key] = got.get(x, [])
                            csms[x]["n_" + key] = len(csms[x][key])
                    except Exception:
                        pass
                acts, ok = Counter(), False
                for to in ENGAGEMENTS:
                    try:
                        got = hs.associations(csm_obj, to, cids)
                        ok = True
                        for x, lst in got.items():
                            acts[x] += len(lst)
                    except Exception:
                        pass
                if ok:
                    for x in cids:
                        csms[x]["n_activities"] = acts.get(x, 0)
        except Exception:
            csm_ok, csms = False, {}
    return {"all_contacts": contacts, "all_companies": companies, "all_deals": deals, "csms": csms, "csm_available": csm_ok, "ver": HSH_VERSION}


CONTACT_CHECKS = [
    ("no_owner", "No contact owner", "Every contact needs an owner. Assign one."),
    ("no_company", "No company", "The contact isn’t linked to a company (no primary company)."),
    ("no_deal", "No deal (has an account)", "The contact has an account (an account created date or a client ID), but neither it nor any other contact of the same client has a deal."),
    ("many_deals", "More than one deal", "The contact is linked to several deals. Each client should have one."),
    ("no_csm", "No CSM record (KYB approved or ACTIVE)", "KYB is approved or the client is ACTIVE, but no contact of the client is linked to a CSM record."),
    ("csm_pending", "CSM record while PENDING", "A PENDING client shouldn’t be in CSM yet; the deal should be in KYB pending."),
    ("many_csm", "More than one CSM record", "Each client should have one CSM record."),
    ("owner_mismatch", "Company owner differs", "The contact owner and its company’s owner should be the same person."),
    ("name_mismatch", "Company name ≠ verified name", "The company should carry the contact’s verified company name."),
]


STAGE_RANK = {"lead": 0, "account": 1, "pending": 2, "kyb": 3, "card": 4, "wallet": 5, "active": 6, "suspended": 7, "rejected": 8}


def client_view(contacts, ids, rec=None):
    """The client’s situation for a company, deal or CSM record linked to several contacts.
    Uses the client’s own contact (the one with a KYC ID); without one, the linked contact that has gone furthest.
    The record’s own first transaction date and client status are added, so a team member’s contact
    (which the sync doesn’t fill with transaction dates) can’t make a client look less advanced than it is."""
    linked = [contacts[x] for x in ids or [] if x in contacts]
    if not linked and not (rec and (rec.get("ftx") or rec.get("kyb"))):
        return None, None
    own = [c for c in linked if c.get("kyc")]
    pool = own or linked
    best = max(pool, key=lambda c: STAGE_RANK.get(expected(long_view(c))["key"], 0), default={})
    lv = long_view(best)
    if rec:
        if rec.get("ftx") and not lv.get("date_of_first_transaction"):
            lv["date_of_first_transaction"] = rec["ftx"]
        if rec.get("kyb") and not lv.get("client_status"):
            lv["client_status"] = rec["kyb"]
    cid = next((x for x in ids or [] if x in contacts and contacts[x] is best), None)
    return lv, cid


STATUS_PRIORITY = ["ACTIVE", "SUSPENDED", "OFFBOARDED", "PENDING", "REJECTED"]
FUNNEL_PRIORITY = ["Transaction Done", "Wallet Funded", "Card Ordered", "Account Created", "Nafath Verified", "AML Rejected", "CRN"]
_MERGE_DATES = ["date_of_first_transaction", "wallet_top_up_approved_date", "date_of_card_order", "date_of_kyb_approved", "date_of_account_creation"]


def company_view(company, contacts_list, rec=None):
    """The client’s situation, company first: the company record carries the client’s ID, KYB status and every
    milestone date (KYB approved or rejected, first card order, first wallet top-up, first transaction). Whatever the
    company lacks is filled from its contacts (each KYC record counts, whoever got furthest) and the deal’s or CSM
    record’s own facts."""
    lv = {}
    company = company or {}
    for short, long in (("ftx", "date_of_first_transaction"), ("wal", "wallet_top_up_approved_date"), ("card", "date_of_card_order"),
                        ("kyb_ok", "date_of_kyb_approved")):
        if company.get(short):
            lv[long] = company[short]
    if company.get("client_id"):
        lv["client_id"] = company["client_id"]
    for c in contacts_list:
        lc = long_view(c)
        for k in _MERGE_DATES:
            if lc.get(k) and not lv.get(k):  # only what the company doesn’t already say
                lv[k] = lc[k]
        if lc.get("client_id") and not lv.get("client_id"):
            lv["client_id"] = lc["client_id"]
    statuses = [long_view(c).get("client_status") for c in contacts_list] + [(company or {}).get("kyb"), (rec or {}).get("kyb")]
    statuses = [str(x).upper() for x in statuses if x]
    if (company or {}).get("kyb"):
        lv["client_status"] = str(company["kyb"]).upper()  # the company’s own status wins
    elif statuses:
        lv["client_status"] = min(statuses, key=lambda x: STATUS_PRIORITY.index(x) if x in STATUS_PRIORITY else 99)
    for short, long in (("ftx", "date_of_first_transaction"), ("wal", "wallet_top_up_approved_date"), ("card", "date_of_card_order")):
        if (rec or {}).get(short) and not lv.get(long):
            lv[long] = rec[short]
    # rejected only when the client as a whole is rejected (another KYC record of the same company may have gone through)
    if (lv.get("client_status") == "REJECTED" or (company.get("kyb_no") and not company.get("kyb"))) and not lv.get("date_of_first_transaction"):
        lv["client_status"] = "REJECTED"
        lv["date_of_amb_rejected"] = company.get("kyb_no") or "rejected"
    funnels = [c.get("fs") for c in contacts_list if c.get("fs")]
    if lv.get("date_of_first_transaction"):  # the company’s or any contact’s first transaction
        funnels.append("Transaction Done")
    elif lv.get("wallet_top_up_approved_date"):
        funnels.append("Wallet Funded")
    elif lv.get("date_of_card_order"):
        funnels.append("Card Ordered")
    if funnels:
        lv["funnel_stage"] = min(funnels, key=lambda f: FUNNEL_PRIORITY.index(f) if f in FUNNEL_PRIORITY else 99)
    return lv if (lv or contacts_list) else None


# The “CSM - Active - Churn” workflow: after the first transaction, the CSM stage follows the last transaction date
CHURN_STEPS = [(30, "Churned (30+ Days)"), (14, "Churn Risk (14+ Days)"), (3, "Churn Risk (3+ Days)"), (-1, "Active/Healthy")]


def churn_stages(last_day, today=None):
    """The CSM stage(s) the workflow would set for this last transaction date. Within a day of a boundary both
    neighbouring stages are accepted, because the workflow runs on a schedule. None when there’s no date."""
    from datetime import date as _date
    if not last_day:
        return None
    today = today or _date.today()
    try:
        days = (today - _date.fromisoformat(last_day)).days
    except ValueError:
        return None
    ok = set()
    for d in (days - 1, days, days + 1):
        for limit, stage in CHURN_STEPS:
            if d > limit:
                ok.add(stage)
                break
    return ok


# “CSM creation”: who gets a new CSM record, by client tier
CSM_ROTA = {"KA": {"95468185", "95792304"}, "SMB": {"97126628", "92326336", "100193718", "91182504"}}


def csm_expected(r, comp):
    """The CSM stage the workflows set, from the CSM record’s own fields (the company’s where the CSM record lacks one):
    “kyb non active CSM”: KYB status not ACTIVE → Customer Lost (owner CSM Darbpay).
    “Set CSM Status”: first transaction → Active/Healthy, else first wallet top-up → Wallet Funded,
                      else first card order → First Card Ordered, else KYB approved → KYB Approved.
    “CSM - Active - Churn”: after the first transaction, the stage follows the last transaction date."""
    comp = comp or {}
    get = lambda k: r.get(k) or comp.get(k)
    status = str(get("kyb") or "").upper()
    if status and status != "ACTIVE":
        return {"key": "lost", "label": f"KYB status {status}", "csm": {"Customer Lost"}, "deal": None, "csm_needed": False, "owner": "CSM Darbpay"}
    if get("ftx"):
        last = get("ltx")
        return {"key": "active", "label": "First transaction made", "csm": churn_stages(last) or {"Active/Healthy"}, "deal": None, "csm_needed": True, "last_tx": last}
    if get("wal"):
        return {"key": "wallet", "label": "Wallet topped up", "csm": {"Wallet Funded"}, "deal": None, "csm_needed": True}
    if get("card"):
        return {"key": "card", "label": "Card ordered", "csm": {"First Card Ordered"}, "deal": None, "csm_needed": True}
    if get("kyb_ok"):
        return {"key": "kyb", "label": "KYB approved", "csm": {"KYB Completed"}, "deal": None, "csm_needed": True}
    return None


def tier_rule(r):
    """The Client Tier a company should have: KA when CR Capital (SAR) is 15M or more or Expected Monthly Spend is over SAR 200,000;
    SMB when neither, as long as one of the two is known; None when both are empty."""
    cap, spend = r.get("capital"), str(r.get("spend") or "").upper()
    if (cap is not None and cap >= 15_000_000) or spend == "OVER_200K":
        return "KA"
    if cap is not None or spend in ("UNDER_100K", "BETWEEN_100K_200K"):
        return "SMB"
    return None


def evaluate_all(hsh, owners=None, owner_teams=None, csm_teams=None):
    """Checks for every contact, company, deal and CSM record. Returns {"contacts": {id: set}, "companies": ..., ...}
    plus the links used by the reports."""
    contacts = hsh.get("all_contacts") or {}
    companies = hsh.get("all_companies") or {}
    deals = hsh.get("all_deals") or {}
    csms = hsh.get("csms") or {}
    c2m = {}
    for mid, m in csms.items():
        for cid in m.get("contacts") or []:
            c2m.setdefault(cid, []).append(mid)
    c2d = {}
    for did, d in deals.items():
        for cid in d.get("contacts") or []:
            c2d.setdefault(cid, []).append(did)
    comp_contacts = {}
    for cid, c in contacts.items():
        if c.get("co"):
            comp_contacts.setdefault(c["co"], []).append(cid)
    comp_csm, comp_deal = Counter(), Counter()
    for m in csms.values():
        for x in m.get("companies") or []:
            comp_csm[x] += 1
    for d in deals.values():
        for x in d.get("companies") or []:
            comp_deal[x] += 1
    by_client = Counter(c["cid"] for c in contacts.values() if c.get("cid") and c.get("kyc"))  # the clients’ own contacts
    # a client’s deals and CSM records count for every contact of that client (team members share them)
    client_deals, client_csms = Counter(), Counter()
    for cid, c in contacts.items():
        if c.get("cid"):
            client_deals[c["cid"]] += max(c.get("nd") or 0, len(c2d.get(cid, [])))
            client_csms[c["cid"]] += len(c2m.get(cid, []))
    res_c = {}
    for cid, c in contacts.items():
        f = set()
        lv = long_view(c)
        exp = expected(lv)
        if not c.get("o"):
            f.add("no_owner")
        if not c.get("co"):
            f.add("no_company")
        nd = max(c.get("nd") or 0, len(c2d.get(cid, [])))
        co = c.get("co")
        company_has_deal = bool(co and (comp_deal[co] or (companies.get(co) or {}).get("n_deals")))
        if expects_deal(lv) and not nd and not company_has_deal and not (c.get("cid") and client_deals[c["cid"]]):
            f.add("no_deal")
        if nd > 1:
            f.add("many_deals")
        if hsh.get("csm_available"):
            ms = c2m.get(cid, [])
            if exp["csm_needed"] and not ms and not (co and comp_csm[co]) and not (c.get("cid") and client_csms[c["cid"]]):
                f.add("no_csm")
            if (c.get("st") or "").upper() == "PENDING" and ms:
                f.add("csm_pending")
            if len(ms) > 1:
                f.add("many_csm")
        comp = companies.get(c.get("co") or "")
        if comp:
            if c.get("o") and comp.get("owner") and str(comp["owner"]) != str(c["o"]):
                f.add("owner_mismatch")
            if c.get("vn") and _norm(comp.get("name")) != _norm(c["vn"]):
                f.add("name_mismatch")
        res_c[cid] = f
    out = {"contacts": res_c, "c2m": c2m, "c2d": c2d}
    name_of = lambda m: _norm(m.get("client_name") or m.get("vname") or m.get("name"))
    by_name = Counter(name_of(m) for m in csms.values() if name_of(m))
    for m in csms.values():
        m["_dup_name"] = bool(name_of(m) and by_name[name_of(m)] > 1)
    # companies, deals and CSM records, checked against the contact they belong to
    for obj, recs in (("companies", companies), ("deals", deals), ("csms", csms)):
        same = (lambda r: r.get("pipeline") == BD_PIPELINE) if obj == "deals" else (lambda r: True)  # duplicates count within the BD pipeline
        by_cl = Counter(r.get("client_id") for r in recs.values() if r.get("client_id") and same(r))
        by_crn = Counter(r.get("crn") for r in recs.values() if r.get("crn") and same(r))
        res = {}
        for rid, r in recs.items():
            fails = set()
            if obj == "companies":
                comp_id = rid
            else:
                comp_id = next((x for x in (r.get("companies") or []) if x in companies), None)
            if comp_id:
                links = comp_contacts.get(comp_id, [])
                lv = company_view(companies.get(comp_id), [contacts[x] for x in links], r if obj != "companies" else None)
                cid = next(iter(sorted(links, key=lambda x: -STAGE_RANK.get(expected(long_view(contacts[x]))["key"], 0))), None)
            else:
                links = r.get("contacts") or []
                lv, cid = client_view(contacts, links, r if obj != "companies" else None)
            c = contacts.get(cid) if cid else None
            exp = expected(lv) if lv else None
            is_client = bool(r.get("client_id") or r.get("crn") or (lv and expects_deal(lv)))
            if obj == "deals":
                is_client = is_client or r.get("stage") in CLIENT_DEAL_STAGES
            if not r.get("owner"):
                fails.add("no_owner")
            if is_client and not r.get("client_id"):
                fails.add("no_client_id")
            if is_client and not r.get("crn"):
                fails.add("no_crn")
            if r.get("client_id") and same(r) and by_cl[r["client_id"]] > 1:
                fails.add("dup_client")
            if r.get("crn") and same(r) and by_crn[r["crn"]] > 1:
                fails.add("dup_crn")
            if obj == "companies":
                if not r.get("n_contacts") and cid is None:
                    fails.add("no_contact")
                if hsh.get("csm_available") and r.get("kyb_ok") and str(r.get("kyb") or "").upper() == "ACTIVE" and not comp_csm[rid]:
                    fails.add("no_csm")
                rule = tier_rule(r)
                tier = str(r.get("tier") or "").upper()
                if rule == "KA" and tier == "SMB":
                    fails.add("tier_ka")
                elif rule == "SMB" and tier == "KA":
                    fails.add("tier_smb")
                elif rule and tier not in ("KA", "SMB"):
                    fails.add("tier_none")
                if c:
                    if c.get("o") and r.get("owner") and str(r["owner"]) != str(c["o"]):
                        fails.add("owner_mismatch")
                    if c.get("vn") and _norm(r.get("name")) != _norm(c["vn"]):
                        fails.add("name_mismatch")
                    if lv and lv.get("funnel_stage") and (r.get("funnel_stage") or "") != lv["funnel_stage"]:
                        fails.add("stage_mismatch")
            elif obj == "deals":
                if not r.get("contacts"):
                    fails.add("no_contact")
                if not r.get("companies"):
                    fails.add("no_company")
                if r.get("pipeline") == BD_PIPELINE and exp and exp["deal"] and r.get("stage") not in exp["deal"] and deal_stage_checked(r, lv, exp):
                    fails.add("stage_mismatch")
            else:  # CSM records, by the CSM workflows
                comp = companies.get(comp_id) if comp_id else None
                exp = csm_expected(r, comp)
                if not r.get("contacts"):
                    fails.add("no_contact")
                if not r.get("companies"):
                    fails.add("no_company")
                if not r.get("deals"):
                    fails.add("no_deal")
                if exp and r.get("stage") not in exp["csm"]:
                    # a CSM marking a client Customer Lost is a decision: reported on its own, not as a wrong stage
                    fails.add("lost_but_active" if r.get("stage") == "Customer Lost" else "stage_mismatch")
                oname = (owners or {}).get(str(r.get("owner") or ""), "")
                if exp and exp["key"] == "lost" and owners is not None and oname.strip().lower() != "csm darbpay":
                    fails.add("lost_owner")
                if r.get("owner") and owner_teams is not None and csm_teams:
                    if not (set(owner_teams.get(str(r["owner"])) or []) & set(csm_teams)):
                        fails.add("not_csm_team")
                if r.get("_dup_name"):
                    fails.add("dup_name")
                if r.get("vname") and _norm(r.get("client_name")) != _norm(r["vname"]):
                    fails.add("name_mismatch")
                if comp is not None and r.get("owner") and not comp.get("first_csm"):
                    fails.add("no_first_csm")
            res[rid] = {"fails": fails, "contact": cid, "expected": exp}
        out[obj] = res
    return out



def pull_synced(hs, progress=None):
    """The contacts the BigQuery sync manages (with a KYC ID), with every synced field: used only for
    Signups & activation → Sheet vs HubSpot."""
    (progress or (lambda m: None))("Reading the synced contacts for the sheet comparison")
    out = {}
    for r in hs.search("contacts", [{"propertyName": "kyc_id", "operator": "HAS_PROPERTY"}], CONTACT_PROPS, "createdate", 0):
        p = r.get("properties") or {}
        rec = {k: p.get(k) for k in CONTACT_PROPS if p.get(k) not in (None, "") and k not in ("email", "client_email", "firstname", "lastname")}
        for k in list(rec):
            if k.startswith("date_") or k.endswith("_date") or k.endswith("_at") or k == "createdate":
                rec[k] = _day(rec[k])
        out[str(r["id"])] = rec
    return out



def csm_duplicates(csms):
    """Duplicate groups among CSM records: [(kind, value, [record ids])], biggest first."""
    groups = []
    for kind, key in (("Client ID", lambda m: m.get("client_id")), ("CRN", lambda m: m.get("crn")),
                      ("Name", lambda m: _norm(m.get("client_name") or m.get("vname") or m.get("name")))):
        by = {}
        for rid, m in csms.items():
            k = key(m)
            if k:
                by.setdefault(k, []).append(rid)
        for k, ids in by.items():
            if len(ids) > 1:
                shown = next((csms[i].get("client_name") or csms[i].get("vname") or csms[i].get("name") for i in ids), k) if kind == "Name" else k
                groups.append((kind, k, shown, sorted(ids)))
    return sorted(groups, key=lambda g: (-len(g[3]), g[0], g[2]))
