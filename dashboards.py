"""Turns cached records into what each dashboard shows. All filtering and counting happens here, on the server,
so the browser only ever receives totals for the dashboard it is allowed to open.
"""
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

DASHBOARDS = {
    "sdr": {"title": "SDR", "blurb": "Leads per SDR from contacts and companies: status, response time and client tier."},
    "bdm": {"title": "BDM", "blurb": "Deals per BDM: stages, pipelines, lead source, contact owner and client tier."},
    "mkt": {"title": "Marketing", "blurb": "Inbound and outbound marketing: leads, demos, deals and won by lead source, with spend and cost per lead for inbound."},
    "cad": {"title": "Activation cadence", "blurb": "The four activation cadence workflows: WhatsApp messages sent and replied to, sequence emails sent, opened and replied to, per cadence and template."},
    "hsh": {"title": "HubSpot health", "blurb": "Data quality in HubSpot: contacts without an owner, company, deal or CSM record, duplicates, and what differs from the client data sheet."},
    "sgn": {"title": "Signups & activation", "blurb": "Signups per day and every step after it: Nafath, KYB, card orders, wallet top-ups and first transactions, from the client data sheet."},
    "adm": {"title": "Admin audit", "blurb": "Admins only: HubSpot users and permissions, logins, security activity, API use, custom properties and lists."},
    "csm": {"title": "CSM", "blurb": "CSM accounts by owner, stage, client tier and churn reason, with KYB-to-transaction activation and Monthly TPV."},
}

PRESETS = [("today", "today"), ("yesterday", "yesterday"), ("this_week", "this week"), ("last_week", "last week"),
           ("this_month", "this month"), ("last_month", "last month"), ("this_year", "this year"), ("last_year", "last year")]

SDR_GROUPS = [("untouched", "Untouched", "warn"), ("progress", "In progress", "slate"), ("demo", "Demo stage", "ok"), ("lost", "Disqualified", "silver")]
CSM_GROUPS = [("onboarding", "Onboarding", "silver"), ("active", "Active/Healthy", "ok"), ("risk", "Churn risk", "warn"), ("lost", "Churned or lost", "bad")]
TIERS = [("KA", "KA", "slate"), ("SMB", "SMB", "silver"), (None, "No tier", "muted")]


# ---------------------------------------------------------------- dates
def date_range(preset, today, week_starts_on="sunday"):
    """(first day, day after last) for a preset, or None for 'any'."""
    shift = (today.weekday() + 1) % 7 if week_starts_on == "sunday" else today.weekday()
    sow = today - timedelta(days=shift)
    som = today.replace(day=1)
    nxt = (som + timedelta(days=32)).replace(day=1)
    prev = (som - timedelta(days=1)).replace(day=1)
    return {
        "today": (today, today + timedelta(days=1)),
        "yesterday": (today - timedelta(days=1), today),
        "this_week": (sow, sow + timedelta(days=7)),
        "last_week": (sow - timedelta(days=7), sow),
        "this_month": (som, nxt),
        "last_month": (prev, som),
        "this_year": (date(today.year, 1, 1), date(today.year + 1, 1, 1)),
        "last_year": (date(today.year - 1, 1, 1), date(today.year, 1, 1)),
    }.get(preset)


def _day(v):
    try:
        return date.fromisoformat(str(v or "")[:10])
    except ValueError:
        return None


def period(args, key, preset, today, cfg):
    """(first day, day after last) for a date filter, or None for All time. Custom ranges come from <key>_from and <key>_to."""
    if preset in (None, "", "any", "never"):
        return None
    if preset == "custom":
        a, b = _day(args.get(f"{key}_from")), _day(args.get(f"{key}_to"))
        if not a and not b:
            return None
        a, b = a or date(2000, 1, 1), b or today
        if b < a:
            a, b = b, a
        return (a, b + timedelta(days=1))
    return date_range(preset, today, cfg["week_starts_on"])


def date_options(verb, all_value="any", all_label=None, extra=None):
    """Today … Last year, Custom date range, All time (in that order)."""
    return ([_opt(k, f"{verb} {v}") for k, v in PRESETS] + [_opt("custom", f"{verb}: custom date range")] + (extra or [])
            + [_opt(all_value, all_label or f"{verb}: all time")])


def date_filter(key, label, options, value, args, **more):
    return {"key": key, "label": label, "options": options, "value": value, "date": True,
            "from": str(args.get(f"{key}_from") or "")[:10], "to": str(args.get(f"{key}_to") or "")[:10], **more}


def in_range(day, rng):
    if rng is None:
        return True
    return bool(day) and rng[0].isoformat() <= day < rng[1].isoformat()


# ---------------------------------------------------------------- helpers
def _opt(value, label):
    return [value, label]


def _choices(counter, all_label, blank_label=None):
    opts = [_opt("", all_label)]
    for v, _ in sorted(counter.items(), key=lambda kv: (-kv[1], str(kv[0]))):
        opts.append(_opt("__none__" if v is None else v, blank_label if v is None else v))
    return opts


SEP = "|"


def picked(args, key):
    """A filter’s picked values: several values are joined with |. Empty means All."""
    return [x for x in str(args.get(key, "") or "").split(SEP) if x]


def _match(value, picked):
    if not picked:
        return True
    if isinstance(picked, (list, tuple, set)):
        return any(_match(value, p) for p in picked)
    return (value is None and picked == "__none__") or value == picked


def _date_filters(args, prefix_label, default_create):
    c_opts = date_options("Created")
    a_opts = date_options("Assigned")
    cpre = args.get("cpre") if args.get("cpre") in {o[0] for o in c_opts} else default_create
    apre = args.get("apre") if args.get("apre") in {o[0] for o in a_opts} else "any"
    return cpre, apre, [date_filter("cpre", "Create date", c_opts, cpre, args), date_filter("apre", "Owner assign date", a_opts, apre, args)]


def D(**kw):
    """A drill spec: which records a number counts. None becomes "__none__" (an empty field)."""
    return {k: ("__none__" if v is None else v) for k, v in kw.items()}


def _bars_drill(counter, field, blank):
    return [{"label": blank if k is None else k, "value": v, "drill": D(**{field: k})} for k, v in counter.most_common()]


def _hours(ms_list):
    vals = [m for m in ms_list if m]
    return round(sum(vals) / len(vals) / 3_600_000, 2) if vals else None


def _owner_name(meta, oid):
    return meta["owners"].get(oid, "Former owner") if oid else "No owner"


# ---------------------------------------------------------------- SDR
_GROUPS = {}


def _group_of(status):
    g = _GROUPS.get(status)
    if g is None:
        g = _GROUPS[status] = sdr_group(status)
    return g


def sdr_group(status):
    t = (status or "").lower()
    if not t or t.startswith("new"):
        return "untouched"
    if t in {"no answer", "follow up", "first call done", "second call done", "email sent", "unresponsive", "incomplete contact details", "exhausted"}:
        return "progress"
    if any(t.startswith(x) for x in ("ready for demo", "demo booked", "one or more contact in demo", "stuck in demo", "demo won", "onboarding in progress")) or t == "active customer":
        return "demo"
    return "lost"


def filter_sdr(raw, args, today, cfg):
    meta = raw["meta"]
    cpre, apre, filters = _date_filters(args, "", "this_month")
    crng = period(args, "cpre", cpre, today, cfg)
    arng = period(args, "apre", apre, today, cfg)
    base = [{**r, "id": k, "group": sdr_group(r["status"])} for k, r in raw["sdr"].items() if in_range(r["created"], crng) and in_range(r["assigned"], arng)]

    owners = Counter(r["owner"] for r in base)
    owner_opts = [_opt("", "All SDRs")] + sorted((_opt(o or "__none__", _owner_name(meta, o)) for o in owners), key=lambda x: x[1])
    src_opts = _choices(Counter(r["source"] for r in base), "All lead sources", "No source")
    owner, src = picked(args, "owner"), picked(args, "source")
    filters += [{"key": "owner", "label": "Contact owner", "options": owner_opts, "value": owner, "multi": True},
                {"key": "source", "label": "Lead source", "options": src_opts, "value": src, "multi": True}]
    rows = [r for r in base if _match(r["owner"], owner) and _match(r["source"], src)]
    return rows, filters, cpre, apre


def _spend_in(rows, rng, alias=None):
    """Spend per channel inside a date range; a row that only partly overlaps counts for its share of days.
    Channel names are matched to HubSpot's Lead source label, value or "label (value)"."""
    alias = alias or {}
    out = Counter()
    for s in rows:
        s = {**s, "channel": alias.get(s["channel"].strip().lower(), s["channel"].strip())}
        a, b = date.fromisoformat(s["from"]), date.fromisoformat(s["to"]) + timedelta(days=1)
        if rng is None:
            out[s["channel"]] += s["spend"]
            continue
        lo, hi = max(a, rng[0]), min(b, rng[1])
        if hi > lo:
            out[s["channel"]] += s["spend"] * (hi - lo).days / (b - a).days
    return out


def spend_note(meta):
    """One line saying where spend comes from, and anything broken."""
    sheet, ads = meta.get("sheet") or {"status": "off"}, meta.get("ads") or {}
    parts, errors = [], []
    for a in ads.values():
        (parts if a["status"] == "ok" else errors).append(a)
    if not ads and sheet["status"] == "off":
        return "Spend isn’t connected yet. Add your ad platforms’ API variables, or a Google Sheet, in Railway.", None
    bits = [f"{a['label']} (API)" for a in parts]
    if sheet["status"] == "ok":
        bits.append("the Google Sheet for other channels" if bits else f"the Google Sheet ({sheet.get('rows', 0):,} rows)")
    joined = (", ".join(bits[:-1]) + " and " + bits[-1]) if len(bits) > 1 else (bits[0] if bits else "the last figures that were read")
    text = "Spend from " + joined + "."
    if sheet["status"] == "error":
        errors.append({"label": "Google Sheet", "error": sheet.get("error")})
    if errors:
        text += " Not updating: " + "; ".join(f"{e['label']}: {e.get('error')}" for e in errors) + " (showing the last spend read)."
    return text, ("error" if errors else None)


def _cpl_section(raw, rows, args, today, cfg, cpre):
    sheet = raw["meta"].get("sheet") or {"status": "off"}
    crng = period(args, "cpre", cpre, today, cfg)
    spend = _spend_in(raw.get("spend", []), crng, raw["meta"].get("source_alias"))
    leads = Counter(r["source"] for r in rows if r["source"])
    demos = Counter(r["source"] for r in rows if r["source"] and r["group"] == "demo")
    won = Counter(d["source"] for d in raw.get("bdm", {}).values() if d["won"] and d["source"] and in_range(d["created"], crng))
    chans = sorted(set(spend) | set(leads), key=lambda c: (-spend.get(c, 0), -leads.get(c, 0), c))
    cost = lambda sp, n: round(sp / n, 1) if n and sp else None
    trows = [{"label": c, "spend": round(spend.get(c, 0)), "leads": leads[c], "cpl": cost(spend.get(c, 0), leads[c]),
              "demos": demos[c], "cpd": cost(spend.get(c, 0), demos[c]), "won": won[c], "cpw": cost(spend.get(c, 0), won[c]),
              "drill": D(source=c)} for c in chans]
    if trows:
        ts, tl, td, tw = sum(spend.values()), sum(leads[c] for c in chans), sum(demos[c] for c in chans), sum(won[c] for c in chans)
        trows.append({"label": "All channels", "spend": round(ts), "leads": tl, "cpl": cost(ts, tl), "demos": td, "cpd": cost(ts, td),
                      "won": tw, "cpw": cost(ts, tw), "drill": D(), "_total": True})
    msg, tone = spend_note(raw["meta"])
    cols = [["label", "Channel"], ["spend", "Spend", "sar"], ["leads", "Leads", "n", {}], ["cpl", "Cost per lead", "sar"],
            ["demos", "Demo stage", "n", {"group": "demo"}], ["cpd", "Cost per demo", "sar"], ["won", "Won deals", "n"], ["cpw", "Cost per won deal", "sar"]]
    return {"id": "cpl", "title": "Cost per lead", "blocks": [
        {"type": "message", "text": msg, "tone": tone},
        {"type": "table", "title": "Cost per channel", "columns": cols, "rows": trows}]}


def compute_sdr(raw, args, today, cfg):
    meta = raw["meta"]
    rows, filters, cpre, apre = filter_sdr(raw, args, today, cfg)
    groups = Counter(r["group"] for r in rows)
    tiers = Counter(r["tier"] for r in rows)
    resp = _hours(r["resp_ms"] for r in rows)
    per = defaultdict(list)
    for r in rows:
        per[r["owner"]].append(r)
    team = []
    for oid, rs in per.items():
        g = Counter(r["group"] for r in rs)
        team.append({"label": _owner_name(meta, oid), "total": len(rs), **{k: g[k] for k, *_ in SDR_GROUPS}, "resp_h": _hours(r["resp_ms"] for r in rs), "drill": D(owner=oid)})
    team.sort(key=lambda x: -x["total"])

    return {
        "filters": filters,
        "summary": [("n", len(rows)), ("t", " leads were created "), ("b", _label(cpre, "created")), ("t", " and assigned "), ("b", _label(apre, "assigned")),
                    ("t", " to the SDR team. "), ("n", groups["untouched"]), ("t", " are still untouched and "), ("n", groups["demo"]), ("t", " reached the demo stage.")],
        "sections": [
            {"id": "overview", "title": "Overview", "blocks": [
                {"type": "tiles", "title": "Leads", "tiles": [
                    {"label": "Leads", "value": len(rows), "note": "Contacts owned by SDRs", "tone": "hero", "drill": D()},
                    {"label": "Untouched", "value": groups["untouched"], "note": "Status New or empty", "tone": "warn", "drill": D(group="untouched")},
                    {"label": "In progress", "value": groups["progress"], "note": "Calling, follow-up, emailed", "drill": D(group="progress")},
                    {"label": "Demo stage", "value": groups["demo"], "note": "Booked, in demo or onboarding", "tone": "ok", "drill": D(group="demo")},
                    {"label": "Disqualified", "value": groups["lost"], "note": "NQL, not interested, lost", "drill": D(group="lost")},
                    {"label": "Avg response time", "value": resp, "fmt": "hours", "note": "HubSpot lead response time"}]},
                {"type": "tiles", "title": "Companies", "tiles": [
                    {"label": "KA leads", "value": tiers["KA"], "note": "Company tier KA", "drill": D(tier="KA")},
                    {"label": "SMB leads", "value": tiers["SMB"], "note": "Company tier SMB", "drill": D(tier="SMB")},
                    {"label": "No tier", "value": tiers[None], "note": "No company, or tier empty", "tone": "warn", "drill": D(tier=None)}]},
                {"type": "stack", "title": "Leads per SDR", "legend": SDR_GROUPS, "part_key": "group",
                 "rows": [{"label": t["label"], "parts": [t[k] for k, *_ in SDR_GROUPS], "total": t["total"], "drill": t["drill"]} for t in team]},
                {"type": "bars", "title": "Leads by lead source", "rows": _bars_drill(Counter(r["source"] for r in rows), "source", "No source")},
            ]},
            {"id": "team", "title": "By SDR", "blocks": [
                {"type": "table", "title": "Each SDR’s leads", "columns": [["label", "SDR"], ["total", "Leads", "n", {}]] + [[k, l, "n", {"group": k}] for k, l, _ in SDR_GROUPS] + [["resp_h", "Avg response", "hours"]], "rows": team}]},
            {"id": "status", "title": "Lead status", "blocks": [
                {"type": "bars", "title": "Every lead status", "rows": _bars_drill(Counter(r["status"] for r in rows), "status", "No status")}]},
        ],
        "notes": ["Leads are contacts whose owner’s main HubSpot team is SDRs, created in the picked create-date range and, if picked, assigned in the assign-date range.",
                  "Untouched: New or no status. In progress: No Answer, Follow Up, First or Second Call Done, Email sent, Unresponsive, Incomplete Contact Details, Exhausted. Demo stage: Ready For Demo, Demo Booked, One or More contact in demo, Stuck in Demo, Demo Won, Onboarding in Progress, Active Customer. Disqualified: every other status.",
                  "Client tier comes from each contact’s first associated company."],
    }


# ---------------------------------------------------------------- BDM
def filter_bdm(raw, args, today, cfg):
    meta = raw["meta"]
    stages = meta["stages"]
    cpre, apre, filters = _date_filters(args, "", "this_month")
    crng = period(args, "cpre", cpre, today, cfg)
    arng = period(args, "apre", apre, today, cfg)
    base = [{**r, "id": k, "outcome": "won" if r["won"] else "lost" if r["lost"] else "open"}
            for k, r in raw["bdm"].items() if in_range(r["created"], crng) and in_range(r["assigned"], arng)]

    def stage_label(sid):
        return stages.get(sid, {}).get("label", "No stage") if sid else "No stage"

    owners = Counter(r["owner"] for r in base)
    picks = {
        "owner": ([_opt("", "All BDMs")] + sorted((_opt(o or "__none__", _owner_name(meta, o)) for o in owners), key=lambda x: x[1]), "Deal owner"),
        "source": (_choices(Counter(r["source"] for r in base), "All lead sources", "No source"), "Lead source"),
        "contact_owner": (_choices(Counter(r["contact_owner"] for r in base), "All contact owners", "No contact owner"), "Contact owner"),
        "pipeline": (_choices(Counter(r["pipeline"] for r in base), "All pipelines", "No pipeline"), "Pipeline"),
        "stage": ([_opt("", "All stages")] + [_opt(sid or "__none__", f"{stage_label(sid)} ({stages.get(sid, {}).get('pipeline', '—')})" if sid else "No stage")
                                             for sid in sorted({r["stage_id"] for r in base}, key=lambda s: (stages.get(s, {}).get("pipeline", ""), stages.get(s, {}).get("order", 99)))], "Deal stage"),
        "tier": ([_opt("", "All tiers"), _opt("KA", "KA"), _opt("SMB", "SMB"), _opt("__none__", "No tier")], "Client tier"),
    }
    field = {"owner": "owner", "source": "source", "contact_owner": "contact_owner", "pipeline": "pipeline", "stage": "stage_id", "tier": "tier"}
    rows = base
    for key, (opts, label) in picks.items():
        val = picked(args, key)
        filters.append({"key": key, "label": label, "options": opts, "value": val, "multi": True})
        rows = [r for r in rows if _match(r[field[key]], val)]
    return rows, filters, cpre, apre


def compute_bdm(raw, args, today, cfg):
    meta = raw["meta"]
    stages = meta["stages"]
    rows, filters, cpre, apre = filter_bdm(raw, args, today, cfg)

    def stage_label(sid):
        return stages.get(sid, {}).get("label", "No stage") if sid else "No stage"

    won = [r for r in rows if r["won"]]
    lost = [r for r in rows if r["lost"]]
    open_ = [r for r in rows if not r["won"] and not r["lost"]]
    rate = round(100 * len(won) / (len(won) + len(lost)), 1) if (won or lost) else None
    amounts = cfg["include_amounts"]
    per = defaultdict(list)
    for r in rows:
        per[r["owner"]].append(r)
    team = sorted(({"label": _owner_name(meta, o), "total": len(rs), "open": sum(1 for r in rs if not r["won"] and not r["lost"]),
                    "won": sum(1 for r in rs if r["won"]), "lost": sum(1 for r in rs if r["lost"]),
                    "won_amount": round(sum(r["amount"] for r in rs if r["won"])), "drill": D(owner=o)} for o, rs in per.items()), key=lambda x: -x["total"])
    by_stage = defaultdict(lambda: Counter())
    for r in rows:
        by_stage[r["stage_id"]][r["tier"]] += 1
    stage_rows = [{"pipeline": stages.get(s, {}).get("pipeline", "—"), "label": stage_label(s), "KA": c["KA"], "SMB": c["SMB"], "none": c[None], "total": sum(c.values()), "drill": D(stage_id=s),
                   "_o": (stages.get(s, {}).get("pipeline", "~"), stages.get(s, {}).get("order", 99))} for s, c in by_stage.items()]
    stage_rows.sort(key=lambda x: x["_o"])
    for s in stage_rows:
        s.pop("_o")
    tiers = Counter(r["tier"] for r in rows)

    tiles = [{"label": "Deals created", "value": len(rows), "note": "Deals owned by BDMs", "tone": "hero", "drill": D()},
             {"label": "Open", "value": len(open_), "note": "Not won or lost yet", "drill": D(outcome="open")},
             {"label": "Won", "value": len(won), "note": "In a won stage", "tone": "ok", "drill": D(outcome="won")},
             {"label": "Lost", "value": len(lost), "note": "In a closed, not-won stage", "tone": "bad", "drill": D(outcome="lost")},
             {"label": "Win rate", "value": rate, "fmt": "pct", "note": "Won out of won and lost"}]
    if amounts:
        tiles += [{"label": "Won amount", "value": round(sum(r["amount"] for r in won)), "fmt": "sar", "note": "SAR", "tone": "ok"},
                  {"label": "Open amount", "value": round(sum(r["amount"] for r in open_)), "fmt": "sar", "note": "SAR"}]
    team_cols = [["label", "BDM"], ["total", "Deals", "n", {}], ["open", "Open", "n", {"outcome": "open"}], ["won", "Won", "n", {"outcome": "won"}], ["lost", "Lost", "n", {"outcome": "lost"}]] + ([["won_amount", "Won amount", "sar"]] if amounts else [])

    return {
        "filters": filters,
        "summary": [("n", len(rows)), ("t", " deals were created "), ("b", _label(cpre, "created")), ("t", " by the BD team; "), ("n", len(won)), ("t", " are won and "), ("n", len(open_)), ("t", " are still open.")],
        "sections": [
            {"id": "overview", "title": "Overview", "blocks": [
                {"type": "tiles", "title": "Deals", "tiles": tiles},
                {"type": "tiles", "title": "Client tier", "tiles": [
                    {"label": "KA deals", "value": tiers["KA"], "note": "Client Tier KA", "drill": D(tier="KA")},
                    {"label": "SMB deals", "value": tiers["SMB"], "note": "Client Tier SMB", "drill": D(tier="SMB")},
                    {"label": "No tier", "value": tiers[None], "note": "Client Tier empty", "tone": "warn", "drill": D(tier=None)}]},
                {"type": "stack", "title": "Deals per BDM", "legend": [("open", "Open", "slate"), ("won", "Won", "ok"), ("lost", "Lost", "bad")], "part_key": "outcome",
                 "rows": [{"label": t["label"], "parts": [t["open"], t["won"], t["lost"]], "total": t["total"], "drill": t["drill"]} for t in team]},
                {"type": "bars", "title": "Deals by lead source", "rows": _bars_drill(Counter(r["source"] for r in rows), "source", "No source")},
            ]},
            {"id": "team", "title": "By BDM", "blocks": [{"type": "table", "title": "Each BDM’s deals", "columns": team_cols, "rows": team}]},
            {"id": "stages", "title": "Stages", "blocks": [
                {"type": "table", "title": "Deals by stage and client tier",
                 "columns": [["pipeline", "Pipeline"], ["label", "Deal stage"], ["KA", "KA", "n", {"tier": "KA"}], ["SMB", "SMB", "n", {"tier": "SMB"}], ["none", "No tier", "n", {"tier": "__none__"}], ["total", "Total", "n", {}]], "rows": stage_rows},
                {"type": "bars", "title": "Deals by contact owner", "rows": _bars_drill(Counter(r["contact_owner"] for r in rows), "contact_owner", "No contact owner")}]},
        ],
        "notes": ["Deals are deals whose owner’s main HubSpot team is BDMs, created in the picked create-date range and, if picked, assigned in the assign-date range.",
                  "Lead source, Contact Owner and Client Tier are the deal’s own fields.",
                  "Won and lost follow each stage’s closed and probability settings in HubSpot, plus any stage IDs listed in config.json."],
    }


# ---------------------------------------------------------------- CSM
def csm_group(stage):
    t = stage or ""
    if t.startswith("KYB") or t in ("First Card Ordered", "Wallet Funded"):
        return "onboarding"
    if t == "Active/Healthy":
        return "active"
    if t.startswith("Churn Risk"):
        return "risk"
    if t.startswith("Churned") or t == "Customer Lost":
        return "lost"
    return "other"


STAGE_COLORS = {"KYB Approved": "#a9abb5", "First Card Ordered": "#7d8296", "Wallet Funded": "#4a5068", "Active/Healthy": "#2f7d5b",
                "Churn Risk (3+ Days)": "#e0a43a", "Churn Risk (14+ Days)": "#b7791f", "Churned (30+ Days)": "#c45656", "Customer Lost": "#8e2c2c", None: "#dedee2"}


def _pct(part, whole):
    return round(100 * part / whole, 1) if whole else None


def _tier_pie(rows, tier, label):
    subset = [r for r in rows if r["tier"] == tier]
    counts = Counter(r["stage"] for r in subset)
    order = [s for s in CSM_ORDER if counts.get(s)] + sorted(s for s in counts if s and s not in CSM_ORDER) + ([None] if counts.get(None) else [])
    return {"type": "pie", "title": f"{label} accounts by stage", "total": len(subset), "drill": D(tier=tier),
            "slices": [{"label": s or "No stage", "value": counts[s], "pct": _pct(counts[s], len(subset)), "color": STAGE_COLORS.get(s, "#9aa0b0"),
                        "drill": D(tier=tier, stage=s)} for s in order]}


CSM_ORDER = ["KYB Approved", "First Card Ordered", "Wallet Funded", "Active/Healthy", "Churn Risk (3+ Days)", "Churn Risk (14+ Days)", "Churned (30+ Days)", "Customer Lost"]


def filter_csm(raw, args, today, cfg):
    meta = raw["meta"]
    cpre, apre, filters = _date_filters(args, "", "any")
    crng = period(args, "cpre", cpre, today, cfg)
    arng = period(args, "apre", apre, today, cfg)
    base = []
    for k, r in raw["csm"].items():
        if not (in_range(r["created"], crng) and in_range(r["assigned"], arng)):
            continue
        active = (r.get("client_status") or "").upper() == "ACTIVE"
        cap = r.get("capital")
        base.append({**r, "id": k, "group": csm_group(r["stage"]), "active_client": "yes" if active else "no",
                     "cap_tier": None if cap is None else ("KA" if cap >= 15_000_000 else "SMB"),
                     "activated": "yes" if active and (r.get("first_tx") or r.get("last_tx")) else "no"})

    owners = Counter(r["owner"] for r in base)
    stage_counts = Counter(r["stage"] for r in base)
    stage_opts = [_opt("", "All stages")] + [_opt(s, s) for s in sorted((s for s in stage_counts if s), key=lambda s: CSM_ORDER.index(s) if s in CSM_ORDER else 99)]
    if None in stage_counts:
        stage_opts.append(_opt("__none__", "No stage"))
    picks = {
        "owner": ([_opt("", "All CSMs")] + sorted((_opt(o or "__none__", _owner_name(meta, o)) for o in owners), key=lambda x: x[1]), "Owner"),
        "stage": (stage_opts, "Stage"),
        "tier": ([_opt("", "All tiers"), _opt("KA", "KA"), _opt("SMB", "SMB"), _opt("__none__", "No tier")], "Client tier"),
        "churn": (_choices(Counter(r["churn"] for r in base), "All churn reasons", "No churn reason"), "Churn reason"),
    }
    rows = base
    for key, (opts, label) in picks.items():
        val = picked(args, key)
        filters.append({"key": key, "label": label, "options": opts, "value": val, "multi": True})
        rows = [r for r in rows if _match(r[key], val)]
    return rows, filters, cpre, apre


