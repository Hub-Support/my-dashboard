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
from datetime import datetime, timezone

CONTACT_PROPS = ["kyc_id", "client_id", "national_unified_number", "verified_company_name", "firstname", "lastname", "email",
                 "client_email", "hubspot_owner_id", "createdate", "client_status", "client_status_reason", "user_role",
                 "business_type", "funnel_stage", "cr_capital", "capital", "expected_monthly_spend", "product_adoption",
                 "mcc_categories", "code_used_at_signup", "referring_partner_name", "assigned_partner_code",
                 "date_of_account_creation", "date_of_owner_nafath_verified", "date_of_kyb_approved", "date_of_amb_rejected",
                 "date_of_card_order", "expense_card_order_date", "date_of_wallet_top_up", "wallet_top_up_approved_date",
                 "date_of_first_transaction", "last_transaction_date", "registration_date", "client_status_changed_at"]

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
        rec = {k: p.get(k) for k in CONTACT_PROPS if p.get(k) not in (None, "")}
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
    comp_ids = sorted({x for rec in contacts.values() for x in rec["companies"]})
    say(f"HubSpot health: reading {len(comp_ids):,} companies")
    companies = {}
    for r in hs.batch_read("companies", comp_ids, ["name", "hubspot_owner_id"]):
        p = r.get("properties") or {}
        companies[str(r["id"])] = {"name": p.get("name"), "owner": p.get("hubspot_owner_id")}
    return {"contacts": contacts, "companies": companies, "csm_available": to_csm is not None}


# ---------------------------------------------------------------- the rules
def _norm(s):
    return re.sub(r"[^\w]+", " ", str(s or "")).strip().casefold()


def _kyc_ok(k):
    return bool(re.fullmatch(r"c[a-z0-9]{20,30}", str(k or "").strip()))


def expects_deal(c):
    return bool(c.get("date_of_account_creation") or c.get("client_id"))


def expects_csm(c):
    st = (c.get("client_status") or "").upper()
    return st != "PENDING" and bool(c.get("date_of_kyb_approved") or st == "ACTIVE")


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
    ("not_in_sheet", "Not in the data sheet", "No row of the client data sheet points to this contact (its HubSpot Record ID)."),
    ("sheet_diff", "Differs from the data sheet", "At least one synced field differs from the client data sheet."),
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
        row = sheet_by_hs.get(cid)
        if sheet_rows and row is None:
            fails.add("not_in_sheet")
        if row is not None:
            for f, _, kind in COMPARE:
                sv = sheet_value(row, f)
                if compare_value(kind, sv, c.get(f)):
                    diffs[f] = (sv, c.get(f))
            if diffs:
                fails.add("sheet_diff")
        out[cid] = {"fails": fails, "diffs": diffs, "row": row.get("row") if row else None}
    return out
