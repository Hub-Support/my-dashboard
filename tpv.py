"""TPV for CSM accounts, from each CSM record’s own TPV fields (synced from the payment system for the client ID):

  This/Last Week TPV, This/Last Month TPV, This/Last Quarter TPV, This/Last Year TPV (calendar periods, Asia/Riyadh),
  All Time TPV and Last 30 Days TPV.

HubSpot only holds the current and the previous period, so the history of completed periods is built two ways:
  * every pull saves each company’s “Last …” value under that period’s start date;
  * on a full pull, HubSpot’s own change history of the “Last …” fields is read, so earlier periods fill in too.
Saved history is kept across pulls and rebuilds.
"""
from datetime import date, datetime, timedelta

PERIODS = {"week": "Week", "month": "Month", "quarter": "Quarter", "year": "Year"}
# metric → (field for the current period, field for the previous period, stored as)
METRICS = {"tpv": ("this_{p}_tpv", "last_{p}_tpv"), "tx": ("this_{p}_transactions", "last_{p}_transactions"), "auth": ("this_{p}_auth_rate", "last_{p}_auth_rate")}
TPV_PROPS = {p: (f"this_{p}_tpv", f"last_{p}_tpv") for p in PERIODS}
CSM_PROPS = ["verified_company_name", "client", "company_name", "client_id", "crn__commercial_registration_number", "all_time_tpv", "last_30_days_tpv",
             "all_time_transactions", "last_30_days_transactions",
             # rolling 15 days, written by the payment sync
             "last_15_days_tpv", "previous_15_days_tpv", "last_15_days_transactions", "previous_15_days_transactions",
             "last_15_days_auth_rate", "previous_15_days_auth_rate",
             # rolling 7 days (TPV only)
             "last_7_days_tpv", "previous_7_days_tpv"] + \
            [f.format(p=p) for m in METRICS.values() for f in m for p in PERIODS]
SOURCE = "csm-v2"  # where the saved history came from; history saved from another source is dropped
DAILY_DAYS = 45      # how many days of daily All Time TPV / transactions to keep (rolling 15 days over the 15 before need 30)
DAILY_V = 2          # bump to start the daily values again (2: the first pull wrongly trusted HubSpot’s short history)


def _day(ts, tz):
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone(tz).date()
    except ValueError:
        return None


def _trim_daily(daily, today):
    """Keep the last DAILY_DAYS days, plus the last value before them (moved to the cut-off day) so earlier totals stay known."""
    cut = (today - timedelta(days=DAILY_DAYS)).isoformat()
    out = {}
    for mid, days in daily.items():
        keep = {d: v for d, v in days.items() if d >= cut}
        before = [d for d in days if d < cut]
        if before:
            keep.setdefault(cut, days[max(before)])
        out[mid] = keep
    return out


def as_of(days, day, since=None):
    """All Time [TPV, transactions] at the end of a day: the latest value saved on or before it. With nothing saved by then:
    [0, 0] if the day is on or after `since` (the account had no TPV yet while we were already saving), else None (unknown)."""
    best = None
    for d in days or {}:
        if d <= day and (best is None or d > best):
            best = d
    if best:
        return days[best]
    return [0, 0] if since and day >= since else None


def rolling(daily, mid, today, n=14, since=None):
    """TPV and transactions over the last n days and the n days before them, from the daily All Time values.
    Returns (this tpv, this tx, previous tpv, previous tx); a part is None when the day it starts on isn’t known yet."""
    days = daily.get(mid) or {}
    t0, t1, t2 = today.isoformat(), (today - timedelta(days=n)).isoformat(), (today - timedelta(days=2 * n)).isoformat()
    a, b, c = as_of(days, t0, since), as_of(days, t1, since), as_of(days, t2, since)
    cur = (a[0] - b[0], a[1] - b[1]) if a and b else (None, None)
    prev = (b[0] - c[0], b[1] - c[1]) if b and c else (None, None)
    return (*cur, *prev)