def compute_csm(raw, args, today, cfg):
    meta = raw["meta"]
    rows, filters, cpre, apre = filter_csm(raw, args, today, cfg)
    g = Counter(r["group"] for r in rows)
    tiers = Counter(r["tier"] for r in rows)
    kyb_n = sum(1 for r in rows if r["active_client"] == "yes")
    caps = Counter(r["cap_tier"] for r in rows)
    act_n = sum(1 for r in rows if r["activated"] == "yes")
    per = defaultdict(list)
    for r in rows:
        per[r["owner"]].append(r)
    team = []
    for o, rs in per.items():
        gg = Counter(r["group"] for r in rs)
        kyb = sum(1 for r in rs if r["active_client"] == "yes")
        act = sum(1 for r in rs if r["activated"] == "yes")
        team.append({"label": _owner_name(meta, o), "total": len(rs), "kyb": kyb, "activated": act, "activation": _pct(act, kyb),
                     **{k: gg[k] for k, *_ in CSM_GROUPS},
                     "tpv": round(sum(r["tpv"] for r in rs)), "drill": D(owner=o)})
    team.sort(key=lambda x: -x["total"])
    by_stage = defaultdict(Counter)
    for r in rows:
        by_stage[r["stage"]][r["tier"]] += 1
    stage_rows = sorted(({"label": s or "No stage", "parts": [c["KA"], c["SMB"], c[None]], "total": sum(c.values()), "drill": D(stage=s)} for s, c in by_stage.items()),
                        key=lambda x: CSM_ORDER.index(x["label"]) if x["label"] in CSM_ORDER else 99)
    # Full breakdown: every CSM by every stage, with activation.
    present = Counter(r["stage"] for r in rows)
    stage_cols = [s for s in CSM_ORDER if present.get(s)] + sorted(s for s in present if s and s not in CSM_ORDER) + ([None] if present.get(None) else [])
    key = {st: f"st{i}" for i, st in enumerate(stage_cols)}

    def brow(label, rs, drill):
        c = Counter(r["stage"] for r in rs)
        k = sum(1 for r in rs if r["active_client"] == "yes")
        a = sum(1 for r in rs if r["activated"] == "yes")
        return {"label": label, **{key[st]: c[st] for st in stage_cols}, "total": len(rs), "kyb": k, "activated": a, "activation": _pct(a, k),
                "tpv": round(sum(r["tpv"] for r in rs)), "drill": drill}

    breakdown = sorted((brow(_owner_name(meta, o), rs, D(owner=o)) for o, rs in per.items()), key=lambda x: x["label"])
    if breakdown:
        breakdown.append({**brow("All CSMs", rows, D()), "_total": True})
    breakdown_cols = ([["label", "CSM"], ["activation", "Activation rate", "pct"], ["activated", "Transacting", "n", {"activated": "yes"}],
                       ["total", "Accounts", "n", {}]]
                      + [[key[st], st or "No stage", "n", {"stage": st if st else "__none__"}] for st in stage_cols]
                      + [["tpv", "Monthly TPV", "sar"]])

    churn = defaultdict(lambda: {"KA": 0, "SMB": 0, "none": 0, "total": 0, "tpv": 0.0})
    for r in rows:
        c = churn[r["churn"]]
        c["KA" if r["tier"] == "KA" else "SMB" if r["tier"] == "SMB" else "none"] += 1
        c["total"] += 1
        c["tpv"] += r["tpv"]
    churn_rows = sorted(({"label": k or "No churn reason", **v, "tpv": round(v["tpv"]), "drill": D(churn=k)} for k, v in churn.items()), key=lambda x: -x["total"])

    return {
        "filters": filters,
        "summary": [("n", len(rows)), ("t", " CSM accounts match these filters. "), ("n", g["active"]), ("t", " are Active/Healthy, "), ("n", g["risk"]),
                    ("t", " are at churn risk and "), ("n", g["lost"]), ("t", " have churned or been lost.")],
        "sections": [
            {"id": "overview", "title": "Overview", "blocks": [
                {"type": "tiles", "title": "Accounts", "tiles": [
                    {"label": "Accounts", "value": len(rows), "note": "CSM records", "tone": "hero", "drill": D()},
                    {"label": "Onboarding", "value": g["onboarding"], "note": "KYB approved, card ordered, wallet funded", "drill": D(group="onboarding")},
                    {"label": "Active/Healthy", "value": g["active"], "note": "Stage Active/Healthy", "tone": "ok", "drill": D(group="active")},
                    {"label": "Churn risk", "value": g["risk"], "note": "3+ or 14+ days", "tone": "warn", "drill": D(group="risk")},
                    {"label": "Churned or lost", "value": g["lost"], "note": "Churned 30+ days or Customer Lost", "tone": "bad", "drill": D(group="lost")},
                    {"label": "Monthly TPV", "value": round(sum(r["tpv"] for r in rows)), "fmt": "sar", "note": "SAR, sum of Monthly TPV", "tone": "ok"},
                    {"label": "Transacting", "value": act_n, "note": "Client status Active, with a first or last transaction date", "tone": "ok", "drill": D(activated="yes")},
                    {"label": "Activation rate", "value": _pct(act_n, kyb_n), "fmt": "pct", "note": "Transacting ÷ accounts with Client status Active"}]},
                {"type": "tiles", "title": "Client tier", "tiles": [
                    {"label": "KA", "value": tiers["KA"], "note": "Client Tier KA", "drill": D(tier="KA")},
                    {"label": "SMB", "value": tiers["SMB"], "note": "Client Tier SMB", "drill": D(tier="SMB")},
                    {"label": "No tier", "value": tiers[None], "note": "Client Tier empty", "tone": "warn", "drill": D(tier=None)}]},
                {"type": "tiles", "title": "CR capital", "tiles": [
                    {"label": "KA by CR capital", "value": caps["KA"], "note": "Capital 15M SAR or more", "drill": D(cap_tier="KA")},
                    {"label": "SMB by CR capital", "value": caps["SMB"], "note": "Capital under 15M SAR", "drill": D(cap_tier="SMB")}]},
                _tier_pie(rows, "KA", "KA"),
                _tier_pie(rows, "SMB", "SMB"),
                {"type": "stack", "title": "Accounts by stage", "legend": [("KA", "KA", "slate"), ("SMB", "SMB", "silver"), ("__none__", "No tier", "muted")], "part_key": "tier", "rows": stage_rows},
                {"type": "bars", "title": "Top churn reasons", "tone": "bad", "rows": [{"label": c["label"], "value": c["total"], "drill": c["drill"]} for c in churn_rows if c["label"] != "No churn reason"][:12]},
                {"type": "stack", "title": "Accounts per CSM", "legend": CSM_GROUPS, "part_key": "group",
                 "rows": [{"label": t["label"], "parts": [t[k] for k, *_ in CSM_GROUPS], "total": t["total"], "drill": t["drill"]} for t in team]},
                {"type": "table", "title": "Every CSM by stage, with activation", "compact": True, "columns": breakdown_cols, "rows": breakdown},
            ]},
            {"id": "churn", "title": "Churn reasons", "blocks": [
                {"type": "table", "title": "Every churn reason by client tier", "columns": [["label", "Churn reason"], ["KA", "KA", "n", {"tier": "KA"}], ["SMB", "SMB", "n", {"tier": "SMB"}], ["none", "No tier", "n", {"tier": "__none__"}], ["total", "Accounts", "n", {}], ["tpv", "Monthly TPV", "sar"]], "rows": churn_rows}]},
        ],
        "notes": ["Accounts are records of the CSMs object whose owner’s main HubSpot team is CSMs, created in the picked create-date range and, if picked, assigned in the assign-date range.",
                  "Onboarding: KYB Approved, First Card Ordered, Wallet Funded. Churn risk: the 3+ and 14+ day stages. Churned or lost: Churned (30+ Days) and Customer Lost.",
                  "Monthly TPV and Active Cards are summed from each record’s own fields.",
                  "Activation rate: accounts with Client status Active that have a first or last transaction date, out of all accounts with Client status Active."],
    }



# ---------------------------------------------------------------- Marketing
DLV_ORDER = ["Delivered", "Undelivered", "Submitted", "Unknown", "No status"]
DLV_TONE = {"Delivered": "ok", "Undelivered": "bad", "Submitted": "slate", "Unknown": "silver", "No status": "muted"}


def filter_sms(raw, args, today, cfg):
    """The SMS campaigns report: every contact whose SMS Campaign ID is known, filtered only by the SMS filters."""
    base = []
    for k, r in raw.get("mkt", {}).items():
        if not r.get("sms_cid"):
            continue
        if "_sms" not in r:  # filled in once per record, in place, instead of copying on every load
            eng = list(r.get("sms_eng") or [])
            if r.get("sms") and r["sms"] not in eng:
                eng.append(r["sms"])
            r["id"], r["group"] = k, _group_of(r["status"])
            r["sms_eng"], r["sms_eng_base"] = eng, sorted({sms_base(e) for e in eng})
            r["sms_file"] = list(r.get("sms_file") or [])
            r["sms_dlv"] = r.get("sms_dlv") or "No status"
            r["sms_clicked"], r["sms_opened"], r["_sms"] = ("yes" if r.get("sms_click") else "no"), ("yes" if r.get("sms_open") else "no"), True
        base.append(r)
    date_opts = date_options("Last SMS sent", all_value="", all_label="All SMS sent dates (all time)", extra=[_opt("never", "No SMS sent date")])
    cid_counts = Counter(c for r in base for c in r["sms_cid"])
    cid_opts = [_opt("", "All campaign IDs")] + [_opt(c, c) for c in sorted(cid_counts)]
    cid = picked(args, "smscid")
    when = args.get("smsdate", "") if args.get("smsdate", "") in {o[0] for o in date_opts} else ""
    rng = period(args, "smsdate", when, today, cfg)
    eng_counts = Counter(e for r in base for e in r["sms_eng"])
    eng_opts = [_opt("", "All SMS campaigns")] + [_opt(e, e) for e in sorted(eng_counts, key=lambda e: (sms_base(e), e))]
    file_counts = Counter(f for r in base for f in r["sms_file"])
    file_opts = [_opt("", "All audience files")] + [_opt(f, f) for f in sorted(file_counts)] + [_opt("__none__", "No audience file recorded")]
    eng, fil = picked(args, "smseng"), picked(args, "smsfile")
    dlv_counts = Counter(r["sms_dlv"] for r in base)
    dlv_opts = [_opt("", "All delivery statuses")] + [_opt(x, x) for x in sorted(dlv_counts, key=lambda x: (DLV_ORDER.index(x) if x in DLV_ORDER else 9, x))]
    dlv = picked(args, "smsdlv")
    filters = [{"key": "smscid", "label": "SMS campaign ID", "options": cid_opts, "value": cid, "multi": True, "tabs": ["sms"]},
               date_filter("smsdate", "Last SMS sent date", date_opts, when, args, tabs=["sms"]),
               {"key": "smseng", "label": "SMS campaign engagement", "options": eng_opts, "value": eng, "multi": True, "tabs": ["sms"]},
               {"key": "smsfile", "label": "SMS audience file", "options": file_opts, "value": fil, "multi": True, "tabs": ["sms"]},
               {"key": "smsdlv", "label": "SMS delivery status", "options": dlv_opts, "value": dlv, "multi": True, "tabs": ["sms"]}]

    def ok(r):
        if cid and not any(c in r["sms_cid"] for c in cid):
            return False
        if when == "never" and r.get("sms_sent"):
            return False
        if rng and not in_range(r.get("sms_sent"), rng):
            return False
        if eng and not any(e in r["sms_eng"] for e in eng):
            return False
        if fil and not (("__none__" in fil and not r["sms_file"]) or any(f in r["sms_file"] for f in fil if f != "__none__")):
            return False
        if dlv and r["sms_dlv"] not in dlv:
            return False
        return True

    return [r for r in base if ok(r)], filters, when


def filter_mkt(raw, args, today, cfg, apply_sms=None):
    if apply_sms is None and args.get("_tab") == "sms":
        rows, filters, _ = filter_sms(raw, args, today, cfg)
        return rows, filters, "any", "any"
    meta = raw["meta"]
    cpre, apre, filters = _date_filters(args, "", "this_month")
    crng = period(args, "cpre", cpre, today, cfg)
    arng = period(args, "apre", apre, today, cfg)
    base = []
    for k, r in raw.get("mkt", {}).items():
        if in_range(r["created"], crng) and in_range(r["assigned"], arng):
            if "id" not in r:  # filled in once per record, in place, instead of copying every contact on every load
                r["id"], r["group"] = k, _group_of(r["status"])
            base.append(r)
    owners = Counter(r["owner"] for r in base)
    owner_opts = [_opt("", "All owners")] + sorted((_opt(o or "__none__", _owner_name(meta, o)) for o in owners), key=lambda x: x[1])
    src_opts = _choices(Counter(r["source"] for r in base), "All lead sources", "No lead source")
    owner, src = picked(args, "owner"), picked(args, "source")
    filters += [{"key": "owner", "label": "Contact owner", "options": owner_opts, "value": owner, "multi": True},
                {"key": "source", "label": "Lead source", "options": src_opts, "value": src, "multi": True}]
    for f in filters:
        f["hide_tabs"] = ["sms", "email"]
    rows = [r for r in base if _match(r["owner"], owner) and _match(r["source"], src)]
    return rows, filters, cpre, apre


def sms_base(name):
    """“NHC SMS — A” -> “NHC SMS”; names without a variant stay as they are."""
    return name.split(" — ")[0].strip() if name else None


def sms_variant(name):
    return name.split(" — ", 1)[1].strip() if name and " — " in name else "—"


def _unknown_rows(rows):
    return [r for r in rows if r["kind"] == "unknown"]


def _with_blank(bars, label, drill, count=None):
    """Make sure a 'No …' row is in a bar list (always shown, even when it’s 0 or outside the top rows)."""
    found = [b for b in bars if b["label"] == label]
    rest = [b for b in bars if b["label"] != label][:19]
    value = count if count is not None else (found[0]["value"] if found else 0)
    return rest + [{"label": label, "value": value, "drill": drill if value else None}]


def _mkt_tab(kind, title, raw, rows, crng, cfg, with_spend, args=None):
    meta = raw["meta"]
    unknown_rs = _unknown_rows(rows)
    unknown = len(unknown_rs)
    rs = [r for r in rows if r["kind"] == kind]
    sources = [s for s, k in meta.get("mkt_kind", {}).items() if k == kind]
    g = Counter(r["group"] for r in rs)
    deals = [d for d in raw.get("bdm", {}).values() if d["source"] in sources and in_range(d["created"], crng)]
    won = [d for d in deals if d["won"]]
    spend = _spend_in(raw.get("spend", []), crng, meta.get("source_alias")) if with_spend else Counter()
    sp = sum(spend[s] for s in sources)
    cost = lambda a, n: round(a / n, 1) if n and a else None
    tiles = [{"label": "Leads", "value": len(rs), "note": f"Contacts from {title.lower()} sources", "tone": "hero", "drill": D(kind=kind)},
             {"label": "Untouched", "value": g["untouched"], "note": "Status New or empty", "tone": "warn", "drill": D(kind=kind, group="untouched")},
             {"label": "Demo stage", "value": g["demo"], "note": "Booked, in demo or onboarding", "tone": "ok", "drill": D(kind=kind, group="demo")},
             {"label": "Disqualified", "value": g["lost"], "note": "NQL, not interested, lost", "drill": D(kind=kind, group="lost")},
             {"label": "Deals created", "value": len(deals), "note": "BD deals from these sources"},
             {"label": "Won deals", "value": len(won), "note": "Now in a won stage", "tone": "ok"},
             {"label": "Lead-to-deal rate", "value": _pct(len(deals), len(rs)), "fmt": "pct", "note": "Deals ÷ leads"}]
    tiles.append({"label": "Unknown lead source", "value": unknown, "tone": "warn", "note": "No lead source; not counted above", "drill": D(kind="unknown")})
    if with_spend:
        tiles += [{"label": "Spend", "value": round(sp), "fmt": "sar", "note": "Ad platforms and Google Sheet"},
                  {"label": "Cost per lead", "value": cost(sp, len(rs)), "fmt": "sar", "note": "Spend ÷ leads"},
                  {"label": "Cost per won deal", "value": cost(sp, len(won)), "fmt": "sar", "note": "Spend ÷ won deals"}]
    by_src = defaultdict(list)
    for r in rs:
        by_src[r["source"]].append(r)
    d_src = Counter(d["source"] for d in deals)
    w_src = Counter(d["source"] for d in won)
    names = sorted(set(by_src) | set(d_src), key=lambda s: -len(by_src.get(s, [])))
    trows = []
    for s in names:
        lead_n = len(by_src.get(s, []))
        demo_n = sum(1 for r in by_src.get(s, []) if r["group"] == "demo")
        row = {"label": s, "leads": lead_n, "demos": demo_n, "deals": d_src[s], "won": w_src[s],
               "l2d": _pct(demo_n, lead_n), "l2deal": _pct(d_src[s], lead_n), "d2w": _pct(w_src[s], d_src[s]), "drill": D(kind=kind, source=s)}
        if with_spend:
            row.update(spend=round(spend[s]), cpl=cost(spend[s], lead_n), cpw=cost(spend[s], w_src[s]))
        trows.append(row)
    if trows:
        tl, td, tdl, tw = len(rs), g["demo"], len(deals), len(won)
        tot = {"label": "All sources", "leads": tl, "demos": td, "deals": tdl, "won": tw, "l2d": _pct(td, tl), "l2deal": _pct(tdl, tl),
               "d2w": _pct(tw, tdl), "drill": D(kind=kind), "_total": True}
        if with_spend:
            tot.update(spend=round(sp), cpl=cost(sp, tl), cpw=cost(sp, tw))
        trows.append(tot)
    if unknown:
        trows.append({"label": "Unknown lead source (not counted above)", "leads": unknown, "demos": None, "deals": None, "won": None,
                      "l2d": None, "l2deal": None, "d2w": None, "drill": D(kind="unknown")})
    cols = [["label", "Lead source"], ["leads", "Leads", "n", {}], ["demos", "Demo stage", "n", {"group": "demo"}], ["deals", "Deals", "n"],
            ["won", "Won", "n"], ["l2d", "Lead → demo", "pct"], ["l2deal", "Lead → deal", "pct"], ["d2w", "Deal → won", "pct"]]
    if with_spend:
        cols += [["spend", "Spend", "sar"], ["cpl", "Cost per lead", "sar"], ["cpw", "Cost per won deal", "sar"]]
    owners = Counter(r["owner"] for r in rs)
    blocks = [{"type": "tiles", "title": title, "tiles": tiles}]
    if with_spend:
        text, tone = spend_note(meta)
        blocks.append({"type": "message", "text": text, "tone": tone})
    blocks += [
        {"type": "stack", "title": "Leads by source", "legend": SDR_GROUPS, "part_key": "group",
         "rows": [{"label": s, "parts": [sum(1 for r in by_src[s] if r["group"] == k) for k, *_ in SDR_GROUPS], "total": len(by_src[s]), "drill": D(kind=kind, source=s)}
                  for s in sorted(by_src, key=lambda x: -len(by_src[x]))]
                 + ([{"label": "No lead source", "parts": [sum(1 for r in unknown_rs if r["group"] == k) for k, *_ in SDR_GROUPS], "total": len(unknown_rs), "drill": D(kind="unknown")}] if unknown_rs else [])},
        {"type": "bars", "title": "Lead status", "rows": _with_blank([{**b, "drill": {**b["drill"], "kind": kind}} for b in _bars_drill(Counter(r["status"] for r in rs), "status", "No status")], "No status", D(kind=kind, status=None))},
        {"type": "bars", "title": "Leads per owner", "rows": _with_blank([{"label": _owner_name(meta, o), "value": n, "drill": D(kind=kind, owner=o)} for o, n in owners.most_common(19) if o],
                                                                        "No owner", D(kind=kind, owner=None), owners.get(None, 0))},
        {"type": "table", "title": "Funnel by lead source", "compact": with_spend, "columns": cols, "rows": trows},
    ]
    return {"id": kind, "title": title, "blocks": blocks}


def _sms_blocks(raw, rs):
    """SMS campaigns by engagement, with every Last SMS Delivery Status. A contact counts under every campaign it engaged with."""
    if not rs:
        return [{"type": "message", "text": "No contacts match these SMS filters. Pick All in the SMS filters to see every campaign."}]
    statuses = [x for x in DLV_ORDER if any(r["sms_dlv"] == x for r in rs)] + sorted({r["sms_dlv"] for r in rs} - set(DLV_ORDER))
    key = {x: "d_" + "".join(ch for ch in x.lower() if ch.isalnum()) for x in statuses}
    by = defaultdict(list)
    for r in rs:
        for e in r["sms_eng"]:
            by[e].append(r)

    def rate(items):
        dl = sum(1 for r in items if r["sms_dlv"] == "Delivered")
        und = sum(1 for r in items if r["sms_dlv"] == "Undelivered")
        return _pct(dl, dl + und)

    def line(label, variant, items, drill):
        c = Counter(r["sms_dlv"] for r in items)
        dm = sum(1 for r in items if r["group"] == "demo")
        return {"label": label, "variant": variant, "contacts": len(items), **{key[x]: c[x] for x in statuses}, "rate": rate(items),
                "demos": dm, "l2d": _pct(dm, len(items)), "drill": drill}

    names = sorted(by, key=lambda x: (sms_base(x), x))
    trows = [line(sms_base(n), sms_variant(n), by[n], D(sms_eng=n)) for n in names]
    trows.append({**line("All SMS contacts", "", rs, D()), "_total": True})
    camps = defaultdict(list)
    for r in rs:
        for c in r["sms_cid"]:
            camps[c].append(r)
    crows = [line(c, "", camps[c], D(sms_cid=c)) for c in sorted(camps, key=lambda c: -len(camps[c]))]
    crows.append({**line("All SMS contacts", "", rs, D()), "_total": True})
    total = Counter(r["sms_dlv"] for r in rs)
    tiles = [{"label": "SMS contacts", "value": len(rs), "note": "Contacts with a known SMS Campaign ID", "tone": "hero", "drill": D()}]
    tiles += [{"label": x, "value": total[x], "note": f"{_pct(total[x], len(rs)) or 0}% of SMS contacts", "tone": DLV_TONE.get(x) if DLV_TONE.get(x) in ("ok", "bad", "warn") else None,
               "drill": D(sms_dlv=x)} for x in statuses]
    tiles += [{"label": "Delivery rate", "value": rate(rs), "fmt": "pct", "note": "Delivered ÷ (delivered + undelivered)"},
              {"label": "Demo stage", "value": sum(1 for r in rs if r["group"] == "demo"), "note": "Now in a demo-stage Lead Status", "tone": "ok", "drill": D(group="demo")}]
    stat_cols = [[key[x], x, "n", {"sms_dlv": x}] for x in statuses] + [["rate", "Delivery rate", "pct"], ["demos", "Demo stage", "n", {"group": "demo"}], ["l2d", "Lead → demo", "pct"]]
    cid_cols = [["label", "Campaign ID"], ["contacts", "Contacts", "n", {}]] + stat_cols
    cols = ([["label", "Campaign"], ["variant", "Variant"], ["contacts", "Contacts", "n", {}]]
            + [[key[x], x, "n", {"sms_dlv": x}] for x in statuses]
            + [["rate", "Delivery rate", "pct"], ["demos", "Demo stage", "n", {"group": "demo"}], ["l2d", "Lead → demo", "pct"]])
    return [
        {"type": "tiles", "title": "SMS campaigns", "tiles": tiles},
        {"type": "stack", "title": "SMS contacts by campaign ID and delivery status", "legend": [(x, x, DLV_TONE.get(x, "slate")) for x in statuses], "part_key": "sms_dlv",
         "rows": [{"label": c, "parts": [sum(1 for r in items if r["sms_dlv"] == x) for x in statuses], "total": len(items), "drill": D(sms_cid=c)}
                  for c, items in sorted(camps.items(), key=lambda kv: -len(kv[1]))]},
        {"type": "table", "title": "SMS report by campaign ID", "compact": len(statuses) > 4, "columns": cid_cols, "rows": crows},
        {"type": "table", "title": "SMS report by campaign variant (engagement)", "compact": len(statuses) > 4, "columns": cols, "rows": trows},
    ]


def _mkt_overview(raw, rows, args, crng, cfg):
    meta = raw["meta"]
    kind_of = meta.get("mkt_kind", {})
    unknown_rows = _unknown_rows(rows)
    unknown = len(unknown_rows)
    rows = [r for r in rows if r["kind"] != "unknown"]
    by_src = defaultdict(list)
    for r in rows:
        by_src[r["source"]].append(r)
    deals = [d for d in raw.get("bdm", {}).values() if d["source"] in kind_of and in_range(d["created"], crng)]
    d_src, w_src = Counter(d["source"] for d in deals), Counter(d["source"] for d in deals if d["won"])
    spend = _spend_in(raw.get("spend", []), crng, meta.get("source_alias"))
    known = len(rows)
    total = known + (unknown or 0)
    stats = []
    for s in set(by_src) | set(d_src):
        n = len(by_src.get(s, []))
        stats.append({"source": s, "kind": kind_of.get(s, "outbound"), "leads": n, "demos": sum(1 for r in by_src.get(s, []) if r["group"] == "demo"),
                      "deals": d_src[s], "won": w_src[s], "l2deal": _pct(d_src[s], n), "spend": spend.get(s, 0),
                      "cpl": round(spend[s] / n, 1) if n and spend.get(s) else None})

    def best(key, label, note, fmt=None, min_leads=0, low=False):
        pool = [x for x in stats if x[key] not in (None, 0) and x["leads"] >= min_leads]
        if not pool:
            return {"label": label, "value": "—", "note": "Not enough data yet"}
        top = (min if low else max)(pool, key=lambda x: x[key])
        val = top[key]
        shown = fmt_value(val, fmt)
        return {"label": label, "value": top["source"], "note": note.format(v=shown, n=top["leads"]), "tone": "ok",
                "drill": D(source=top["source"]), "help": None}

    def fmt_value(v, fmt):
        if fmt == "pct":
            return f"{v}%"
        if fmt == "sar":
            return f"SAR {v:,.0f}"
        return f"{v:,}"

    min_n = 30
    best_tiles = [best("leads", "Most leads", "{v} leads"),
                  best("won", "Most won deals", "{v} won deals"),
                  best("l2deal", "Best lead → deal", "{v} of {n} leads became deals", "pct", min_leads=min_n),
                  best("cpl", "Lowest cost per lead", "{v} per lead", "sar", min_leads=min_n, low=True)]
    for t, h in zip(best_tiles, ["The channel with the most leads in the dates above.",
                                 "The channel with the most BD deals now won, created in the dates above.",
                                 f"Highest deals ÷ leads among channels with at least {min_n} leads.",
                                 f"Lowest spend ÷ leads among channels with spend and at least {min_n} leads."]):
        t["help"] = h
    inbound = sum(1 for r in rows if r["kind"] == "inbound")
    outbound = known - inbound
    tiles = [{"label": "All contacts", "value": total, "note": "Every lead source, including unknown", "tone": "hero"},
             {"label": "Inbound", "value": inbound, "note": f"{_pct(inbound, total) or 0}% of contacts", "drill": D(kind="inbound")},
             {"label": "Outbound", "value": outbound, "note": f"{_pct(outbound, total) or 0}% of contacts", "drill": D(kind="outbound")},
             {"label": "Unknown lead source", "value": unknown, "note": f"{_pct(unknown, total) or 0}% of contacts have no lead source", "tone": "warn", "drill": D(kind="unknown")}]
    stats.sort(key=lambda x: -x["leads"])
    trows = [{"label": x["source"], "type": x["kind"].title(), "leads": x["leads"], "share": _pct(x["leads"], total), "demos": x["demos"],
              "deals": x["deals"], "won": x["won"], "l2deal": x["l2deal"], "drill": D(source=x["source"])} for x in stats]
    if unknown:
        trows.append({"label": "Unknown lead source", "type": "—", "leads": unknown, "share": _pct(unknown, total), "demos": sum(1 for r in unknown_rows if r["group"] == "demo"),
                      "deals": None, "won": None, "l2deal": None, "drill": D(kind="unknown")})
    trows.append({"label": "All contacts", "type": "", "leads": total, "share": 100.0 if total else None,
                  "demos": sum(x["demos"] for x in stats), "deals": sum(x["deals"] for x in stats), "won": sum(x["won"] for x in stats),
                  "l2deal": _pct(sum(x["deals"] for x in stats), known), "_total": True, "drill": D()})
    cols = [["label", "Lead source"], ["type", "Type"], ["leads", "Contacts", "n", {}], ["share", "Share", "pct"], ["demos", "Demo stage", "n", {"group": "demo"}],
            ["deals", "Deals", "n"], ["won", "Won", "n"], ["l2deal", "Lead → deal", "pct"]]
    blocks = [{"type": "tiles", "title": "Contacts", "tiles": tiles},
              {"type": "tiles", "title": "Best channel", "tiles": best_tiles},
              {"type": "bars", "title": "Contacts by lead source", "rows": [{"label": x["source"], "value": x["leads"], "drill": D(source=x["source"])} for x in stats]
               + [{"label": "No lead source", "value": unknown, "drill": D(kind="unknown") if unknown else None}]},
              {"type": "table", "title": "Contacts by channel, including unknown", "columns": cols, "rows": trows}]
    return {"id": "overview", "title": "Overview", "blocks": blocks}

