"""TPV for CSM accounts, from the company record (the payment system syncs these fields onto each company):

  This/Last Week TPV, This/Last Month TPV, This/Last Quarter TPV, This/Last Year TPV (calendar periods, Asia/Riyadh),
  the matching transaction counts, All Time TPV and Last 30 Days TPV.

HubSpot only holds the current and the previous period, so the history of completed periods is built two ways:
  * every pull saves each company’s “Last …” value under that period’s start date;
  * on a full pull, HubSpot’s own change history of the “Last …” fields is read, so earlier periods fill in too.
Saved history is kept across pulls and rebuilds.
"""
from datetime import date, datetime, timedelta

PERIODS = {"week": "Week", "month": "Month", "quarter": "Quarter", "year": "Year"}
TPV_PROPS = {p: (f"this_{p}_tpv", f"last_{p}_tpv", f"this_{p}_transactions", f"last_{p}_transactions") for p in PERIODS}
COMPANY_PROPS = ["name", "client_id", "crn__commercial_registration_number", "all_time_tpv", "last_30_days_tpv", "all_time_transactions"] + \
                [x for v in TPV_PROPS.values() for x in v]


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
    """{"csm_company": {csm id: company id}, "companies": {company id: {...current values}},
        "series": {period: {company id: {period start: TPV}}}, "read_at": day}"""
    say = progress or (lambda m: None)
    old = old or {}
    series = {p: {c: dict(v) for c, v in (old.get("series") or {}).get(p, {}).items()} for p in PERIODS}
    say("TPV: linking CSM accounts to companies")
    links = hs.associations(csm_obj, "companies", list(csm_ids)) if csm_ids else {}
    csm_company = {m: cs[0] for m, cs in links.items() if cs}
    comp_ids = sorted(set(csm_company.values()))
    say(f"TPV: reading {len(comp_ids):,} companies")
    today = datetime.now(tz).date()
    companies = {}
    for r in hs.batch_read("companies", comp_ids, COMPANY_PROPS):
        p = r.get("properties") or {}
        cid = str(r["id"])
        rec = {"name": p.get("name"), "client_id": _id(p.get("client_id")), "crn": _id(p.get("crn__commercial_registration_number")),
               "all": _num(p.get("all_time_tpv")), "d30": _num(p.get("last_30_days_tpv")), "all_tx": _num(p.get("all_time_transactions"))}
        for per, (this_p, last_p, this_t, last_t) in TPV_PROPS.items():
            rec[per] = {"this": _num(p.get(this_p)), "last": _num(p.get(last_p)), "this_tx": _num(p.get(this_t)), "last_tx": _num(p.get(last_t))}
            last = rec[per]["last"]
            start = period_start(today, per, week_starts_on)
            # save the completed period under its start date, but not on a period’s first day: the payment sync may not
            # have rolled “Last …” over yet (and may count weeks from another day); HubSpot’s history fills that day in
            if last is not None and today != start:
                series[per].setdefault(cid, {})[previous_start(start, per).isoformat()] = last
        companies[cid] = rec
    if full and comp_ids:  # earlier periods, from HubSpot’s change history of the “Last …” fields
        say("TPV: reading the history of past periods")
        props = [TPV_PROPS[p][1] for p in PERIODS]
        for i in range(0, len(comp_ids), 50):
            try:
                j = hs.call("POST", "/crm/v3/objects/companies/batch/read",
                            body={"inputs": [{"id": x} for x in comp_ids[i:i + 50]], "properties": [], "propertiesWithHistory": props})
            except Exception:  # history is a bonus: the current values still show
                break
            for r in j.get("results", []):
                cid = str(r["id"])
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
                        series[per].setdefault(cid, {})[key] = v
    return {"csm_company": csm_company, "companies": companies, "series": series, "read_at": today.isoformat()}

