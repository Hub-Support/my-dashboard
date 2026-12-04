"""Reads one tab of one Google Sheet with a service account (read-only). No Google libraries needed.

Settings (Railway variables), either the simple way:
  GOOGLE_SHEET_CSV_URL  the tab’s “Publish to web” CSV link (File → Share → Publish to web → the Spend tab → CSV)
or with a service account:
  GOOGLE_SA_JSON    the service account's JSON key, pasted whole (seal it)
  GOOGLE_SHEET_ID   the long ID in the sheet's address, between /d/ and /edit
  GOOGLE_SHEET_TAB  the tab to read, default "Spend"
"""
import json
import os
import re
import time
from datetime import date, timedelta
from urllib.parse import quote

import jwt
import requests

SCOPE = "https://www.googleapis.com/auth/spreadsheets.readonly"
_token = {"value": None, "exp": 0}


class SheetError(RuntimeError):
    pass


def configured():
    return bool(os.environ.get("GOOGLE_SHEET_CSV_URL", "").strip()) or \
        bool(os.environ.get("GOOGLE_SA_JSON", "").strip() and os.environ.get("GOOGLE_SHEET_ID", "").strip())


def _read_csv_link(url):
    """Reads a sheet tab published to the web as CSV. Only docs.google.com links are accepted."""
    import csv
    import io
    if not re.match(r"^https://docs\.google\.com/spreadsheets/", url):
        raise SheetError("GOOGLE_SHEET_CSV_URL must be the docs.google.com link from File → Share → Publish to web (CSV).")
    r = requests.get(url, timeout=60)
    if r.status_code in (401, 403, 404):
        raise SheetError("The published CSV link didn’t open. Publish the Spend tab again (File → Share → Publish to web → CSV) and copy the new link.")
    if not r.ok:
        raise SheetError(f"Google Sheets answered {r.status_code}.")
    if "text/html" in r.headers.get("Content-Type", ""):
        raise SheetError("That link opens a web page, not CSV. In Publish to web, pick the Spend tab and Comma-separated values (.csv).")
    rows = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
    return rows


def _access_token():
    if _token["value"] and time.time() < _token["exp"] - 60:
        return _token["value"]
    try:
        sa = json.loads(os.environ["GOOGLE_SA_JSON"])
        email, key = sa["client_email"], sa["private_key"]
    except (KeyError, ValueError) as e:
        raise SheetError("GOOGLE_SA_JSON isn’t a valid service-account key. Paste the whole .json file’s contents.") from e
    now = int(time.time())
    assertion = jwt.encode({"iss": email, "scope": SCOPE, "aud": "https://oauth2.googleapis.com/token", "iat": now, "exp": now + 3600},
                           key, algorithm="RS256")
    r = requests.post("https://oauth2.googleapis.com/token", timeout=30,
                      data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion})
    if not r.ok:
        raise SheetError(f"Google refused the service-account key ({r.status_code}). Check GOOGLE_SA_JSON.")
    j = r.json()
    _token.update(value=j["access_token"], exp=now + int(j.get("expires_in", 3600)))
    return _token["value"]


def read_values():
    link = os.environ.get("GOOGLE_SHEET_CSV_URL", "").strip()
    if link:
        return _read_csv_link(link)
    sheet_id = os.environ["GOOGLE_SHEET_ID"].strip()
    tab = os.environ.get("GOOGLE_SHEET_TAB", "Spend").strip() or "Spend"
    url = f"https://sheets.googleapis.com/v4/spreadsheets/{quote(sheet_id)}/values/{quote(tab)}"
    r = requests.get(url, timeout=60, headers={"Authorization": f"Bearer {_access_token()}"},
                     params={"valueRenderOption": "UNFORMATTED_VALUE", "dateTimeRenderOption": "SERIAL_NUMBER"})
    if r.status_code == 403:
        raise SheetError("The sheet isn’t shared with the service account. Share it with the service account’s email as Viewer.")
    if r.status_code == 404:
        raise SheetError("Sheet not found. Check GOOGLE_SHEET_ID.")
    if r.status_code == 400:
        raise SheetError(f"Couldn’t read the tab “{tab}”. Check the tab name (GOOGLE_SHEET_TAB).")
    if not r.ok:
        raise SheetError(f"Google Sheets answered {r.status_code}.")
    return r.json().get("values", [])


# ---------------------------------------------------------------- parsing spend rows
def _to_date(v):
    """A sheet date (serial number or YYYY-MM-DD / YYYY-MM text) -> date, or None."""
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        return date(1899, 12, 30) + timedelta(days=int(v))
    s = str(v).strip()
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        return date(int(m[1]), int(m[2]), int(m[3]))
    m = re.fullmatch(r"(\d{4})-(\d{1,2})", s)
    if m:
        return date(int(m[1]), int(m[2]), 1)
    return None


def _month_end(d):
    return (d.replace(day=1) + timedelta(days=32)).replace(day=1) - timedelta(days=1)


def _money(v):
    if isinstance(v, (int, float)):
        return float(v)
    s = re.sub(r"[^\d.\-]", "", str(v or ""))
    try:
        return float(s) if s not in ("", "-", ".") else None
    except ValueError:
        return None


def parse_spend(values):
    """Rows of From/To/Channel/Spend (or Date, Week or Month instead of From/To) -> list of dicts, plus skipped-row count."""
    if not values:
        return [], 0
    head = [str(h).strip().lower() for h in values[0]]

    def col(*names):
        for n in names:
            for i, h in enumerate(head):
                if h == n or h.startswith(n + " ") or h.startswith(n + "("):
                    return i
        return None

    c_from, c_to = col("from", "start date", "start"), col("to", "end date", "end")
    c_date, c_week, c_month = col("date", "day"), col("week", "week start"), col("month")
    c_chan, c_spend = col("channel", "lead source", "source"), col("spend", "cost", "amount")
    if c_chan is None or c_spend is None:
        raise SheetError("The Spend tab needs a Channel column and a Spend column in its first row.")
    get = lambda row, i: row[i] if i is not None and i < len(row) else None
    out, skipped = [], 0
    for row in values[1:]:
        chan, spend = str(get(row, c_chan) or "").strip(), _money(get(row, c_spend))
        if not chan and spend is None:
            continue
        start = end = None
        if _to_date(get(row, c_from)) and _to_date(get(row, c_to)):
            start, end = _to_date(get(row, c_from)), _to_date(get(row, c_to))
        elif _to_date(get(row, c_date)):
            start = end = _to_date(get(row, c_date))
        elif _to_date(get(row, c_week)):
            start = _to_date(get(row, c_week)); end = start + timedelta(days=6)
        elif _to_date(get(row, c_month)):
            start = _to_date(get(row, c_month)).replace(day=1); end = _month_end(start)
        if not chan or spend is None or not start or end < start:
            skipped += 1
            continue
        out.append({"from": start.isoformat(), "to": end.isoformat(), "channel": chan, "spend": spend})
    return out, skipped


def read_spend():
    return parse_spend(read_values())