def _mkt_unknown_tab(raw, rows):
    meta = raw["meta"]
    rs = _unknown_rows(rows)
    g = Counter(r["group"] for r in rs)
    per = defaultdict(list)
    for r in rs:
        per[r["owner"]].append(r)
    owners = sorted(per, key=lambda o: -len(per[o]))
    tiles = [{"label": "Unknown lead source", "value": len(rs), "note": "Contacts with no lead source", "tone": "hero", "drill": D(kind="unknown")},
             {"label": "Untouched", "value": g["untouched"], "note": "Status New or empty", "tone": "warn", "drill": D(kind="unknown", group="untouched")},
             {"label": "In progress", "value": g["progress"], "note": "Calling, follow-up, emailed", "drill": D(kind="unknown", group="progress")},
             {"label": "Demo stage", "value": g["demo"], "note": "Booked, in demo or onboarding", "tone": "ok", "drill": D(kind="unknown", group="demo")},
             {"label": "Disqualified", "value": g["lost"], "note": "NQL, not interested, lost", "drill": D(kind="unknown", group="lost")},
             {"label": "No owner", "value": len(per.get(None, [])), "note": "Nobody assigned", "tone": "warn", "drill": D(kind="unknown", owner=None)}]
    table = []
    for o in owners:
        gg = Counter(r["group"] for r in per[o])
        table.append({"label": _owner_name(meta, o), "total": len(per[o]), **{k: gg[k] for k, *_ in SDR_GROUPS}, "drill": D(kind="unknown", owner=o)})
    if table:
        table.append({"label": "All owners", "total": len(rs), **{k: g[k] for k, *_ in SDR_GROUPS}, "drill": D(kind="unknown"), "_total": True})
    return {"id": "unknown", "title": "Unknown lead source", "blocks": [
        {"type": "tiles", "title": "Unknown lead source", "tiles": tiles},
        {"type": "bars", "title": "Lead status", "rows": [{**b, "drill": {**b["drill"], "kind": "unknown"}} for b in _bars_drill(Counter(r["status"] for r in rs), "status", "No status")]},
        {"type": "stack", "title": "Contacts per owner", "legend": SDR_GROUPS, "part_key": "group",
         "rows": [{"label": _owner_name(meta, o), "parts": [sum(1 for r in per[o] if r["group"] == k) for k, *_ in SDR_GROUPS], "total": len(per[o]), "drill": D(kind="unknown", owner=o)} for o in owners[:25]]},
        {"type": "table", "title": "Each owner’s unknown-source contacts by status", "columns": [["label", "Owner"], ["total", "Contacts", "n", {}]] + [[k, l, "n", {"group": k}] for k, l, _ in SDR_GROUPS], "rows": table},
    ]}



# ---------------------------------------------------------------- Email sequences
MEETING_DAYS, DEAL_DAYS = 30, 60
ROW_KEYS = ["sent", "reached", "contacts", "open_rate", "click_rate", "replies", "hs_reply_rate", "repliers", "reply_rate", "link_meet", "hs_meet_rate",
            "meet", "deal", "bounced", "failed", "unsub"]
EMAIL_COLS = [["created", "Last sequence email"], ["owner", "Contact owner"], ["kind", "Sequence(s)"], ["source", "Emails sent"], ["status", "Replied"]]


MAIN_DOMAIN = "darbpay.com"


def _dom_ok(v, dom):
    d = v[10] if len(v) > 10 else None
    if not dom:
        return True
    if dom == "__other__":
        return bool(d) and d != MAIN_DOMAIN
    return d == dom


def _tpl_name(raw, tid):
    subj = raw.get("tpl_subject", {}).get(tid)
    return subj or (f"Template {tid}" if tid else "No template")


def _seq_name(meta, sid):
    return meta.get("seq_names", {}).get(sid) or (f"Sequence {sid}" if sid else "No sequence")


def filter_email(raw, args, today, cfg):
    """Sequence emails matching the Email filters (activity date, sequence, sender). Returns (emails, filters)."""
    meta = raw["meta"]
    allm = raw.get("seq_emails", {})
    date_opts = date_options("Sent", all_value="", all_label="All email dates (all time)")
    when = args.get("emdate", "") if args.get("emdate", "") in {o[0] for o in date_opts} else ""
    rng = period(args, "emdate", when, today, cfg)
    seqs = Counter(v[1] for v in allm.values())
    seq_opts = [_opt("", "All sequences")] + sorted((_opt(sq, _seq_name(meta, sq)) for sq in seqs if sq), key=lambda o: o[1].lower())
    senders = Counter(v[7] for v in allm.values())
    snd_opts = [_opt("", "All senders")] + sorted((_opt(o or "__none__", _owner_name(meta, o)) for o in senders), key=lambda o: o[1])
    sq, snd = picked(args, "emseq"), picked(args, "emsender")
    tpls = Counter(v[9] for v in allm.values() if len(v) > 9 and v[9] and (not sq or v[1] in sq))
    tpl_opts = [_opt("", "All templates")] + sorted((_opt(t, _tpl_name(raw, t)) for t in tpls), key=lambda o: o[1].lower())
    tpl = picked(args, "emtpl")
    doms = Counter(v[10] for v in allm.values() if len(v) > 10 and v[10])
    dom_opts = [_opt("", "All sending domains"), _opt("__other__", f"Non-{MAIN_DOMAIN} domains only"), _opt(MAIN_DOMAIN, f"{MAIN_DOMAIN} only")] + \
               [_opt(d, d) for d, _ in doms.most_common() if d != MAIN_DOMAIN]
    dom = picked(args, "emdomain")
    filters = [date_filter("emdate", "Email activity date", date_opts, when, args, tabs=["email"]),
               {"key": "emseq", "label": "Sequence", "options": seq_opts, "value": sq, "multi": True, "tabs": ["email"]},
               {"key": "emdomain", "label": "Sending domain", "options": dom_opts, "value": dom, "multi": True, "tabs": ["email"]},
               {"key": "emtpl", "label": "Template", "options": tpl_opts, "value": tpl, "multi": True, "tabs": ["email"]},
               {"key": "emsender", "label": "Sender", "options": snd_opts, "value": snd, "multi": True, "tabs": ["email"]}]
    emails = [(k, v) for k, v in allm.items() if in_range(v[0], rng) and (not sq or v[1] in sq) and _match(v[7], snd)
              and (not tpl or (len(v) > 9 and v[9] in tpl)) and (not dom or any(_dom_ok(v, d) for d in dom))]
    return emails, filters, rng, sq


def _email_facts(raw, emails, rng, sq):
    """Everything the report and its lists count, per sequence and in total."""
    mkt = raw.get("mkt", {})
    first_sent = {}
    for _, v in emails:
        if v[2] == "SENT" and v[6]:
            if v[6] not in first_sent or v[0] < first_sent[v[6]]:
                first_sent[v[6]] = v[0]
    meet_by_contact = defaultdict(list)
    for m in raw.get("meetings", {}).values():
        for c in m[3]:
            meet_by_contact[c].append(m)
    deals_by_contact = defaultdict(list)
    for did, cids in raw.get("deal_contacts", {}).items():
        d = raw.get("bdm", {}).get(did)
        if d:
            for c in cids:
                deals_by_contact[c].append((did, d))

    def within(day, start, days):
        if not day or not start:
            return False
        a, b = date.fromisoformat(start), date.fromisoformat(day)
        return a <= b <= a + timedelta(days=days)

    met = {c for c, s0 in first_sent.items() if any(within(m[0], s0, MEETING_DAYS) for m in meet_by_contact.get(c, []))}
    first_any = {}
    for _, v in emails:
        if v[6] and (v[6] not in first_any or v[0] < first_any[v[6]]):
            first_any[v[6]] = v[0]
    met_link = {c for c, s0 in first_any.items() if any(len(m) > 4 and m[4] == "MEETINGS_PUBLIC" and within(m[0], s0, MEETING_DAYS) for m in meet_by_contact.get(c, []))}
    dealt = {c for c, s0 in first_sent.items() if any(within(d["created"], s0, DEAL_DAYS) for _, d in deals_by_contact.get(c, []))}
    meetings_n = sum(1 for c, s0 in first_sent.items() for m in meet_by_contact.get(c, []) if within(m[0], s0, MEETING_DAYS))
    deals_n = len({did for c, s0 in first_sent.items() for did, d in deals_by_contact.get(c, []) if within(d["created"], s0, DEAL_DAYS)})
    enrolled = {k for k, r in mkt.items() if r.get("seq_last_on") and in_range(r["seq_last_on"], rng) and (not sq or r.get("seq_last") in sq)}
    return first_sent, met, dealt, meetings_n, deals_n, enrolled, met_link


def _enrollments(raw, emails):
    """Enrollments the way HubSpot’s sequence Insights counts them: one per sequence and recipient.
    Returns {(sequence, recipient): facts}. Recipient is the address fingerprint, or the contact when no address was stored."""
    mkt = raw.get("mkt", {})
    out = {}
    for _, v in emails:
        who = (v[8] if len(v) > 8 and v[8] else None) or (f"c:{v[6]}" if v[6] else None)
        if not who:
            continue
        e = out.setdefault((v[1], who), {"contact": v[6], "opened": False, "clicked": False, "replied": False, "bounced": False, "failed": False,
                                         "sent": 0, "last": "", "first": v[0]})
        if v[6] and not e["contact"]:
            e["contact"] = v[6]
        e["first"] = min(e["first"], v[0])
        if v[2] == "SENT":
            e["sent"] += 1
            e["last"] = max(e["last"], v[0])
            e["opened"] |= v[3] > 0
            e["clicked"] |= v[4] > 0
            e["replied"] |= v[5] > 0
        e["bounced"] |= v[2] == "BOUNCED"
        e["failed"] |= v[2] == "FAILED"
    for e in out.values():
        r = mkt.get(e["contact"] or "", {})
        e["unsub"] = bool(r.get("optout11")) and not e["replied"] and not e["bounced"]
        e["noresp"] = not (e["replied"] or e["bounced"] or e["unsub"])
    return out


def _pct2(part, whole):
    return round(100 * part / whole, 2) if whole else None


def _seq_stats(items, emails_sent):
    n = len(items)
    c = lambda k: sum(1 for e in items if e[k])
    _pct = _pct2  # HubSpot shows sequence rates to two decimals
    return {"enrolled": n, "sent": emails_sent, "replies": c("replied"), "reply_rate": _pct(c("replied"), n), "noresp": c("noresp"), "noresp_rate": _pct(c("noresp"), n),
            "opens": c("opened"), "open_rate": _pct(c("opened"), n), "clicks": c("clicked"), "click_rate": _pct(c("clicked"), n),
            "bounced": c("bounced"), "bounce_rate": _pct(c("bounced"), n), "unsubs": c("unsub"), "unsub_rate": _pct(c("unsub"), n)}


def _email_blocks(raw, emails, rng, sq, enr=None):
    meta = raw["meta"]
    warn = []
    if meta.get("email_error"):
        warn = [{"type": "message", "tone": "error", "text": f"Sequence emails couldn’t be read from HubSpot: {meta['email_error']} "
                 "Add the missing scope to the HubSpot private app (see the README), then rebuild from the admin panel."}]
    if not emails:
        allm = raw.get("seq_emails", {})
        if allm and not any(len(v) > 10 and v[10] for v in allm.values()):
            return warn + [{"type": "message", "text": "Sending domains haven’t been fetched from HubSpot yet, so the Sending domain filter can’t match anything. "
                            "They arrive with the next full pull; until then, pick All sending domains."}]
        return warn + [{"type": "message", "text": "No sequence emails match these filters. Pick All in the Email filters to see every sequence."}]
    enr = enr if enr is not None else _enrollments(raw, emails)
    sent_by_seq = Counter(v[1] for _, v in emails if v[2] == "SENT")
    t = _seq_stats(list(enr.values()), sum(sent_by_seq.values()))
    insights = [{"label": "Total enrollments", "value": t["enrolled"], "note": f"{t['enrolled']:,} contacts", "tone": "hero", "drill": D(em="enrolled")},
                {"label": "Reply rate", "value": t["reply_rate"], "fmt": "pct", "note": f"{t['replies']:,} replies", "tone": "ok", "drill": D(em="replied")},
                {"label": "No response", "value": t["noresp_rate"], "fmt": "pct", "note": f"{t['noresp']:,} no response", "tone": "warn", "drill": D(em="noresp")}]
    engagement = [{"label": "Open rate", "value": t["open_rate"], "fmt": "pct", "note": f"{t['opens']:,} opens", "drill": D(em="opened")},
                  {"label": "Click rate", "value": t["click_rate"], "fmt": "pct", "note": f"{t['clicks']:,} clicks", "drill": D(em="clicked")},
                  {"label": "Bounce rate", "value": t["bounce_rate"], "fmt": "pct", "note": f"{t['bounced']:,} bounced", "tone": "bad", "drill": D(em="bounced")},
                  {"label": "Unsubscribe rate", "value": t["unsub_rate"], "fmt": "pct", "note": f"{t['unsubs']:,} unsubscribes", "tone": "warn", "drill": D(em="unsub")}]
    by_seq = defaultdict(list)
    for (sid, _), e in enr.items():
        by_seq[sid].append(e)
    rows = []
    for sid, items in sorted(by_seq.items(), key=lambda kv: -len(kv[1])):
        rows.append({"label": _seq_name(meta, sid), **_seq_stats(items, sent_by_seq[sid]), "drill": D(emseq_row=sid)})
    rows.append({"label": "All sequences", **t, "drill": D(), "_total": True})
    cols1 = [["label", "Sequence"], ["enrolled", "Total enrollments", "n", {"em": "enrolled"}], ["sent", "Emails sent", "n"],
             ["reply_rate", "Reply rate", "pct"], ["replies", "Replies", "n", {"em": "replied"}],
             ["noresp_rate", "No response", "pct"], ["noresp", "No response (contacts)", "n", {"em": "noresp"}]]
    cols2 = [["label", "Sequence"], ["open_rate", "Open rate", "pct"], ["opens", "Opens", "n", {"em": "opened"}], ["click_rate", "Click rate", "pct"],
             ["clicks", "Clicks", "n", {"em": "clicked"}], ["bounce_rate", "Bounce rate", "pct"], ["bounced", "Bounced", "n", {"em": "bounced"}],
             ["unsub_rate", "Unsubscribe rate", "pct"], ["unsubs", "Unsubscribes", "n", {"em": "unsub"}]]
    months = defaultdict(Counter)
    for _, v in emails:
        months[v[0][:7]][v[2]] += 1
    month_rows = [{"label": m, "parts": [c["SENT"], c["BOUNCED"], c["FAILED"]], "total": sum(c.values()), "drill": None} for m, c in sorted(months.items())]
    allv_ = [v for _, v in emails]
    step_agg = _agg(allv_, lambda v: (v[1], v[9] if len(v) > 9 else ""), optout=lambda c: raw.get("mkt", {}).get(c, {}).get("optout11"))
    tpl_rows = _template_rows(raw, emails, step_agg)
    daily = _daily_blocks(raw, emails)
    return warn + [
        {"type": "tiles", "title": "Insights", "tiles": insights},
        {"type": "tiles", "title": "Email engagement", "tiles": engagement},
    ] + daily + [
        {"type": "table", "title": "Insights by sequence", "compact": True, "columns": cols1, "rows": rows},
        {"type": "table", "title": "Email engagement by sequence", "compact": True, "columns": cols2, "rows": rows},
    ] + _template_summary(raw, emails, step_agg) + [
        {"type": "table", "title": "By template (each sequence step)", "compact": True, "help_cols": {"Open rate": "Sent emails opened at least once ÷ sent emails (per email, not per person).",
                       "Click rate": "Sent emails clicked at least once ÷ sent emails (per email).",
                       "Reply rate": "Sent emails that got a reply ÷ sent emails (per email).",
                       "Bounce rate": "Bounced emails ÷ emails attempted (per email)."}, "columns": [
            ["label", "Sequence"], ["step", "Step", "n"], ["template", "Template (subject)"], ["sent", "Emails sent", "n"],
            ["open_rate", "Open rate", "pct"], ["click_rate", "Click rate", "pct"], ["reply_rate", "Reply rate", "pct"], ["bounce_rate", "Bounce rate", "pct"],
            ["dropoff", "Drop-off from previous step", "pct"]], "rows": tpl_rows},
    ]


def _who(v):
    return (v[8] if len(v) > 8 and v[8] else None) or (f"c:{v[6]}" if v[6] else None)


def _agg(vals, keyfn, optout=None, step1=None, days=False):
    """One pass over the emails, tallied per key: attempts, delivered, bounced, failed, opened, clicked, replied (per email),
    and the recipients, openers, repliers and unsubscribed contacts (per person)."""
    out = {}
    get = out.get
    for v in vals:
        k = keyfn(v)
        a = get(k)
        if a is None:
            a = out[k] = {"att": 0, "sent": 0, "bounced": 0, "failed": 0, "opened": 0, "clicked": 0, "replied": 0, "new": 0,
                          "who": set(), "open_who": set(), "reply_who": set(), "unsub": set(), "days": set()}
        w = v[8] if len(v) > 8 and v[8] else (("c:" + v[6]) if v[6] else None)
        a["att"] += 1
        st = v[2]
        if st == "SENT":
            a["sent"] += 1
            if days:
                a["days"].add(v[0])
            if v[3]:
                a["opened"] += 1
                if w:
                    a["open_who"].add(w)
            if v[4]:
                a["clicked"] += 1
            if v[5]:
                a["replied"] += 1
                if w:
                    a["reply_who"].add(w)
        elif st == "BOUNCED":
            a["bounced"] += 1
        elif st == "FAILED":
            a["failed"] += 1
        if w:
            a["who"].add(w)
        if optout is not None and v[6] and optout(v[6]):
            a["unsub"].add(v[6])
        if step1 is not None and len(v) > 9 and v[9] == step1.get(v[1]):
            a["new"] += 1
    return out


def _merge(parts):
    """Adds several tallies together (counts summed, people combined so each counts once)."""
    m = {"att": 0, "sent": 0, "bounced": 0, "failed": 0, "opened": 0, "clicked": 0, "replied": 0, "new": 0,
         "who": set(), "open_who": set(), "reply_who": set(), "unsub": set(), "days": set()}
    for a in parts:
        for k in ("att", "sent", "bounced", "failed", "opened", "clicked", "replied", "new"):
            m[k] += a[k]
        for k in ("who", "open_who", "reply_who", "unsub", "days"):
            m[k] |= a[k]
    return m


def _daily_blocks(raw, emails):
    """Volume view: what the daily sending produces. Rates here are per email."""
    allv = [v for _, v in emails]
    if not allv:
        return []
    first_step = {}
    for v in allv:  # the template that went out first in each sequence is its step 1
        t = v[9] if len(v) > 9 else ""
        if v[1] not in first_step or (v[0], t) < first_step[v[1]]:
            first_step[v[1]] = (v[0], t)
    step1 = {sid: t for sid, (_, t) in first_step.items()}
    days_seen = {v[0] for v in allv}
    span = (date.fromisoformat(max(days_seen)) - date.fromisoformat(min(days_seen))).days + 1
    weekly = span > 45

    def bucket(day):
        if not weekly:
            return day
        d0 = date.fromisoformat(day)
        return (d0 - timedelta(days=(d0.weekday() + 1) % 7)).isoformat()  # weeks start Sunday

    per_day = Counter(v[0] for v in allv if v[2] == "SENT")
    groups = _agg(allv, (lambda v: bucket(v[0])) if weekly else (lambda v: v[0]), step1=step1)
    total = _merge(groups.values())

    def row(label, a):
        n = a["sent"]
        return {"label": label, "sent": n, "new": a["new"], "reached": len(a["who"]), "opened": a["opened"], "open_rate": _pct2(a["opened"], n),
                "clicked": a["clicked"], "click_rate": _pct2(a["clicked"], n), "replied": a["replied"], "reply_rate": _pct2(a["replied"], n),
                "bounced": a["bounced"], "bounce_rate": _pct2(a["bounced"], a["att"]), "drill": None}

    rows = [row(f"Week of {g}" if weekly else g, a) for g, a in sorted(groups.items(), reverse=True)]
    tot = row("All days", total)
    rows.append({**tot, "_total": True})
    active = len(per_day)
    avg = round(tot["sent"] / active) if active else 0
    busiest_day, busiest_n = max(per_day.items(), key=lambda kv: kv[1]) if per_day else ("—", 0)
    k = lambda x: round(1000 * x / tot["sent"], 1) if tot["sent"] else None
    tiles = [{"label": "Emails per day", "value": avg, "note": f"Average over {active:,} sending days", "tone": "hero"},
             {"label": "Busiest day", "value": busiest_n, "note": f"Emails sent on {busiest_day}"},
             {"label": "Replies per 1,000 emails", "value": k(tot["replied"]), "note": f"{tot['replied']:,} emails replied to", "tone": "ok"},
             {"label": "Opens per 1,000 emails", "value": k(tot["opened"]), "note": f"{tot['opened']:,} emails opened"},
             {"label": "Clicks per 1,000 emails", "value": k(tot["clicked"]), "note": f"{tot['clicked']:,} emails clicked"},
             {"label": "Bounces per 1,000 emails", "value": round(1000 * tot["bounced"] / max(1, tot["sent"] + tot["bounced"]), 1), "note": f"{tot['bounced']:,} bounced", "tone": "bad"}]
    chart = [{"label": r["label"].replace("Week of ", "wk "), "parts": [r["sent"], r["bounced"]], "total": r["sent"] + r["bounced"], "drill": None} for r in reversed(rows[:-1])][-31:]
    unit = "week" if weekly else "day"
    return [
        {"type": "tiles", "title": "Daily email performance", "tiles": tiles},
        {"type": "stack", "title": f"Emails per {unit}", "legend": [("SENT", "Sent", "ok"), ("BOUNCED", "Bounced", "bad")], "rows": chart},
        {"type": "table", "title": f"Performance per {unit} (rates per email)", "compact": True,
         "help_cols": {**{"Open rate": "Sent emails opened at least once ÷ sent emails (per email, not per person).",
                       "Click rate": "Sent emails clicked at least once ÷ sent emails (per email).",
                       "Reply rate": "Sent emails that got a reply ÷ sent emails (per email).",
                       "Bounce rate": "Bounced emails ÷ emails attempted (per email)."}, "Opened": "Sent emails opened at least once.", "Clicked": "Sent emails clicked at least once.",
                       "Replied": "Sent emails that got a reply.", "Bounced": "Emails that bounced.", unit.title(): f"The {unit}, Sunday to Saturday where weekly, Riyadh time."}, "columns": [
            ["label", unit.title()], ["sent", "Emails sent", "n"], ["new", "New enrollments (step 1)", "n"], ["reached", "People reached", "n"],
            ["opened", "Opened", "n"], ["open_rate", "Open rate", "pct"], ["clicked", "Clicked", "n"], ["click_rate", "Click rate", "pct"],
            ["replied", "Replied", "n"], ["reply_rate", "Reply rate", "pct"], ["bounced", "Bounced", "n"], ["bounce_rate", "Bounce rate", "pct"]], "rows": rows},
    ] + _domain_blocks(raw, allv) + _user_blocks(raw, allv)


def _domain_blocks(raw, allv):
    mkt = raw.get("mkt", {})
    agg = _agg(allv, lambda v: (v[10] if len(v) > 10 and v[10] else "Unknown domain"), optout=lambda c: mkt.get(c, {}).get("optout11"))
    if len(agg) < 2 and "Unknown domain" in agg:
        return []
    rows = []
    for d, a in sorted(agg.items(), key=lambda kv: -kv[1]["att"]):
        uniq = len(a["who"])
        rows.append({"label": d, "type": "Main domain" if d == MAIN_DOMAIN else ("—" if d == "Unknown domain" else "Secondary domain"),
                     "sending": a["att"], "delivered": a["sent"], "delivery_rate": _pct2(a["sent"], a["att"]), "bounced": a["bounced"],
                     "bounce_rate": _pct2(a["bounced"], a["att"]), "failed": a["failed"], "unique": uniq, "open_rate": _pct2(len(a["open_who"]), uniq),
                     "reply_rate": _pct2(len(a["reply_who"]), uniq), "unsub_rate": _pct2(len(a["unsub"]), uniq), "drill": None})
    return [
        {"type": "stack", "title": "Sending by domain", "legend": [("d", "Delivered", "ok"), ("b", "Bounced", "bad"), ("f", "Failed", "warn")],
         "rows": [{"label": r["label"], "parts": [r["delivered"], r["bounced"], r["failed"]], "total": r["sending"], "drill": None} for r in rows]},
        {"type": "bars", "title": "Bounce rate by domain", "fmt": "pct", "tone": "bad",
         "rows": [{"label": r["label"], "value": r["bounce_rate"] or 0, "drill": None} for r in sorted(rows, key=lambda r: -(r["bounce_rate"] or 0))]},
        {"type": "table", "title": "By sending domain", "compact": True,
         "help_cols": {"Type": "Main domain (darbpay.com) or a secondary sending domain.",
                       "Open rate": "Distinct contacts who opened an email from this domain ÷ unique contacts it emailed.",
                       "Reply rate": "Distinct contacts who replied ÷ unique contacts the domain emailed.",
                       "Unsubscribe rate": "Contacts now opted out of one-to-one email ÷ unique contacts the domain emailed.",
                       "Unique contacts": "Distinct recipients the domain emailed."}, "columns": [
            ["label", "Sending domain"], ["type", "Type"], ["sending", "Sending", "n"], ["delivered", "Delivered", "n"], ["delivery_rate", "Delivery rate", "pct"],
            ["bounced", "Bounced", "n"], ["bounce_rate", "Bounce rate", "pct"], ["failed", "Failed", "n"], ["unique", "Unique contacts", "n"],
            ["open_rate", "Open rate", "pct"], ["reply_rate", "Reply rate", "pct"], ["unsub_rate", "Unsubscribe rate", "pct"]], "rows": rows},
    ]


