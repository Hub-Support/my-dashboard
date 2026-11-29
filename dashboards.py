"""Turns cached records into what each dashboard shows. All filtering and counting happens here, on the server,
so the browser only ever receives totals for the dashboard it is allowed to open.
"""
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

DASHBOARDS = {
    "sdr": {"title": "SDR", "blurb": "Leads per SDR from contacts and companies: status, response time and client tier."},
    "bdm": {"title": "BDM", "blurb": "Deals per BDM: stages, pipelines, lead source, contact owner and client tier."},
    "csm": {"title": "CSM", "blurb": "CSM accounts by owner, stage, client tier and churn reason, with KYB-to-transaction activation and Monthly TPV."},
}

PRESETS = [("today", "today"), ("yesterday", "yesterday"), ("this_week", "this week"), ("last_week", "last week"),
           ("this_month", "this month"), ("last_month", "last month")]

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
    }.get(preset)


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


def _match(value, picked):
    if not picked:
        return True
    return (value is None and picked == "__none__") or value == picked


def _date_filters(args, prefix_label, default_create):
    c_opts = [_opt(k, f"Created {v}") for k, v in PRESETS] + [_opt("any", "Created any time")]
    a_opts = [_opt("any", "Assigned any time")] + [_opt(k, f"Assigned {v}") for k, v in PRESETS]
    cpre = args.get("cpre") if args.get("cpre") in {o[0] for o in c_opts} else default_create
    apre = args.get("apre") if args.get("apre") in {o[0] for o in a_opts} else "any"
    return cpre, apre, [
        {"key": "cpre", "label": "Create date", "options": c_opts, "value": cpre},
        {"key": "apre", "label": "Owner assign date", "options": a_opts, "value": apre},
    ]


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
    crng = date_range(cpre, today, cfg["week_starts_on"]) if cpre != "any" else None
    arng = date_range(apre, today, cfg["week_starts_on"]) if apre != "any" else None
    base = [{**r, "id": k, "group": sdr_group(r["status"])} for k, r in raw["sdr"].items() if in_range(r["created"], crng) and in_range(r["assigned"], arng)]

    owners = Counter(r["owner"] for r in base)
    owner_opts = [_opt("", "All SDRs")] + sorted((_opt(o or "__none__", _owner_name(meta, o)) for o in owners), key=lambda x: x[1])
    src_opts = _choices(Counter(r["source"] for r in base), "All lead sources", "No source")
    owner, src = args.get("owner", ""), args.get("source", "")
    filters += [{"key": "owner", "label": "Contact owner", "options": owner_opts, "value": owner},
                {"key": "source", "label": "Lead source", "options": src_opts, "value": src}]
    rows = [r for r in base if _match(r["owner"], owner) and _match(r["source"], src)]
    return rows, filters, cpre, apre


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
    crng = date_range(cpre, today, cfg["week_starts_on"]) if cpre != "any" else None
    arng = date_range(apre, today, cfg["week_starts_on"]) if apre != "any" else None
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
        val = args.get(key, "")
        filters.append({"key": key, "label": label, "options": opts, "value": val})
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
    crng = date_range(cpre, today, cfg["week_starts_on"]) if cpre != "any" else None
    arng = date_range(apre, today, cfg["week_starts_on"]) if apre != "any" else None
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
        val = args.get(key, "")
        filters.append({"key": key, "label": label, "options": opts, "value": val})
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


# ---------------------------------------------------------------- shared
def _label(preset, verb):
    return dict(PRESETS).get(preset, "at any time")


def _bars(counter):
    return [{"label": k, "value": v} for k, v in counter.most_common()]


COMPUTE = {"sdr": compute_sdr, "bdm": compute_bdm, "csm": compute_csm}
FILTER = {"sdr": filter_sdr, "bdm": filter_bdm, "csm": filter_csm}
DRILL_FIELDS = {
    "sdr": {"owner", "group", "tier", "source", "status"},
    "bdm": {"owner", "outcome", "tier", "source", "stage_id", "contact_owner", "pipeline"},
    "csm": {"owner", "group", "tier", "stage", "churn", "activated", "active_client", "cap_tier"},
}
PAGE = 50


def drill(dash, raw, args, spec, page, cfg):
    """The records behind one number: same filters as the dashboard, plus the clicked number's spec."""
    today = datetime.now(ZoneInfo(cfg["timezone"])).date()
    rows, *_ = FILTER[dash](raw, args, today, cfg)
    spec = {k: v for k, v in spec.items() if k in DRILL_FIELDS[dash]}
    rows = [r for r in rows if all(_match(r.get(k), v) for k, v in spec.items())]
    rows.sort(key=lambda r: (r.get("created") or "", r["id"]), reverse=True)
    meta = raw["meta"]
    stages = meta.get("stages", {})
    start = max(0, page) * PAGE
    out = []
    for r in rows[start:start + PAGE]:
        item = {"id": r["id"], "created": r.get("created"), "owner": _owner_name(meta, r.get("owner"))}
        if dash == "sdr":
            item.update(status=r["status"] or "No status", source=r["source"] or "No source", tier=r["tier"] or "No tier")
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
    words = {**STAGE_HELP, **TIER_HELP, **HELP.get(dash, {})}
    for sec in out["sections"]:
        for b in sec["blocks"]:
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
