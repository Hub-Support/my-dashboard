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
TPV_PROPS = {p: (f"this_{p}_tpv", f"last_{p}_tpv") for p in PERIODS}
CSM_PROPS = ["verified_company_name", "client", "company_name", "client_id", "crn__commercial_registration_number", "all_time_tpv", "last_30_days_tpv"] + \
            [x for v in TPV_PROPS.values() for x in v]
SOURCE = "csm-v1"  # where the saved history came from; history saved from another source is dropped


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
    series = {p: ({c: dict(v) for c, v in (old.get("series") or {}).get(p, {}).items()} if keep else {}) for p in PERIODS}
    ids = sorted(str(x) for x in csm_ids)
    say(f"TPV: reading {len(ids):,} CSM accounts")
    today = datetime.now(tz).date()
    records = {}
    for r in hs.batch_read(csm_obj, ids, CSM_PROPS):
        p = r.get("properties") or {}
        mid = str(r["id"])
        rec = {"name": p.get("verified_company_name") or p.get("client") or p.get("company_name"), "client_id": _id(p.get("client_id")),
               "crn": _id(p.get("crn__commercial_registration_number")), "all": _num(p.get("all_time_tpv")), "d30": _num(p.get("last_30_days_tpv"))}
        for per, (this_p, last_p) in TPV_PROPS.items():
            rec[per] = {"this": _num(p.get(this_p)), "last": _num(p.get(last_p)), "this_tx": None, "last_tx": None}
            last = rec[per]["last"]
            start = period_start(today, per, week_starts_on)
            # save the completed period under its start date, but not on a period’s first day: the payment sync may not
            # have rolled “Last …” over yet (and may count weeks from another day); HubSpot’s history fills that day in
            if last is not None and today != start:
                series[per].setdefault(mid, {})[previous_start(start, per).isoformat()] = last
        records[mid] = rec
    if (full or not keep) and ids:  # earlier periods, from HubSpot’s change history of the “Last …” fields
        say("TPV: reading the history of past periods")
        props = [TPV_PROPS[p][1] for p in PERIODS]
        for i in range(0, len(ids), 50):
            try:
                j = hs.call("POST", f"/crm/v3/objects/{csm_obj}/batch/read",
                            body={"inputs": [{"id": x} for x in ids[i:i + 50]], "properties": [], "propertiesWithHistory": props})
            except Exception:  # history is a bonus: the current values still show
                break
            for r in j.get("results", []):
                mid = str(r["id"])
                hist = r.get("propertiesWithHistory") or {}
                for per in PERIODS:
                    for h in sorted(hist.get(TPV_PROPS[per][1]) or [], key=lambda x: x.get("timestamp") or ""):  # oldest first, newest wins
                        v = _num(h.get("value"))
                        ts = h.get("timestamp")
                        if v is None or not ts:
                            continue
                        try:
                            d = datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone(tz).date()
                        except ValueError:
                            continue
                        key = previous_start(period_start(d, per, week_starts_on), per).isoformat()
                        series[per].setdefault(mid, {})[key] = v
    return {"records": records, "series": series, "read_at": today.isoformat(), "source": SOURCE}