def _user_blocks(raw, allv):
    """Sending per user (the email’s owner): volume, delivery, contacts, opens, replies and unsubscribes."""
    meta, mkt = raw["meta"], raw.get("mkt", {})
    optout = lambda c: mkt.get(c, {}).get("optout11")
    rows = []
    per_user = _agg(allv, lambda v: v[7], optout=optout, days=True)
    for o, a in per_user.items():
        uniq = len(a["who"])
        rows.append({"label": _owner_name(meta, o), "owner": o, "sending": a["att"], "delivered": a["sent"], "delivery_rate": _pct2(a["sent"], a["att"]),
                     "bounced": a["bounced"], "bounce_rate": _pct2(a["bounced"], a["att"]), "failed": a["failed"], "total_contacts": a["att"], "unique": uniq,
                     "repeat": a["att"] - uniq, "replies": len(a["reply_who"]), "reply_rate": _pct2(len(a["reply_who"]), uniq),
                     "opens": len(a["open_who"]), "open_rate": _pct2(len(a["open_who"]), uniq),
                     "unsubs": len(a["unsub"]), "unsub_rate": _pct2(len(a["unsub"]), uniq), "per_day": round(a["sent"] / len(a["days"])) if a["days"] else 0, "drill": None})
    if not rows:
        return []
    rows.sort(key=lambda r: -r["sending"])
    top = rows[:20]
    tot = {k: sum(r[k] for r in rows) for k in ("sending", "delivered", "bounced", "failed", "total_contacts", "repeat", "replies", "unsubs", "opens")}
    al = _merge(per_user.values())  # people combined across users, so a contact emailed by two users counts once
    all_unique = len(al["who"])
    tot["opens"], tot["replies"], tot["unsubs"] = len(al["open_who"]), len(al["reply_who"]), len(al["unsub"])
    total_row = {"label": "All users", **tot, "unique": all_unique, "delivery_rate": _pct2(tot["delivered"], tot["sending"]),
                 "bounce_rate": _pct2(tot["bounced"], tot["sending"]), "reply_rate": _pct2(tot["replies"], all_unique),
                 "open_rate": _pct2(tot["opens"], all_unique),
                 "unsub_rate": _pct2(tot["unsubs"], all_unique), "per_day": None, "_total": True, "drill": None}
    for r in rows + [total_row]:
        r["sending_parts"] = [r["delivered"], r["bounced"], r["failed"]]
    return [
        {"type": "table", "title": "Performance by user", "compact": True,
         "help_cols": {"Open rate": "Distinct contacts who opened one of this user’s sequence emails ÷ unique contacts the user emailed.",
                       "Reply rate": "Distinct contacts who replied ÷ unique contacts the user emailed.",
                       "Unsubscribe rate": "Contacts now opted out of one-to-one email ÷ unique contacts the user emailed.",
                       "Bounce rate": "Bounced emails ÷ emails the user tried to send."}, "bars": True, "parts_legend": [["Delivered", "ok"], ["Bounced", "bad"], ["Failed", "warn"]],
         "columns": [
            ["label", "User"], ["sending", "Sending", "sbar"], ["delivery_rate", "Delivery rate", "pct"], ["bounce_rate", "Bounce rate", "pct"],
            ["unique", "Unique contacts", "nbar"],
            ["open_rate", "Open rate", "pbar"], ["opens", "Opens", "n"],
            ["replies", "Replies", "nbar"], ["reply_rate", "Reply rate", "pct"],
            ["unsubs", "Unsubscribes", "nbar"], ["unsub_rate", "Unsubscribe rate", "pct"], ["per_day", "Delivered per day", "n"]],
         "rows": rows + [total_row]},
    ]


def _template_summary(raw, emails, step_agg):
    """Template-wise view across all sequences: how each email (template) performs wherever it’s used."""
    meta = raw["meta"]
    parts, seqs_of = defaultdict(list), defaultdict(set)
    for (sid, tid), a in step_agg.items():
        parts[tid or ""].append(a)
        seqs_of[tid or ""].add(sid)
    agg = {tid: (ps[0] if len(ps) == 1 else _merge(ps)) for tid, ps in parts.items()}
    if not agg or (len(agg) == 1 and "" in agg):
        return []
    rows = []
    for tid, a in agg.items():
        n, reached = a["sent"], len(a["who"])
        names = sorted(_seq_name(meta, x) for x in seqs_of[tid])
        joined = ", ".join(names)
        rows.append({"label": _tpl_name(raw, tid)[:70], "sequences": joined[:60] + ("…" if len(joined) > 60 else ""), "seq_n": len(names),
                     "sent": n, "reached": reached, "open_rate": _pct2(a["opened"], n), "click_rate": _pct2(a["clicked"], n), "reply_rate": _pct2(a["replied"], n),
                     "bounce_rate": _pct2(a["bounced"], a["att"]), "unsub_rate": _pct2(len(a["unsub"]), reached), "drill": None})
    rows.sort(key=lambda r: -r["sent"])
    top = [r for r in rows if r["sent"] >= 50][:15] or rows[:15]
    return [
        {"type": "bars", "title": "Open rate by template (per email, templates with 50+ emails)", "fmt": "pct",
         "rows": [{"label": r["label"], "value": r["open_rate"] or 0, "drill": None} for r in sorted(top, key=lambda r: -(r["open_rate"] or 0))]},
        {"type": "bars", "title": "Reply rate by template (per email)", "fmt": "pct", "tone": "ok",
         "rows": [{"label": r["label"], "value": r["reply_rate"] or 0, "drill": None} for r in sorted(top, key=lambda r: -(r["reply_rate"] or 0))]},
        {"type": "table", "title": "Template-wise breakdown (all sequences)", "compact": True,
         "help_cols": {**{"Open rate": "Sent emails opened at least once ÷ sent emails (per email, not per person).",
                       "Click rate": "Sent emails clicked at least once ÷ sent emails (per email).",
                       "Reply rate": "Sent emails that got a reply ÷ sent emails (per email).",
                       "Bounce rate": "Bounced emails ÷ emails attempted (per email)."}, "Unsubscribe rate": "Contacts now opted out of one-to-one email ÷ people this template reached."}, "columns": [
            ["label", "Template (subject)"], ["seq_n", "Used in sequences", "n"], ["sequences", "Sequences"], ["sent", "Emails sent", "n"],
            ["reached", "People reached", "n"], ["open_rate", "Open rate", "pct"], ["click_rate", "Click rate", "pct"], ["reply_rate", "Reply rate", "pct"],
            ["bounce_rate", "Bounce rate", "pct"], ["unsub_rate", "Unsubscribe rate", "pct"]], "rows": rows},
    ]


def _template_rows(raw, emails, agg):
    """One row per template inside its sequence, in send order (step 1 first). Rates are per email, as for single emails."""
    meta = raw["meta"]
    allv = [v for _, v in emails]
    first = {}
    for v in allv:
        k = (v[1], v[9] if len(v) > 9 else "")
        if k not in first or v[0] < first[k]:
            first[k] = v[0]
    seqs = defaultdict(list)
    for (sid, tid), a in agg.items():
        seqs[sid].append((first[(sid, tid)], -a["att"], tid, a))
    rows = []
    for sid in sorted(seqs, key=lambda s_: -sum(x[3]["att"] for x in seqs[s_])):
        prev = None
        for step, (_, _, tid, a) in enumerate(sorted(seqs[sid], key=lambda x: (x[0], x[1], x[2])), start=1):
            n, att = a["sent"], a["att"]
            rows.append({"label": _seq_name(meta, sid), "step": step, "template": _tpl_name(raw, tid)[:70], "sent": n,
                         "open_rate": _pct2(a["opened"], n), "click_rate": _pct2(a["clicked"], n), "reply_rate": _pct2(a["replied"], n),
                         "bounce_rate": _pct2(a["bounced"], att), "dropoff": _pct2(prev - att, prev) if prev else None, "drill": None})
            prev = att
    return rows

def email_drill(raw, args, spec, page, cfg):
    """Contacts behind a number on the Email report (enrollments with a known contact)."""
    today = datetime.now(ZoneInfo(cfg["timezone"])).date()
    emails, _, rng, sq = filter_email(raw, args, today, cfg)
    if spec.get("emseq_row"):
        emails = [(k, v) for k, v in emails if v[1] == spec["emseq_row"]]
    meta, mkt = raw["meta"], raw.get("mkt", {})
    enr = _enrollments(raw, emails)
    em = spec.get("em", "enrolled")
    key = {"enrolled": None, "replied": "replied", "noresp": "noresp", "opened": "opened", "clicked": "clicked", "bounced": "bounced", "unsub": "unsub"}.get(em)
    chosen = [((sid, who), e) for (sid, who), e in enr.items() if key is None or e[key]]
    chosen.sort(key=lambda kv: kv[1]["last"] or kv[1]["first"], reverse=True)
    unknown = sum(1 for _, e in chosen if not e["contact"])
    items_all = [{"id": e["contact"], "created": e["last"] or e["first"], "owner": _owner_name(meta, mkt.get(e["contact"], {}).get("owner")),
                  "kind": _seq_name(meta, sid), "source": f"{e['sent']:,}", "status": "Yes" if e["replied"] else "No"} for (sid, _), e in chosen if e["contact"]]
    start = max(0, page) * PAGE
    out = {"total": len(items_all), "page": page, "pages": (len(items_all) + PAGE - 1) // PAGE, "items": items_all[start:start + PAGE],
           "columns": [["created", "Last sequence email"], ["owner", "Contact owner"], ["kind", "Sequence"], ["source", "Emails sent"], ["status", "Replied"]]}
    if unknown:
        out["note"] = f"{unknown:,} of these enrollments have no contact record linked in HubSpot, so they can’t be listed."
    return out

MKT_TABS = [("overview", "Overview"), ("inbound", "Inbound marketing"), ("outbound", "Outbound marketing"), ("sms", "SMS campaigns"), ("email", "Email sequences")]


def compute_mkt(raw, args, today, cfg):
    """Builds only the Marketing report being viewed (args["_tab"]); the other tabs are sent empty and built when opened."""
    tab = args.get("_tab") if args.get("_tab") in dict(MKT_TABS) else "overview"
    sections = {t: {"id": t, "title": title, "blocks": [], "lazy": True} for t, title in MKT_TABS}
    if tab in ("overview", "inbound", "outbound"):
        rows, filters, cpre, apre = filter_mkt(raw, args, today, cfg, apply_sms=False)
        crng = period(args, "cpre", cpre, today, cfg)
        if tab == "overview":
            sections["overview"] = _mkt_overview(raw, rows, args, crng, cfg)
        elif tab == "inbound":
            sections["inbound"] = _mkt_tab("inbound", "Inbound marketing", raw, rows, crng, cfg, True, args)
        else:
            sections["outbound"] = _mkt_tab("outbound", "Outbound marketing", raw, rows, crng, cfg, False, args)
        summary = [("n", sum(1 for r in rows if r["kind"] == "inbound")), ("t", " inbound, "), ("n", sum(1 for r in rows if r["kind"] == "outbound")),
                   ("t", " outbound and "), ("n", sum(1 for r in rows if r["kind"] == "unknown")), ("t", " unknown-source contacts were created "),
                   ("b", _label(cpre, "created")), ("t", ".")]
    elif tab == "sms":
        sms_rows, filters, _ = filter_sms(raw, args, today, cfg)
        sections["sms"] = {"id": "sms", "title": "SMS campaigns", "blocks": _sms_blocks(raw, sms_rows)}
        summary = [("n", len(sms_rows)), ("t", " contacts with a known SMS Campaign ID match these SMS filters.")]
    else:
        em_rows, filters, em_rng, em_seq = filter_email(raw, args, today, cfg)
        enr = _enrollments(raw, em_rows)
        sections["email"] = {"id": "email", "title": "Email sequences", "blocks": _email_blocks(raw, em_rows, em_rng, em_seq, enr)}
        summary = [("n", len(enr)), ("t", " sequence enrollments and "), ("n", sum(1 for _, v in em_rows if v[2] == "SENT")),
                   ("t", " sent emails match these filters.")]
    mk = raw["meta"].get("mkt_kind", {})
    return {
        "filters": filters,
        "summary": summary,
        "sections": [sections[t] for t, _ in MKT_TABS],
        "active": tab,
        "notes": ["Leads are all contacts from these lead sources, whoever owns them, created (and, if picked, assigned) in the dates above.",
                  "Inbound sources: " + ", ".join(sorted(s for s, k in mk.items() if k == "inbound")) + ". Outbound sources: " + ", ".join(sorted(s for s, k in mk.items() if k == "outbound")) + ".",
                  "Deals and won deals are BD deals with that lead source, created in the dates above.",
                  "Spend comes from the ad platforms and the Google Sheet’s Spend tab; a week or month that only partly falls in the dates counts for its share of days."],
    }


# ---------------------------------------------------------------- Activation cadence
def _cad_settings():
    import cadence
    return cadence.load_settings()


def _cad_messages(raw, rng, picked_cads, settings):
    """Workflow WhatsApp messages in the date range:
    (cadence, template key, contact, day, replied, thread, status, group) per message. Shared template texts are
    attributed to a cadence by what the contact received around them (see cadence.attribute)."""
    import cadence
    groups = raw.get("wa_groups", {})
    admin = {g: v for g, v in settings.get("templates", {}).items() if v.get("name") or v.get("cadence")}
    out = []
    for tid, t in raw.get("wa_threads", {}).items():
        sent = t.get("sent", [])
        if not sent:
            continue
        rep_ms = t.get("replies") or []
        who = cadence.attribute(sent, groups, admin)
        for row, (cad, name) in zip(sent, who):
            day, ms, gid = row[0], row[1], row[2]
            if not in_range(day, rng):
                continue
            if picked_cads and cad not in picked_cads:
                continue
            status = row[3] if len(row) > 3 else None
            replied = any(ms < r <= ms + cadence.REPLY_HOURS * 3_600_000 for r in rep_ms)
            out.append((cad, f"{name}|{cad}", t.get("contact"), day, replied, tid, status, gid))
    return out

def _dlv(items):
    """Delivered (or read) messages; None when HubSpot didn’t give statuses."""
    if not any(m[6] for m in items):
        return None
    return sum(1 for m in items if m[6] in ("DELIVERED", "READ"))


def _read(items):
    if not any(m[6] for m in items):
        return None
    return sum(1 for m in items if m[6] == "READ")


def filter_cad(raw, args, today, cfg):
    settings = _cad_settings()
    opts = date_options("Sent")
    when = args.get("cadate") if args.get("cadate") in {o[0] for o in opts} else "this_month"
    rng = period(args, "cadate", when, today, cfg)
    cads = settings.get("cadences") or []
    cad_opts = [_opt("", "All cadences")] + [_opt(c, c) for c in cads] + [_opt("Not labelled yet", "Not labelled yet")]
    picked_cads = picked(args, "cad")
    filters = [date_filter("cadate", "Sent date", opts, when, args),
               {"key": "cad", "label": "Cadence", "options": cad_opts, "value": picked_cads, "multi": True}]
    return settings, rng, when, picked_cads, filters


def compute_cad(raw, args, today, cfg):
    meta = raw["meta"]
    settings, rng, when, picked_cads, filters = filter_cad(raw, args, today, cfg)
    msgs = _cad_messages(raw, rng, picked_cads, settings)
    import cadence
    groups = raw.get("wa_groups", {})
    labels = cadence.effective_labels(settings, groups)
    seqmap = cadence.effective_sequences(settings, meta.get("seq_names", {}))
    cads = [c for c in (settings.get("cadences") or []) if not picked_cads or c in picked_cads]
    # sequence emails of each cadence’s sequences
    allm = raw.get("seq_emails", {})
    em_by_cad = {c: [(k, v) for k, v in allm.items() if v[1] in set(seqmap.get(c, [])) and in_range(v[0], rng)] for c in cads}
    rows = []
    for c in cads + (["Not labelled yet"] if any(m[0] == "Not labelled yet" for m in msgs) else []):
        cm = [m for m in msgs if m[0] == c]
        em = em_by_cad.get(c, [])
        enr = _enrollments(raw, em) if em else {}
        st = _seq_stats(list(enr.values()), sum(1 for _, v in em if v[2] == "SENT")) if em else None
        reached = {m[2] for m in cm if m[2]}
        rows.append({"label": c, "wa_sent": len(cm), "wa_delivered": _dlv(cm), "wa_read": _read(cm), "wa_contacts": len(reached), "wa_replied": sum(1 for m in cm if m[4]),
                     "wa_reply_rate": _pct2(sum(1 for m in cm if m[4]), len(cm)), "em_enrolled": st["enrolled"] if st else 0,
                     "em_sent": st["sent"] if st else 0, "em_open_rate": st["open_rate"] if st else None, "em_reply_rate": st["reply_rate"] if st else None,
                     "em_bounce_rate": st["bounce_rate"] if st else None, "seqs": len(seqmap.get(c, [])), "drill": D(cad=c)})
    tot_wa, tot_rep = sum(r["wa_sent"] for r in rows), sum(r["wa_replied"] for r in rows)
    tot_em = sum(r["em_sent"] for r in rows)
    reached_all = {m[2] for m in msgs if m[2]}
    unlabelled = sum(1 for m in msgs if m[0] == "Not labelled yet")
    tiles = [{"label": "WhatsApp messages sent", "value": tot_wa, "note": "Sent by the cadence workflows", "tone": "hero", "drill": D(wa="sent")},
             {"label": "Contacts reached on WhatsApp", "value": len(reached_all), "note": "Distinct contacts", "drill": D(wa="sent")},
             {"label": "WhatsApp reply rate", "value": _pct2(tot_rep, tot_wa), "fmt": "pct", "note": f"{tot_rep:,} messages answered within 72 h", "tone": "ok", "drill": D(wa="replied")},
             {"label": "Sequence emails sent", "value": tot_em, "note": "From the cadences’ sequences"},
             {"label": "Email enrollments", "value": sum(r["em_enrolled"] for r in rows), "note": "Contacts enrolled in those sequences"}]
    blocks = []
    if meta.get("wa_error"):
        blocks.append({"type": "message", "tone": "error", "text": f"WhatsApp threads couldn’t be read from HubSpot: {meta['wa_error']} Check the conversations.read scope, then rebuild from the admin panel."})
    if unlabelled:
        blocks.append({"type": "message", "text": f"{unlabelled:,} WhatsApp messages belong to templates that aren’t labelled yet. An admin can label them in Admin panel → Activation cadence setup."})
    if not any(seqmap.get(c) for c in cads):
        blocks.append({"type": "message", "text": "No sequences are linked to the cadences yet, so emails show 0. An admin can tick each cadence’s sequences in Admin panel → Activation cadence setup."})
    weeks = defaultdict(lambda: [0, 0])
    for m in msgs:
        d0 = date.fromisoformat(m[3]); weeks[(d0 - timedelta(days=(d0.weekday() + 1) % 7)).isoformat()][0] += 1
    for c in cads:
        for _, v in em_by_cad.get(c, []):
            if v[2] == "SENT":
                d0 = date.fromisoformat(v[0]); weeks[(d0 - timedelta(days=(d0.weekday() + 1) % 7)).isoformat()][1] += 1
    trows = []
    by_tpl = defaultdict(list)
    for m in msgs:
        by_tpl[m[1]].append(m)
    for key, items in sorted(by_tpl.items(), key=lambda kv: (kv[0].split("|")[1], -len(kv[1]))):
        name, cad = key.split("|", 1)
        gid = Counter(m[7] for m in items).most_common(1)[0][0]
        trows.append({"label": name, "cadence": cad if cad != "Not labelled yet" else "—", "sample": (groups.get(gid, {}).get("sample") or "")[:48] + "…",
                      "sent": len(items), "delivered": _dlv(items), "read": _read(items), "contacts": len({m[2] for m in items if m[2]}), "replied": sum(1 for m in items if m[4]),
                      "reply_rate": _pct2(sum(1 for m in items if m[4]), len(items)), "drill": D(tpl=key)})
    blocks += [
        {"type": "tiles", "title": "Activation cadences", "tiles": tiles},
        {"type": "table", "title": "By cadence", "compact": True, "columns": [
            ["label", "Cadence"], ["wa_sent", "WhatsApp sent", "n", {"wa": "sent"}], ["wa_delivered", "Delivered", "n"], ["wa_read", "Read", "n"],
            ["wa_contacts", "WhatsApp contacts", "n"], ["wa_replied", "WhatsApp replies", "n", {"wa": "replied"}],
            ["wa_reply_rate", "WhatsApp reply rate", "pct"], ["seqs", "Sequences", "n"], ["em_enrolled", "Email enrollments", "n"], ["em_sent", "Emails sent", "n"],
            ["em_open_rate", "Email open rate", "pct"], ["em_reply_rate", "Email reply rate", "pct"], ["em_bounce_rate", "Email bounce rate", "pct"]], "rows": rows},
        {"type": "stack", "title": "Messages per week", "legend": [("w", "WhatsApp", "ok"), ("e", "Email", "slate")],
         "rows": [{"label": f"wk {w}", "parts": v, "total": sum(v), "drill": None} for w, v in sorted(weeks.items())][-26:]},
        {"type": "table", "title": "WhatsApp templates", "compact": True, "columns": [
            ["label", "Template"], ["cadence", "Cadence"], ["sample", "Message starts with"], ["sent", "Sent", "n", {"wa": "sent"}], ["delivered", "Delivered", "n"],
            ["read", "Read", "n"], ["contacts", "Contacts", "n"],
            ["replied", "Replies", "n", {"wa": "replied"}], ["reply_rate", "Reply rate", "pct"]], "rows": trows},
    ]
    return {"filters": filters,
            "summary": [("n", tot_wa), ("t", " WhatsApp messages and "), ("n", tot_em), ("t", " sequence emails were sent by the activation cadences "),
                        ("b", _label(when, "sent")), ("t", ".")],
            "sections": [{"id": "overview", "title": "Overview", "blocks": blocks}],
            "notes": ["WhatsApp messages are those the cadence workflows sent (system-sent messages on the contact’s WhatsApp thread), grouped into templates by their text.",
                      "A WhatsApp message counts as replied when the contact wrote back within 72 hours; automatic away messages from a contact’s own business account are left out.",
                      "Emails come from the sequences each cadence enrolls contacts into, as set in the admin panel."]}


def cad_drill(raw, args, spec, page, cfg):
    today = datetime.now(ZoneInfo(cfg["timezone"])).date()
    settings, rng, when, picked_cads, _ = filter_cad(raw, args, today, cfg)
    msgs = _cad_messages(raw, rng, picked_cads, settings)
    if spec.get("cad"):
        msgs = [m for m in msgs if m[0] == spec["cad"]]
    if spec.get("tpl"):
        msgs = [m for m in msgs if m[1] == spec["tpl"]]
    if spec.get("wa") == "replied":
        msgs = [m for m in msgs if m[4]]
    meta, mkt = raw["meta"], raw.get("mkt", {})
    import cadence
    labels = cadence.effective_labels(settings, raw.get("wa_groups", {}))
    per = {}
    for m in msgs:
        if not m[2]:
            continue
        p = per.setdefault(m[2], {"last": "", "n": 0, "replied": False, "cads": set()})
        p["last"] = max(p["last"], m[3]); p["n"] += 1; p["replied"] |= m[4]; p["cads"].add(m[1].split("|")[0])
    ids = sorted(per, key=lambda c: per[c]["last"], reverse=True)
    items_all = [{"id": c, "created": per[c]["last"], "owner": _owner_name(meta, mkt.get(c, {}).get("owner")), "kind": ", ".join(sorted(per[c]["cads"]))[:80],
                  "source": f"{per[c]['n']:,}", "status": "Yes" if per[c]["replied"] else "No"} for c in ids]
    start = max(0, page) * PAGE
    return {"total": len(items_all), "page": page, "pages": (len(items_all) + PAGE - 1) // PAGE, "items": items_all[start:start + PAGE],
            "columns": [["created", "Last WhatsApp"], ["owner", "Contact owner"], ["kind", "Templates"], ["source", "Messages"], ["status", "Replied"]]}


# ---------------------------------------------------------------- Admin audit
from admin_audit import PROPERTY_OBJECTS

SENS = {"non_sensitive": "Non-sensitive", "sensitive": "Sensitive", "highly_sensitive": "Highly sensitive"}
LIST_TYPES = {"SNAPSHOT": "Snapshot", "DYNAMIC": "Active", "MANUAL": "Static"}
OBJ_NAMES = {"0-1": "Contacts", "0-2": "Companies", "0-3": "Deals", "0-5": "Tickets"}


def _adm_facts(raw, today_ms):
    a = raw.get("adm") or {}
    users = a.get("users") or []
    by_id = {u["id"]: u for u in users}
    by_email = {(u.get("email") or "").lower(): u for u in users}
    last_ok, ok30, fail30, countries30 = {}, defaultdict(int), defaultdict(int), defaultdict(set)
    for ms, uid, email, ok, cc in a.get("logins") or []:
        u = by_id.get(uid) or by_email.get((email or "").lower())
        if not u:
            continue
        if ok:
            last_ok[u["id"]] = max(last_ok.get(u["id"], 0), ms)
        if ms >= today_ms - 30 * 86_400_000:
            (ok30 if ok else fail30)[u["id"]] += 1
            if ok and cc:
                countries30[u["id"]].add(cc)
    def age(u):
        t = last_ok.get(u["id"])
        return None if not t else (today_ms - t) / 86_400_000
    checks = [
        ("Super admins", "Full access, including users and billing. Keep this short.", [u for u in users if u.get("super")]),
        ("No permission set", "Permissions set by hand drift from the standard sets.", [u for u in users if not u.get("roles") and not u.get("super")]),
        ("No primary team", "Team reports and team-based access miss them.", [u for u in users if not u.get("team")]),
        ("No login in 30 days", "A licence, or a path in, nobody uses.", [u for u in users if age(u) is None or age(u) > 30]),
        ("No login in 90 days", "Strong candidates to deactivate.", [u for u in users if age(u) is None or age(u) > 90]),
        ("Only failed logins (30 d)", "Locked out, or someone else trying the account.", [u for u in users if fail30.get(u["id"]) and not ok30.get(u["id"])]),
        ("Logins from 3+ countries (30 d)", "Travel or VPN, or a shared or stolen login.", [u for u in users if len(countries30.get(u["id"], ())) >= 3]),
    ]
    return a, users, by_id, age, checks