def period_start(d, p, week_starts_on="sunday"):
    """The first day of the calendar period that contains day d."""
    if p == "week":
        shift = (d.weekday() + 1) % 7 if week_starts_on == "sunday" else d.weekday()
        return d - timedelta(days=shift)
    if p == "month":
        return d.replace(day=1)
    if p == "quarter":
        return date(d.year, 3 * ((d.month - 1) // 3) + 1, 1)
    return date(d.year, 1, 1)


def previous_start(start, p):
    if p == "week":
        return start - timedelta(days=7)
    if p == "month":
        return (start - timedelta(days=1)).replace(day=1)
    if p == "quarter":
        m = start.month - 3
        return date(start.year - (m < 1), m + 12 if m < 1 else m, 1)
    return date(start.year - 1, 1, 1)


def label(start, p):
    s = date.fromisoformat(start) if isinstance(start, str) else start
    if p == "week":
        return f"Week of {s.strftime('%d %b %Y')}"
    if p == "month":
        return s.strftime("%b %Y")
    if p == "quarter":
        return f"Q{(s.month - 1) // 3 + 1} {s.year}"
    return str(s.year)


def _num(v):
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _id(v):
    s = str(v or "").strip()
    s = s[:-2] if s.endswith(".0") else s
    return s or None


def pull(hs, csm_obj, csm_ids, old, full, tz, week_starts_on, progress=None):
    """TPV of the CSM accounts, read from each CSM record’s own TPV fields.
    {"records": {csm id: {...current values}}, "series": {period: {csm id: {period start: TPV}}}, "read_at": day, "source": SOURCE}"""
    say = progress or (lambda m: None)
    old = old or {}
    keep = old.get("source") == SOURCE
    # history per metric: series (TPV), series_tx (transactions), series_auth (auth rate) → {period: {csm id: {period start: value}}}
    skey = {"tpv": "series", "tx": "series_tx", "auth": "series_auth"}
    hist_all = {m: {p: ({c: dict(v) for c, v in (old.get(skey[m]) or {}).get(p, {}).items()} if keep else {}) for p in PERIODS} for m in METRICS}
    series = hist_all["tpv"]
    ids = sorted(str(x) for x in csm_ids)
    say(f"TPV: reading {len(ids):,} CSM accounts")
    today = datetime.now(tz).date()
    records = {}
    same = keep and old.get("daily_v") == DAILY_V
    daily = {c: dict(v) for c, v in (old.get("daily") or {}).items()} if same else {}
    daily_from = (old.get("daily_from") if same else None) or today.isoformat()  # the first day the daily values can be trusted
    for r in hs.batch_read(csm_obj, ids, CSM_PROPS):
        p = r.get("properties") or {}
        mid = str(r["id"])
        rec = {"name": p.get("verified_company_name") or p.get("client") or p.get("company_name"), "client_id": _id(p.get("client_id")),
               "crn": _id(p.get("crn__commercial_registration_number")), "all": _num(p.get("all_time_tpv")), "d30": _num(p.get("last_30_days_tpv")),
               "all_tx": _num(p.get("all_time_transactions")), "d30_tx": _num(p.get("last_30_days_transactions")),
               "d7": {"t": _num(p.get("last_7_days_tpv")), "p": _num(p.get("previous_7_days_tpv"))},
               "d15": {"t": _num(p.get("last_15_days_tpv")), "p": _num(p.get("previous_15_days_tpv")), "tx": _num(p.get("last_15_days_transactions")),
                       "px": _num(p.get("previous_15_days_transactions")), "auth": _num(p.get("last_15_days_auth_rate")),
                       "pauth": _num(p.get("previous_15_days_auth_rate"))}}
        for per in PERIODS:
            v = {m: (_num(p.get(f[0].format(p=per))), _num(p.get(f[1].format(p=per)))) for m, f in METRICS.items()}
            rec[per] = {"this": v["tpv"][0], "last": v["tpv"][1], "this_tx": v["tx"][0], "last_tx": v["tx"][1], "this_auth": v["auth"][0], "last_auth": v["auth"][1]}
            start = period_start(today, per, week_starts_on)
            # save the completed period under its start date, but not on a period’s first day: the payment sync may not
            # have rolled “Last …” over yet (and may count weeks from another day); HubSpot’s history fills that day in
            for m in METRICS:
                last = v[m][1]
                if last is not None and today != start:
                    hist_all[m][per].setdefault(mid, {})[previous_start(start, per).isoformat()] = last
        records[mid] = rec
        if rec["all"] is not None:  # today’s All Time TPV and transactions, for rolling windows
            daily.setdefault(mid, {})[today.isoformat()] = [rec["all"], rec["all_tx"] or 0]
    if (full or not keep or old.get("daily_v") != DAILY_V) and ids:  # earlier days, from HubSpot’s change history of All Time TPV / transactions
        say("TPV: reading the daily history of All Time TPV")
        start = (today - timedelta(days=DAILY_DAYS + 5)).isoformat()
        complete = True
        for i in range(0, len(ids), 50):
            try:
                j = hs.call("POST", f"/crm/v3/objects/{csm_obj}/batch/read",
                            body={"inputs": [{"id": x} for x in ids[i:i + 50]], "properties": [], "propertiesWithHistory": ["all_time_tpv", "all_time_transactions"]})
            except Exception:  # history is a bonus: the window fills in from the daily pulls
                complete = False
                break
            for r in j.get("results", []):
                mid = str(r["id"])
                hist = r.get("propertiesWithHistory") or {}
                got = {}
                for k, idx in (("all_time_tpv", 0), ("all_time_transactions", 1)):
                    for h in sorted(hist.get(k) or [], key=lambda x: x.get("timestamp") or ""):  # oldest first: the last change of a day wins
                        d = _day(h.get("timestamp"), tz)
                        v = _num(h.get("value"))
                        if d and v is not None:
                            got.setdefault(d.isoformat(), [None, None])[idx] = v
                # carry each value forward so every saved day has both numbers; keep the window, plus the last value before it
                last, anchor = [0, 0], None
                days = daily.setdefault(mid, {})
                for d in sorted(got):
                    last = [got[d][0] if got[d][0] is not None else last[0], got[d][1] if got[d][1] is not None else last[1]]
                    if d >= start:
                        days.setdefault(d, list(last))
                    else:
                        anchor = list(last)
                if anchor is not None:
                    days.setdefault(start, anchor)
        # HubSpot keeps only each field’s last ~20 changes (about two days at an hourly sync), so its history can’t vouch for
        # earlier days: the windows are complete only from the first day we saved ourselves (daily_from)
    if (full or not keep) and ids:  # earlier periods, from HubSpot’s change history of the “Last …” fields
        say("TPV: reading the history of past periods")
        props = [f[1].format(p=p) for f in METRICS.values() for p in PERIODS]
        for i in range(0, len(ids), 50):
            try:
                j = hs.call("POST", f"/crm/v3/objects/{csm_obj}/batch/read",
                            body={"inputs": [{"id": x} for x in ids[i:i + 50]], "properties": [], "propertiesWithHistory": props})
            except Exception:  # history is a bonus: the current values still show
                break
            for r in j.get("results", []):
                mid = str(r["id"])
                hist = r.get("propertiesWithHistory") or {}
                for m, f in METRICS.items():
                  for per in PERIODS:
                    for h in sorted(hist.get(f[1].format(p=per)) or [], key=lambda x: x.get("timestamp") or ""):  # oldest first, newest wins
                        v = _num(h.get("value"))
                        ts = h.get("timestamp")
                        if v is None or not ts:
                            continue
                        try:
                            d = datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone(tz).date()
                        except ValueError:
                            continue
                        key = previous_start(period_start(d, per, week_starts_on), per).isoformat()
                        hist_all[m][per].setdefault(mid, {})[key] = v
    return {"records": records, "series": hist_all["tpv"], "series_tx": hist_all["tx"], "series_auth": hist_all["auth"],
            "daily": _trim_daily(daily, today), "daily_v": DAILY_V, "daily_from": daily_from, "read_at": today.isoformat(), "source": SOURCE}
