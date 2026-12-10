"""Signups & activation: the client data sheet (one row per signup), read from a Google Sheet tab published as CSV.

Setting (Railway variable): SIGNUP_SHEET_CSV_URL, the tab’s “Publish to web” CSV link.
Personal columns (names, email, phone, KYC ID, CRN, national number, client ID, company name) are dropped on reading and
never stored, whichever tab the link points to. Sync bookkeeping columns are ignored too.
"""
import csv
import io
import os
import re
from datetime import date, datetime, timedelta

import requests

PERSONAL = {"crn", "email", "firstname", "lastname", "phone", "kyc_id", "national_unified_number", "client_id", "verified_company_name",
            "client_status_reason_description", "organizationmember"}
BOOKKEEPING = {"run time", "props synced", "missing props", "dry_run", "sync errors", "action", "hubspot synced at",
               "identity conflict attempts", "identity collision", "x`", ""}
# The column with the HubSpot contact ID, under any of its usual names (spaces, case and underscores ignored)
HS_ID_COLUMNS = {"hubspotrecordid", "hubspotid", "hubspotcontactid", "hsobjectid", "hsid", "recordid", "contactid", "hubspotobjectid"}
# Milestones, in funnel order: (column, label)
MILESTONES = [("date_of_account_creation", "Signed up"), ("date_of_owner_nafath_verified", "Nafath verified"),
              ("date_of_kyb_complete", "KYB completed"), ("date_of_kyb_approved", "KYB approved"), ("date_of_amb_rejected", "AML rejected"),
              ("date_of_card_order", "Card ordered"), ("expense_card_order_date", "Expense card ordered"), ("fleet_card_order_date", "Fleet card ordered"),
              ("ads_card_order_date", "Ads card ordered"), ("date_of_wallet_top_up", "Wallet topped up"),
              ("wallet_top_up_approved_date", "Top-up approved"), ("date_of_first_transaction", "First transaction"),
              ("last_transaction_date", "Last transaction")]
HIDDEN = {"date_of_kyb_complete", "fleet_card_order_date", "ads_card_order_date",  # almost always empty
          "expense_card_order_date", "date_of_wallet_top_up"}  # near-duplicates of Card ordered and Top-up approved  # almost always empty in the sheet, so not shown
CATEGORIES = [("client_status", "Client status"), ("funnel_stage", "Funnel stage"), ("business_type", "Business type"), ("user_role", "User role"),
              ("client_status_reason", "Status reason"), ("product_adoption", "Product adoption"), ("mcc_categories", "MCC categories"),
              ("code_used_at_signup", "Signup code"), ("referring_partner_name", "Referring partner"), ("assigned_partner_code", "Assigned partner code")]
MULTI = {"product_adoption", "mcc_categories"}  # values separated by ;
AMOUNTS = [("cr_capital", "CR capital"), ("expected_monthly_spend", "Expected monthly spend"), ("capital", "Capital")]


class SheetError(RuntimeError):
    pass


def configured():
    return bool(os.environ.get("SIGNUP_SHEET_CSV_URL", "").strip())


def _date_order(values):
    """'dmy' or 'mdy' for a column of a/b/yyyy dates: a first part above 12 means day first, a second part above 12 month first."""
    for v in values:
        m = re.match(r"\s*(\d{1,2})/(\d{1,2})/\d{4}", v or "")
        if m:
            if int(m[1]) > 12:
                return "dmy"
            if int(m[2]) > 12:
                return "mdy"
    return os.environ.get("SHEET_DATE_ORDER", "mdy")


def to_day(v, order="mdy"):
    s = str(v or "").strip()
    if not s:
        return None
    try:
        f = float(s)
        if 20000 < f < 80000:  # a sheet serial number
            return (date(1899, 12, 30) + timedelta(days=int(f))).isoformat()
    except ValueError:
        pass
    m = re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        return f"{int(m[1]):04d}-{int(m[2]):02d}-{int(m[3]):02d}"
    m = re.match(r"(\d{1,2})/(\d{1,2})/(\d{4})", s)
    if m:
        a, b, y = int(m[1]), int(m[2]), int(m[3])
        d, mo = (a, b) if order == "dmy" else (b, a)
        try:
            return date(y, mo, d).isoformat()
        except ValueError:
            return None
    return None