def compute_adm(raw, args, today, cfg):
    import time as _time
    now_ms = int(_time.time() * 1000)
    a, users, by_id, age, checks = _adm_facts(raw, now_ms)
    roles, teams, errors = a.get("roles") or {}, a.get("teams") or {}, a.get("errors") or {}
    name_of = lambda uid: (by_id.get(uid) or {}).get("name") or (f"User {uid}" if uid else "—")
    warn = [{"type": "message", "tone": "error", "text": "Some admin data couldn’t be read from HubSpot (" + "; ".join(f"{k}: {v}" for k, v in errors.items())[:600]
             + "). Add the scopes listed in the README to the HubSpot private app."}] if errors else []
    if not users and not errors:
        warn.append({"type": "message", "text": "No admin data yet. It’s read at the next pull."})
    # ---- users and permissions
    logins = a.get("logins") or []
    fail7 = sum(1 for x in logins if not x[3] and x[0] >= now_ms - 7 * 86_400_000)
    sec = a.get("security") or []
    api = a.get("api") or {}
    today_key = max(api) if api else None
    api_today = api.get(today_key) if today_key else None
    in30 = sum(1 for u in users if age(u) is not None and age(u) <= 30)
    tiles = [{"label": "Users", "value": len(users), "note": f"{in30:,} logged in in the last 30 days", "tone": "hero", "drill": D(adm="all")},
             {"label": "Super admins", "value": sum(1 for u in users if u.get("super")), "note": f"{_pct(sum(1 for u in users if u.get('super')), len(users)) or 0}% of users", "drill": D(adm="check", i="0")},
             {"label": "Failed logins", "value": fail7, "note": "Last 7 days", "tone": "bad" if fail7 else None},
             {"label": "API calls today", "value": _pct(api_today["used"], api_today["limit"]) if api_today and api_today["limit"] else None, "fmt": "pct",
              "note": f"{api_today['used']:,} of {api_today['limit']:,} allowed" if api_today else "Not read yet"},
             {"label": "Security events", "value": len(sec), "note": "Last 90 days", "tone": "warn"}]
    by_role = defaultdict(lambda: [0, 0, 0])
    for u in users:
        for r in (u.get("roles") or ["__none__"]):
            g = age(u)
            by_role[roles.get(r, "No permission set") if r != "__none__" else "No permission set"][0 if g is not None and g <= 30 else 1 if g is not None and g <= 90 else 2] += 1
    role_rows = [{"label": k, "parts": v, "total": sum(v), "drill": None} for k, v in sorted(by_role.items(), key=lambda kv: -sum(kv[1]))]
    check_rows = [{"label": n, "users": len(us), "why": why, "drill": D(adm="check", i=str(i))} for i, (n, why, us) in enumerate(checks)]
    rtab = []
    for rid, rname in sorted(roles.items(), key=lambda kv: -sum(1 for u in users if kv[0] in (u.get("roles") or []))):
        mem = [u for u in users if rid in (u.get("roles") or [])]
        rtab.append({"label": rname, "users": len(mem), "supers": sum(1 for u in mem if u.get("super")), "drill": D(adm="role", r=rid)})
    ttab = [{"label": t["name"], "primary": sum(1 for u in users if u.get("team") == tid), "secondary": sum(1 for u in users if tid in (u.get("teams2") or [])), "drill": D(adm="team", t=tid)}
            for tid, t in sorted(teams.items(), key=lambda kv: -sum(1 for u in users if u.get("team") == kv[0]))]
    overview = warn + [
        {"type": "tiles", "title": "Users and permissions", "tiles": tiles},
        {"type": "stack", "title": f"Users by permission set ({len(users)} users)", "legend": [("a", "Logged in last 30 days", "ok"), ("b", "Last login 30–90 days", "warn"), ("c", "No login in 90 days", "bad")], "rows": role_rows},
        {"type": "table", "title": "User checks", "compact": True, "no_total": True, "columns": [["label", "Check"], ["users", "Users", "n", {}], ["why", "Why it matters"]], "rows": check_rows},
        {"type": "table", "title": "Permission sets", "compact": True, "columns": [["label", "Permission set"], ["users", "Users", "n", {}], ["supers", "Super admins", "n"]], "rows": rtab},
        {"type": "table", "title": "Teams", "compact": True, "columns": [["label", "Team"], ["primary", "Primary members", "n", {}], ["secondary", "Secondary members", "n"]], "rows": ttab},
    ]
    # ---- logins, security, API
    weeks = defaultdict(lambda: [0, 0])
    for ms, uid, email, ok, cc in logins:
        d0 = datetime.fromtimestamp(ms / 1000, ZoneInfo(cfg["timezone"])).date()
        weeks[(d0 - timedelta(days=(d0.weekday() + 1) % 7)).isoformat()][0 if ok else 1] += 1
    sec_types = Counter(x[1] for x in sec)
    today_start = int(datetime.combine(today, datetime.min.time(), ZoneInfo(cfg["timezone"])).timestamp() * 1000)
    aud_today = [x for x in (a.get("audit") or []) if x[0] >= today_start]
    aud_rows = [{"label": datetime.fromtimestamp(x[0] / 1000, ZoneInfo(cfg["timezone"])).strftime("%H:%M"), "who": x[4] or name_of(x[5]),
                 "what": " · ".join(y for y in (x[1], x[2], x[3]) if y).replace("_", " ").title(), "drill": None} for x in sorted(aud_today, reverse=True)[:60]]
    supers = {u["id"] for u in users if u.get("super")}
    props = a.get("props") or []
    since30 = now_ms - 30 * 86_400_000
    changes = defaultdict(lambda: [0, 0, 0])
    for x in sec:
        if x[2] and x[2] not in supers:
            changes[x[2]][0] += 1
    for p in props:
        if p["created"] >= since30 and p["created_by"] and p["created_by"] not in supers:
            changes[p["created_by"]][1] += 1
        elif p["updated"] >= since30 and p["updated_by"] and p["updated_by"] not in supers:
            changes[p["updated_by"]][2] += 1
    ch_rows = [{"label": name_of(uid), "parts": v, "total": sum(v), "drill": None} for uid, v in sorted(changes.items(), key=lambda kv: -sum(kv[1]))[:20]]
    api_rows = [{"label": d, "value": v["used"], "drill": None} for d, v in sorted(api.items())][-30:]
    security_blocks = warn[:1] + [
        {"type": "stack", "title": f"Logins per week ({len(logins):,} in 90 days; {sum(1 for x in logins if not x[3]):,} failed)",
         "legend": [("ok", "Succeeded", "ok"), ("no", "Failed", "bad")], "rows": [{"label": f"wk {w}", "parts": v, "total": sum(v), "drill": None} for w, v in sorted(weeks.items())]},
        {"type": "bars", "title": f"Security events by type ({len(sec):,} in 90 days)", "tone": "warn",
         "rows": [{"label": t.replace("_", " ").title(), "value": n, "drill": None} for t, n in sec_types.most_common(12)]},
        {"type": "table", "title": f"Audit events today ({len(aud_today):,})", "compact": True, "columns": [["label", "Time"], ["who", "Who"], ["what", "What"]], "rows": aud_rows}
        if aud_rows else {"type": "message", "text": "No audit events yet today."},
        {"type": "stack", "title": "Changes by people who aren’t super admins (security events: 90 days; properties: 30 days)",
         "legend": [("s", "Security events", "slate"), ("c", "Properties created", "ok"), ("u", "Properties changed", "warn")], "rows": ch_rows}
        if ch_rows else {"type": "message", "text": "No changes by people who aren’t super admins."},
        {"type": "bars", "title": "API calls per day" + (f" (daily limit {api_today['limit']:,})" if api_today else ""), "rows": api_rows}
        if api_rows else {"type": "message", "text": "API usage is recorded once a day from the first pull on."},
    ]
    # ---- properties and lists
    recent = sorted([p for p in props if max(p["created"], p["updated"]) >= since30], key=lambda p: -max(p["created"], p["updated"]))
    fmt_day = lambda ms: datetime.fromtimestamp(ms / 1000, ZoneInfo(cfg["timezone"])).strftime("%Y-%m-%d") if ms else "—"
    prow = [{"label": p["label"] or p["name"], "object": p["object"].title(), "sens": SENS.get(p["sensitivity"], p["sensitivity"]), "created": fmt_day(p["created"]),
             "cby": name_of(p["created_by"]), "changed": fmt_day(p["updated"]), "uby": name_of(p["updated_by"]), "drill": None} for p in recent[:25]]
    marked = sum(1 for p in recent if p["sensitivity"] != "non_sensitive")
    lists = a.get("lists") or []
    old = now_ms - 180 * 86_400_000
    ltype = defaultdict(lambda: [0, 0])
    for l in lists:
        ltype[LIST_TYPES.get(l["type"], l["type"].title() or "Other")][1 if l["updated"] < old else 0] += 1
    stale = sorted([l for l in lists if l["updated"] < old], key=lambda l: -l["size"])[:20]
    lrows = [{"label": l["name"], "object": OBJ_NAMES.get(l["object"], l["object"]), "type": LIST_TYPES.get(l["type"], l["type"]), "size": l["size"],
              "updated": fmt_day(l["updated"]), "by": name_of(l["updated_by"]), "drill": None} for l in stale]
    props_blocks = warn[:1] + [
        {"type": "tiles", "title": "Properties, objects and lists", "tiles": [
            {"label": "Custom properties", "value": len(props), "note": f"Across {', '.join(o.title() for o in PROPERTY_OBJECTS)}"},
            {"label": "Created or changed (30 days)", "value": len(recent), "note": f"{marked:,} marked sensitive", "tone": "warn" if marked else None},
            {"label": "Lists", "value": len(lists), "note": f"{sum(1 for l in lists if l['updated'] < old):,} not changed in 180 days ({_pct(sum(1 for l in lists if l['updated'] < old), len(lists)) or 0}%)"}]},
        {"type": "table", "title": f"Custom properties created or changed in the last 30 days ({len(recent):,}{'; latest 25 shown' if len(recent) > 25 else ''})", "compact": True, "columns": [
            ["label", "Property"], ["object", "Object"], ["sens", "Sensitivity"], ["created", "Created"], ["cby", "Created by"], ["changed", "Last changed"], ["uby", "Changed by"]], "rows": prow}
        if prow else {"type": "message", "text": "No custom properties were created or changed in the last 30 days."},
        {"type": "stack", "title": "Lists by type", "legend": [("n", "Changed in the last 180 days", "ok"), ("o", "Not changed in 180 days", "silver")],
         "rows": [{"label": k, "parts": v, "total": sum(v), "drill": None} for k, v in sorted(ltype.items(), key=lambda kv: -sum(kv[1]))]},
        {"type": "table", "title": "Biggest lists not changed in 180 days", "compact": True, "no_total": True, "columns": [
            ["label", "List"], ["object", "Object"], ["type", "Type"], ["size", "Size", "n"], ["updated", "Last updated"], ["by", "Updated by"]], "rows": lrows}
        if lrows else {"type": "message", "text": "Every list was changed in the last 180 days."},
    ]
    return {"filters": [],
            "summary": [("n", len(users)), ("t", " HubSpot users, "), ("n", sum(1 for u in users if u.get("super"))), ("t", " super admins and "),
                        ("n", len(sec)), ("t", " security events in the last 90 days.")],
            "sections": [{"id": "overview", "title": "Users and permissions", "blocks": overview},
                         {"id": "security", "title": "Logins, security and API", "blocks": security_blocks},
                         {"id": "props", "title": "Properties and lists", "blocks": props_blocks}],
            "notes": ["Logins, security events and the audit log come from HubSpot’s account activity (Enterprise), kept for 90 days.",
                      "Last login counts successful logins only. API calls are recorded once a day at each pull.",
                      "Properties are custom ones on contacts, companies, deals and tickets; HubSpot’s own properties are left out."]}


def adm_drill(raw, args, spec, page, cfg):
    """The users behind a number on the Admin audit."""
    import time as _time
    now_ms = int(_time.time() * 1000)
    a, users, by_id, age, checks = _adm_facts(raw, now_ms)
    roles, teams = a.get("roles") or {}, a.get("teams") or {}
    kind = spec.get("adm", "all")
    if kind == "check":
        i = int(spec.get("i", "0"))
        chosen = checks[i][2] if 0 <= i < len(checks) else []
    elif kind == "role":
        chosen = [u for u in users if spec.get("r") in (u.get("roles") or [])]
    elif kind == "team":
        chosen = [u for u in users if u.get("team") == spec.get("t")]
    else:
        chosen = users
    portal = raw["meta"].get("portal")
    def last(u):
        g = age(u)
        return "No login in 90 days" if g is None else ("today" if g < 1 else f"{int(g)} days ago")
    items_all = [{"id": u["id"], "name": u.get("name") or u.get("email"), "url": f"https://app.hubspot.com/settings/{portal}/users" if portal else None,
                  "created": last(u), "owner": u.get("email") or "", "kind": ", ".join(roles.get(r, r) for r in u.get("roles") or []) or ("Super admin" if u.get("super") else "—"),
                  "source": (teams.get(u.get("team") or "", {}) or {}).get("name") or "—", "status": "Yes" if u.get("super") else "No"}
                 for u in sorted(chosen, key=lambda u: (u.get("name") or "").lower())]
    start = max(0, page) * PAGE
    return {"total": len(items_all), "page": page, "pages": (len(items_all) + PAGE - 1) // PAGE, "items": items_all[start:start + PAGE], "named": True,
            "columns": [["created", "Last login"], ["owner", "Email"], ["kind", "Permission set"], ["source", "Primary team"], ["status", "Super admin"]]}


# ---------------------------------------------------------------- Signups & activation
def filter_sgn(raw, args, today, cfg):
    import signup_data as sd
    info = raw.get("signups") or {}
    rows = info.get("rows") or []
    opts = date_options("Signed up")
    when = args.get("sgdate") if args.get("sgdate") in {o[0] for o in opts} else "this_month"
    rng = period(args, "sgdate", when, today, cfg)
    filters = [date_filter("sgdate", "Date", opts, when, args)]
    for key, label in [("business_type", "Business type"), ("user_role", "User role"), ("client_status", "Client status"), ("funnel_stage", "Funnel stage"),
                       ("product_adoption", "Product adoption"), ("code_used_at_signup", "Signup code"), ("referring_partner_name", "Referring partner")]:
        if not any(key in r for r in rows[:50]):
            continue
        c = Counter()
        for r in rows:
            v = r.get(key)
            for x in (v if isinstance(v, list) else [v]) or [None]:
                c[x or "__none__"] += 1
        filters.append({"key": key, "label": label, "multi": True, "value": picked(args, key),
                        "options": [_opt("", f"All {label.lower()}s" if not label.endswith("s") else f"All {label.lower()}")] +
                                   [_opt(k, "Blank" if k == "__none__" else k) for k, _ in c.most_common(60)]})
    sel = {f["key"]: f["value"] for f in filters[1:] if f["value"]}

    def ok(r):
        for k, v in sel.items():
            x = r.get(k)
            if isinstance(x, list):
                if not ((("__none__" in v) and not x) or any(y in v for y in x)):
                    return False
            elif not _match(x, v):
                return False
        return True
    base = [r for r in rows if ok(r)]
    return info, base, rng, when, filters


def compute_sgn(raw, args, today, cfg):
    import signup_data as sd
    info, base, rng, when, filters = filter_sgn(raw, args, today, cfg)
    blocks = []
    if info.get("error"):
        blocks.append({"type": "message", "tone": "error", "text": f"The signup sheet couldn’t be read: {info['error']}"})
    if not info.get("rows"):
        blocks.append({"type": "message", "text": "Not connected yet. Publish the data tab as CSV and add its link in Railway as SIGNUP_SHEET_CSV_URL."})
        return {"filters": filters, "summary": [("n", 0), ("t", " signups.")], "sections": [{"id": "overview", "title": "Overview", "blocks": blocks}]}
    cols = set(info.get("columns") or [])
    ms = [(c, l) for c, l in sd.MILESTONES if c in cols and c not in sd.HIDDEN]
    signed = [r for r in base if r.get("date_of_account_creation") and in_range(r["date_of_account_creation"], rng)]
    n = len(signed)
    # events in the period, each by its own date
    events = {c: sum(1 for r in base if r.get(c) and in_range(r[c], rng)) for c, _ in ms}
    tile_cols = ["date_of_account_creation", "date_of_owner_nafath_verified", "date_of_kyb_approved", "date_of_card_order", "wallet_top_up_approved_date", "date_of_first_transaction", "date_of_amb_rejected"]
    tiles = [{"label": dict(ms)[c], "value": events[c], "note": "Signups in the dates picked" if c == "date_of_account_creation" else "By its own date, in the dates picked",
              "tone": "hero" if c == "date_of_account_creation" else ("bad" if c == "date_of_amb_rejected" else ("ok" if c == "date_of_first_transaction" else None)),
              "drill": D(ev=c)} for c in tile_cols if c in dict(ms)]
    # per day (or week) for every milestone
    days_in = sorted({r[c] for r in base for c, _ in ms if r.get(c) and in_range(r[c], rng)})
    weekly = len(days_in) > 45 or not rng
    def bucket(d0):
        if not weekly:
            return d0
        x = date.fromisoformat(d0)
        return (x - timedelta(days=(x.weekday() + 1) % 7)).isoformat()
    per = defaultdict(Counter)
    for r in base:
        for c, _ in ms:
            if r.get(c) and in_range(r[c], rng):
                per[bucket(r[c])][c] += 1
    unit = "week" if weekly else "day"
    per_rows = [{"label": (f"Week of {b}" if weekly else b), **{c: per[b][c] for c, _ in ms}, "drill": D(ev="date_of_account_creation", day=b, wk="1" if weekly else "")}
                for b in sorted(per, reverse=True)]
    per_rows.append({"label": "Total", **{c: events[c] for c, _ in ms}, "_total": True, "drill": None})
    chart = lambda c, title, tone: {"type": "bars", "title": title, "tone": tone,
                                     "rows": [{"label": (b if not weekly else f"wk {b}"), "value": per[b][c], "drill": None} for b in sorted(per)][-31:]}
    # cohort funnel: of those who signed up in the dates, how many reached each step, and how fast
    def median(xs):
        xs = sorted(xs)
        return None if not xs else (xs[len(xs) // 2] if len(xs) % 2 else round((xs[len(xs) // 2 - 1] + xs[len(xs) // 2]) / 2, 1))
    funnel = []
    for c, l in ms:
        reached = [r for r in signed if r.get(c)]
        gaps = [(date.fromisoformat(r[c]) - date.fromisoformat(r["date_of_account_creation"])).days for r in reached if c != "date_of_account_creation"]
        funnel.append({"label": l, "n": len(reached), "share": _pct2(len(reached), n), "days": median([g for g in gaps if g >= 0]) if gaps else None, "drill": D(co=c)})
    blocks += [
        {"type": "tiles", "title": "Signups & activation", "tiles": tiles},
        chart("date_of_account_creation", f"Signups per {unit}", None),
        chart("date_of_first_transaction", f"First transactions per {unit}", "ok") if "date_of_first_transaction" in cols else {"type": "message", "text": "No first-transaction column."},
        {"type": "table", "title": f"Every date column per {unit} (each counted by its own date)", "compact": True,
         "columns": [["label", unit.title()]] + [[c, l, "n"] for c, l in ms], "rows": per_rows},
        {"type": "table", "title": f"What happened to the {n:,} who signed up in the dates picked", "compact": True, "no_total": True,
         "columns": [["label", "Step"], ["n", "Clients", "n", {}], ["share", "% of signups", "pct"], ["days", "Median days after signup", "n"]], "rows": funnel},
    ]
    # Business type and Client status reports: each value with how far its signups got
    steps = [(c, l) for c, l in ms if c in ("date_of_owner_nafath_verified", "date_of_kyb_approved", "date_of_amb_rejected", "date_of_card_order",
                                             "wallet_top_up_approved_date", "date_of_first_transaction")]
    def report(key, title):
        groups = defaultdict(list)
        for r in signed:
            groups[r.get(key) or "Blank"].append(r)
        rows_ = []
        for g, items in sorted(groups.items(), key=lambda kv: -len(kv[1])):
            row = {"label": g, "n": len(items), "drill": D(cat=key, v=g)}
            for c, _ in steps:
                row[c] = sum(1 for r in items if r.get(c))
            ft = row.get("date_of_first_transaction", 0)
            row["ft_rate"] = _pct2(ft, len(items))
            rows_.append(row)
        tot = {"label": "All signups", "n": n, "_total": True, "drill": None, **{c: sum(1 for r in signed if r.get(c)) for c, _ in steps}}
        tot["ft_rate"] = _pct2(tot.get("date_of_first_transaction", 0), n)
        cols_ = [["label", title], ["n", "Signups", "n", {}]] + [[c, l, "n", {"co": c}] for c, l in steps] + [["ft_rate", "First-transaction rate", "pct"]]
        return [
            {"type": "bars", "title": f"Signups by {title.lower()}", "rows": [{"label": r["label"], "value": r["n"], "drill": r["drill"]} for r in rows_]},
            {"type": "bars", "title": f"First-transaction rate by {title.lower()}", "fmt": "pct", "tone": "ok",
             "rows": [{"label": r["label"], "value": r["ft_rate"] or 0, "drill": None} for r in rows_]},
            {"type": "table", "title": f"{title}: how far the signups got", "compact": True, "columns": cols_, "rows": rows_ + [tot]},
        ]
    # Weekly trend: each event counted in the week it happened (Sunday–Saturday)
    def wk(d0):
        x = date.fromisoformat(d0)
        return (x - timedelta(days=(x.weekday() + 1) % 7)).isoformat()
    trend_cols = [("date_of_account_creation", "Signed up this week", "slate"), ("date_of_wallet_top_up", "Topped up wallet this week", "warn"),
                  ("date_of_first_transaction", "First transaction this week", "ok"), ("last_transaction_date", "Last transaction this week", "bad")]
    trend_cols = [t for t in trend_cols if t[0] in cols]
    tw = defaultdict(Counter)
    for r in base:
        for c, _, _ in trend_cols:
            if r.get(c) and in_range(r[c], rng):
                tw[wk(r[c])][c] += 1
    weeks_sorted = sorted(tw)
    lab = lambda w: date.fromisoformat(w).strftime("%d %b")
    wrows = [{"label": f"{date.fromisoformat(w).strftime('%d %b')} – {(date.fromisoformat(w) + timedelta(days=6)).strftime('%d %b %Y')}",
              **{c: tw[w][c] for c, _, _ in trend_cols}, "drill": None, "_w": w} for w in reversed(weeks_sorted)]
    for r in wrows:
        r["drill"] = D(ev="date_of_account_creation", day=r.pop("_w"), wk="1")
    wrows.append({"label": "Total", **{c: sum(tw[w][c] for w in weeks_sorted) for c, _, _ in trend_cols}, "_total": True, "drill": None})
    weekly_blocks = [
        {"type": "lines", "title": "Week by week", "labels": [lab(w) for w in weeks_sorted],
         "series": [{"name": nm, "tone": tone, "values": [tw[w][c] for w in weeks_sorted]} for c, nm, tone in trend_cols]},
        {"type": "table", "title": "Week by week: how many clients did each thing in that week", "compact": True,
         "columns": [["label", "Week (Sun–Sat)"]] + [[c, nm, "n", {"ev": c}] for c, nm, _ in trend_cols], "rows": wrows},
    ] if weeks_sorted else [{"type": "message", "text": "Nothing happened in the dates picked."}]
    # Business type and client status on one page, plus the two crossed
    types_blocks = []
    if "business_type" in cols:
        types_blocks += report("business_type", "Business type")
    if "client_status" in cols:
        types_blocks += report("client_status", "Client status")
    if "business_type" in cols and "client_status" in cols and signed:
        statuses = [k for k, _ in Counter(r.get("client_status") or "Blank" for r in signed).most_common()]
        cross = defaultdict(Counter)
        for r in signed:
            cross[r.get("business_type") or "Blank"][r.get("client_status") or "Blank"] += 1
        xrows = [{"label": bt, **{f"x{i}": c.get(st, 0) for i, st in enumerate(statuses)}, "all": sum(c.values()), "drill": D(cat="business_type", v=bt)}
                 for bt, c in sorted(cross.items(), key=lambda kv: -sum(kv[1].values()))]
        types_blocks.append({"type": "table", "title": "Client status by business type", "compact": True,
                             "help_cols": {"All statuses": "Signups of this business type, whatever their status.",
                                           **{st: f"Signups of this business type whose client status is {st}." for st in statuses}},
                             "columns": [["label", "Business type"]] + [[f"x{i}", st, "n", {"st": st}] for i, st in enumerate(statuses)] + [["all", "All statuses", "n", {}]],
                             "rows": xrows})
    if not types_blocks:
        types_blocks = [{"type": "message", "text": "No business_type or client_status column in the sheet."}]
    # In HubSpot: is each signup’s record really there?
    chk = info.get("hs_check") or {}
    def hs_state(r):
        if not r.get("hs_id"):
            return "No HubSpot ID in the sheet"
        v = chk.get(r["hs_id"])
        if v is None:
            return "Not checked yet"
        return "Found in HubSpot" if v == "found" else ("Merged into another contact" if v.startswith("merged:") else "Not found in HubSpot")
    st = Counter(hs_state(r) for r in signed)
    order = ["Found in HubSpot", "Merged into another contact", "Not found in HubSpot", "No HubSpot ID in the sheet", "Not checked yet"]
    hs_tiles = [{"label": k, "value": st.get(k, 0), "note": f"{_pct2(st.get(k, 0), n) or 0}% of signups",
                 "tone": "ok" if k == "Found in HubSpot" else ("bad" if k in ("Not found in HubSpot", "No HubSpot ID in the sheet") else "warn"),
                 "drill": D(hs=k)} for k in order if st.get(k) or k in order[:4]]
    def by(key):
        g = defaultdict(Counter)
        for r in signed:
            g[r.get(key) or "Blank"][hs_state(r)] += 1
        return [{"label": k, **{f"s{i}": v.get(o, 0) for i, o in enumerate(order[:4])}, "drill": D(cat=key, v=k)} for k, v in sorted(g.items(), key=lambda kv: -sum(kv[1].values()))]
    hs_cols = lambda t: [["label", t]] + [[f"s{i}", o, "n", {"hs": o}] for i, o in enumerate(order[:4])]
    hs_blocks = []
    if info.get("check_error"):
        hs_blocks.append({"type": "message", "tone": "error", "text": f"The check against HubSpot failed: {info['check_error']}"})
    hs_blocks += [
        {"type": "tiles", "title": f"Are the {n:,} signups in HubSpot?", "tiles": hs_tiles},
        {"type": "table", "title": "In HubSpot, by business type", "compact": True, "columns": hs_cols("Business type"), "rows": by("business_type")},
        {"type": "table", "title": "In HubSpot, by client status", "compact": True, "columns": hs_cols("Client status"), "rows": by("client_status")},
    ]
    read_at = info.get("read_at")
    return {"filters": filters,
            "summary": [("n", n), ("t", " signups and "), ("n", events.get("date_of_first_transaction", 0)), ("t", " first transactions "), ("b", _label(when, "")), ("t", ".")],
            "sections": [{"id": "overview", "title": "Overview", "blocks": blocks},
                         {"id": "weekly", "title": "Week by week", "blocks": weekly_blocks},
                         {"id": "types", "title": "Business type & status", "blocks": types_blocks},
                         {"id": "hubspot", "title": "In HubSpot", "blocks": hs_blocks},
                         {"id": "compare", "title": "Sheet vs HubSpot", "blocks": _sgn_compare_blocks(raw, signed)}],
            "notes": ["Each row of the sheet is one signup. Every date column is counted on its own date: a first transaction today counts today, whenever the client signed up.",
                      "“What happened to the signups” follows only the clients who signed up in the dates picked.",
                      "Personal columns (names, email, phone, KYC ID, CRN, national number, company name) are dropped when the sheet is read."]}



def _sgn_compare_blocks(raw, signed):
    """Field by field: what the client data sheet says against what the HubSpot contact holds."""
    import hs_health
    if not (raw.get("hsh") or {}).get("contacts"):
        return [{"type": "message", "text": "The HubSpot contacts aren’t read yet. They come with HubSpot health (add hsh to DARB_DASHBOARD) at the next pull."}]
    ev = _hsh_eval(raw)
    rows = [r for r in signed if r.get("hs_id")]
    found = [r for r in rows if r["hs_id"] in ev]
    differ = [r for r in found if ev[r["hs_id"]]["diffs"]]
    blocks = [{"type": "tiles", "title": "The data sheet against HubSpot, for the signups in the dates picked", "tiles": [
        {"label": "Signups with a HubSpot ID", "value": len(rows), "tone": "hero", "note": "Rows whose HubSpot Record ID is filled in"},
        {"label": "Compared", "value": len(found), "note": "Their HubSpot contact was read (it has a KYC ID)"},
        {"label": "Match on every field", "value": len(found) - len(differ), "tone": "ok", "note": f"{_pct2(len(found) - len(differ), len(found)) or 0}% of compared"},
        {"label": "Differ on a field", "value": len(differ), "tone": "warn" if differ else "ok", "note": f"{_pct2(len(differ), len(found)) or 0}% of compared", "drill": D(cmp="any")},
        {"label": "Not compared", "value": len(rows) - len(found), "note": "No synced HubSpot contact for the ID: see In HubSpot", "drill": D(cmp="none")}]}]
    out = []
    for f, l, kind in hs_health.COMPARE:
        n_cmp = sum(1 for r in found if hs_health.sheet_value(r, f) not in (None, "", []))
        n_diff = sum(1 for r in found if f in ev[r["hs_id"]]["diffs"])
        out.append({"label": l, "compared": n_cmp, "differ": n_diff, "share": _pct2(n_diff, n_cmp), "drill": D(cmp=f)})
    out.sort(key=lambda r: -r["differ"])
    blocks.append({"type": "table", "title": "Field by field", "compact": True, "no_total": True,
                   "help_cols": {"Field": "A field the sync writes from the sheet to the HubSpot contact.",
                                 "Compared": "Signups with a value for this field in the sheet and a synced HubSpot contact. A blank in the sheet isn’t compared, because the sync never clears a value.",
                                 "Differ": "HubSpot holds something else. Dates a day apart count as the same (time zone). Click to list them, with both values.",
                                 "% differ": "Differ ÷ compared."},
                   "columns": [["label", "Field"], ["compared", "Compared", "n"], ["differ", "Differ", "n", {}], ["share", "% differ", "pct"]], "rows": out})
    return blocks

def sgn_drill(raw, args, spec, page, cfg):
    today = datetime.now(ZoneInfo(cfg["timezone"])).date()
    info, base, rng, when, _ = filter_sgn(raw, args, today, cfg)
    if spec.get("ev"):
        c = spec["ev"]
        rows = [r for r in base if r.get(c) and in_range(r[c], rng)]
        if spec.get("day"):
            d0 = spec["day"]
            if spec.get("wk"):
                end = (date.fromisoformat(d0) + timedelta(days=6)).isoformat()
                rows = [r for r in rows if d0 <= r[c] <= end]
            else:
                rows = [r for r in rows if r[c] == d0]
    else:
        signed = [r for r in base if r.get("date_of_account_creation") and in_range(r["date_of_account_creation"], rng)]
        if spec.get("cmp"):  # Sheet vs HubSpot
            import hs_health
            ev = _hsh_eval(raw)
            f = spec["cmp"]
            if f == "none":
                rows = [r for r in signed if r.get("hs_id") and r["hs_id"] not in ev]
            elif f == "any":
                rows = [r for r in signed if r.get("hs_id") in ev and ev[r["hs_id"]]["diffs"]]
            else:
                rows = [r for r in signed if r.get("hs_id") in ev and f in ev[r["hs_id"]]["diffs"]]
            labels = {k: l for k, l, _ in hs_health.COMPARE}

            def vals(r):
                d = ev.get(r["hs_id"], {}).get("diffs") or {}
                if f == "any":
                    return ", ".join(labels[k] for k in d), ""
                if f == "none" or f not in d:
                    return "—", "—"
                a, b = d[f]
                return (";".join(a) if isinstance(a, list) else str(a or "—")), str(b or "—")
            import signup_data as sd

            def sheet_cell(r):
                u = sd.sheet_row_url(r.get("row"))
                return {"text": f"{r['row']:,}", "url": u} if u and r.get("row") else ({"text": f"{r['row']:,}"} if r.get("row") else "—")
            rows.sort(key=lambda r: r.get("date_of_account_creation") or "", reverse=True)
            cols = ([["created", "Signed up"], ["kind", "Client status"], ["sv", "Fields that differ"], ["row", "Sheet row"]] if f == "any" else
                    [["created", "Signed up"], ["kind", "Client status"], ["sv", "Sheet"], ["hv", "HubSpot"], ["row", "Sheet row"]])
            items_all = []
            for r in rows:
                a, b = vals(r)
                items_all.append({"id": r["hs_id"], "created": r.get("date_of_account_creation"), "kind": r.get("client_status") or "—", "sv": a, "hv": b, "row": sheet_cell(r)})
            start = max(0, page) * PAGE
            return {"total": len(items_all), "page": page, "pages": (len(items_all) + PAGE - 1) // PAGE, "items": items_all[start:start + PAGE], "columns": cols}
        if spec.get("sw"):  # one signup week
            w0 = spec["sw"]
            w1 = (date.fromisoformat(w0) + timedelta(days=6)).isoformat()
            signed = [r for r in signed if w0 <= r["date_of_account_creation"] <= w1]
        if spec.get("cat") and spec.get("st"):  # one cell of Client status by business type
            k, v = spec["cat"], spec.get("v")
            rows = [r for r in signed if (r.get(k) or "Blank") == v and (r.get("client_status") or "Blank") == spec["st"]]
        elif spec.get("cat") and spec.get("co"):
            k, v = spec["cat"], spec.get("v")
            rows = [r for r in signed if r.get(spec["co"]) and (r.get(k) or "Blank") == v]
        elif spec.get("hs"):
            if spec.get("cat"):  # one business type or client status of the In HubSpot tables
                k, v = spec["cat"], spec.get("v")
                signed = [r for r in signed if (r.get(k) or "Blank") == v]
            chk = info.get("hs_check") or {}
            def st(r):
                if not r.get("hs_id"):
                    return "No HubSpot ID in the sheet"
                v = chk.get(r["hs_id"])
                return "Not checked yet" if v is None else ("Found in HubSpot" if v == "found" else ("Merged into another contact" if v.startswith("merged:") else "Not found in HubSpot"))
            rows = [r for r in signed if st(r) == spec["hs"]]
            if spec["hs"] in ("Not found in HubSpot", "No HubSpot ID in the sheet"):
                import signup_data as sd
                items_all = [{"id": r.get("hs_id") or f"row{r.get('row')}", "name": f"Row {r.get('row'):,}" if r.get("row") else "Row —", "url": sd.sheet_row_url(r.get("row")),
                              "created": r.get("date_of_account_creation"), "owner": r.get("business_type") or "—", "kind": r.get("client_status") or "—",
                              "source": r.get("funnel_stage") or "—", "status": r.get("date_of_first_transaction") or "—",
                              "hsid": f"HubSpot ID {r['hs_id']}" if r.get("hs_id") else "No HubSpot ID"} for r in rows]
                start = max(0, page) * PAGE
                linked = bool(sd.sheet_row_url(2))
                return {"total": len(items_all), "page": page, "pages": (len(items_all) + PAGE - 1) // PAGE, "items": items_all[start:start + PAGE], "named": True,
                        "note": ("These have no HubSpot record. Click a row to open it in the sheet." if linked else
                                 "These have no HubSpot record. The row is the line in the sheet; add SIGNUP_SHEET_EDIT_URL in Railway to make it open the sheet."),
                        "columns": [["hsid", "HubSpot"], ["created", "Signed up"], ["owner", "Business type"], ["kind", "Client status"], ["source", "Funnel stage"], ["status", "First transaction"]]}
        elif spec.get("co"):
            rows = [r for r in signed if r.get(spec["co"])]
        elif spec.get("cat"):
            k, v = spec["cat"], spec.get("v")
            rows = [r for r in signed if (v in r.get(k) if isinstance(r.get(k), list) else ((r.get(k) or "Blank") == v))]
        else:
            rows = signed
    rows = [r for r in rows if r.get("hs_id")]
    rows.sort(key=lambda r: r.get("date_of_account_creation") or "", reverse=True)
    import signup_data as sd
    def sheet_cell(r):
        if not r.get("row"):
            return "—"
        u = sd.sheet_row_url(r["row"])
        return {"text": f"{r['row']:,}", "url": u} if u else {"text": f"{r['row']:,}"}
    items_all = [{"id": r["hs_id"], "created": r.get("date_of_account_creation"), "owner": r.get("business_type") or "—", "kind": r.get("client_status") or "—",
                  "source": r.get("funnel_stage") or "—", "status": r.get("date_of_first_transaction") or "—", "row": sheet_cell(r)} for r in rows]
    start = max(0, page) * PAGE
    return {"total": len(items_all), "page": page, "pages": (len(items_all) + PAGE - 1) // PAGE, "items": items_all[start:start + PAGE],
            "columns": [["row", "Sheet row"], ["created", "Signed up"], ["owner", "Business type"], ["kind", "Client status"], ["source", "Funnel stage"], ["status", "First transaction"]]}


# ---------------------------------------------------------------- HubSpot health
def filter_hsh(raw, args, today, cfg):
    info = raw.get("hsh") or {}
    meta = raw.get("meta") or {"owners": {}}
    contacts = info.get("contacts") or {}
    opts = date_options("Contact created", all_value="", all_label="All contacts (any create date)")
    when = args.get("hcdate") if args.get("hcdate") in {o[0] for o in opts} else ""
    rng = period(args, "hcdate", when, today, cfg)
    def choices(key, label, all_label, namer=lambda v: v):
        c = Counter((x.get(key) or "__none__") for x in contacts.values())
        return {"key": key, "label": label, "multi": True, "value": picked(args, key),
                "options": [_opt("", all_label)] + [_opt(k, "None" if k == "__none__" else namer(k)) for k, _ in c.most_common(80)]}
    filters = [date_filter("hcdate", "Contact created", opts, when, args),
               choices("hubspot_owner_id", "Owner", "All owners", lambda o: _owner_name(meta, o)),
               choices("client_status", "Client status", "All client statuses"), choices("funnel_stage", "Funnel stage", "All funnel stages")]
    sel = {f["key"]: f["value"] for f in filters[1:] if f["value"]}
    keep = {cid: c for cid, c in contacts.items() if (not rng or (c.get("createdate") and in_range(c["createdate"], rng)))
            and all(_match(c.get(k), v) for k, v in sel.items())}
    return info, meta, keep, filters, when


_HSH_CACHE = {}


def _hsh_eval(raw):
    import hs_health
    info = raw.get("hsh") or {}
    key = (info.get("read_at"), (raw.get("signups") or {}).get("read_at"))
    if _HSH_CACHE.get("key") != key:
        _HSH_CACHE.clear()
        _HSH_CACHE.update(key=key, ev=hs_health.evaluate(info, (raw.get("signups") or {}).get("rows")), obj=hs_health.evaluate_objects(info))
    return _HSH_CACHE["ev"]


def _hsh_obj(raw):
    _hsh_eval(raw)
    return _HSH_CACHE["obj"]


def _hsh_object_section(raw, info, meta, keep, obj, title, noun, one=None):
    """One report for companies, BD deals or CSM records: checks, stage rules and owners."""
    import hs_health
    recs = info.get(obj) or {}
    ev = _hsh_obj(raw)[obj]
    # follow the page filters through the linked contact; records with no synced contact stay in
    ids = [rid for rid in recs if not ev[rid]["contact"] or ev[rid]["contact"] in keep]
    n = len(ids)
    if not recs:
        return [{"type": "message", "text": f"No {noun} were read from HubSpot." + (" The private app needs read access to the CSM object." if obj == "csms" else "")}]
    checks = hs_health.OBJECT_CHECKS[obj]
    cnt = Counter(k for rid in ids for k in ev[rid]["fails"])
    healthy = sum(1 for rid in ids if not ev[rid]["fails"])
    main = [k for k, _, _ in checks][:4]
    lab = {k: l for k, l, _ in checks}
    one = one or noun[:-1]
    blocks = [{"type": "tiles", "title": title, "tiles": [
        {"label": noun.capitalize(), "value": n, "note": f"{healthy:,} pass every check", "tone": "hero", "drill": D(obj=obj, chk="")}] + [
        {"label": lab[k], "value": cnt.get(k, 0), "note": f"{_pct2(cnt.get(k, 0), n) or 0}% of {noun}", "tone": "bad" if cnt.get(k) else "ok", "drill": D(obj=obj, chk=k)} for k in main]},
        {"type": "table", "title": f"{noun.capitalize()} checks", "compact": True, "no_total": True,
         "help_cols": {"Check": f"A rule every {one} should meet.", "Records": "Records that break the rule. Click to list them.", "What it means": "Why it matters and what to do."},
         "columns": [["label", "Check"], ["n", "Records", "n", {}], ["why", "What it means"]],
         "rows": [{"label": l, "n": cnt.get(k, 0), "why": w, "drill": D(obj=obj, chk=k)} for k, l, w in checks]}]
    if obj in ("deals", "csms"):
        by_exp = defaultdict(Counter)
        for rid in ids:
            e = ev[rid]["expected"]
            if not e:
                continue
            by_exp[e["key"]]["label"] = 0
            by_exp[e["key"]]["n"] += 1
            by_exp[e["key"]]["wrong"] += 1 if ({"stage_mismatch", "too_early"} & ev[rid]["fails"]) else 0
        order = ["rejected", "suspended", "pending", "active", "wallet", "card", "kyb", "account", "lead"]
        labels = {"rejected": "Rejected", "suspended": "Suspended", "pending": "KYB pending", "active": "First transaction made", "wallet": "Wallet topped up",
                  "card": "Card ordered", "kyb": "KYB approved", "account": "Account created", "lead": "Before an account"}
        texts = {k: hs_health.expected_text(obj, next(ev[r]["expected"] for r in ids if ev[r]["expected"] and ev[r]["expected"]["key"] == k)) for k in by_exp}
        blocks.append({"type": "table", "title": "Stage rules: what the client has done, and the stage it should be in", "compact": True,
                       "help_cols": {"Client’s situation": "From the linked contact, checked in this order: rejected, suspended, KYB pending, first transaction, wallet topped up, card ordered, KYB approved, account created.",
                                     "Should be in": "The stage the record should be in for that situation.", "Records": f"{noun.capitalize()} whose client is in that situation.",
                                     "In the wrong stage": "Records not in the expected stage. Click to list them, with their current stage."},
                       "columns": [["label", "Client’s situation"], ["should", "Should be in"], ["n", "Records", "n"], ["wrong", "In the wrong stage", "n", {}]],
                       "rows": [{"label": labels[k], "should": texts[k], "n": by_exp[k]["n"], "wrong": by_exp[k]["wrong"], "drill": D(obj=obj, exp=k)} for k in order if k in by_exp]})
    by_owner = defaultdict(Counter)
    for rid in ids:
        o = recs[rid].get("owner") or None
        by_owner[o]["n"] += 1
        for k in ev[rid]["fails"]:
            by_owner[o][k] += 1
    cols = [k for k, _, _ in checks if k != "no_owner"][:6]
    if obj == "companies":
        buckets = Counter()
        for rid in ids:
            k = ev[rid]["n_contacts"] or 0
            buckets["3 or more" if k >= 3 else str(k)] += 1
        names = {"0": "No synced contact", "1": "One synced contact", "2": "Two synced contacts", "3 or more": "Three or more"}
        blocks.append({"type": "table", "title": "Synced contacts per company", "compact": True,
                       "help_cols": {"Contacts linked": "How many contacts with a KYC ID are linked to the company. One is the rule.",
                                     "Companies": "Companies with that many synced contacts. Click to list them.", "Share": "Companies ÷ all companies here."},
                       "columns": [["label", "Contacts linked"], ["n", "Companies", "n", {}], ["share", "Share", "pct"]],
                       "rows": [{"label": names[k], "n": buckets.get(k, 0), "share": _pct2(buckets.get(k, 0), n), "drill": D(obj=obj, nc=k)} for k in ("1", "0", "2", "3 or more")]})
    blocks.append({"type": "table", "title": f"Checks by {one} owner", "compact": True,
                   "help_cols": {"Owner": "The record owner.", "Records": f"{noun.capitalize()} this person owns.", **{lab[k]: w for k, _, w in checks}},
                   "columns": [["label", "Owner"], ["n", "Records", "n", {}]] + [[k, lab[k], "n", {"chk": k}] for k in cols],
                   "rows": [{"label": _owner_name(meta, o), "n": v["n"], **{k: v.get(k, 0) for k in cols}, "drill": D(obj=obj, owner=o or "__none__")}
                            for o, v in sorted(by_owner.items(), key=lambda kv: -kv[1]["n"])]})
    return blocks



def _capital_band(v):
    if v is None:
        return "No CR capital"
    return ("Under 100K" if v < 100_000 else "100K–1M" if v < 1_000_000 else "1M–5M" if v < 5_000_000 else
            "5M–15M" if v < 15_000_000 else "15M and above")


CAPITAL_BANDS = ["15M and above", "5M–15M", "1M–5M", "100K–1M", "Under 100K", "No CR capital"]


def _hsh_profile_section(raw, info, meta, keep):
    """Company profile: client tier, CR capital, deals, contacts and activities per company."""
    recs = info.get("companies") or {}
    ev = _hsh_obj(raw)["companies"]
    ids = [rid for rid in recs if not ev[rid]["contact"] or ev[rid]["contact"] in keep]
    if not ids:
        return [{"type": "message", "text": "No companies were read from HubSpot."}]
    n = len(ids)
    tot = lambda key, sub: sum(recs[r].get(key) or 0 for r in sub)
    caps = sorted(recs[r]["capital"] for r in ids if recs[r].get("capital") is not None)
    median = caps[len(caps) // 2] if caps else None
    no_act = sum(1 for r in ids if not recs[r].get("n_activities"))
    blocks = [{"type": "tiles", "title": "Company profile", "tiles": [
        {"label": "Companies", "value": n, "note": f"{sum(1 for r in ids if recs[r].get('tier')):,} with a client tier", "tone": "hero", "drill": D(obj="profile")},
        {"label": "Deals", "value": tot("n_deals", ids), "note": f"{tot('n_deals', ids) / n:.1f} per company"},
        {"label": "Contacts", "value": tot("n_contacts", ids), "note": f"{tot('n_contacts', ids) / n:.1f} per company"},
        {"label": "Activities", "value": tot("n_activities", ids), "note": f"{tot('n_activities', ids) / n:.1f} per company"},
        {"label": "Never contacted", "value": no_act, "note": f"{_pct2(no_act, n) or 0}% of companies have no activity", "tone": "bad" if no_act else "ok", "drill": D(obj="profile", act="0")},
        {"label": "Median CR capital", "value": round(median) if median is not None else None, "fmt": "sar", "note": f"{len(caps):,} companies have a CR capital"}]}]

    def group_table(title, key_of, order, label):
        g = defaultdict(list)
        for r in ids:
            g[key_of(recs[r])].append(r)
        keys = [k for k in order if k in g] + sorted(k for k in g if k not in order)
        rows_ = []
        for k in keys:
            sub = g[k]
            cs = [recs[r]["capital"] for r in sub if recs[r].get("capital") is not None]
            rows_.append({"label": k, "n": len(sub), "capital": round(sum(cs) / len(cs)) if cs else None, "deals": tot("n_deals", sub),
                          "contacts": tot("n_contacts", sub), "acts": tot("n_activities", sub), "acts_avg": round(tot("n_activities", sub) / len(sub), 1),
                          "none": sum(1 for r in sub if not recs[r].get("n_activities")), "drill": D(obj="profile", grp=label, v=k)})
        rows_.append({"label": "All companies", "n": n, "capital": round(sum(caps) / len(caps)) if caps else None, "deals": tot("n_deals", ids),
                      "contacts": tot("n_contacts", ids), "acts": tot("n_activities", ids), "acts_avg": round(tot("n_activities", ids) / n, 1),
                      "none": no_act, "_total": True, "drill": None})
        return {"type": "table", "title": title, "compact": True,
                "help_cols": {label: f"The company’s {label.lower()}.", "Companies": "Companies in this group. Click to list them, with each company’s figures.",
                              "Average CR capital": "Average CR Capital (SAR) of the companies that have one.",
                              "Deals": "Deals linked to these companies (HubSpot’s Number of Associated Deals).",
                              "Contacts": "Contacts linked to these companies (Number of Associated Contacts).",
                              "Activities": "Calls, chats, emails, meetings, SMS and WhatsApp logged on these companies (Number of times contacted).",
                              "Activities per company": "Activities ÷ companies.", "Never contacted": "Companies with no activity logged. Click to list them."},
                "columns": [["label", label], ["n", "Companies", "n", {}], ["capital", "Average CR capital", "sar"], ["deals", "Deals", "n"], ["contacts", "Contacts", "n"],
                            ["acts", "Activities", "n"], ["acts_avg", "Activities per company", "n"], ["none", "Never contacted", "n", {"act": "0"}]],
                "rows": rows_}
    tiers = sorted({recs[r].get("tier") for r in ids if recs[r].get("tier")})
    blocks.append(group_table("By client tier", lambda c: c.get("tier") or "No tier", tiers + ["No tier"], "Client tier"))
    blocks.append(group_table("By CR capital", lambda c: _capital_band(c.get("capital")), CAPITAL_BANDS, "CR capital band"))
    act_b = Counter()
    for r in ids:
        a = recs[r].get("n_activities") or 0
        act_b["0" if a == 0 else "1–5" if a <= 5 else "6–20" if a <= 20 else "21–50" if a <= 50 else "51+"] += 1
    blocks.append({"type": "bars", "title": "Companies by number of activities",
                   "rows": [{"label": k, "value": act_b.get(k, 0), "drill": D(obj="profile", ab=k)} for k in ["0", "1–5", "6–20", "21–50", "51+"]]})
    dc = Counter()
    for r in ids:
        k = recs[r].get("n_contacts") or 0
        dc["0" if k == 0 else "1" if k == 1 else "2–3" if k <= 3 else "4+"] += 1
    blocks.append({"type": "bars", "title": "Companies by number of contacts",
                   "rows": [{"label": k, "value": dc.get(k, 0), "drill": D(obj="profile", cb=k)} for k in ["0", "1", "2–3", "4+"]]})
    return blocks


def _spend_label(v):
    return {"UNDER_100K": "Under 100K", "BETWEEN_100K_200K": "100K–200K", "OVER_200K": "Over 200K"}.get(str(v or "").strip().upper(), "Not given" if not v else str(v).replace("_", " ").title())


def _num(v):
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _prof_table(title, ids, key_of, order, label, metrics, drill_obj, helps):
    """A profile table: one row per group, with sums and averages, an overall row, and lists behind every group."""
    g = defaultdict(list)
    for r in ids:
        g[key_of(r)].append(r)
    keys = [k for k in order if k in g] + sorted(k for k in g if k not in order)

    def row(lbl, sub, drill):
        out = {"label": lbl, "n": len(sub), "drill": drill}
        for key, _, _, get, agg in metrics:
            vals = [get(r) for r in sub]
            vals = [v for v in vals if v is not None]
            out[key] = (round(sum(vals) / len(vals), 1 if agg == "avg1" else 0) if vals else None) if agg in ("avg", "avg1") else (sum(vals) if vals else 0)
        return out
    rows_ = [row(k, g[k], D(obj=drill_obj, grp=label, v=k)) for k in keys]
    rows_.append({**row("All", ids, None), "_total": True})
    return {"type": "table", "title": title, "compact": True,
            "help_cols": {label: helps.get(label, f"The record’s {label.lower()}."), "Records": "Records in this group. Click to list them, with each record’s figures.", **{m[1]: helps.get(m[1], "") for m in metrics}},
            "columns": [["label", label], ["n", "Records", "n", {}]] + [[m[0], m[1], m[2]] for m in metrics], "rows": rows_}


def _contact_profile(raw, info, meta, keep):
    companies = info.get("companies") or {}
    ids = list(keep)
    if not ids:
        return [{"type": "message", "text": "No contacts to show."}]
    c = lambda i: keep[i]
    comp = lambda i: companies.get((c(i).get("companies") or [None])[0] or "", {})
    tier = lambda i: comp(i).get("tier") or "No tier"
    cap = lambda i: _num(c(i).get("cr_capital")) if _num(c(i).get("cr_capital")) is not None else comp(i).get("capital")
    acts = lambda i: int(_num(c(i).get("num_contacted_notes")) or 0)
    spend = lambda i: _spend_label(c(i).get("expected_monthly_spend"))
    nd, nc, nm = (lambda i: len(c(i).get("deals") or [])), (lambda i: len(c(i).get("companies") or [])), (lambda i: len(c(i).get("csm") or []))
    n = len(ids)
    sum_ = lambda f: sum(f(i) for i in ids)
    never = sum(1 for i in ids if acts(i) == 0)
    helps = {"Client tier": "The client tier of the contact’s company.", "Average CR capital": "Average CR capital of the contacts that have one (the contact’s CR capital, or its company’s).",
             "Deals": "Deals linked to these contacts.", "Companies": "Companies linked to these contacts.", "CSM records": "CSM records linked to these contacts.",
             "Activities": "Calls, chats, emails, meetings, SMS and WhatsApp logged on these contacts (Number of times contacted).",
             "Activities per contact": "Activities ÷ contacts.", "Never contacted": "Contacts with no activity logged.",
             "Monthly spend": "Expected Monthly Spend: the band the client gave at onboarding."}
    metrics = [("cap", "Average CR capital", "sar", cap, "avg"), ("deals", "Deals", "n", nd, "sum"), ("comps", "Companies", "n", nc, "sum"),
               ("csm", "CSM records", "n", nm, "sum"), ("acts", "Activities", "n", acts, "sum"), ("acts_avg", "Activities per contact", "n", acts, "avg1"),
               ("never", "Never contacted", "n", lambda i: 1 if acts(i) == 0 else 0, "sum")]
    caps = sorted(v for v in (cap(i) for i in ids) if v is not None)
    blocks = [{"type": "tiles", "title": "Contact profile", "tiles": [
        {"label": "Contacts", "value": n, "note": f"{sum(1 for i in ids if tier(i) != 'No tier'):,} with a client tier (from their company)", "tone": "hero", "drill": D(obj="cprofile")},
        {"label": "Deals", "value": sum_(nd), "note": f"{sum_(nd) / n:.1f} per contact"},
        {"label": "Companies", "value": sum_(nc), "note": f"{sum_(nc) / n:.1f} per contact"},
        {"label": "CSM records", "value": sum_(nm), "note": f"{sum_(nm) / n:.1f} per contact"},
        {"label": "Activities", "value": sum_(acts), "note": f"{sum_(acts) / n:.1f} per contact"},
        {"label": "Never contacted", "value": never, "note": f"{_pct2(never, n) or 0}% of contacts", "tone": "bad" if never else "ok", "drill": D(obj="cprofile", act="0")},
        {"label": "Median CR capital", "value": round(caps[len(caps) // 2]) if caps else None, "fmt": "sar", "note": f"{len(caps):,} contacts have a CR capital"}]}]
    tiers = sorted({tier(i) for i in ids} - {"No tier"})
    blocks.append(_prof_table("By client tier", ids, tier, tiers + ["No tier"], "Client tier", metrics, "cprofile", helps))
    blocks.append(_prof_table("By CR capital", ids, lambda i: _capital_band(cap(i)), CAPITAL_BANDS, "CR capital band", metrics, "cprofile", helps))
    blocks.append(_prof_table("By monthly spend", ids, spend, ["Over 200K", "100K–200K", "Under 100K", "Not given"], "Monthly spend", metrics, "cprofile", helps))
    return blocks


def _csm_profile(raw, info, meta, keep):
    import hs_health
    recs = info.get("csms") or {}
    ev = _hsh_obj(raw)["csms"]
    ids = [r for r in recs if not ev[r]["contact"] or ev[r]["contact"] in keep]
    if not ids:
        return [{"type": "message", "text": "No CSM records were read from HubSpot."}]
    x = lambda r: recs[r]
    n = len(ids)
    g = lambda key: (lambda r: x(r).get(key) or 0)
    has_acts = any("n_activities" in x(r) for r in ids)
    sum_ = lambda key: sum(x(r).get(key) or 0 for r in ids)
    tpv_total = sum(x(r).get("tpv") or 0 for r in ids)
    helps = {"Client tier": "The CSM record’s Client Tier.", "CSM stage": "The CSM record’s stage.", "KYB status": "The client’s KYB Status (Client status) on the CSM record.",
             "Average CR capital": "Average CR Capital (SAR) of the records that have one.", "Monthly TPV": "Total Monthly TPV of these records.",
             "Deals": "Deals linked to these CSM records.", "Companies": "Companies linked to these CSM records.", "Contacts": "Contacts linked to these CSM records.",
             "Activities": "Calls, emails, meetings, notes and tasks linked to these CSM records."}
    metrics = [("cap", "Average CR capital", "sar", lambda r: x(r).get("capital"), "avg"), ("tpv", "Monthly TPV", "sar", lambda r: x(r).get("tpv"), "sum"),
               ("deals", "Deals", "n", g("n_deals"), "sum"), ("comps", "Companies", "n", g("n_companies"), "sum"), ("cons", "Contacts", "n", g("n_contacts"), "sum")]
    if has_acts:
        metrics.append(("acts", "Activities", "n", g("n_activities"), "sum"))
    tiles = [{"label": "CSM records", "value": n, "note": f"{sum(1 for r in ids if x(r).get('tier')):,} with a client tier", "tone": "hero", "drill": D(obj="mprofile")},
             {"label": "Monthly TPV", "value": round(tpv_total), "fmt": "sar", "note": f"{sum(1 for r in ids if x(r).get('tpv')):,} records with TPV"},
             {"label": "Deals", "value": sum_("n_deals"), "note": f"{sum_('n_deals') / n:.1f} per record"},
             {"label": "Companies", "value": sum_("n_companies"), "note": f"{sum_('n_companies') / n:.1f} per record"},
             {"label": "Contacts", "value": sum_("n_contacts"), "note": f"{sum_('n_contacts') / n:.1f} per record"}]
    if has_acts:
        none = sum(1 for r in ids if not x(r).get("n_activities"))
        tiles += [{"label": "Activities", "value": sum_("n_activities"), "note": f"{sum_('n_activities') / n:.1f} per record"},
                  {"label": "No activity", "value": none, "note": f"{_pct2(none, n) or 0}% of records", "tone": "bad" if none else "ok", "drill": D(obj="mprofile", act="0")}]
    blocks = [{"type": "tiles", "title": "CSM profile", "tiles": tiles}]
    stage_order = [hs_health.CSM_STAGES[k] for k in hs_health.CSM_STAGES] + ["No stage"]
    blocks.append(_prof_table("By CSM stage", ids, lambda r: hs_health.CSM_STAGES.get(x(r).get("stage"), x(r).get("stage") or "No stage"), stage_order, "CSM stage", metrics, "mprofile", helps))
    tiers = sorted({x(r).get("tier") for r in ids if x(r).get("tier")})
    blocks.append(_prof_table("By client tier", ids, lambda r: x(r).get("tier") or "No tier", tiers + ["No tier"], "Client tier", metrics, "mprofile", helps))
    blocks.append(_prof_table("By KYB status", ids, lambda r: x(r).get("kyb") or "Blank", ["ACTIVE", "PENDING", "SUSPENDED", "REJECTED", "OFFBOARDED", "Blank"], "KYB status", metrics, "mprofile", helps))
    return blocks


def _mark_drills(node, **extra):
    """Adds keys to every list link inside a block, so its lists can be routed to another dashboard’s lists."""
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "drill" and isinstance(v, dict):
                v.update(extra)
            else:
                _mark_drills(v, **extra)
    elif isinstance(node, list):
        for v in node:
            _mark_drills(v, **extra)


def _hsh_audit_blocks(raw, args, today, cfg):
    """The Admin audit, as one report of HubSpot health (shown to admins only)."""
    if not raw.get("adm"):
        return [{"type": "message", "text": "No admin data yet. It’s read at the next pull."}]
    out = compute_adm(raw, args, today, cfg)
    blocks = []
    for sec in out.get("sections") or []:
        for b in sec.get("blocks") or []:
            blocks.append(b)
    _mark_drills(blocks, adm="1")
    return blocks


def _hsh_activity_sections(raw, args, today, cfg):
    return []

def compute_hsh(raw, args, today, cfg):
    import hs_health
    info, meta, keep, filters, when = filter_hsh(raw, args, today, cfg)
    blocks = []
    if info.get("error"):
        blocks.append({"type": "message", "tone": "error", "text": f"HubSpot couldn’t be read for this report: {info['error']}"})
    if not info.get("contacts"):
        blocks.append({"type": "message", "text": "No data yet. The contacts are read at the next pull."})
        return {"filters": filters, "summary": [("n", 0), ("t", " contacts.")], "sections": [{"id": "contacts", "title": "Contacts", "blocks": blocks}]}
    ev = _hsh_eval(raw)
    n = len(keep)
    cnt = Counter(k for cid in keep for k in ev[cid]["fails"])
    labels = {k: l for k, l, _ in hs_health.CHECKS}
    whys = {k: w for k, _, w in hs_health.CHECKS}
    if not info.get("csm_available"):
        blocks.append({"type": "message", "text": "The CSM records couldn’t be read, so the CSM checks are left out. The private app needs read access to the CSM object."})
    tile = lambda k, tone="bad": {"label": labels[k], "value": cnt.get(k, 0), "note": f"{_pct2(cnt.get(k, 0), n) or 0}% of contacts", "tone": tone if cnt.get(k) else "ok", "drill": D(chk=k)}
    healthy = sum(1 for cid in keep if not ev[cid]["fails"])
    blocks.append({"type": "tiles", "title": "Contacts managed by the sync (with a KYC ID)", "tiles": [
        {"label": "Contacts", "value": n, "note": f"{healthy:,} pass every check", "tone": "hero", "drill": D(chk="")},
        tile("no_owner"), tile("no_company"), tile("no_deal"), tile("no_csm"), tile("owner_mismatch", "warn"), tile("name_mismatch", "warn")]})
    check_rows = [{"label": l, "n": cnt.get(k, 0), "why": w, "drill": D(chk=k)} for k, l, w in hs_health.CHECKS
                  if not (k in ("no_csm", "csm_pending", "many_csm") and not info.get("csm_available"))]
    blocks.append({"type": "table", "title": "Contact checks", "compact": True, "no_total": True,
                   "help_cols": {"Check": "A rule every synced contact should meet.", "Contacts": "Contacts that break the rule. Click to list them.",
                                 "What it means": "Why it matters and what to do."},
                   "columns": [["label", "Check"], ["n", "Contacts", "n", {}], ["why", "What it means"]], "rows": check_rows})
    # by owner
    by_owner = defaultdict(Counter)
    for cid, c in keep.items():
        o = c.get("hubspot_owner_id") or None
        by_owner[o]["n"] += 1
        for k in ev[cid]["fails"]:
            by_owner[o][k] += 1
    owner_cols = ["no_company", "no_deal", "no_csm", "owner_mismatch", "name_mismatch", "many_deals"]
    blocks.append({"type": "table", "title": "Checks by contact owner", "compact": True,
                   "help_cols": {"Owner": "The contact owner.", "Contacts": "Synced contacts this person owns.", **{labels[k]: whys[k] for k in owner_cols}},
                   "columns": [["label", "Owner"], ["n", "Contacts", "n", {}]] + [[k, labels[k], "n", {"chk": k}] for k in owner_cols if not (k == "no_csm" and not info.get("csm_available"))],
                   "rows": [{"label": _owner_name(meta, o), "n": v["n"], **{k: v.get(k, 0) for k in owner_cols}, "drill": D(owner=o or "__none__")}
                            for o, v in sorted(by_owner.items(), key=lambda kv: -kv[1]["n"])]})
    st = Counter((c.get("client_status") or "Blank") for cid, c in keep.items() if "no_owner" in ev[cid]["fails"])
    blocks.append({"type": "bars", "title": "Contacts without an owner, by client status",
                   "rows": [{"label": k, "value": v, "drill": D(chk="no_owner", st=k)} for k, v in st.most_common()]})
    read_at = info.get("read_at")
    return {"filters": filters,
            "summary": [("n", n), ("t", " synced contacts; "), ("n", n - healthy), ("t", " fail at least one check.")],
            "sections": [{"id": "contacts", "title": "Contacts", "blocks": blocks + _contact_profile(raw, info, meta, keep)},
                         {"id": "companies", "title": "Companies", "blocks": _hsh_object_section(raw, info, meta, keep, "companies", "Companies with a client ID or CRN, or linked to a synced contact", "companies", "company")
                          + _hsh_profile_section(raw, info, meta, keep)},
                         {"id": "deals", "title": "Deals", "blocks": _hsh_object_section(raw, info, meta, keep, "deals", "Deals in the BD pipeline", "deals", "deal")},
                         {"id": "csm", "title": "CSM", "blocks": _hsh_object_section(raw, info, meta, keep, "csms", "CSM records", "CSM records", "CSM record")
                          + _csm_profile(raw, info, meta, keep)}] + _hsh_activity_sections(raw, args, today, cfg) + [
                         {"id": "audit", "title": "Admin audit", "blocks": _hsh_audit_blocks(raw, args, today, cfg)}],
            "notes": ["Companies, Deals and CSM follow the page filters through their linked contact; records with no synced contact are always included.",
                      "Contacts managed by the BigQuery → HubSpot sync: every contact with a KYC ID. They’re read in full, with their company, deal and CSM links, at every pull.",
                      "A deal is expected once the contact has an account (an account created date or a client ID). A CSM record is expected once KYB is approved or the client is ACTIVE, and never while the client is PENDING.",
                      "Everything here comes from HubSpot. The comparison with the client data sheet is on Signups & activation → Sheet vs HubSpot.",
                      "Admin audit is shown to admins only."]}


def hsh_drill(raw, args, spec, page, cfg):
    import hs_health, signup_data as sd
    if spec.get("adm"):
        return {**adm_drill(raw, args, {k: v for k, v in spec.items() if k != "adm"}, page, cfg), "_adm": True}
    today = datetime.now(ZoneInfo(cfg["timezone"])).date()
    info, meta, keep, _, _ = filter_hsh(raw, args, today, cfg)
    obj = spec.get("obj")
    if obj == "cprofile":
        companies = info.get("companies") or {}
        comp = lambda i: companies.get((keep[i].get("companies") or [None])[0] or "", {})
        cap = lambda i: _num(keep[i].get("cr_capital")) if _num(keep[i].get("cr_capital")) is not None else comp(i).get("capital")
        acts = lambda i: int(_num(keep[i].get("num_contacted_notes")) or 0)
        spend = lambda i: _spend_label(keep[i].get("expected_monthly_spend"))
        ids = list(keep)
        grp, v = spec.get("grp"), spec.get("v")
        if grp == "Client tier":
            ids = [i for i in ids if (comp(i).get("tier") or "No tier") == v]
        elif grp == "CR capital band":
            ids = [i for i in ids if _capital_band(cap(i)) == v]
        elif grp == "Monthly spend":
            ids = [i for i in ids if spend(i) == v]
        if spec.get("act") == "0":
            ids = [i for i in ids if acts(i) == 0]
        ids.sort(key=lambda i: cap(i) or 0, reverse=True)
        items_all = [{"id": i, "owner": _owner_name(meta, keep[i].get("hubspot_owner_id")), "tier": comp(i).get("tier") or "—", "capital": cap(i),
                      "deals": len(keep[i].get("deals") or []), "comps": len(keep[i].get("companies") or []), "csm": len(keep[i].get("csm") or []),
                      "acts": acts(i), "spend": spend(i), "status": keep[i].get("client_status") or "—"} for i in ids]
        start = max(0, page) * PAGE
        return {"total": len(items_all), "page": page, "pages": (len(items_all) + PAGE - 1) // PAGE, "items": items_all[start:start + PAGE],
                "note": "Sorted by CR capital, largest first.", "sorted": True,
                "columns": [["owner", "Owner"], ["tier", "Client tier"], ["capital", "CR capital", "sar"], ["deals", "Deals", "n"], ["comps", "Companies", "n"],
                            ["csm", "CSM records", "n"], ["acts", "Activities", "n"], ["spend", "Monthly spend"], ["status", "Client status"]]}
    if obj == "mprofile":
        recs = info.get("csms") or {}
        ev = _hsh_obj(raw)["csms"]
        ids = [r for r in recs if not ev[r]["contact"] or ev[r]["contact"] in keep]
        grp, v = spec.get("grp"), spec.get("v")
        if grp == "CSM stage":
            ids = [r for r in ids if hs_health.CSM_STAGES.get(recs[r].get("stage"), recs[r].get("stage") or "No stage") == v]
        elif grp == "Client tier":
            ids = [r for r in ids if (recs[r].get("tier") or "No tier") == v]
        elif grp == "KYB status":
            ids = [r for r in ids if (recs[r].get("kyb") or "Blank") == v]
        if spec.get("act") == "0":
            ids = [r for r in ids if not recs[r].get("n_activities")]
        portal = meta.get("portal") or str(cfg.get("portal_id") or "")
        type_id = meta.get("csm_type") or cfg.get("csm_type_id")
        ids.sort(key=lambda r: recs[r].get("tpv") or 0, reverse=True)
        items_all = [{"id": r, "name": recs[r].get("name") or f"CSM record {r}", "url": f"https://app.hubspot.com/contacts/{portal}/record/{type_id}/{r}" if portal and type_id else None,
                      "owner": _owner_name(meta, recs[r].get("owner")), "cid": recs[r].get("client_id") or "—",
                      "stage": hs_health.CSM_STAGES.get(recs[r].get("stage"), recs[r].get("stage") or "—"), "kyb": recs[r].get("kyb") or "—",
                      "tier": recs[r].get("tier") or "—", "capital": recs[r].get("capital"), "tpv": recs[r].get("tpv"),
                      "spend": _spend_label(recs[r].get("spend_band")), "deals": recs[r].get("n_deals", "—"),
                      "comps": recs[r].get("n_companies", "—"), "cons": recs[r].get("n_contacts", "—"), "acts": recs[r].get("n_activities", "—")} for r in ids]
        start = max(0, page) * PAGE
        return {"total": len(items_all), "page": page, "pages": (len(items_all) + PAGE - 1) // PAGE, "items": items_all[start:start + PAGE], "named": True,
                "note": "Sorted by Monthly TPV, largest first.", "sorted": True,
                "columns": [["owner", "Owner"], ["cid", "Client ID"], ["stage", "Stage"], ["kyb", "KYB status"], ["tier", "Client tier"], ["capital", "CR capital", "sar"],
                            ["tpv", "Monthly TPV", "sar"], ["spend", "Expected spend"], ["deals", "Deals", "n"], ["comps", "Companies", "n"],
                            ["cons", "Contacts", "n"], ["acts", "Activities", "n"]]}
    if obj == "profile":
        recs = info.get("companies") or {}
        ev = _hsh_obj(raw)["companies"]
        ids = [rid for rid in recs if not ev[rid]["contact"] or ev[rid]["contact"] in keep]
        if spec.get("grp") == "Client tier":
            ids = [r for r in ids if (recs[r].get("tier") or "No tier") == spec.get("v")]
        elif spec.get("grp") == "CR capital band":
            ids = [r for r in ids if _capital_band(recs[r].get("capital")) == spec.get("v")]
        if spec.get("act") == "0":
            ids = [r for r in ids if not recs[r].get("n_activities")]
        if spec.get("ab"):
            band = lambda a: "0" if a == 0 else "1–5" if a <= 5 else "6–20" if a <= 20 else "21–50" if a <= 50 else "51+"
            ids = [r for r in ids if band(recs[r].get("n_activities") or 0) == spec["ab"]]
        if spec.get("cb"):
            cband = lambda k: "0" if k == 0 else "1" if k == 1 else "2–3" if k <= 3 else "4+"
            ids = [r for r in ids if cband(recs[r].get("n_contacts") or 0) == spec["cb"]]
        portal = meta.get("portal") or str(cfg.get("portal_id") or "")
        ids.sort(key=lambda r: (recs[r].get("capital") or 0), reverse=True)
        items_all = [{"id": r, "name": recs[r].get("name") or f"Company {r}", "url": f"https://app.hubspot.com/contacts/{portal}/record/0-2/{r}" if portal else None,
                      "owner": _owner_name(meta, recs[r].get("owner")), "tier": recs[r].get("tier") or "—", "capital": recs[r].get("capital"),
                      "deals": recs[r].get("n_deals") or 0, "contacts": recs[r].get("n_contacts") or 0, "acts": recs[r].get("n_activities") or 0,
                      "last": recs[r].get("last_activity") or "—", "cid": recs[r].get("client_id") or "—"} for r in ids]
        start = max(0, page) * PAGE
        return {"total": len(items_all), "page": page, "pages": (len(items_all) + PAGE - 1) // PAGE, "items": items_all[start:start + PAGE], "named": True,
                "note": "Sorted by CR capital, largest first.", "sorted": True,
                "columns": [["owner", "Owner"], ["tier", "Client tier"], ["capital", "CR capital", "sar"], ["deals", "Deals", "n"], ["contacts", "Contacts", "n"],
                            ["acts", "Activities", "n"], ["last", "Last activity"], ["cid", "Client ID"]]}
    if obj in ("companies", "deals", "csms"):
        recs = info.get(obj) or {}
        ev = _hsh_obj(raw)[obj]
        contacts = info.get("contacts") or {}
        ids = [rid for rid in recs if not ev[rid]["contact"] or ev[rid]["contact"] in keep]
        if spec.get("owner"):
            ids = [r for r in ids if (recs[r].get("owner") or "__none__") == spec["owner"]]
        if spec.get("chk"):
            ids = [r for r in ids if spec["chk"] in ev[r]["fails"]]
        if spec.get("nc"):
            want = spec["nc"]
            ids = [r for r in ids if ("3 or more" if (ev[r]["n_contacts"] or 0) >= 3 else str(ev[r]["n_contacts"] or 0)) == want]
        if spec.get("exp"):
            ids = [r for r in ids if ev[r]["expected"] and ev[r]["expected"]["key"] == spec["exp"] and ({"stage_mismatch", "too_early"} & ev[r]["fails"])]
        portal = meta.get("portal") or str(cfg.get("portal_id") or "")
        type_id = {"companies": "0-2", "deals": "0-3", "csms": meta.get("csm_type") or cfg.get("csm_type_id")}[obj]
        stage_name = (lambda v: hs_health.DEAL_STAGES.get(v, v or "—")) if obj == "deals" else (lambda v: hs_health.CSM_STAGES.get(v, v or "—"))
        def detail(r):
            rec, e, k = recs[r], ev[r], spec.get("chk")
            c = contacts.get(e["contact"]) or {}
            if k in ("stage_mismatch", "too_early") or spec.get("exp"):
                if obj == "companies":
                    return f"Company: {rec.get('funnel_stage') or '—'} · Contact: {c.get('funnel_stage') or '—'}"
                return f"Should be: {hs_health.expected_text(obj, e['expected'])}"
            if k == "owner_mismatch":
                return f"Company: {_owner_name(meta, rec.get('owner'))} · Contact: {_owner_name(meta, c.get('hubspot_owner_id'))}"
            if k == "name_mismatch":
                return f"Company: {rec.get('name') or '—'} · Verified: {c.get('verified_company_name')}"
            if k == "many_contacts" or spec.get("nc"):
                return f"{e['n_contacts'] or 0} synced contacts · Client ID {rec.get('client_id') or '—'}"
            if k == "dup_client":
                return f"Client ID {rec.get('client_id')}"
            if k == "dup_crn":
                return f"CRN {rec.get('crn')}"
            return f"Client ID {rec.get('client_id') or '—'} · CRN {rec.get('crn') or '—'}"
        ids.sort(key=lambda r: ((recs[r].get("client_id") or "") if spec.get("chk") == "dup_client" else (recs[r].get("crn") or "") if spec.get("chk") == "dup_crn" else "", recs[r].get("created") or ""), reverse=spec.get("chk") not in ("dup_client", "dup_crn"))
        items_all = [{"id": r, "name": recs[r].get("name") or f"Record {r}", "url": f"https://app.hubspot.com/contacts/{portal}/record/{type_id}/{r}" if portal and type_id else None,
                      "created": recs[r].get("created"), "owner": _owner_name(meta, recs[r].get("owner")),
                      "kind": stage_name(recs[r].get("stage")) if obj != "companies" else (recs[r].get("funnel_stage") or "—"),
                      "source": (contacts.get(ev[r]["contact"]) or {}).get("client_status") or "—", "status": detail(r)} for r in ids]
        start = max(0, page) * PAGE
        return {"total": len(items_all), "page": page, "pages": (len(items_all) + PAGE - 1) // PAGE, "items": items_all[start:start + PAGE], "named": True,
                "columns": [["created", "Created"], ["owner", "Owner"], ["kind", "Stage"], ["source", "Client status"], ["status", "Detail"]]}
    ev = _hsh_eval(raw)
    companies = info.get("companies") or {}
    ids = list(keep)
    if spec.get("owner"):
        o = spec["owner"]
        ids = [i for i in ids if (keep[i].get("hubspot_owner_id") or "__none__") == o]
    if spec.get("chk"):
        ids = [i for i in ids if spec["chk"] in ev[i]["fails"]]
    if spec.get("st"):
        ids = [i for i in ids if (keep[i].get("client_status") or "Blank") == spec["st"]]
    fld = spec.get("fld")
    if fld:
        ids = [i for i in ids if fld in ev[i]["diffs"]]
    labels = {f: l for f, l, _ in hs_health.COMPARE}

    def detail(i):
        c, e = keep[i], ev[i]
        if fld:
            a, b = e["diffs"][fld]
            a = ";".join(a) if isinstance(a, list) else a
            return f"Sheet: {a or '—'} · HubSpot: {b or '—'}"
        k = spec.get("chk")
        comp = companies.get((c.get("companies") or [None])[0] or "", {})
        if k == "name_mismatch":
            return f"Verified: {c.get('verified_company_name')} · Company: {comp.get('name') or '—'}"
        if k == "owner_mismatch":
            return f"Contact: {_owner_name(meta, c.get('hubspot_owner_id'))} · Company: {_owner_name(meta, comp.get('owner'))}"
        if k == "sheet_diff":
            return ", ".join(labels[f] for f in e["diffs"])
        if k in ("dup_kyc", "bad_kyc"):
            return f"KYC ID {c.get('kyc_id')}"
        if k == "dup_client":
            return f"Client ID {str(c.get('client_id')).split('.')[0]}"
        if k in ("many_companies", "many_deals", "many_csm"):
            return f"{len(c.get('companies') or [])} companies · {len(c.get('deals') or [])} deals · {len(c.get('csm') or [])} CSM"
        return f"KYC ID {c.get('kyc_id')}"

    def sheet_cell(i):
        r = ev[i]["row"]
        if not r:
            return "—"
        u = sd.sheet_row_url(r)
        return {"text": f"{r:,}", "url": u} if u else {"text": f"{r:,}"}
    deals, csms = info.get("deals") or {}, info.get("csms") or {}
    sheet_by_hs = {}
    for r in (raw.get("signups") or {}).get("rows") or []:
        if r.get("hs_id"):
            sheet_by_hs.setdefault(r["hs_id"], r)

    def deal_stage(i):
        st = [hs_health.DEAL_STAGES.get(deals[d]["stage"], "Other pipeline") for d in keep[i].get("deals") or [] if d in deals]
        return " · ".join(st) if st else ("Other pipeline" if keep[i].get("deals") else "No deal")

    def csm_stage(i):
        lst = keep[i].get("csm")
        if lst is None:
            return "—"
        st = [hs_health.CSM_STAGES.get(csms[m]["stage"], csms[m]["stage"] or "No stage") for m in lst if m in csms]
        return " · ".join(st) if st else ("No CSM record" if not lst else "—")
    ids.sort(key=lambda i: keep[i].get("createdate") or "", reverse=True)
    items_all = [{"id": i, "created": keep[i].get("createdate"), "owner": _owner_name(meta, keep[i].get("hubspot_owner_id")),
                  "kind": keep[i].get("client_status") or "—", "source": keep[i].get("funnel_stage") or "—",
                  "deal": deal_stage(i), "csm": csm_stage(i), "lt_hs": keep[i].get("last_transaction_date") or "—",
                  "lt_sheet": (sheet_by_hs.get(i) or {}).get("last_transaction_date") or "—", "row": sheet_cell(i)} for i in ids]
    start = max(0, page) * PAGE
    return {"total": len(items_all), "page": page, "pages": (len(items_all) + PAGE - 1) // PAGE, "items": items_all[start:start + PAGE],
            "columns": [["created", "Created"], ["owner", "Owner"], ["kind", "Client status"], ["source", "Funnel stage"], ["deal", "Deal stage"],
                        ["csm", "CSM stage"], ["lt_hs", "Last transaction (HubSpot)"], ["lt_sheet", "Last transaction (sheet)"], ["row", "Sheet row"]]}

# ---------------------------------------------------------------- shared
def _label(preset, verb):
    if preset == "custom":
        return "in the chosen date range"
    return dict(PRESETS).get(preset, "at any time")


def _bars(counter):
    return [{"label": k, "value": v} for k, v in counter.most_common()]


COMPUTE = {"sdr": compute_sdr, "bdm": compute_bdm, "csm": compute_csm, "mkt": compute_mkt, "cad": compute_cad, "adm": compute_adm, "sgn": compute_sgn, "hsh": compute_hsh}
FILTER = {"sdr": filter_sdr, "bdm": filter_bdm, "csm": filter_csm, "mkt": filter_mkt}
DRILL_FIELDS = {
    "sdr": {"owner", "group", "tier", "source", "status"},
    "bdm": {"owner", "outcome", "tier", "source", "stage_id", "contact_owner", "pipeline"},
    "csm": {"owner", "group", "tier", "stage", "churn", "activated", "active_client", "cap_tier"},
    "mkt": {"owner", "group", "source", "status", "kind", "sms_eng", "sms_eng_base", "sms_clicked", "sms_opened", "sms_dlv", "sms_cid"},
}
PAGE = 50


def drill(dash, raw, args, spec, page, cfg):
    """The records behind one number: same filters as the dashboard, plus the clicked number's spec."""
    today = datetime.now(ZoneInfo(cfg["timezone"])).date()
    rows, *_ = FILTER[dash](raw, args, today, cfg)

    spec = {k: v for k, v in spec.items() if k in DRILL_FIELDS[dash]}
    def hit(r, k, v):
        val = r.get(k)
        return v in val if isinstance(val, list) else _match(val, v)
    rows = [r for r in rows if all(hit(r, k, v) for k, v in spec.items())]
    rows.sort(key=lambda r: (r.get("created") or "", r["id"]), reverse=True)
    meta = raw["meta"]
    stages = meta.get("stages", {})
    start = max(0, page) * PAGE
    out = []
    for r in rows[start:start + PAGE]:
        item = {"id": r["id"], "created": r.get("created"), "owner": _owner_name(meta, r.get("owner"))}
        if dash == "sdr":
            item.update(status=r["status"] or "No status", source=r["source"] or "No source", tier=r["tier"] or "No tier")
        elif dash == "mkt":
            item.update(status=r["status"] or "No status", source=r["source"] or "No lead source", kind=r["kind"].title(),
                        sms=r.get("sms") or "—", sms_click=r.get("sms_click") or "—", sms_sent=r.get("sms_sent") or "—",
                        sms_dlv=r.get("sms_dlv") or "No status")
        elif dash == "bdm":
            item.update(stage=stages.get(r["stage_id"], {}).get("label", "No stage") if r["stage_id"] else "No stage",
                        pipeline=r["pipeline"] or "—", source=r["source"] or "No source", tier=r["tier"] or "No tier",
                        amount=round(r["amount"]) if cfg["include_amounts"] else None)
        else:
            item.update(stage=r["stage"] or "No stage", tier=r["tier"] or "No tier", client_status=(r.get("client_status") or "—").title(),
                        first_tx=r.get("first_tx") or "—", last_tx=r.get("last_tx") or "—", tpv=round(r["tpv"]),
                        capital=round(r["capital"]) if r.get("capital") is not None else None)
        out.append(item)
    return {"total": len(rows), "page": page, "pages": (len(rows) + PAGE - 1) // PAGE, "items": out}


TIER_HELP = {
    "KA": "Client Tier KA: monthly spend above 200K SAR or capital above 15M SAR.",
    "SMB": "Client Tier SMB: every company that isn’t KA.",
    "No tier": "Client Tier is empty, or there is no company.",
}
STAGE_HELP = {
    "KYB Approved": "Accounts currently in the CSM stage KYB Approved.",
    "First Card Ordered": "Accounts currently in the CSM stage First Card Ordered.",
    "Wallet Funded": "Accounts currently in the CSM stage Wallet Funded.",
    "Active/Healthy": "Accounts currently in the CSM stage Active/Healthy.",
    "Churn Risk (3+ Days)": "Accounts currently in the CSM stage Churn Risk (3+ Days).",
    "Churn Risk (14+ Days)": "Accounts currently in the CSM stage Churn Risk (14+ Days).",
    "Churned (30+ Days)": "Accounts currently in the CSM stage Churned (30+ Days).",
    "Customer Lost": "Accounts currently in the CSM stage Customer Lost.",
    "No stage": "Accounts with no CSM stage set.",
}
HELP = {
    "sdr": {
        "Leads": "Contacts owned by the SDR team, created (and, if picked, assigned) in the dates above.",
        "Untouched": "Leads whose Lead Status is New, or empty.",
        "In progress": "No Answer, Follow Up, First or Second Call Done, Email sent, Unresponsive, Incomplete Contact Details, Exhausted.",
        "Demo stage": "Ready For Demo, Demo Booked, One or More contact in demo, Stuck in Demo, Demo Won, Onboarding in Progress, Active Customer.",
        "Disqualified": "Every other Lead Status, such as NQL, Not Interested, Wrong Number, Close Lost, Demo Lost.",
        "Avg response time": "HubSpot’s Lead response time (time to first engagement), averaged over leads that have one.",
        "Avg response": "HubSpot’s Lead response time (time to first engagement), averaged over leads that have one.",
        "KA leads": "Leads whose first associated company is Client Tier KA.",
        "SMB leads": "Leads whose first associated company is Client Tier SMB.",
        "No tier": "Leads with no company, or a company with no Client Tier.",
        "SDR": "The contact owner.",
        "Channel": "The lead source, matched by name to the Channel column of the Spend tab.",
        "Spend": "Marketing spend in the picked create-date range, SAR: daily spend from the connected ad platforms, plus the Google Sheet for other channels.",
        "Cost per lead": "Spend ÷ leads from that channel created in the range.",
        "Demo stage": "Leads from that channel now in a demo-stage Lead Status.",
        "Cost per demo": "Spend ÷ demo-stage leads from that channel.",
        "Won deals": "BD deals created in the range with that lead source, now in a won stage.",
        "Cost per won deal": "Spend ÷ won deals from that channel.",
    },
    "bdm": {
        "Deals created": "Deals owned by the BD team, created (and, if picked, assigned) in the dates above.",
        "Deals": "Deals owned by the BD team in the dates above.",
        "Open": "Deals not in a won or lost stage yet.",
        "Won": "Deals in a stage HubSpot marks as closed won.",
        "Lost": "Deals in a stage HubSpot marks as closed but not won.",
        "Win rate": "Won ÷ (won + lost). Open deals don’t count.",
        "Won amount": "Sum of deal amounts in won stages, SAR.",
        "Open amount": "Sum of deal amounts not won or lost yet, SAR.",
        "KA deals": "Deals whose Client Tier is KA.",
        "SMB deals": "Deals whose Client Tier is SMB.",
        "No tier": "Deals with no Client Tier.",
        "BDM": "The deal owner.",
        "Pipeline": "The deal’s pipeline.",
        "Deal stage": "The deal’s current stage.",
        "Total": "All deals in that stage.",
    },
    "mkt": {
        "Leads": "All contacts from this tab’s lead sources, whoever owns them, created (and, if picked, assigned) in the dates above.",
        "Untouched": "Leads whose Lead Status is New, or empty.",
        "Demo stage": "Leads now in a demo-stage Lead Status (Ready For Demo, Demo Booked, in demo, Demo Won, Onboarding, Active Customer).",
        "Disqualified": "Leads in any other closed-out Lead Status, such as NQL, Not Interested, Wrong Number, Close Lost.",
        "Deals created": "BD deals created in the dates above whose lead source is one of this tab’s sources.",
        "Deals": "BD deals created in the dates above with that lead source.",
        "Won deals": "Those deals now in a won stage.",
        "Won": "Those deals now in a won stage.",
        "Lead-to-deal rate": "Deals created ÷ leads, for the same dates.",
        "Lead → demo": "Demo-stage leads ÷ leads.",
        "Lead → deal": "Deals ÷ leads.",
        "Deal → won": "Won deals ÷ deals.",
        "Spend": "Marketing spend in the picked create-date range, SAR: daily spend from the connected ad platforms, plus the Google Sheet for other channels.",
        "Cost per lead": "Spend ÷ leads.",
        "Cost per won deal": "Spend ÷ won deals.",
        "Lead source": "The contact’s Lead source in HubSpot.",
        "All contacts": "Every contact created in the dates above: inbound, outbound and unknown lead source.",
        "Inbound": "Contacts from paid channels and the website (Contact Us).",
        "Outbound": "Contacts from every other known lead source.",
        "Unknown lead source": "Contacts with an empty Lead source, created (and, if picked, assigned) in the dates above. They aren’t inbound or outbound, so they’re not in those numbers.",
        "In progress": "No Answer, Follow Up, First or Second Call Done, Email sent, Unresponsive, Incomplete Contact Details, Exhausted.",
        "No owner": "Unknown-source contacts with no contact owner.",
        "Owner": "The contact owner.",
        "Contacts": "Contacts from that lead source created in the dates above.",
        "Share": "That lead source’s contacts ÷ all contacts, including unknown.",
        "Type": "Inbound or outbound.",
        "WhatsApp messages sent": "WhatsApp messages the cadence workflows sent in the dates above.",
        "Contacts reached on WhatsApp": "Distinct contacts who got at least one of those messages.",
        "WhatsApp reply rate": "Messages the contact answered within 72 hours ÷ messages sent. Automatic away messages from customers’ business accounts don’t count.",
        "Delivered": "Messages WhatsApp confirmed as delivered (or read).",
        "Read": "Messages WhatsApp confirmed as read.",
        "Sequence emails sent": "Sent emails from the sequences linked to the cadences.",
        "Email enrollments": "Contacts enrolled in those sequences (one per sequence and recipient).",
        "WhatsApp sent": "WhatsApp messages sent by the cadence.",
        "WhatsApp contacts": "Distinct contacts reached on WhatsApp by the cadence.",
        "WhatsApp replies": "Messages answered within 72 hours.",
        "Sequences": "How many sequences are linked to the cadence in the admin panel.",
        "Emails sent": "Sent emails from the cadence’s sequences.",
        "Email open rate": "Enrollments that opened ÷ enrollments, for the cadence’s sequences.",
        "Email reply rate": "Enrollments that replied ÷ enrollments.",
        "Email bounce rate": "Enrollments with a bounce ÷ enrollments.",
        "Template": "The WhatsApp template, as labelled in the admin panel.",
        "Cadence": "The cadence workflow the template belongs to.",
        "Message starts with": "The beginning of one message of this template, to recognise it.",
        "SMS contacts": "Contacts whose SMS Campaign ID is known, matching the SMS filters. This is the base for every number on this report.",
        "Campaign ID": "An SMS Campaign ID: an audience a contact was part of. A contact counts under every campaign ID it has, so rows add up to more than the total.",
        "Clicked": "Contacts with a Last Marketing SMS Click date. HubSpot keeps only the latest click, so it isn’t tied to one campaign.",
        "Delivered": "Contacts whose Last SMS Delivery Status is Delivered (the provider confirmed delivery of their latest SMS).",
        "Undelivered": "Contacts whose Last SMS Delivery Status is Undelivered.",
        "Submitted": "Contacts whose latest SMS was submitted to the provider without a final status yet.",
        "Unknown": "Contacts whose Last SMS Delivery Status is Unknown (the provider didn’t report back).",
        "No status": "SMS contacts with no Last SMS Delivery Status.",
        "Delivery rate": "Delivered ÷ (delivered + undelivered): confirmed outcomes only, leaving out unknown and submitted.",
        "Total enrollments": "One per sequence and recipient who got at least one email from it (sent, bounced or failed), like HubSpot’s sequence Insights.",
        "No response": "Enrollments that didn’t reply, bounce or unsubscribe ÷ total enrollments (HubSpot’s No response).",
        "No response (contacts)": "Enrollments that didn’t reply, bounce or unsubscribe.",
        "Opens": "Enrollments that opened at least one of the sequence’s emails.",
        "Clicks": "Enrollments that clicked at least one of the sequence’s emails.",
        "Bounce rate": "Enrollments with a bounced email ÷ total enrollments.",
        "Unsubscribe rate": "Enrollments whose contact is opted out of one-to-one email (Opted out of email: One to One) ÷ total enrollments.",
        "Unsubscribes": "Enrollments whose contact is opted out of one-to-one email.",
        "Emails per day": "Sent sequence emails ÷ days with at least one sent email, for the filters picked.",
        "Busiest day": "The day with the most sent sequence emails.",
        "Replies per 1,000 emails": "Sent emails that got a reply, per 1,000 sent emails.",
        "Opens per 1,000 emails": "Sent emails opened at least once, per 1,000 sent emails.",
        "Clicks per 1,000 emails": "Sent emails clicked at least once, per 1,000 sent emails.",
        "Bounces per 1,000 emails": "Bounced emails per 1,000 emails attempted (sent + bounced).",
        "New enrollments (step 1)": "Emails that were the first step of their sequence: new people starting a sequence that day.",
        "People reached": "Distinct recipients who got a sequence email that day.",
        "Opened": "Sent emails opened at least once.",
        "Clicked": "Sent emails clicked at least once.",
        "Replied": "Sent emails that got a reply.",
        "Sending days": "Days on which this sender sent at least one sequence email.",
        "Sending domain": "The domain of the address the email was sent from. darbpay.com is the main domain; the others are secondary sending domains.",
        "User": "The email’s owner in HubSpot: the person the sequence sent on behalf of.",
        "Sending": "Every sequence email this user tried to send: delivered + bounced + failed.",
        "Delivered": "Sequence emails with send status Sent.",
        "Delivery rate": "Delivered ÷ sending.",
        "Delivered per day": "Delivered emails ÷ days this user delivered at least one.",
        "Total contacts": "Every email counted as a contact reached, so a contact emailed three times counts three times.",
        "Unique contacts": "Distinct recipients this user emailed.",
        "Opens": "Distinct contacts who opened at least one of this user’s sequence emails.",
        "Sender": "The email’s owner in HubSpot (who sent it).",
        "Used in sequences": "How many sequences use this template.",
        "Sequences": "The sequences that use this template.",
        "Step": "The template’s position in the sequence, by when it was first sent (step 1 first).",
        "Template (subject)": "The email template, shown by its subject line.",
        "Drop-off from previous step": "How many fewer emails this step had than the step before, as a share of it: contacts who left after replying, bouncing, booking or being unenrolled.",
        "Contacts enrolled": "Contacts whose latest sequence enrolment date falls in the dates picked (and, if a sequence is picked, whose latest sequence is that one). HubSpot keeps only the latest enrolment per contact.",
        "Emails sent": "Outgoing sequence emails with send status Sent, by activity date (hs_timestamp).",
        "Contacts emailed": "Distinct contacts associated with those sent emails.",
        "Open rate": "Enrollments that opened at least one email ÷ total enrollments, like HubSpot’s sequence Insights.",
        "Click rate": "Enrollments that clicked at least one email ÷ total enrollments.",
        "Reply rate": "Enrollments with a reply ÷ total enrollments, like HubSpot’s sequence Insights.",
        "Contacts reached": "Distinct contacts who got any sequence email (sent, bounced or failed). The closest the dashboard can get to HubSpot’s Total enrolled, which HubSpot doesn’t share through its API; contacts enrolled but not yet emailed aren’t included.",
        "Replies": "Enrollments with at least one reply.",
        "Reply rate (HubSpot style)": "Replies ÷ contacts reached, like HubSpot’s sequence reply rate (replies ÷ enrolled).",
        "Reply rate (contacts)": "Distinct contacts who replied ÷ distinct contacts who got a sent email.",
        "Meeting-link bookings": "Contacts reached who booked a meeting through a HubSpot meeting link (source Meetings (Public)) within 30 days of their first sequence email.",
        "Meeting rate (HubSpot style)": "Meeting-link bookings ÷ contacts reached, like HubSpot’s sequence meeting rate, which counts meetings booked through the sequence’s meeting link.",
        "Contacts with any meeting": "Emailed contacts with any meeting (logged, synced or booked) created within 30 days of their first sequence email.",
        "Contacts replied": "Distinct emailed contacts with at least one reply.",
        "Meetings booked": "Any meeting with an emailed contact (logged, synced or booked), created on or after that contact’s first sequence email and within 30 days of it.",
        "Contacts with meeting": "Emailed contacts with a meeting created within 30 days of their first sequence email.",
        "New deals after outreach": "BD deals associated with an emailed contact, created on or after the contact’s first sequence email and within 60 days of it.",
        "Contacts with new deal": "Emailed contacts with a BD deal created within 60 days of their first sequence email.",
        "Bounced": "Sequence emails with send status Bounced, shown apart from sent emails.",
        "Failed": "Sequence emails with send status Failed, shown apart from sent emails.",
        "Unsubscribed": "Emailed contacts who are currently opted out of email. This is today’s state, not when they opted out.",
        "Sequence": "The HubSpot sequence the email belongs to.",
        "Click rate": "Clicked ÷ contacts.",
        "Opened": "Contacts with a Last Marketing SMS open date (the latest open, not tied to one campaign).",
        "Open rate": "Opened ÷ contacts.",
        "Campaign": "An SMS campaign from SMS Campaign Engagement, without its variant. A contact counts under every campaign it engaged with.",
        "Variant": "The variant after the dash in the Last SMS Campaign (e.g. A, B, nhc_re_v3a).",
    },
    "cad": {
        "Cadence": "The activation cadence workflow: KYB, Card Ordered, Funded No transaction, or CRN - DOC.",
        "WhatsApp messages sent": "WhatsApp messages the cadence workflows sent in the dates picked.",
        "Contacts reached on WhatsApp": "Distinct contacts who got at least one of those WhatsApp messages.",
        "WhatsApp reply rate": "Messages the contact answered within 72 hours ÷ messages sent. Automatic away messages from customers’ business accounts don’t count.",
        "Sequence emails sent": "Sent emails from the sequences linked to the cadences.",
        "Email enrollments": "Contacts enrolled in the cadences’ sequences (one per sequence and recipient).",
        "WhatsApp sent": "WhatsApp messages the cadence sent.",
        "Sent": "WhatsApp messages of this template that were sent.",
        "Delivered": "Messages WhatsApp confirmed as delivered (or read).",
        "Read": "Messages WhatsApp confirmed as read.",
        "WhatsApp contacts": "Distinct contacts the cadence reached on WhatsApp.",
        "Contacts": "Distinct contacts who got this template.",
        "WhatsApp replies": "Messages the contact answered within 72 hours (away messages excluded).",
        "Replies": "Messages the contact answered within 72 hours (away messages excluded).",
        "Reply rate": "Replies ÷ messages sent.",
        "Sequences": "How many sequences are linked to the cadence.",
        "Emails sent": "Sent emails from the cadence’s sequences.",
        "Email open rate": "Enrollments that opened ÷ enrollments, for the cadence’s sequences.",
        "Email reply rate": "Enrollments that replied ÷ enrollments.",
        "Email bounce rate": "Enrollments with a bounced email ÷ enrollments.",
        "Template": "The WhatsApp template, recognised by its text.",
        "Message starts with": "The beginning of one message of this template, to recognise it.",
    },
    "adm": {
        "Users": "HubSpot users in the account.",
        "Super admins": "Users with full access, including users and billing.",
        "Failed logins": "Failed login attempts in the last 7 days.",
        "API calls today": "The private apps’ API calls today ÷ the daily limit.",
        "Security events": "HubSpot security events (exports, permission changes, users added or removed…) in the last 90 days.",
        "Check": "A check on users that may need attention.",
        "Why it matters": "Why the check is worth looking at.",
        "Permission set": "A HubSpot permission set (role).",
        "Team": "A HubSpot team.",
        "Primary members": "Users whose primary team this is.",
        "Secondary members": "Users with this as an additional team.",
        "Time": "When it happened, Riyadh time.",
        "Who": "The user who did it.",
        "What": "What was done (category · type · action).",
        "Custom properties": "Properties your team created on contacts, companies, deals and tickets.",
        "Created or changed (30 days)": "Custom properties created or changed in the last 30 days.",
        "Lists": "Contact and company lists in HubSpot.",
        "Property": "The custom property.",
        "Object": "The record type the property or list is on.",
        "Sensitivity": "HubSpot’s data sensitivity setting for the property.",
        "Created": "When it was created.",
        "Created by": "The user who created it.",
        "Last changed": "When it was last changed.",
        "Changed by": "The user who last changed it.",
        "List": "The HubSpot list.",
        "Type": "Active (updates itself), Static (fixed members) or Snapshot.",
        "Size": "Records in the list.",
        "Last updated": "When the list was last changed.",
        "Updated by": "The user who last changed the list.",
    },
    "sgn": {
        "Step": "A step after signing up, in the order clients usually reach it.",
        "Signed up": "Clients whose account was created (date_of_account_creation) in the dates picked.",
        "Nafath verified": "Clients whose owner was verified with Nafath (date_of_owner_nafath_verified).",
        "KYB approved": "Clients whose business verification (KYB) was approved (date_of_kyb_approved).",
        "AML rejected": "Clients rejected in the anti-money-laundering check (date_of_amb_rejected).",
        "Card ordered": "Clients who ordered a card (date_of_card_order).",
        "Expense card ordered": "Clients who ordered an expense card (expense_card_order_date).",
        "Wallet topped up": "Clients who topped up their wallet (date_of_wallet_top_up).",
        "Top-up approved": "Clients whose wallet top-up was approved (wallet_top_up_approved_date).",
        "First transaction": "Clients who made their first transaction (date_of_first_transaction).",
        "Last transaction": "Clients whose most recent transaction (last_transaction_date) falls here: they haven’t transacted since.",
        "Clients": "Clients who signed up in the dates picked and have reached this step so far.",
        "Day": "The day, Riyadh time.",
        "Week": "The week, Sunday to Saturday, Riyadh time.",
        "Business type": "The client’s business type: company, establishment, freelancer or charity.",
        "Client status": "The client’s status in Darb: active, rejected, suspended, pending or offboarded.",
        "Signed up": "Clients whose account was created (date_of_account_creation).",
        "Nafath verified": "Clients whose owner was verified through Nafath (date_of_owner_nafath_verified).",
        "KYB approved": "Clients whose business verification was approved (date_of_kyb_approved).",
        "AML rejected": "Clients rejected in the anti-money-laundering check (date_of_amb_rejected).",
        "Card ordered": "Clients who ordered a card (date_of_card_order).",
        "Expense card ordered": "Clients who ordered an expense card (expense_card_order_date).",
        "Wallet topped up": "Clients who topped up their wallet (date_of_wallet_top_up).",
        "Top-up approved": "Clients whose wallet top-up was approved (wallet_top_up_approved_date).",
        "First transaction": "Clients who made their first transaction (date_of_first_transaction).",
        "Last transaction": "Clients whose most recent transaction falls here (last_transaction_date).",
        "Clients": "Signups in the dates picked who reached this step.",
        "Signed up this week": "Clients whose account was created in this week (date_of_account_creation).",
        "Topped up wallet this week": "Clients who topped up their wallet in this week (date_of_wallet_top_up), whenever they signed up.",
        "First transaction this week": "Clients whose first-ever transaction was in this week (date_of_first_transaction), whenever they signed up.",
        "Last transaction this week": "Clients whose most recent transaction was in this week (last_transaction_date): they haven’t transacted since. Active clients always fall in the latest week; in older weeks these are clients who stopped transacting around then.",
        "Week (Sun–Sat)": "The week, Sunday to Saturday, Riyadh time.",
        "Signups": "Clients whose account was created in the dates picked.",
        "Found in HubSpot": "The client’s HubSpot Record ID exists in HubSpot today.",
        "Merged into another contact": "HubSpot merged this record into another contact; the surviving contact holds it now.",
        "Not found in HubSpot": "The HubSpot Record ID in the sheet no longer exists in HubSpot (usually deleted).",
        "No HubSpot ID in the sheet": "The sheet row has no HubSpot Record ID at all.",
        "First-transaction rate": "Signups who made a first transaction ÷ signups.",
        "% of signups": "Clients who reached the step ÷ signups in the dates picked.",
        "Median days after signup": "Half of the clients reached the step faster than this, half slower.",
    },
    "cad": {
        "Cadence": "The activation cadence workflow: KYB, Card Ordered, Funded No transaction or CRN-DOC.",
        "WhatsApp messages sent": "WhatsApp messages the cadence workflows sent in the dates picked.",
        "WhatsApp sent": "WhatsApp messages this cadence (or template) sent in the dates picked.",
        "Sent": "WhatsApp messages of this template sent in the dates picked.",
        "Delivered": "Messages WhatsApp confirmed as delivered (or read).",
        "Read": "Messages WhatsApp confirmed as read.",
        "Contacts reached on WhatsApp": "Distinct contacts who got at least one cadence WhatsApp message.",
        "WhatsApp contacts": "Distinct contacts this cadence reached on WhatsApp.",
        "Contacts": "Distinct contacts this template reached.",
        "WhatsApp reply rate": "Messages the contact answered within 72 hours ÷ messages sent. Automatic away messages don’t count.",
        "WhatsApp replies": "Messages the contact answered within 72 hours (automatic away messages left out).",
        "Replies": "Messages the contact answered within 72 hours (automatic away messages left out).",
        "Reply rate": "Messages answered within 72 hours ÷ messages sent.",
        "Template": "The WhatsApp template, recognised from the message text (or as labelled in the admin panel).",
        "Message starts with": "The beginning of one message of this template, to recognise it.",
        "Sequences": "How many sequences are linked to the cadence.",
        "Sequence emails sent": "Sent emails from the sequences linked to the cadences.",
        "Email enrollments": "Contacts enrolled in those sequences (one per sequence and recipient).",
        "Emails sent": "Sent emails from this cadence’s sequences.",
        "Email open rate": "Enrollments that opened ÷ enrollments, for this cadence’s sequences.",
        "Email reply rate": "Enrollments that replied ÷ enrollments.",
        "Email bounce rate": "Enrollments with a bounced email ÷ enrollments.",
    },
    "adm": {
        "Users": "HubSpot users (seats) in the account. Clicking lists them.",
        "Super admins": "Users with full access, including users, billing and settings.",
        "Failed logins": "Failed HubSpot login attempts in the last 7 days.",
        "API calls today": "The private apps’ API calls today as a share of the daily limit.",
        "Security events": "HubSpot security activity in the last 90 days: exports, password changes, users added or removed, permission changes, integrations.",
        "Check": "A rule that flags users needing attention.",
        "Why it matters": "What the check can point to.",
        "Permission set": "A HubSpot permission set (role) assigned to users.",
        "Team": "A HubSpot team.",
        "Primary members": "Users whose main team this is.",
        "Secondary members": "Users in this team as an additional team.",
        "Time": "When it happened, Riyadh time.",
        "Who": "The user who did it.",
        "What": "The kind of change recorded in HubSpot’s audit log.",
        "Custom properties": "Properties your team created on contacts, companies, deals and tickets (HubSpot’s own left out).",
        "Created or changed (30 days)": "Custom properties created or edited in the last 30 days.",
        "Lists": "HubSpot lists, and how many weren’t changed in 180 days.",
        "Property": "The property’s label.",
        "Object": "What the property or list is on: contacts, companies, deals or tickets.",
        "Sensitivity": "The property’s data sensitivity setting in HubSpot.",
        "Created": "When it was created.",
        "Created by": "Who created it.",
        "Last changed": "When it was last edited.",
        "Changed by": "Who last edited it.",
        "List": "The list’s name.",
        "Type": "Active (updates itself), Static (manual) or Snapshot (filled once).",
        "Size": "Records in the list now.",
        "Last updated": "When the list was last changed.",
        "Updated by": "Who last changed it.",
    },
    "csm": {
        "Accounts": "CSM records owned by the CSM team, created (and, if picked, assigned) in the dates above.",
        "Onboarding": "Accounts in the stages KYB Approved, First Card Ordered or Wallet Funded.",
        "Active/Healthy": "Accounts currently in the CSM stage Active/Healthy.",
        "Churn risk": "Accounts in Churn Risk (3+ Days) or Churn Risk (14+ Days).",
        "Churned or lost": "Accounts in Churned (30+ Days) or Customer Lost.",
        "Monthly TPV": "Sum of the accounts’ Monthly TPV field, SAR.",
        "Transacting": "Accounts with Client status Active that have a First or Last Transaction date.",
        "Activation rate": "Transacting ÷ accounts whose KYB Status (Client status) is Active.",
        "CSM": "The account owner.",
        "Churn reason": "The account’s Churn Reason field.",
        "KA by CR capital": "Accounts whose Capital (SAR), the commercial-registration capital from KYC, is 15,000,000 SAR or more. Accounts with no capital recorded aren’t counted.",
        "SMB by CR capital": "Accounts whose Capital (SAR) is under 15,000,000 SAR. Accounts with no capital recorded aren’t counted.",
    },
}


def _add_help(dash, out):
    """Puts each tile’s and column’s definition next to it, for the hover tooltips."""
    base = {**STAGE_HELP, **TIER_HELP, **HELP.get(dash, {})}
    for sec in out["sections"]:
        for b in sec["blocks"]:
            words = {**base, **(b.get("help_cols") or {})}  # a table can explain a heading its own way
            if b["type"] == "tiles":
                for t in b["tiles"]:
                    t.setdefault("help", words.get(t["label"]))
            elif b["type"] == "table":
                b["help"] = {c[0]: words.get(c[1]) for c in b["columns"] if words.get(c[1])}


def compute(dash, raw, args, cfg):
    today = datetime.now(ZoneInfo(cfg["timezone"])).date()
    out = COMPUTE[dash](raw, args, today, cfg)
    _add_help(dash, out)
    out["summary"] = [{"kind": k, "text": v} for k, v in out["summary"]]
    out["title"] = DASHBOARDS[dash]["title"]
    out["amounts"] = cfg["include_amounts"]
    return out