def _amount(v):
    s = re.sub(r"[^\d.\-eE]", "", str(v or ""))
    try:
        return float(s) if s not in ("", "-", ".") else None
    except ValueError:
        return None


def parse(text):
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        return {"rows": [], "columns": []}
    head = [h.strip() for h in rows[0]]
    low = [h.lower() for h in head]
    keep = [i for i, h in enumerate(low) if h not in PERSONAL and h not in BOOKKEEPING and not h.startswith("legacy column")]
    if "date_of_account_creation" not in low:
        raise SheetError("The tab needs a date_of_account_creation column in its first row.")
    numbered = [(n, r) for n, r in enumerate(rows[1:], start=2) if any(c.strip() for c in r)]  # n = the row in the sheet
    body = [r for _, r in numbered]
    col = lambda i: [r[i] if i < len(r) else "" for r in body]
    date_cols = {i for i in keep if low[i].startswith("date_of") or low[i].endswith("_date") or low[i].endswith("_at") or low[i] == "registration_date"}
    order = {i: _date_order(col(i)) for i in date_cols}
    out = []
    for n, r in numbered:
        rec = {"row": n}
        for i in keep:
            v = (r[i] if i < len(r) else "").strip()
            h = low[i]
            if i in date_cols:
                rec[h] = to_day(v, order[i])
            elif h in MULTI:
                rec[h] = [x.strip() for x in v.split(";") if x.strip()]
            elif h in {a for a, _ in AMOUNTS}:
                if re.search(r"[A-Za-z]{2,}", v):  # a band such as BETWEEN_100K_200K, not a number
                    rec[h], rec[h + "_band"] = None, v.replace("_", " ").title()
                else:
                    rec[h] = _amount(v)
            elif re.sub(r"[^a-z]", "", h) in HS_ID_COLUMNS:
                rec["hs_id"] = re.sub(r"\D", "", v.split(".")[0]) or None
            else:
                rec[h] = v or None
        out.append(rec)
    return {"rows": out, "columns": [low[i] for i in keep]}


def check_in_hubspot(hs, rows):
    """{HubSpot ID from the sheet: "found" | "merged:<id it was merged into>" | "missing"}, checked live against HubSpot contacts."""
    ids = {r["hs_id"] for r in rows if r.get("hs_id")}
    out = {}
    for res in hs.batch_read("contacts", sorted(ids), ["hs_merged_object_ids"]):
        rid = str(res.get("id"))
        if rid in ids:
            out[rid] = "found"
        for m in str((res.get("properties") or {}).get("hs_merged_object_ids") or "").split(";"):
            m = m.strip()
            if m in ids and m not in out:
                out[m] = f"merged:{rid}"
    for i in ids:
        out.setdefault(i, "missing")
    return out


def sheet_row_url(row):
    """A link that opens the editable sheet at this row, when SIGNUP_SHEET_EDIT_URL (the tab’s normal link) is set."""
    url = os.environ.get("SIGNUP_SHEET_EDIT_URL", "").strip()
    m = re.match(r"^(https://docs\.google\.com/spreadsheets/d/[A-Za-z0-9_-]+)", url)
    if not m or not row:
        return None
    gid = re.search(r"[#&?]gid=(\d+)", url)
    return f"{m[1]}/edit#gid={gid[1] if gid else 0}&range=A{row}"


def read():
    url = os.environ.get("SIGNUP_SHEET_CSV_URL", "").strip()
    if not re.match(r"^https://docs\.google\.com/spreadsheets/", url):
        raise SheetError("SIGNUP_SHEET_CSV_URL must be the docs.google.com link from File → Share → Publish to web (CSV).")
    if "output=csv" not in url:
        raise SheetError("The link isn’t a CSV link. In Publish to web, pick the tab and Comma-separated values (.csv); the link ends in output=csv.")
    r = requests.get(url, timeout=90)
    if r.status_code in (401, 403, 404):
        raise SheetError("The published link didn’t open (it may be restricted to darbpay.com sign-in). Publish the tab without that restriction.")
    if not r.ok:
        raise SheetError(f"Google Sheets answered {r.status_code}.")
    if "text/html" in r.headers.get("Content-Type", ""):
        raise SheetError("That link opens a web page, not CSV. Use the CSV link of the tab.")
    return parse(r.content.decode("utf-8-sig"))
