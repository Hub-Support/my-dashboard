"""Turns cached records into what each dashboard shows. All filtering and counting happens here, on the server,
so the browser only ever receives totals for the dashboard it is allowed to open.
"""
import json
import logging
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

DASHBOARDS = {
    "sdr": {"title": "SDR", "blurb": "Leads per SDR from contacts and companies: status, response time and client tier."},
    "bdm": {"title": "BDM", "blurb": "Deals per BDM: stages, pipelines, lead source, contact owner and client tier."},
    "mkt": {"title": "Marketing", "blurb": "Inbound and outbound marketing: leads, demos, deals and won by lead source."},
    "ai": {"title": "AI calling", "blurb": "Leads from SAWT (AI calling): how many came in, how many SAWT called and reached, callbacks, SDR follow-up, demos and deals."},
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


# The SDR overview’s stages (each lead is in exactly one, checked top to bottom in SDR_STAGE_ORDER)
SDR_STAGES = [("untouched", "Untouched", "warn"), ("progress", "In progress", "slate"), ("demo", "Demo booked", "ok"),
              ("followup", "Follow up", "slate"), ("lost", "Disqualified", "silver")]
SDR_DQ = {"nql", "not interested", "demo lost", "lost", "incomplete contact details", "third call done", "no answer", "unresponsive",
          "exhausted", "close lost", "wrong number", "anb rejected"}
SDR_FOLLOW_STAGES = ("demo scheduled", "no show")
_SDR_CTX = {}


def sdr_context(raw):
    """Per lead: SDR-team activity types, first meeting day, and its deals (created day, stage label). Built once per pull."""
    key = (id(raw), raw.get("synced_at"))
    if _SDR_CTX.get("key") == key:
        return _SDR_CTX["ctx"]
    meta = raw.get("meta") or {}
    leads = raw.get("sdr") or {}
    acts = defaultdict(set)
    times = defaultdict(list)  # exact times of SDR activity per lead, for the response time
    for v in (raw.get("sdr_acts") or {}).values():
        if len(v) > 4 and v[4]:
            for cid in v[3]:
                if cid in leads:
                    times[cid].append(v[4])
        for cid in v[3]:
            if cid in leads:
                acts[cid].add(v[0])
    users = meta.get("owner_users") or {}
    sdr_owners = {o for r in leads.values() for o in [r.get("owner")] if o}  # owners of SDR leads: the SDR team
    for t in (raw.get("wa_threads") or {}).values():  # WhatsApp sent by a person in the inbox
        cid = t.get("contact")
        if cid in leads and any(users.get(str(a[1])) in sdr_owners for a in t.get("agent") or []):
            acts[cid].add("w")
            times[cid].extend(a[0] for a in t.get("agent") or [] if users.get(str(a[1])) in sdr_owners and a[0])
    meet = {}  # first SDR demo meeting (same names as the Meetings report) per lead
    for m in (raw.get("meetings") or {}).values():
        if _meeting_link(meta, m)[0] != "sdr":
            continue
        for cid in m[3] or []:
            if cid in leads and m[0]:
                acts[cid].add("m")  # a demo meeting is SDR activity too
                if len(m) > 9 and m[9]:
                    times[cid].append(m[9])
                if cid not in meet or m[0] < meet[cid]:
                    meet[cid] = m[0]
    stages = meta.get("stages") or {}
    deals = defaultdict(list)
    for did, cids in (raw.get("deal_contacts") or {}).items():
        d = (raw.get("bdm") or {}).get(did)
        if not d:
            continue
        lbl = (stages.get(d.get("stage_id") or "", {}).get("label") or "").strip()
        for cid in cids:
            if cid in leads:
                deals[cid].append((d.get("created"), lbl))
    ctx = {"acts": acts, "meet": meet, "deals": deals, "times": times}
    _SDR_CTX.update(key=key, ctx=ctx)
    return ctx


def sdr_stage(cid, status, ctx):
    """Disqualified (Lead Status) → Follow up (status Follow Up, or a deal in Demo Scheduled / No Show) → Demo booked
    (an SDR demo meeting booked on or before the day the lead’s first deal was created, or with no deal yet — the Meetings
    report’s rule) → In progress (a call, one-to-one email, note, WhatsApp, SMS or meeting by the SDR team) → Untouched (none)."""
    t = (status or "").strip().lower()
    if t in SDR_DQ:
        return "lost"
    deals = ctx["deals"].get(cid) or []
    if t == "follow up" or any(lbl.lower().startswith(SDR_FOLLOW_STAGES) for _, lbl in deals):
        return "followup"
    m = ctx["meet"].get(cid)
    if m:
        first_deal = min((d for d, _ in deals if d), default=None)
        if first_deal is None or m <= first_deal:
            return "demo"
    if ctx["acts"].get(cid):
        return "progress"
    return "untouched"


def _first_response(r, times):
    """Lead assigned → the SDR team’s first call, email, note, WhatsApp, SMS or demo meeting, in ms (None if there’s none yet)."""
    start = r.get("assigned_ms")
    if not start or not times:
        return None
    after = [t for t in times if t >= start]
    return (min(after) - start) if after else None


def filter_sdr(raw, args, today, cfg):
    meta = raw["meta"]
    cpre, apre, filters = _date_filters(args, "", "this_month")
    crng = period(args, "cpre", cpre, today, cfg)
    arng = period(args, "apre", apre, today, cfg)
    ctx = sdr_context(raw)
    base = [{**r, "id": k, "group": sdr_stage(k, r["status"], ctx), "acts": sorted(ctx["acts"].get(k, ())), "resp_ms": _first_response(r, ctx["times"].get(k))}
            for k, r in raw["sdr"].items() if in_range(r["created"], crng) and in_range(r["assigned"], arng)]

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


MEET_HOW = {"MEETINGS_PUBLIC": "Meeting link", "CRM_UI": "Logged in HubSpot", "BIDIRECTIONAL_API": "Calendar sync", "CALENDAR": "Calendar sync"}
MEET_OUT = [("COMPLETED", "Completed", "ok"), ("NO_SHOW", "No show", "bad"), ("CANCELED", "Canceled", "silver"),
            ("RESCHEDULED", "Rescheduled", "slate"), ("SCHEDULED", "Scheduled", "muted")]


BD_STEPS = [("booked", "Demo booked", "slate"), ("noshow", "No show", "bad"), ("delivered", "Demo delivered", "ok"),
            ("further", "Further along", "teal"), ("lost", "Lost", "silver"), ("won", "Demo won", "deep"), ("dlost", "Demo lost", "rose"),
            ("none", "No deal", "warn")]


BD_SHOW = [x for x in BD_STEPS if x[0] not in ("further", "lost")]  # the stages the reports show


def _bd_step(stages, sid):
    """Where the meeting’s deal is now: one of the first three BD stages, further along, or lost."""
    st = stages.get(sid or "", {})
    lbl = (st.get("label") or "").strip().lower()
    if lbl.startswith("demo scheduled"):
        return "booked"
    if lbl.startswith("no show"):
        return "noshow"
    if lbl.startswith("demo delivered"):
        return "delivered"
    if lbl.startswith("demo won"):
        return "won"
    if lbl.startswith("demo lost"):
        return "dlost"
    if "lost" in lbl or "rejected" in lbl or "suspended" in lbl:
        return "lost"
    return "further"


AI_DEMO_SLUGS = {"partnership-kickoff-ai-powered-product-demo"}  # not an SDR demo
# The SDR team’s demo meetings, by meeting name (any way they were booked, any link, active or deleted)
SDR_DEMO_NAMES = {"partnership kickoff & product demo: darbpay", "demo: partnership kickoff - smb", "demo: partnership kickoff - ka",
                  "meeting - exploring darb: control your costs with darb", "darb expense management meeting",
                  "darb smart solutions for business expense management"}
CSM_MEETING_NAMES = {"darb: meet your client success manager"}


# Each BD’s own demo link (meetings.hubspot.com/<user>/<link>). A meeting booked through one counts as an SDR demo: the SDR books it for the client.
BD_DEMO_LINKS = {"wejdan-alrumi/demo-partnership-kickoff": "Wejdan Alrumi", "rayan-alhasan/demo-partnership-kickoff": "Rayan Alhasan",
                 "shahad-alanzi/demo-partnership-kickoff": "Shahad Alanzi", "mohammed-abuzahra/demo-partnership-kickoff": "Mohammed Abuzahra",
                 "abdulaziz-alrebaish/demo-partnership-kickoff": "Abdulaziz Alrebaish", "abdulaziz-alsherebi/demo-partnership-kickoff": "Abdulaziz Alsherebi",
                 "fahad-abduljawad/demo-partnership-kickoff": "Fahad Abduljawad", "fahad-aljurf/demo-partnership-kickoff": "Fahad AlJurf",
                 "altaleb-y/demo-partnership-kickoff": "Yaqoub Al Talib", "ghazy/demo-partnership-kickoff": "Ahmed Ghazy",
                 "rowaid/demo-partnership-kickoff": "Rowaid Sindi"}
BD_DEMO_SLUG = "demo-partnership-kickoff"


def _bd_demo_link(meta, m):
    """The BD whose demo link the meeting was booked through, or None. HubSpot may give the link’s slug with or without the user part."""
    lid = m[7] if len(m) > 7 else None
    l = (meta.get("meeting_links") or {}).get(lid or "") if lid else None
    if not l:
        return None
    slug = (l.get("slug") or "").strip("/").lower()
    if slug in BD_DEMO_LINKS:
        return BD_DEMO_LINKS[slug]
    if slug.rsplit("/", 1)[-1] == BD_DEMO_SLUG:
        owner = m[5] if len(m) > 5 else None
        return _owner_name(meta, owner) if owner else "Unknown BD"
    return None


_TEAMS = {}  # the configured team ids, remembered from the last compute (meta["team_ids"] is preferred)


def _bd_owner_ids(meta):
    team = str((meta.get("team_ids") or _TEAMS).get("bdm") or "")
    return {o for o, ts in (meta.get("owner_teams") or {}).items() if team and team in [str(t) for t in ts]}


def _meeting_name(m):
    return " ".join(((m[8] if len(m) > 8 else None) or "").replace("&amp;", "&").split()).lower()


def _meeting_link(meta, m):
    """("sdr", label) for one of the SDR team’s demo meetings (by name), ("ai", label) for the AI-powered demo link,
    ("link", label) for any other meeting link, ("", "") for anything else."""
    name = _meeting_name(m)
    lid = m[7] if len(m) > 7 else None
    l = (meta.get("meeting_links") or {}).get(lid or "")
    title = ((m[8] if len(m) > 8 else None) or "").replace("&amp;", "&")
    label = (l and (l["name"] or l["slug"])) or title or (f"Link {lid}" if lid else "")
    if (l and l["slug"] in AI_DEMO_SLUGS) or "ai-powered" in name:
        return "ai", label
    bd = _bd_demo_link(meta, m)
    if bd:  # booked through a BD’s demo link: an SDR demo everywhere (overview, team, incentive)
        return "sdr", f"{bd} demo link"
    if name in SDR_DEMO_NAMES:
        return "sdr", title
    if name in CSM_MEETING_NAMES:
        return "link", label
    # Booked online through a BD’s own meeting link (they’re all on the “Book a Meeting” website page): an SDR demo
    if (m[4] if len(m) > 4 else None) == "MEETINGS_PUBLIC" and (m[5] if len(m) > 5 else None) in _bd_owner_ids(meta):
        return "sdr", (l and (l["name"] or l["slug"])) or f"{_owner_name(meta, m[5])}’s meeting link"
    if (m[4] if len(m) > 4 else None) == "MEETINGS_PUBLIC":
        return "link", label + ("" if l or not lid else " (deleted or inactive link)")
    return "", ""


def _demo_credit(m, sdrs, leads, deal_sdr=None):
    """Which SDR gets the meeting (BDs host every demo, so the SDR is never on the meeting itself): the SDR who logged it,
    else the SDR who owns the contact, else the SDR in the Contact owner field of the deal created with the meeting,
    else the SDR who owns the meeting."""
    owner, creator = (m[5] if len(m) > 5 else None), (m[6] if len(m) > 6 else None)
    if creator in sdrs:
        return creator
    for c in m[3] or []:
        o = (leads.get(c) or {}).get("owner")
        if o in sdrs:
            return o
    for c in m[3] or []:  # the contact moved to a BD: use the deal’s Contact owner (the SDR)
        for day, co in (deal_sdr or {}).get(c, []):
            if day >= m[0] and co in sdrs:
                return co
    return owner if owner in sdrs else None


def _deal_sdr(raw):
    """{contact id: [(deal created day, deal’s Contact owner id)]}."""
    out = defaultdict(list)
    for did, cids in (raw.get("deal_contacts") or {}).items():
        d = (raw.get("bdm") or {}).get(did)
        if d and d.get("created") and d.get("co_id"):
            for c in cids:
                out[c].append((d["created"], d["co_id"]))
    return out


def _booker_name(meta, b):
    return "No SDR (contact not owned by an SDR)" if b == "__rr__" else _owner_name(meta, b)


def _sdr_owner_ids(meta, cfg):
    team = str((cfg.get("teams") or {}).get("sdr") or "")
    return {o for o, ts in (meta.get("owner_teams") or {}).items() if team and team in [str(t) for t in ts]}


def sdr_meetings(raw, args, today, cfg):
    """Every meeting with a contact, booked in the picked range: who booked it, how, its outcome, and whether it came before the deal.
    Booked by an SDR: the meeting’s owner (for a meeting link, the link’s owner) or the person who logged it is in the SDR team."""
    meta = raw["meta"]
    sdrs = _sdr_owner_ids(meta, cfg) | {r.get("owner") for r in (raw.get("sdr") or {}).values() if r.get("owner")}
    opts = date_options("Booked")
    mpre = args.get("mpre") if args.get("mpre") in {o[0] for o in opts} else "this_month"
    rng = period(args, "mpre", mpre, today, cfg)
    stages = meta.get("stages") or {}
    deals = defaultdict(list)
    for did, cids in (raw.get("deal_contacts") or {}).items():
        d = (raw.get("bdm") or {}).get(did)
        if d and d.get("created"):
            for c in cids:
                deals[c].append((d["created"], did, d.get("stage_id")))
    base = []
    dsdr = _deal_sdr(raw)
    for mid, m in (raw.get("meetings") or {}).items():
        if not m[3] or not in_range(m[0], rng):
            continue
        owner = m[5] if len(m) > 5 else None
        creator = m[6] if len(m) > 6 else None
        booker = _demo_credit(m, sdrs, raw.get("sdr") or {}, dsdr) or (owner or creator)
        dd = sorted(x for c in m[3] for x in deals.get(c, []))
        first = dd[0][0] if dd else None
        mine = next((x for x in dd if x[0] >= m[0]), None)  # the deal created with (or after) the meeting
        dstage = _bd_step(stages, mine[2]) if mine else "none"
        how = MEET_HOW.get(m[4] or "", (m[4] or "Unknown").replace("_", " ").capitalize())
        kind, link_label = _meeting_link(meta, m)
        bdl = _bd_demo_link(meta, m)
        if bdl:  # booked through a BD’s demo link: an SDR demo (credited to the SDR, as above)
            kind = "sdr"
        is_sdr = booker in sdrs
        # The SDR team’s demo meetings are picked by name; they count as SDR demos once a deal was created with them
        is_sdr = kind == "sdr"
        if is_sdr and booker not in sdrs:
            booker = "__rr__"
        base.append({"id": m[3][0], "mid": mid, "day": m[0], "start": m[1], "outcome": m[2] or "SCHEDULED", "how": how, "owner": owner,
                     "booker": booker, "sdr": is_sdr, "before": first is None or m[0] <= first, "has_deal": first is not None,
                     "link": link_label, "kind": kind, "bdl": bdl,
                     "led": mine is not None, "first_deal": first, "dstage": dstage,
                     "dstage_label": (stages.get(mine[2] or "", {}).get("label") or "No stage") if mine else "No deal"})
    by_opts = [_opt("", "Everyone"), _opt("sdr", "SDR team"), _opt("other", "Not SDR team")] + \
              sorted((_opt(o or "__none__", _booker_name(meta, o)) for o in {r["booker"] for r in base}), key=lambda x: x[1])
    how_opts = _choices(Counter(r["how"] for r in base), "Every way of booking")
    by, how = picked(args, "mby"), picked(args, "mhow")
    filters = [date_filter("mpre", "Meeting booked", opts, mpre, args, tabs=["meetings"]),
               {"key": "mby", "label": "Booked by", "options": by_opts, "value": by, "multi": True, "tabs": ["meetings"]},
               {"key": "mhow", "label": "How booked", "options": how_opts, "value": how, "multi": True, "tabs": ["meetings"]}]

    def by_ok(r):
        if not by:
            return True
        return any((b == "sdr" and r["sdr"]) or (b == "other" and not r["sdr"]) or _match(r["booker"], b) for b in by)
    rows = [r for r in base if by_ok(r) and _match(r["how"], how)]
    return rows, filters, mpre


def _meet_stats(rs):
    out = Counter(r["outcome"] for r in rs)
    shown = out["COMPLETED"] + out["NO_SHOW"]
    led = sum(r["led"] for r in rs)
    return {"n": len(rs), "before": sum(r["before"] for r in rs), "after": sum(not r["before"] for r in rs),
            "manual": sum(r["how"] != "Meeting link" for r in rs), "link": sum(r["how"] == "Meeting link" for r in rs),
            "done": out["COMPLETED"], "noshow": out["NO_SHOW"], "cancel": out["CANCELED"], "sched": out["SCHEDULED"] + out["RESCHEDULED"],
            "show": round(100 * out["COMPLETED"] / shown, 1) if shown else None, "led": led, "conv": round(100 * led / len(rs), 1) if rs else None,
            **{"s_" + k: sum(r["dstage"] == k for r in rs) for k, _, _ in BD_STEPS}}


def _sdr_meetings_section(raw, args, today, cfg):
    meta = raw["meta"]
    rows, filters, mpre = sdr_meetings(raw, args, today, cfg)
    sdr_rows = [r for r in rows if r["sdr"]]
    link_rows = [r for r in rows if r["how"] == "Meeting link"]
    st, sst = _meet_stats(rows), _meet_stats(sdr_rows)
    M = lambda **kw: D(mtg="1", **kw)

    def per(rs, key, drill_key):
        g = defaultdict(list)
        for r in rs:
            g[r[key]].append(r)
        out = []
        for o, xs in g.items():
            x = _meet_stats(xs)
            out.append({"label": o if key == "link" else _booker_name(meta, o), **x, "drill": M(**{drill_key: o or "__none__"})})
        out.sort(key=lambda x: -x["n"])
        if out:
            t = _meet_stats(rs)
            out.append({"label": "Total", "_total": True, **t})
        return out

    steps = [["s_" + k, l, "n", {"ds": k}] for k, l, _ in BD_SHOW]
    cols_sdr = [["label", "SDR"], ["n", "Booked", "n", {}], ["before", "Before a deal", "n", {"bd": "1"}], ["link", "Via meeting link", "n", {"lnk": "1"}],
                ["led", "Deal created", "n", {"led": "1"}], ["conv", "Deal rate", "pct"], ["show", "Show rate", "pct"]]
    cols_link = [["label", "Meeting link"], ["n", "Bookings", "n", {}], ["before", "Before a deal", "n", {"bd": "1"}],
                 ["led", "Deal created", "n", {"led": "1"}], ["conv", "Deal rate", "pct"], ["show", "Show rate", "pct"]]
    helps = {"Booked": "Meetings booked in the picked range.", "Before a deal": "Booked on or before the day the contact’s first deal was created, or the contact has no deal yet.",
             "Logged / calendar": "Logged in HubSpot or synced from a calendar.", "Via meeting link": "Booked by the contact through a HubSpot meeting link.",
             "Show rate": "From the meeting outcome: Completed ÷ (Completed + No show), for meetings with that outcome set.",
             "Deal created": "A deal was created for the contact on or after the day the meeting was booked. HubSpot creates one when a meeting is logged, so this should be close to every meeting.",
             "Deal rate": "Deal created ÷ booked. Below 100% means some meetings have no deal yet: worth checking.",
             "Demo booked": "The meeting’s deal is now in Demo Scheduled.", "Demo delivered": "The meeting’s deal is now in Demo Delivered.",
             "Further along": "The meeting’s deal has moved past Demo Delivered (Negotiation, Long-Term Nurture, Account Created, KYB, Card Order, Active…), other than Demo Won.",
             "Lost": "The meeting’s deal is in Close lost, a rejected or a suspended stage (Demo Lost is its own column).",
             "Demo won": "The meeting’s deal is now in Demo Won.", "Demo lost": "The meeting’s deal is now in Demo Lost.", "No deal": "No deal was created for the contact on or after the booking day.",
             "Bookings": "Meetings booked through this link.", "Still scheduled": "No outcome yet, or rescheduled."}

    # week by week, Sunday–Saturday, over the picked range (last 26 weeks at most)
    weeks = sorted({_week_start(date.fromisoformat(r["day"]), cfg) for r in rows})[-26:]
    wk = {w: [0, 0, 0] for w in weeks}
    for r in rows:
        w = _week_start(date.fromisoformat(r["day"]), cfg)
        if w in wk:
            wk[w][0] += r["sdr"]
            wk[w][1] += r["sdr"] and r["before"]
            wk[w][2] += r["how"] == "Meeting link"
    blocks = [
        {"type": "tiles", "title": "Meetings booked", "tiles": [
            {"label": "SDR demos", "value": sst["before"], "tone": "hero", "drill": M(by="sdr", bd="1"),
             "note": f"of {sst['n']:,} SDR demo meetings booked",
             "help": "SDR demo meetings (Partnership Kickoff & Product Demo: Darbpay; Demo: Partnership Kickoff - SMB / KA; Meeting - Exploring Darb: Control your costs with Darb; Darb Expense Management Meeting; Darb Smart Solutions for Business Expense Management; or anything booked online through a BD’s own meeting link, as on the Book a Meeting page) booked on or before the day the contact’s first deal was created, or with no deal yet. A meeting booked after the deal already existed isn’t an SDR demo."},
            {"label": "SDR demo meetings booked", "value": sst["n"], "drill": M(by="sdr"), "note": f"{sst['link']:,} through a meeting link",
             "help": "Every meeting with one of the SDR demo names, however it was booked (meeting link, calendar or logged), whether or not a deal was created yet."},
            {"label": "SDR show rate", "value": sst["show"], "fmt": "pct", "note": f"{sst['done']:,} completed, {sst['noshow']:,} no show",
             "help": "Completed ÷ (Completed + No show) for SDR demo meetings."},
            {"label": "SDR deal rate", "value": sst["conv"], "fmt": "pct", "tone": "ok" if sst["conv"] == 100 else "warn" if sst["conv"] is not None else None,
             "drill": M(by="sdr", ds="none"), "note": f"{sst['s_none']:,} SDR demo meetings with no deal" if sst["n"] else "No meetings",
             "help": "SDR demo meetings with a deal created on or after the booking day ÷ SDR demo meetings booked. HubSpot creates a deal when a meeting is logged, so it should be 100%; click to see the meetings without a deal (they don’t count as SDR demos)."},
            {"label": "Via meeting link", "value": len(link_rows), "drill": M(lnk="1"), "note": "Everyone’s links", "help": "Meetings the contact booked through a HubSpot meeting link."},
            {"label": "All meetings", "value": st["n"], "drill": M(), "note": f"{st['n'] - sst['n']:,} other meetings"}]},
        *_sdr_company_blocks(raw, args, today, cfg, mpre),
        *_sdr_effort_blocks(raw, args, today, cfg),
        {"type": "lines", "title": "SDR demos, week by week", "labels": [w.strftime("%d %b") for w in weeks],
         "series": [{"name": "SDR demo meetings booked", "tone": "slate", "values": [wk[w][0] for w in weeks]},
                    {"name": "SDR demos (before a deal)", "tone": "ok", "values": [wk[w][1] for w in weeks]},
                    {"name": "Via any meeting link", "tone": "warn", "values": [wk[w][2] for w in weeks]}],
         "help": "Weeks run Sunday to Saturday; each point is the week’s first day."},
        {"type": "table", "title": "SDR demo booking performance", "columns": cols_sdr, "rows": per(sdr_rows, "booker", "booker"), "help_cols": helps},
        {"type": "table", "title": "Meeting link performance", "columns": cols_link, "rows": per(link_rows, "link", "lk"), "help_cols": helps,
         "help": "Every meeting booked through a HubSpot meeting link, one row per link. Meetings with an SDR demo name count as SDR demos when a deal was created with them; the AI-powered demo link never does."},
        {"type": "bars", "title": "How meetings were booked", "rows": [{"label": k, "value": v, "drill": M(how=k)} for k, v in Counter(r["how"] for r in rows).most_common()]},
        {"type": "bars", "title": "Meeting outcomes", "rows": [{"label": l, "value": n, "tone": t, "drill": M(out=k)}
                                                               for k, l, t in MEET_OUT for n in [sum(r["outcome"] == k for r in rows)] if n]},
    ]
    if not any(len(m) > 8 for m in (raw.get("meetings") or {}).values()) and raw.get("meetings"):
        blocks.insert(0, {"type": "message", "tone": "warn", "text": "Meeting names and who booked them are read on the next pull. Until then nothing counts as an SDR demo."})
    summary = [("n", st["n"]), ("t", " meetings were booked "), ("b", _label(mpre, "booked")), ("t", "; "), ("n", sst["n"]), ("t", " SDR demo meetings, "),
               ("n", sst["before"]), ("t", " of them booked before a deal (SDR demos).")]
    return {"id": "meetings", "title": "Meetings", "blocks": blocks}, filters, summary


def sdr_companies(raw, args, today, cfg):
    """SDR-team companies with Demo delivered / KYB approved in the Meetings tab’s period, as in the HubSpot
    “SDR - Companies Demo delivered / KYB Approved” reports: HubSpot team = SDRs, credited to the company owner;
    Demo delivered = First Demo Delivered in the period, or an associated deal entered Demo Delivered (Partners) in it."""
    opts = date_options("Booked")
    mpre = args.get("mpre") if args.get("mpre") in {o[0] for o in opts} else "this_month"
    rng = period(args, "mpre", mpre, today, cfg)
    by = picked(args, "mby")
    own = {b for b in by if b not in ("sdr", "other")}
    out = []
    link_co = {v["co"]: v["slug"] for v in (raw.get("sdr_links") or {}).values() if v.get("co")}
    for cid, c in (raw.get("sdr_co") or {}).items():
        if own and (c.get("owner") or "__none__") not in own:
            continue
        dd = in_range(c.get("dd"), rng) or in_range(c.get("pdd"), rng)
        kyb = in_range(c.get("kyb"), rng)
        ds, dns = in_range(c.get("ds"), rng), in_range(c.get("dns"), rng)
        if dd or kyb or ds or dns:
            out.append({"id": cid, "name": c.get("name"), "owner": c.get("owner"), "io": c.get("io") or "Unassigned", "dd": dd, "kyb": kyb, "ds": ds, "dns": dns,
                        "dd_day": c.get("dd") or c.get("pdd"), "kyb_day": c.get("kyb"), "ds_day": c.get("ds"), "dns_day": c.get("dns"),
                        # as in the HubSpot KYB report: no First Demo schedule and no First Demo Delivered at all = direct onboarding
                        "demo": bool(c.get("ds") or c.get("dd")), "link": link_co.get(cid)})
    return out


def _skey(name):
    return re.sub(r"\s*\(D-A\)\s*$", "", str(name or "")).strip().lower()


def sdr_effort(raw, args, today, cfg, rng=None):
    """Deals that came from SDR effort, created in the Meetings tab's period:
    after an SDR demo meeting (booked on or before the day the deal was created, on one of the deal's contacts), or
    after an SDR signup link (the contact signed up through the SDR's link on or before the day the deal was created,
    the deal being on that contact or its company). Credited to an SDR by name: the meeting's SDR, else the link's SDR."""
    meta = raw["meta"]
    opts = date_options("Booked")
    mpre = args.get("mpre") if args.get("mpre") in {o[0] for o in opts} else "this_month"
    rng = rng or period(args, "mpre", mpre, today, cfg)
    sdrs = _sdr_owner_ids(meta, cfg) | {r.get("owner") for r in (raw.get("sdr") or {}).values() if r.get("owner")}
    leads, dsdr = raw.get("sdr") or {}, _deal_sdr(raw)
    names = meta.get("signup_links") or {}
    # SDR demo meetings, all time, per contact: [(booked day, SDR name, meeting id)]
    meet_by_c = defaultdict(list)
    booked = []  # SDR demo meetings booked in the period
    for mid, m in (raw.get("meetings") or {}).items():
        if not m[3] or not m[0] or _meeting_link(meta, m)[0] != "sdr":
            continue
        b = _demo_credit(m, sdrs, leads, dsdr)
        nm = _owner_name(meta, b) if b in sdrs else "No SDR"
        for c in m[3]:
            meet_by_c[c].append((m[0], nm, mid))
        if in_range(m[0], rng):
            booked.append({"mid": mid, "c": m[3][0], "day": m[0], "sdr": nm})
    # every deal with its contacts and create day
    deals = {}
    for did, cids in (raw.get("deal_contacts") or {}).items():
        d = (raw.get("bdm") or {}).get(did)
        if d and d.get("created"):
            deals[did] = {"created": d["created"], "contacts": list(cids)}
    link_by_deal = defaultdict(list)  # deal id: [(signup day, link SDR name)]
    for k, v in (raw.get("sdr_links") or {}).items():
        for did, day in v.get("deals") or []:
            deals.setdefault(did, {"created": day, "contacts": []})
            if v.get("created") and v["created"] <= day:
                link_by_deal[did].append((v["created"], names.get(v["slug"], v["slug"]), k, v.get("kyb"), v.get("co_name")))
    out = []
    for did, d in deals.items():
        if not in_range(d["created"], rng):
            continue
        ms = sorted(x for c in d["contacts"] for x in meet_by_c.get(c, []) if x[0] <= d["created"])
        ls = sorted(link_by_deal.get(did, []))
        if ms or ls:
            out.append({"id": did, "created": d["created"], "meet": ms[0] if ms else None, "link": ls[0] if ls else None,
                        "sdr": ms[0][1] if ms else ls[0][1], "contacts": d["contacts"]})
    return out, booked, mpre


def _sdr_effort_blocks(raw, args, today, cfg):
    deals, booked, mpre = sdr_effort(raw, args, today, cfg)
    E = lambda **kw: D(ef="1", **kw)
    sk = defaultdict(lambda: {"label": None, "booked": 0, "dm": 0, "dl": 0, "both": 0, "all": 0})
    for b in booked:
        r = sk[_skey(b["sdr"])]
        r["label"] = r["label"] or b["sdr"]
        r["booked"] += 1
    for x in deals:
        r = sk[_skey(x["sdr"])]
        r["label"] = r["label"] or x["sdr"]
        r["all"] += 1
        r["dm"] += 1 if x["meet"] else 0
        r["dl"] += 1 if x["link"] else 0
        r["both"] += 1 if x["meet"] and x["link"] else 0
    rows = sorted(({**v, "drill": E(sk=k)} for k, v in sk.items()), key=lambda r: (-r["all"], -r["booked"], r["label"] or ""))
    if rows:
        rows.append({"label": "Total", "_total": True, "booked": len(booked), "dm": sum(1 for x in deals if x["meet"]),
                     "dl": sum(1 for x in deals if x["link"]), "both": sum(1 for x in deals if x["meet"] and x["link"]), "all": len(deals)})
    p = _label(mpre, "")
    return [
        {"type": "tiles", "title": f"Deals from SDR effort ({p})", "tiles": [
            {"label": "SDR demo meetings booked", "value": len(booked), "drill": E(m="booked"),
             "help": "Meetings booked in the period through the SDR team's demo meetings and links (same rule as SDR demos above)."},
            {"label": "Deals from SDR effort", "value": len(deals), "tone": "hero", "drill": E(m="all"),
             "help": "Deals created in the period after an SDR demo meeting or an SDR signup link on the same contact or company."},
            {"label": "After an SDR demo meeting", "value": sum(1 for x in deals if x["meet"]), "tone": "ok", "drill": E(m="dm"),
             "help": "Deals created in the period where one of the deal's contacts had an SDR demo meeting booked on or before the day the deal was created."},
            {"label": "After an SDR signup link", "value": sum(1 for x in deals if x["link"]), "tone": "ok", "drill": E(m="dl"),
             "help": "Deals created in the period on a contact (or its company) that signed up through an SDR's signup link on or before the day the deal was created."}]},
        {"type": "table", "title": "Deals from SDR effort by SDR", "rows": rows,
         "columns": [["label", "SDR"], ["booked", "SDR demo meetings booked", "n", {"m": "booked"}], ["dm", "Deals after a demo meeting", "n", {"m": "dm"}],
                     ["dl", "Deals after a signup link", "n", {"m": "dl"}], ["both", "Both", "n", {"m": "both"}], ["all", "Deals from SDR effort", "n", {"m": "all"}]],
         "help_cols": {"SDR demo meetings booked": "SDR demo meetings booked in the period, credited like the SDR demos above.",
                       "Deals after a demo meeting": "Deals created in the period after an SDR demo meeting on one of their contacts.",
                       "Deals after a signup link": "Deals created in the period on a contact or company that signed up through the SDR's link first.",
                       "Both": "Deals with both an SDR demo meeting and an SDR signup link before them.",
                       "Deals from SDR effort": "Each deal once. A deal with both is credited to the meeting's SDR."},
         "help": "Deals created in the period (the Meeting booked filter above sets it) that came from SDR effort: an SDR demo meeting or an SDR signup link before the deal was created."},
    ]


INC_ACTS = [("c", "Calls"), ("e", "Emails"), ("n", "Notes"), ("w", "WhatsApp"), ("s", "SMS")]


def _inc_data(raw, args, today, cfg):
    """The SDR Incentive tab: deals after an SDR demo meeting, deals after an SDR signup link, and incentive companies."""
    opts = [o for o in date_options("Created") if o[0] != "any"]
    pre = args.get("ipre") if args.get("ipre") in {o[0] for o in opts} else "this_month"
    rng = period(args, "ipre", pre, today, cfg) or date_range("this_month", today, cfg["week_starts_on"])
    leads = raw.get("sdr") or {}
    deals, _, _ = sdr_effort(raw, args, today, cfg, rng)
    A, _ = _sdr_all_acts(raw, cfg)
    by_c = defaultdict(list)
    for a in A:
        if a[0] in dict(INC_ACTS):
            by_c[a[3]].append(a)
    cos = raw.get("sdr_co") or {}
    # the Lead source of the deal's company (from the HubSpot company), through its contacts' company
    src_of = lambda cs: next(((cos.get((leads.get(c) or {}).get("co") or "") or {}).get("src") for c in cs
                              if (cos.get((leads.get(c) or {}).get("co") or "") or {}).get("src")), None) or "No source"
    dm, dl = [], []
    for x in deals:
        if x["meet"]:
            acts = [a for c in x["contacts"] for a in by_c.get(c, []) if a[1] <= x["created"]]
            dm.append({**x, "source": src_of(x["contacts"]), "acts": Counter(a[0] for a in acts)})
        if x["link"]:
            day, name, cid, kyb, co_name = x["link"]
            lco = ((raw.get("sdr_links") or {}).get(cid) or {}).get("co")
            dl.append({**x, "lsdr": name, "signup": day, "kyb": kyb, "co_name": co_name,
                       "source": (cos.get(lco or "") or {}).get("src") or src_of([cid] + x["contacts"])})
    inc = []  # incentive: KYB approved in the period, after a First Demo Delivered
    for cid, c in (raw.get("sdr_co") or {}).items():
        d = c.get("dd") or c.get("pdd")
        if in_range(c.get("kyb"), rng) and d and d <= c["kyb"]:
            inc.append({"id": cid, "name": c.get("name") or f"Company {cid}", "owner": c.get("owner"), "dd": d, "kyb": c["kyb"],
                        "source": c.get("src") or "No source", "io": c.get("io") or "No type"})
    filters = [date_filter("ipre", "Period", opts, pre, args, tabs=["incentive"])]
    return {"pre": pre, "rng": rng, "dm": dm, "dl": dl, "inc": inc, "filters": filters}


INC_CO = {"ds": ("Companies by first demo scheduled", "First demo scheduled", "ds"),
          "dd": ("Companies by first demo delivered", "First demo delivered", "dd"),
          "kn": ("KYB approved with no demo", "KYB approved", "kyb"),
          # incentive reports: the SDR worked the company before its first deal, and
          "sd": ("Demo delivered through an SDR", "First demo delivered", "dd"),   # ... an SDR demo meeting was booked on it by the demo date
          "do": ("Direct onboarding", "KYB approved", "kyb")}                       # ... KYB approved with no demo date at all
_CO_CTX = {}


def _acts_at(c, day):
    """A company's SDR Total Activities at the end of a day, from the field's history (None: not known)."""
    n = c.get("sacts") or 0
    if not n:
        return 0 if "sacts" in c else None
    if not day:
        return n
    if c.get("slast") and c["slast"] <= day:
        return n
    sh = c.get("sh")
    if sh is None:
        return None
    before = [v for dd, v in sh if dd <= day]
    if before:
        return before[-1]
    return 0 if sh and sh[0][1] <= 1 else None  # the history starts after that day: 0 only if it starts at the first activity


def _co_ctx(raw, cfg):
    """Per SDR company: its SDR leads, the first deal's create day, SDR activity on its leads, SDR demo meetings on them, and lead source."""
    key = (id(raw), raw.get("synced_at"))
    if _CO_CTX.get("key") == key:
        return _CO_CTX["ctx"]
    meta = raw["meta"]
    leads = raw.get("sdr") or {}
    cts = defaultdict(list)
    for c, r in leads.items():
        if r.get("co"):
            cts[r["co"]].append(c)
    first_deal, first_stage = {}, {}
    stages = meta.get("stages") or {}
    for did, cids in (raw.get("deal_contacts") or {}).items():
        d = (raw.get("bdm") or {}).get(did)
        if not d or not d.get("created"):
            continue
        for c in cids:
            co = (leads.get(c) or {}).get("co")
            if co and (co not in first_deal or d["created"] < first_deal[co]):
                first_deal[co] = d["created"]
                first_stage[co] = (stages.get(d.get("stage_id") or "", {}).get("label") or "Unknown stage").strip()
    A, _ = _sdr_all_acts(raw, cfg)
    acts = defaultdict(list)
    for a in A:
        acts[a[3]].append(a)
    meets = defaultdict(list)
    for m in (raw.get("meetings") or {}).values():
        if m[3] and m[0] and _meeting_link(meta, m)[0] == "sdr":
            for c in m[3]:
                meets[c].append(m[0])
    ctx = {"cts": cts, "first_deal": first_deal, "first_stage": first_stage, "acts": acts, "meets": meets}
    _CO_CTX.update(key=key, ctx=ctx)
    return ctx


def _inc_co_data(raw, args, today, cfg, g):
    """One company report: filters (SDR = company owner, the report's date), this period and the one before."""
    meta = raw["meta"]
    title, dlabel, field = INC_CO[g]
    cos = raw.get("sdr_co") or {}
    verb = {"ds": "Scheduled", "dd": "Delivered", "kn": "KYB approved", "sd": "Delivered", "do": "KYB approved"}[g]
    opts = [[k, l] for k, l in date_options(verb) if k != "any"]
    pk = f"i{g}pre"
    pre = args.get(pk) if args.get(pk) in {o[0] for o in opts} else "this_month"
    rng = period(args, pk, pre, today, cfg) or date_range("this_month", today, cfg["week_starts_on"])
    prng = _prev_range(pre, rng, today)
    who = picked(args, f"i{g}sdr")
    owners = sorted({c.get("owner") for c in cos.values() if c.get("owner")}, key=lambda o: _owner_name(meta, o))
    filters = [{"key": f"i{g}sdr", "label": "SDR", "options": [_opt("", "All SDRs")] + [_opt(o, _owner_name(meta, o)) for o in owners], "value": who, "multi": True},
               date_filter(pk, dlabel, opts, pre, args)]
    ctx = _co_ctx(raw, cfg)
    leads = raw.get("sdr") or {}

    def pick(r):
        out = []
        for cid, c in cos.items():
            if who and (c.get("owner") or "") not in who:
                continue
            day = (c.get("dd") or c.get("pdd")) if field == "dd" else c.get(field)
            if not in_range(day, r):
                continue
            if g in ("kn", "do") and (c.get("ds") or c.get("dd")):
                continue
            if g in ("sd", "do") and not _acts_at(c, day):  # no SDR activity by the demo / KYB approved date (or not known)
                continue
            cts = ctx["cts"].get(cid, [])
            fd = c.get("fdc")  # the company's First Deal Created Date
            cut = fd or day
            # the company's own SDR Total Activities when its first deal was created (None: not known);
            # in the SDR-worked reports, by the report's date (demo delivered / KYB approved) instead
            pre_n = _acts_at(c, day) if g in ("sd", "do") else c.get("sacts_pre")
            out.append({"id": cid, "name": c.get("name") or f"Company {cid}", "owner": c.get("owner"), "day": day, "io": c.get("io") or "No type",
                        "deal": fd, "pre": pre_n or 0, "pre_known": pre_n is not None, "all_acts": c.get("sacts") or 0, "slast": c.get("slast"),
                        "source": c.get("src") or "No source",  # the company's own Lead source
                        "stage": ((meta.get("stages") or {}).get(c.get("dstage") or "", {}).get("label") or "Unknown stage").strip() if c.get("dstage") else "No deal",
                        "meet_before": any(m <= fd for x in cts for m in ctx["meets"].get(x, [])) if fd else False,
                        "meet_day": min((m for x in cts for m in ctx["meets"].get(x, []) if m <= day), default=None)})
            if g == "sd" and not out[-1]["meet_day"]:  # no SDR demo meeting booked by the demo date
                out.pop()
        return out
    return {"title": title, "dlabel": dlabel, "pre": pre, "rng": rng, "filters": filters, "cur": pick(rng), "prev": pick(prng),
            "plabel": SQ_PREV.get(pre, "the previous period")}


def _inc_co_group(raw, args, today, cfg, g):
    meta = raw["meta"]
    d = _inc_co_data(raw, args, today, cfg, g)
    cur, prev, pl = d["cur"], d["prev"], d["plabel"]
    C = lambda **kw: D(inc="1", r="co", g=g, **kw)

    def tile(label, a, b, drill, tone=None, help_=None):
        note = (f"{'+' if a >= b else ''}{round(100 * (a - b) / b)}% vs {b:,} {pl}") if b else f"{b:,} {pl}"
        t = {"label": label, "value": a, "note": note, "drill": drill}
        if tone:
            t["tone"] = tone
        if help_:
            t["help"] = help_
        return t
    io = lambda xs, k: sum(1 for x in xs if x["io"] == k)
    if not any("sacts" in c for c in (raw.get("sdr_co") or {}).values()):
        return {"type": "group", "id": f"inc{g}", "title": d["title"], "summary": "The companies’ SDR activity fields are read on the next pull (Pull changes now).",
                "filters": d["filters"], "blocks": []}
    by = "by the demo" if g == "sd" else "by KYB approval" if g == "do" else "before the deal"
    tot = lambda xs: sum(x["pre"] for x in xs)
    nowork = lambda xs: sum(1 for x in xs if x["pre_known"] and not x["pre"])
    tiles = [tile("Companies", len(cur), len(prev), C(), "hero", f"SDR-team companies whose {d['dlabel']} date is in the period"
                  + {"kn": ", with no First Demo schedule and no First Demo Delivered.",
                     "sd": ", with SDR activity and an SDR demo meeting (round robin, an SDR or BD demo link) booked by the demo date.",
                     "do": ", with no demo date and with SDR activity on the company by the KYB approved date."}.get(g, ".")),
             tile("Inbound", io(cur, "Inbound"), io(prev, "Inbound"), C(io="Inbound")),
             tile("Outbound", io(cur, "Outbound"), io(prev, "Outbound"), C(io="Outbound")),
             tile(f"SDR activities {by}", tot(cur), tot(prev), C(),
                  help_="The company’s SDR Total Activities (calls, notes, emails and WhatsApp by SDRs) when its first deal was created; all of them if there’s no deal.")]
    for key, lab, dk, name in (("owner", "Top SDR", "own", lambda o: _owner_name(meta, o)), ("source", "Top lead source", "src", lambda v: v)):
        cnt = Counter(x[key] for x in cur if not (key == "source" and x[key] == "No source"))
        if cnt:
            k, n = cnt.most_common(1)[0]
            tiles.insert(1 + (key == "source"), {"label": lab, "value": name(k), "drill": C(**{dk: k or "__none__"}),
                          "note": f"{n:,} companies · {round(100 * n / len(cur))}% of the report",
                          "help": f"The {'SDR (company owner)' if key == 'owner' else 'Lead source'} with the most companies in this report."})
    if g == "kn":
        tiles.append(tile("No SDR meeting before the deal", sum(1 for x in cur if not x["meet_before"]), sum(1 for x in prev if not x["meet_before"]), C(nm="1"),
                          help_="No SDR demo meeting was booked on the company’s leads before its first deal was created."))

    def stats(xs):
        return {"cos": len(xs), "deal": sum(1 for x in xs if x["deal"]), "worked": sum(1 for x in xs if x["pre"]), "none": nowork(xs),
                "all": tot(xs), "avg": round(tot(xs) / len(xs), 1) if xs else None, "ever": sum(x["all_acts"] for x in xs)}

    def rows_by(key, label_of, dk):
        gr = defaultdict(list)
        for x in cur:
            gr[x[key]].append(x)
        rows = [{"label": label_of(k), **stats(xs), "drill": C(**{dk: k or "__none__"})} for k, xs in sorted(gr.items(), key=lambda kv: -len(kv[1]))]
        if rows:
            rows.append({"label": "Total", "_total": True, **stats(cur)})
        return rows
    cols = lambda first: [["label", first], ["cos", "Companies", "n", {}], ["deal", "With a deal", "n", {"hd": "1"}],
                          ["worked", "Worked before the deal", "n", {"wk": "1"}],
                          ["all", f"SDR activities {by}", "n"], ["avg", "Per company"], ["ever", "SDR activities (all time)", "n"]]
    hc = {"With a deal": "Companies with a First Deal Created Date.",
          "Worked before the deal": "SDR Total Activities was above 0 when the first deal was created.",
          f"SDR activities {by}": "The company’s SDR Total Activities (calls, notes, emails and WhatsApp by SDRs) " + ("on the report’s date." if g in ("sd", "do") else "when its first deal was created."),
          "SDR activities (all time)": "The company’s SDR Total Activities now, including activity after the deal."}
    stg = [k for k, _ in Counter(x["stage"] for x in cur if x["stage"] != "No deal").most_common()] + ["No deal"]

    def stage_rows(key, label_of, dk):
        gr = defaultdict(list)
        for x in cur:
            gr[x[key]].append(x)
        rows = []
        for k, xs in sorted(gr.items(), key=lambda kv: -len(kv[1])):
            c = Counter(x["stage"] for x in xs)
            rows.append({"label": label_of(k), "cos": len(xs), **{f"s{i}": c[st] for i, st in enumerate(stg)}, "drill": C(**{dk: k or "__none__"})})
        if rows:
            c = Counter(x["stage"] for x in cur)
            rows.append({"label": "Total", "_total": True, "cos": len(cur), **{f"s{i}": c[st] for i, st in enumerate(stg)}})
        return rows
    scols = lambda first: [["label", first], ["cos", "Companies", "n", {}]] + [[f"s{i}", st, "n", {"stg": st}] for i, st in enumerate(stg)]
    stage_help = "The company’s Deal Stage property (synced from its deal). No deal = the property is empty."
    tables = [{"type": "table", "title": "By SDR, with activity before the deal", "rows": rows_by("owner", lambda o: _owner_name(meta, o), "own"), "columns": cols("SDR (company owner)"),
               "help_cols": hc, "help": "Companies by company owner, with the company’s own SDR activity count before the first deal was created."},
              {"type": "table", "title": "By lead source", "rows": rows_by("source", lambda v: v, "src"), "columns": cols("Lead source"), "help_cols": hc,
               "help": "The same companies by the company’s Lead source."},
              {"type": "table", "title": "SDR vs deal stage", "rows": stage_rows("owner", lambda o: _owner_name(meta, o), "own"), "columns": scols("SDR (company owner)"),
               "help": stage_help},
              {"type": "table", "title": "Lead source vs deal stage", "rows": stage_rows("source", lambda v: v, "src"), "columns": scols("Lead source"),
               "help": stage_help}]
    summ = f"{len(cur):,} companies with {d['dlabel']} {_label(d['pre'], '')}"
    summ += {"kn": "; no First Demo schedule and no First Demo Delivered.",
             "sd": "; each had SDR activity and an SDR demo meeting by the demo date.",
             "do": "; no demo date, and SDR activity on the company by the KYB approved date."}.get(g, ".")
    return {"type": "group", "id": f"inc{g}", "title": d["title"], "summary": summ, "filters": d["filters"], "blocks": [{"type": "tiles", "tiles": tiles}] + tables,
            "fold": "Show more"}


DAY_M = [("deals", "Deals created"), ("booked", "Demo scheduled"), ("noshow", "No show"), ("delivered", "Demo delivered"), ("meet", "Demo meetings booked")]


def _inc_day_data(raw, args, today, cfg):
    """One date, every SDR result on it: deals created, demos scheduled / no show / delivered (companies), SDR demo meetings booked."""
    opts = [[k, l.strip().capitalize()] for k, l in date_options("") if k != "any"]
    pre = args.get("idpre") if args.get("idpre") in {o[0] for o in opts} else "today"
    rng = period(args, "idpre", pre, today, cfg) or date_range("today", today, cfg["week_starts_on"])
    prng = _prev_range(pre, rng, today)
    ev, sdrs = sdr_events(raw, cfg)
    leads = raw.get("sdr") or {}

    def pick(r):
        rows = [(m, day, o, rid) for m, day, o, rid in ev if m in ("booked", "noshow", "delivered", "meet") and o in sdrs and day and rid and in_range(day, r)]
        for did, cids in (raw.get("deal_contacts") or {}).items():  # deals on SDR leads
            dd = (raw.get("bdm") or {}).get(did) or {}
            own = next(((leads.get(c) or {}).get("owner") for c in cids if (leads.get(c) or {}).get("owner") in sdrs), None)
            if own and in_range(dd.get("created"), r):
                rows.append(("deals", dd["created"], own, "dl" + did))
        return rows
    return {"pre": pre, "cur": pick(rng), "prev": pick(prng), "plabel": SQ_PREV.get(pre, "the previous period"),
            "filters": [date_filter("idpre", "Date", opts, pre, args)]}


def _inc_day_group(raw, args, today, cfg):
    d = _inc_day_data(raw, args, today, cfg)
    cur, prev = Counter(e[0] for e in d["cur"]), Counter(e[0] for e in d["prev"])
    tiles = []
    for k, l in DAY_M:
        a, b = cur[k], prev[k]
        note = (f"{'+' if a >= b else ''}{round(100 * (a - b) / b)}% vs {b:,} {d['plabel']}") if b else f"{b:,} {d['plabel']}"
        tiles.append({"label": l, "value": a, "note": note, "drill": D(inc="1", r="day", m=k), "tone": "hero" if k == "deals" else None})
    for t in tiles:
        if t["tone"] is None:
            t.pop("tone")
    help_ = {"deals": "Deals created on the date on a contact owned by an SDR.", "booked": "SDR companies whose First Demo schedule date is the date.",
             "noshow": "SDR companies whose First Demo no show date is the date.", "delivered": "SDR companies whose First Demo Delivered date (or Demo Delivered (Partners)) is the date.",
             "meet": "SDR demo meetings booked on the date (booked on or before the day the deal was created)."}
    for t, (k, _) in zip(tiles, DAY_M):
        t["help"] = help_[k]
    return {"type": "group", "id": "incday", "title": "SDR results by date",
            "summary": f"{cur['deals']:,} deals created, {cur['booked']:,} demos scheduled, {cur['noshow']:,} no shows, {cur['delivered']:,} delivered and "
                       f"{cur['meet']:,} demo meetings booked {_label(d['pre'], '')}.",
            "filters": d["filters"], "blocks": [{"type": "tiles", "tiles": tiles}]}


def _inc_meet_group(raw, args, today, cfg):
    """How meetings were booked and their outcomes (moved here from the old Meetings tab), with the meeting filters."""
    rows, filters, mpre = sdr_meetings(raw, args, today, cfg)
    for f in filters:
        f.pop("tabs", None)
        f.pop("hide_tabs", None)
    M = lambda **kw: D(mtg="1", **kw)
    meta = raw["meta"]
    bl = [r for r in rows if r.get("bdl")]
    od = {k: l for k, l, _ in MEET_OUT}

    def outc(xs):
        c = Counter("SCHEDULED" if r["outcome"] == "RESCHEDULED" else r["outcome"] for r in xs)
        shown = c["COMPLETED"] + c["NO_SHOW"]
        return {"n": len(xs), "done": c["COMPLETED"], "noshow": c["NO_SHOW"], "cancel": c["CANCELED"], "sched": c["SCHEDULED"],
                "show": round(100 * c["COMPLETED"] / shown, 1) if shown else None, "led": sum(1 for r in xs if r["led"])}
    by_sdr = defaultdict(list)
    for r in bl:
        by_sdr[r["booker"]].append(r)
    sdr_rows = sorted(({"label": _booker_name(meta, b), **outc(xs), "drill": M(bdl="1", bks=b or "__none__")} for b, xs in by_sdr.items()), key=lambda x: -x["n"])
    if sdr_rows:
        sdr_rows.append({"label": "Total", "_total": True, **outc(bl)})
    sc = lambda extra: [["label", "SDR (credited)"], ["n", "Booked", "n", {**extra}], ["done", "Completed", "n", {**extra, "out": "COMPLETED"}],
                        ["noshow", "No show", "n", {**extra, "out": "NO_SHOW"}], ["cancel", "Canceled", "n", {**extra, "out": "CANCELED"}],
                        ["sched", "Still scheduled", "n", {**extra, "out": "SCHEDULED"}], ["show", "Show rate", "pct"], ["led", "Deal created", "n", {**extra, "led": "1"}]]
    direct = [
        {"type": "bars", "title": "Booked directly through a BD demo link", "rows": [{"label": k, "value": v, "drill": M(bdl=k)} for k, v in Counter(r["bdl"] for r in bl).most_common()],
         "headline": f"{len(bl):,} meetings booked through BD demo links" + (f"; most through {Counter(r['bdl'] for r in bl).most_common(1)[0][0]}’s link." if bl else "."),
         "help": "Meetings booked through a BD’s own demo link (meetings.hubspot.com/<BD>/demo-partnership-kickoff). The SDR books these for the client, so each counts as an SDR demo booked."},
        {"type": "table", "title": "BD demo link bookings by SDR", "rows": sdr_rows, "columns": sc({"bdl": "1"}),
         "help": "Who gets the credit: the SDR who logged the meeting, else the SDR who owns the contact, else the SDR in the deal’s Contact owner field.",
         "help_cols": {"Booked": "Meetings booked through any BD demo link, credited to this SDR.", "Show rate": "Completed ÷ (Completed + No show).",
                       "Deal created": "A deal was created on the contact on or after the meeting was booked."}}]
    return {"type": "group", "id": "incmeet", "title": "Meetings", "summary": f"{len(rows):,} meetings booked {_label(mpre, '')}; {len(bl):,} directly through a BD demo link.", "filters": filters,
            "blocks": [{"type": "tiles", "tiles": [{"label": "Meetings booked", "value": len(rows), "tone": "hero", "drill": M()}]
                        + [{"label": "Top SDR", "value": _booker_name(meta, k), "drill": M(bks=k or "__none__"),
                            "note": f"{n:,} SDR meetings · {round(100 * n / max(1, sum(1 for r in rows if r['kind'] == 'sdr')))}% of SDR meetings"}
                           for k, n in Counter(r["booker"] for r in rows if r["kind"] == "sdr" and r["booker"] and r["booker"] != "__rr__").most_common(1)]
                        + [{"label": "Top BD demo link", "value": k, "drill": M(bdl=k), "note": f"{n:,} meetings booked through it"}
                           for k, n in Counter(r["bdl"] for r in bl).most_common(1)]},
                       {"type": "bars", "title": "How meetings were booked", "rows": [{"label": k, "value": v, "drill": M(how=k)} for k, v in Counter(r["how"] for r in rows).most_common()]},
                       {"type": "bars", "title": "Meeting outcomes", "rows": [{"label": l, "value": n, "tone": t, "drill": M(out=k)}
                                                                              for k, l, t in MEET_OUT for n in [sum(r["outcome"] == k for r in rows)] if n]},
                       *direct]}


def _sdr_incentive_section(raw, args, today, cfg):
    meta = raw["meta"]
    d = _inc_data(raw, args, today, cfg)
    dm, dl, inc = d["dm"], d["dl"], d["inc"]
    I = lambda **kw: D(inc="1", **kw)
    p = _label(d["pre"], "")

    def meet_rows(key, label_of, dk):
        g = defaultdict(list)
        for x in dm:
            g[x[key]].append(x)
        rows = []
        for k, xs in sorted(g.items(), key=lambda kv: -len(kv[1])):
            c = Counter()
            for x in xs:
                c.update(x["acts"])
            rows.append({"label": label_of(k), "deals": len(xs), **{t: c[t] for t, _ in INC_ACTS}, "all": sum(c.values()), "drill": I(r="dm", **{dk: k})})
        if rows:
            c = Counter()
            for x in dm:
                c.update(x["acts"])
            rows.append({"label": "Total", "_total": True, "deals": len(dm), **{t: c[t] for t, _ in INC_ACTS}, "all": sum(c.values())})
        return rows

    meet_cols = lambda first: [["label", first], ["deals", "Deals", "n", {}]] + [[t, l, "n"] for t, l in INC_ACTS] + [["all", "Total SDR activity", "n"]]
    meet_help = {"Deals": "Deals created in the period where one of the deal’s contacts had an SDR demo meeting (round robin or an SDR demo link) booked on or before the day the deal was created.",
                 "Total SDR activity": "Calls, one-to-one emails, notes, WhatsApp and SMS by the SDR team on the deal’s contacts, up to the day the deal was created."}

    def link_rows(key, label_of, dk):
        g = defaultdict(list)
        for x in dl:
            g[x[key]].append(x)
        rows = [{"label": label_of(k), "deals": len(xs), "kyb": sum(1 for x in xs if x["kyb"]), "kybp": sum(1 for x in xs if in_range(x["kyb"], d["rng"])),
                 "drill": I(r="dl", **{dk: k})} for k, xs in sorted(g.items(), key=lambda kv: -len(kv[1]))]
        if rows:
            rows.append({"label": "Total", "_total": True, "deals": len(dl), "kyb": sum(1 for x in dl if x["kyb"]), "kybp": sum(1 for x in dl if in_range(x["kyb"], d["rng"]))})
        return rows

    link_cols = lambda first: [["label", first], ["deals", "Deals", "n", {}], ["kyb", "KYB approved (any date)", "n", {"kq": "any"}],
                               ["kybp", "KYB approved in the period", "n", {"kq": "p"}]]
    link_help = {"Deals": "Deals created in the period on a contact (or its company) that signed up through an SDR’s signup link on or before the day the deal was created.",
                 "KYB approved (any date)": "The signed-up company has a KYB Approved date.", "KYB approved in the period": "The company’s KYB Approved date is in the period."}
    inc_rows = [{"label": x["name"], "sdr": _owner_name(meta, x["owner"]), "source": x["source"], "io": x["io"], "dd": x["dd"], "kyb": x["kyb"]}
                for x in sorted(inc, key=lambda x: x["kyb"], reverse=True)]
    blocks = [_inc_day_group(raw, args, today, cfg)] + [_inc_co_group(raw, args, today, cfg, g) for g in ("ds", "dd", "sd", "do")] + [
        {"type": "group", "id": "inc3", "title": "Incentive deals",
         "summary": f"{len(inc):,} SDR companies KYB approved {p} after their first demo was delivered.",
         "blocks": [{"type": "tiles", "tiles": [{"label": "Incentive deals", "value": len(inc), "tone": "hero", "drill": I(r="inc"),
                                                 "help": "SDR-team companies whose KYB Approved date is in the period and whose First Demo Delivered date is on or before it."}]
                     + [{"label": lab, "value": nm(k), "note": f"{n:,} incentive deals · {round(100 * n / len(inc))}%"}
                        for lab, key, nm in (("Top SDR", "owner", lambda o: _owner_name(meta, o)), ("Top lead source", "source", lambda v: v))
                        for k, n in Counter(x[key] for x in inc if x.get(key) and x[key] != "No source").most_common(1)]},
                    {"type": "table", "title": "Incentive companies", "rows": inc_rows, "fold": "Show companies", "fold_key": "inc-cos",
                     "columns": [["label", "Company"], ["sdr", "SDR (company owner)"], ["source", "Lead source"], ["io", "Lead source type"], ["dd", "First demo delivered"], ["kyb", "KYB approved"]],
                     "help": "Each incentive company with its Lead source (from the company)."}]},
    ]
    blocks.append(_inc_meet_group(raw, args, today, cfg))
    summary = [("n", len(inc)), ("t", " incentive deals "), ("b", p), ("t", ".")]
    return {"id": "incentive", "title": "SDR Incentive", "blocks": blocks}, d["filters"], summary


def sdr_incentive_drill(raw, args, spec, page, cfg):
    today = datetime.now(ZoneInfo(cfg["timezone"])).date()
    meta = raw["meta"]
    d = _inc_data(raw, args, today, cfg)
    r = spec.get("r")
    if r == "day":
        dd = _inc_day_data(raw, args, today, cfg)
        lab = dict(DAY_M)
        xs = sorted((e for e in dd["cur"] if not spec.get("m") or e[0] == spec["m"]), key=lambda e: e[1], reverse=True)
        cos = raw.get("sdr_co") or {}
        items = []
        for m, day, o, rid in xs:
            rid = str(rid)
            if rid.startswith("dl"):
                items.append({"id": rid[2:], "kind": "deal", "day": day, "what": lab[m], "sdr": _owner_name(meta, o)})
            elif rid.startswith("co"):
                items.append({"id": rid[2:], "kind": "company", "name": (cos.get(rid[2:]) or {}).get("name") or f"Company {rid[2:]}", "day": day, "what": lab[m],
                              "sdr": _owner_name(meta, o)})
            else:
                items.append({"id": rid, "kind": "contact", "day": day, "what": lab[m], "sdr": _owner_name(meta, o)})
        start = max(0, page) * PAGE
        return {"total": len(items), "page": page, "pages": (len(items) + PAGE - 1) // PAGE, "items": items[start:start + PAGE], "sorted": True,
                "note": "Newest first.", "columns": [["day", "Date"], ["what", "What"], ["sdr", "SDR"]]}
    if r == "co":
        g = spec.get("g") if spec.get("g") in INC_CO else "ds"
        cd = _inc_co_data(raw, args, today, cfg, g)
        xs = [x for x in cd["cur"] if (not spec.get("own") or (x["owner"] or "__none__") == spec["own"]) and (not spec.get("src") or x["source"] == spec["src"])
              and (not spec.get("io") or x["io"] == spec["io"]) and (spec.get("nm") != "1" or not x["meet_before"]) and (spec.get("hd") != "1" or x["deal"])
              and (not spec.get("stg") or x["stage"] == spec["stg"]) and (spec.get("nw") != "1" or (x["pre_known"] and not x["pre"]))
              and (spec.get("wk") != "1" or x["pre"])]
        items = [{"id": x["id"], "kind": "company", "name": x["name"], "sdr": _owner_name(meta, x["owner"]), "day": x["day"], "deal": x["deal"] or "—", "stage": x["stage"],
                  "source": x["source"], "io": x["io"], "acts": x["pre"] if x["pre_known"] else "Not known", "ever": x["all_acts"], "slast": x["slast"] or "—"}
                 for x in sorted(xs, key=lambda x: x["day"] or "", reverse=True)]
        cols = [["day", cd["dlabel"]], ["sdr", "SDR (company owner)"], ["deal", "First deal created"], ["stage", "Deal stage now"], ["source", "Lead source"], ["io", "Lead source type"],
                ["acts", "SDR activities before the deal"], ["ever", "SDR activities (all time)"], ["slast", "Last SDR activity"]]
        start = max(0, page) * PAGE
        return {"total": len(items), "page": page, "pages": (len(items) + PAGE - 1) // PAGE, "items": items[start:start + PAGE], "sorted": True,
                "note": "Companies, newest first.", "columns": cols}
    if r == "inc":
        xs = list(d["inc"])
        items = [{"id": x["id"], "kind": "company", "name": x["name"], "sdr": _owner_name(meta, x["owner"]), "source": x["source"], "dd": x["dd"], "kyb": x["kyb"]}
                 for x in sorted(xs, key=lambda x: x["kyb"], reverse=True)]
        cols = [["sdr", "SDR (company owner)"], ["source", "Lead source"], ["dd", "First demo delivered"], ["kyb", "KYB approved"]]
    elif r == "dl":
        xs = [x for x in d["dl"] if (not spec.get("sk") or x["lsdr"] == spec["sk"]) and (not spec.get("src") or x["source"] == spec["src"])
              and (spec.get("kq") != "any" or x["kyb"]) and (spec.get("kq") != "p" or in_range(x["kyb"], d["rng"]))]
        items = [{"id": x["id"], "kind": "deal", "created": x["created"], "lsdr": x["lsdr"], "signup": x["signup"], "co": x["co_name"] or "—", "kyb": x["kyb"] or "—"}
                 for x in sorted(xs, key=lambda x: x["created"], reverse=True)]
        cols = [["created", "Deal created"], ["lsdr", "SDR (link)"], ["signup", "Signed up"], ["co", "Company"], ["kyb", "KYB approved"]]
    else:
        xs = [x for x in d["dm"] if (not spec.get("sk") or x["sdr"] == spec["sk"]) and (not spec.get("src") or x["source"] == spec["src"])]
        items = [{"id": x["id"], "kind": "deal", "created": x["created"], "sdr": x["sdr"], "meet": x["meet"][0], "source": x["source"],
                  "acts": sum(x["acts"].values())} for x in sorted(xs, key=lambda x: x["created"], reverse=True)]
        cols = [["created", "Deal created"], ["sdr", "SDR"], ["meet", "Demo meeting booked"], ["source", "Lead source"], ["acts", "SDR activity before the deal"]]
    start = max(0, page) * PAGE
    return {"total": len(items), "page": page, "pages": (len(items) + PAGE - 1) // PAGE, "items": items[start:start + PAGE], "sorted": True,
            "note": "Newest first.", "columns": cols}


def sdr_effort_drill(raw, args, spec, page, cfg):
    today = datetime.now(ZoneInfo(cfg["timezone"])).date()
    meta = raw["meta"]
    deals, booked, _ = sdr_effort(raw, args, today, cfg)
    m, sk = spec.get("m") or "all", spec.get("sk")
    if m == "booked":
        xs = [b for b in booked if not sk or _skey(b["sdr"]) == sk]
        xs.sort(key=lambda b: b["day"], reverse=True)
        items = [{"id": b["c"], "kind": "contact", "day": b["day"], "sdr": b["sdr"]} for b in xs]
        cols = [["day", "Booked"], ["sdr", "SDR"]]
        note = "SDR demo meetings, one row per meeting, linked to its contact. Newest first."
    else:
        xs = [x for x in deals if (not sk or _skey(x["sdr"]) == sk) and (m == "all" or (m == "dm" and x["meet"]) or (m == "dl" and x["link"])
                                                                         or (m == "both" and x["meet"] and x["link"]))]
        xs.sort(key=lambda x: x["created"], reverse=True)
        items = [{"id": x["id"], "kind": "deal", "created": x["created"], "sdr": x["sdr"],
                  "meet": f"{x['meet'][0]} · {x['meet'][1]}" if x["meet"] else "—", "link": f"{x['link'][0]} · {x['link'][1]}" if x["link"] else "—"} for x in xs]
        cols = [["created", "Deal created"], ["sdr", "Credited SDR"], ["meet", "SDR demo meeting (booked · SDR)"], ["link", "Signup link (signed up · SDR)"]]
        note = "Deals, newest first."
    start = max(0, page) * PAGE
    return {"total": len(items), "page": page, "pages": (len(items) + PAGE - 1) // PAGE, "items": items[start:start + PAGE], "sorted": True,
            "note": note, "columns": cols}


def _sdr_company_blocks(raw, args, today, cfg, mpre):
    meta = raw["meta"]
    if not raw.get("sdr_co"):
        msg = raw["meta"].get("sdr_co_error")
        return [{"type": "message", "tone": "error" if msg else "warn",
                 "text": f"SDR companies couldn’t be read from HubSpot: {msg}" if msg else "Demo delivered and KYB approved (companies) are read on the next pull."}]
    cos = sdr_companies(raw, args, today, cfg)
    C = lambda **kw: D(mtg="1", co="1", **kw)
    dd, kyb, ds, dns = [c for c in cos if c["dd"]], [c for c in cos if c["kyb"]], [c for c in cos if c["ds"]], [c for c in cos if c["dns"]]
    io = lambda xs, k: sum(1 for c in xs if c["io"] == k)
    rows = []
    for o in sorted({c["owner"] for c in cos}, key=lambda o: _owner_name(meta, o)):
        a, b = [c for c in dd if c["owner"] == o], [c for c in kyb if c["owner"] == o]
        rows.append({"label": _owner_name(meta, o), "ds": sum(1 for c in ds if c["owner"] == o), "dns": sum(1 for c in dns if c["owner"] == o), "dd": len(a), "dd_in": io(a, "Inbound"), "dd_out": io(a, "Outbound"), "dd_un": len(a) - io(a, "Inbound") - io(a, "Outbound"),
                     "kyb": len(b), "kyb_in": io(b, "Inbound"), "kyb_out": io(b, "Outbound"), "kyb_un": len(b) - io(b, "Inbound") - io(b, "Outbound"),
                     "drill": C(own=o or "__none__")})
    rows.sort(key=lambda r: (-r["dd"], -r["kyb"]))
    if rows:
        rows.append({"label": "Total", "_total": True, "ds": len(ds), "dns": len(dns), "dd": len(dd), "dd_in": io(dd, "Inbound"), "dd_out": io(dd, "Outbound"),
                     "dd_un": len(dd) - io(dd, "Inbound") - io(dd, "Outbound"), "kyb": len(kyb), "kyb_in": io(kyb, "Inbound"),
                     "kyb_out": io(kyb, "Outbound"), "kyb_un": len(kyb) - io(kyb, "Inbound") - io(kyb, "Outbound")})
    help_dd = ("SDR-team companies (HubSpot team = SDRs) whose First Demo Delivered is in the period, or with a deal that entered Demo Delivered (Partners) in it, "
               "by company owner. Same rule as your HubSpot report “SDR - Companies Demo delivered”.")
    help_kyb = "SDR-team companies whose KYB Approved date is in the period, by company owner."
    kd = [c for c in kyb if c["demo"]]
    kn = [c for c in kyb if not c["demo"]]
    names = raw["meta"].get("signup_links") or {}
    lname = lambda slug: names.get(slug, slug)
    # report 1: demos, and KYB approved after a demo
    r1 = []
    for o in sorted({c["owner"] for c in cos}, key=lambda o: _owner_name(meta, o)):
        a = [c for c in dd if c["owner"] == o]
        r1.append({"label": _owner_name(meta, o), "ds": sum(1 for c in ds if c["owner"] == o), "dns": sum(1 for c in dns if c["owner"] == o), "dd": len(a),
                   "dd_in": io(a, "Inbound"), "dd_out": io(a, "Outbound"), "dd_un": len(a) - io(a, "Inbound") - io(a, "Outbound"),
                   "kd": sum(1 for c in kd if c["owner"] == o), "drill": C(own=o or "__none__")})
    r1 = [r for r in r1 if r["ds"] or r["dns"] or r["dd"] or r["kd"]]
    r1.sort(key=lambda r: (-r["ds"], -r["dd"]))
    if r1:
        r1.append({"label": "Total", "_total": True, "ds": len(ds), "dns": len(dns), "dd": len(dd), "dd_in": io(dd, "Inbound"), "dd_out": io(dd, "Outbound"),
                   "dd_un": len(dd) - io(dd, "Inbound") - io(dd, "Outbound"), "kd": len(kd)})
    # report 2: direct onboarding (KYB approved with no demo)
    r2 = []
    for o in sorted({c["owner"] for c in kn}, key=lambda o: _owner_name(meta, o)):
        a = [c for c in kn if c["owner"] == o]
        r2.append({"label": _owner_name(meta, o), "kn": len(a), "in": io(a, "Inbound"), "out": io(a, "Outbound"), "un": len(a) - io(a, "Inbound") - io(a, "Outbound"),
                   "lk": sum(1 for c in a if c["link"]), "drill": C(own=o or "__none__", m="kn")})
    r2.sort(key=lambda r: -r["kn"])
    if r2:
        r2.append({"label": "Total", "_total": True, "kn": len(kn), "in": io(kn, "Inbound"), "out": io(kn, "Outbound"),
                   "un": len(kn) - io(kn, "Inbound") - io(kn, "Outbound"), "lk": sum(1 for c in kn if c["link"])})
    # SDR signup links: sign-ups in the period and their companies' KYB approvals in the period
    rng = period(args, "mpre", mpre, today, cfg)
    sl = raw.get("sdr_links") or {}
    r3 = []
    for slug, nm in names.items():
        su = [v for v in sl.values() if v["slug"] == slug and in_range(v.get("created"), rng)]
        kcos = {v["co"]: v for v in sl.values() if v["slug"] == slug and v.get("co") and in_range(v.get("kyb"), rng)}
        r3.append({"label": nm, "su": len(su), "kyb": len(kcos), "kn": sum(1 for v in kcos.values() if not (v.get("ds") or v.get("dd"))),
                   "drill": C(sl="1", slug=slug)})
    r3.sort(key=lambda r: (-r["kyb"], -r["su"], r["label"]))
    if r3:
        r3.append({"label": "Total", "_total": True, "su": sum(r["su"] for r in r3), "kyb": sum(r["kyb"] for r in r3), "kn": sum(r["kn"] for r in r3)})
    blocks = [
        {"type": "tiles", "title": f"Companies: demos and KYB ({_label(mpre, '')})", "tiles": [
            {"label": "Demo scheduled", "value": len(ds), "drill": C(m="ds"), "note": f"{io(ds, 'Inbound'):,} inbound · {io(ds, 'Outbound'):,} outbound",
             "help": "SDR-team companies whose First Demo schedule date is in the period, by company owner."},
            {"label": "Demo no show", "value": len(dns), "tone": "bad", "drill": C(m="dns"), "note": f"{io(dns, 'Inbound'):,} inbound · {io(dns, 'Outbound'):,} outbound",
             "help": "SDR-team companies whose First Demo no show date is in the period, by company owner."},
            {"label": "Demo delivered", "value": len(dd), "tone": "ok", "drill": C(m="dd"), "note": f"{io(dd, 'Inbound'):,} inbound · {io(dd, 'Outbound'):,} outbound", "help": help_dd},
            {"label": "KYB approved", "value": len(kyb), "tone": "ok", "drill": C(m="kyb"), "note": f"{len(kd):,} after a demo · {len(kn):,} direct", "help": help_kyb},
            {"label": "Direct onboarding", "value": len(kn), "drill": C(m="kn"), "note": f"{sum(1 for c in kn if c['link']):,} through an SDR signup link",
             "help": "KYB approved in the period with no First Demo schedule and no First Demo Delivered. Same rule as your HubSpot report “SDR - Companies KYB Approved”."}]},
        {"type": "table", "title": "Demos by SDR (companies)", "rows": r1,
         "columns": [["label", "SDR (company owner)"], ["ds", "Demo scheduled", "n", {"m": "ds"}], ["dns", "No show", "n", {"m": "dns"}], ["dd", "Demo delivered", "n", {"m": "dd"}],
                     ["dd_in", "Inbound", "n", {"m": "dd", "io": "Inbound"}], ["dd_out", "Outbound", "n", {"m": "dd", "io": "Outbound"}],
                     ["dd_un", "No type", "n", {"m": "dd", "io": "Unassigned"}], ["kd", "KYB approved after a demo", "n", {"m": "kd"}]],
         "help_cols": {"Demo delivered": help_dd, "Inbound": "Demo delivered, company Lead Source Type = Inbound.", "Outbound": "Demo delivered, company Lead Source Type = Outbound.",
                       "No type": "Demo delivered, no Lead Source Type on the company.",
                       "KYB approved after a demo": "KYB approved in the period, and the company has a First Demo schedule or First Demo Delivered date."},
         "help": "Counts companies, not meetings, like your HubSpot “SDR - Companies …” reports. The Booked date filter above sets the period."},
        {"type": "table", "title": "Direct onboarding by SDR (KYB approved, no demo)", "rows": r2,
         "columns": [["label", "SDR (company owner)"], ["kn", "Direct onboarding", "n", {"m": "kn"}], ["in", "Inbound", "n", {"m": "kn", "io": "Inbound"}],
                     ["out", "Outbound", "n", {"m": "kn", "io": "Outbound"}], ["un", "No type", "n", {"m": "kn", "io": "Unassigned"}],
                     ["lk", "Through an SDR signup link", "n", {"m": "kn", "lk": "1"}]],
         "help_cols": {"Direct onboarding": "KYB approved in the period with no First Demo schedule and no First Demo Delivered.",
                       "Through an SDR signup link": "A contact of the company signed up through an SDR’s personal signup link."},
         "help": "SDR-team companies KYB approved in the period without any demo, by company owner. Same rule as your HubSpot report “SDR - Companies KYB Approved” (First Demo Delivered and First Demo schedule unknown)."},
        {"type": "table", "title": "SDR signup links", "rows": r3,
         "columns": [["label", "Link (SDR)"], ["su", "Sign-ups", "n", {"lm": "su"}], ["kyb", "KYB approved", "n", {"lm": "kyb"}], ["kn", "KYB approved, no demo", "n", {"lm": "kn"}]],
         "help_cols": {"Sign-ups": "Contacts created in the period whose Signup First URL (or Signup Last URL) has the SDR’s utm_source.",
                       "KYB approved": "Companies of those link sign-ups (any sign-up date) KYB approved in the period.",
                       "KYB approved, no demo": "Of those, companies with no First Demo schedule and no First Demo Delivered."},
         "help": "Each SDR’s personal signup link, app.darbpay.com/client/signup?utm_source=<SDR>. Read from the contact’s Signup First URL and Signup Last URL."},
    ]
    if raw["meta"].get("sdr_links_error"):
        blocks.append({"type": "message", "tone": "error", "text": f"SDR signup links couldn’t be read from HubSpot: {raw['meta']['sdr_links_error']}"})
    elif "sdr_links" not in raw:
        blocks.append({"type": "message", "tone": "warn", "text": "SDR signup links are read on the next pull."})
    return blocks


def sdr_company_drill(raw, args, spec, page, cfg):
    today = datetime.now(ZoneInfo(cfg["timezone"])).date()
    meta = raw["meta"]
    if spec.get("sl") == "1":  # an SDR signup link: its sign-ups (contacts) or their KYB-approved companies
        opts = date_options("Booked")
        mpre = args.get("mpre") if args.get("mpre") in {o[0] for o in opts} else "this_month"
        rng = period(args, "mpre", mpre, today, cfg)
        names = meta.get("signup_links") or {}
        sl = [(k, v) for k, v in (raw.get("sdr_links") or {}).items() if not spec.get("slug") or v["slug"] == spec["slug"]]
        if spec.get("lm") in ("kyb", "kn"):
            cos = {}
            for k, v in sl:
                if v.get("co") and in_range(v.get("kyb"), rng) and (spec["lm"] == "kyb" or not (v.get("ds") or v.get("dd"))):
                    cos[v["co"]] = v
            items = [{"id": c, "kind": "company", "name": v.get("co_name") or f"Company {c}", "link": names.get(v["slug"], v["slug"]), "kyb": v.get("kyb") or "—",
                      "ds": v.get("ds") or "—", "dd": v.get("dd") or "—"} for c, v in sorted(cos.items(), key=lambda kv: kv[1].get("kyb") or "", reverse=True)]
            cols = [["link", "Link (SDR)"], ["kyb", "KYB approved"], ["ds", "First demo scheduled"], ["dd", "First demo delivered"]]
        else:
            items = [{"id": k, "kind": "contact", "link": names.get(v["slug"], v["slug"]), "created": v.get("created") or "—", "co": v.get("co_name") or "—",
                      "kyb": v.get("kyb") or "—"} for k, v in sorted(sl, key=lambda kv: kv[1].get("created") or "", reverse=True) if in_range(v.get("created"), rng)]
            cols = [["link", "Link (SDR)"], ["created", "Signed up"], ["co", "Company"], ["kyb", "KYB approved"]]
        start = max(0, page) * PAGE
        return {"total": len(items), "page": page, "pages": (len(items) + PAGE - 1) // PAGE, "items": items[start:start + PAGE], "sorted": True,
                "note": "Newest first.", "columns": cols}
    xs = sdr_companies(raw, args, today, cfg)
    if spec.get("m") in ("dd", "kyb", "ds", "dns"):
        xs = [c for c in xs if c[spec["m"]]]
    elif spec.get("m") == "kd":
        xs = [c for c in xs if c["kyb"] and c["demo"]]
    elif spec.get("m") == "kn":
        xs = [c for c in xs if c["kyb"] and not c["demo"]]
    if spec.get("lk") == "1":
        xs = [c for c in xs if c["link"]]
    if spec.get("own"):
        xs = [c for c in xs if (c["owner"] or "__none__") == spec["own"]]
    if spec.get("io"):
        xs = [c for c in xs if c["io"] == spec["io"]]
    xs.sort(key=lambda c: (c["dd_day"] or c["kyb_day"] or ""), reverse=True)
    names = meta.get("signup_links") or {}
    items = [{"id": c["id"], "name": c["name"] or f"Company {c['id']}", "owner": _owner_name(meta, c["owner"]), "io": c["io"],
              "lk": names.get(c["link"], c["link"]) if c["link"] else "—",
              "ds": c["ds_day"] or "—", "dns": c["dns_day"] or "—", "dd": c["dd_day"] or "—", "kyb": c["kyb_day"] or "—"} for c in xs]
    start = max(0, page) * PAGE
    return {"total": len(items), "page": page, "pages": (len(items) + PAGE - 1) // PAGE, "items": items[start:start + PAGE], "sorted": True,
            "note": "Companies, newest first.", "columns": [["owner", "Company owner"], ["io", "Lead source type"], ["ds", "First demo scheduled"], ["dns", "First demo no show"], ["dd", "Demo delivered"], ["kyb", "KYB approved"],
                                                         ["lk", "SDR signup link"]]}


def _week_start(d, cfg):
    shift = (d.weekday() + 1) % 7 if cfg.get("week_starts_on", "sunday") == "sunday" else d.weekday()
    return d - timedelta(days=shift)


def sdr_meet_drill(raw, args, spec, page, cfg):
    """The meetings behind a number on the SDR Meetings tab, one row per meeting, linked to its contact."""
    today = datetime.now(ZoneInfo(cfg["timezone"])).date()
    meta = raw["meta"]
    rows, _, _ = sdr_meetings(raw, args, today, cfg)
    if spec.get("by") == "sdr":
        rows = [r for r in rows if r["sdr"]]
    if "booker" in spec:
        rows = [r for r in rows if r["sdr"] and (r["booker"] or "__none__") == spec["booker"]]
    if "lk" in spec:
        rows = [r for r in rows if r["how"] == "Meeting link" and (r["link"] or "__none__") == spec["lk"]]
    if spec.get("bd") == "1":
        rows = [r for r in rows if r["before"]]
    if spec.get("lnk") in ("0", "1"):
        rows = [r for r in rows if (r["how"] == "Meeting link") == (spec["lnk"] == "1")]
    if spec.get("out"):
        rows = [r for r in rows if r["outcome"] == spec["out"] or (spec["out"] == "SCHEDULED" and r["outcome"] == "RESCHEDULED")]
    if spec.get("led") == "1":
        rows = [r for r in rows if r["led"]]
    if spec.get("how"):
        rows = [r for r in rows if r["how"] == spec["how"]]
    if spec.get("ds"):
        rows = [r for r in rows if r["dstage"] == spec["ds"]]
    if spec.get("bdl"):  # booked through a BD demo link ("1": any)
        rows = [r for r in rows if r.get("bdl") and spec["bdl"] in ("1", r["bdl"])]
    if spec.get("bks"):  # BD demo link bookings credited to this SDR
        rows = [r for r in rows if (r["booker"] or "__none__") == spec["bks"]]
    rows.sort(key=lambda r: r["day"], reverse=True)
    outs = {k: l for k, l, _ in MEET_OUT}
    items = [{"id": r["id"], "day": r["day"], "start": r["start"] or "—", "booker": _booker_name(meta, r["booker"]), "how": r["how"],
              "link": (f"{r['bdl']} demo link" if r.get("bdl") else r["link"]) or "—",
              "sdrc": "Yes" if r["sdr"] else "No",
              "outcome": outs.get(r["outcome"], r["outcome"].capitalize()), "before": "Yes" if r["before"] else "No",
              "deal": r["first_deal"] or "No deal", "dstage": r["dstage_label"]} for r in rows]
    start = max(0, page) * PAGE
    return {"total": len(items), "page": page, "pages": (len(items) + PAGE - 1) // PAGE, "items": items[start:start + PAGE],
            "note": "One row per meeting, newest booking first. The name is the meeting’s first contact.", "sorted": True,
            "columns": [["day", "Booked"], ["start", "Meeting date"], ["booker", "Booked by"], ["how", "How booked"], ["outcome", "Outcome"],
                        ["link", "Meeting link"], ["sdrc", "SDR demo"], ["before", "Before a deal"], ["deal", "First deal created"], ["dstage", "Deal stage now"]]}


# ---------------------------------------------------------------- SDR overview: what the SDR team did in a period
SDR_OV = [("leads", "Leads assigned", "slate"), ("calls", "Calls", "slate"), ("emails", "Emails", "slate"), ("wa", "WhatsApp", "slate"),
          ("notes", "Notes", "slate"), ("meet", "Demo meetings booked", "ok"), ("booked", "Demos scheduled", "slate"),
          ("noshow", "No show", "bad"), ("delivered", "Demos delivered", "ok")]
SDR_OV_HELP = {
    "leads": "Contacts owned by the SDR, counted on the day they were assigned to them (created day if there’s no assign date).",
    "calls": "Calls logged by the SDR, on the call’s date.",
    "emails": "One-to-one emails the SDR sent from their own email domain, on the send date. Sequence and automated emails aren’t counted.",
    "wa": "WhatsApp: messages logged on contacts, and messages the SDR sent from the HubSpot inbox. Counted once per contact per day.",
    "notes": "Notes the SDR wrote, on the note’s date.",
    "meet": "SDR demo meetings (Partnership Kickoff & Product Demo: Darbpay; Demo: Partnership Kickoff - SMB / KA; Meeting - Exploring Darb; Darb Expense Management Meeting; Darb Smart Solutions…, plus anything booked online through a BD’s own meeting link, as on the Book a Meeting page) booked on or before the day the contact’s first deal was created (or with no deal yet), counted on the day they were booked, credited to the SDR who owns the contact (BDs host every demo), or the SDR in the Contact owner field of the deal created with the meeting if the contact has moved to a BD.",
    "booked": "SDR-team companies whose First Demo schedule date is in the period, credited to the company owner.",
    "noshow": "SDR-team companies whose First Demo no show date is in the period, credited to the company owner.",
    "delivered": "SDR-team companies whose First Demo Delivered is in the period (or with a deal that entered Demo Delivered (Partners) in it), credited to the company owner — the same rule as your HubSpot report “SDR - Companies Demo delivered”.",
}
_OV_CACHE = {}


def sdr_events(raw, cfg):
    """Every SDR event as (metric, day, owner, record id). Leads/activities/meetings point at contacts, demo stages at deals."""
    key = (id(raw), raw.get("synced_at"))
    if _OV_CACHE.get("key") == key:
        return _OV_CACHE["ev"], _OV_CACHE["sdrs"]
    meta = raw["meta"]
    leads = raw.get("sdr") or {}
    sdrs = _sdr_owner_ids(meta, cfg) | {r.get("owner") for r in leads.values() if r.get("owner")}
    ev = []
    for cid, r in leads.items():
        ev.append(("leads", r.get("assigned") or r.get("created"), r.get("owner"), cid))
    wa_seen = set()
    for v in (raw.get("sdr_acts") or {}).values():
        t, owner, day, cids = v[0], v[1], v[2], v[3]
        if t == "w":
            k = (owner, cids[0] if cids else None, day)
            if k in wa_seen:
                continue
            wa_seen.add(k)
        if t not in ("c", "e", "n", "w"):  # SMS isn’t an Overview number
            continue
        ev.append(({"c": "calls", "e": "emails", "n": "notes", "w": "wa"}[t], day, owner, cids[0] if cids else None))
    users = meta.get("owner_users") or {}
    for t in (raw.get("wa_threads") or {}).values():
        for a in t.get("agent") or []:
            owner = users.get(str(a[1]))
            day = a[2] if len(a) > 2 else None
            k = (owner, t.get("contact"), day)
            if owner in sdrs and day and k not in wa_seen:
                wa_seen.add(k)
                ev.append(("wa", day, owner, t.get("contact")))
    dsdr = _deal_sdr(raw)
    first_deal = {}
    for c, xs in dsdr.items():
        first_deal[c] = min(d for d, _ in xs)
    for did, cids in (raw.get("deal_contacts") or {}).items():  # deals without a Contact owner count too
        d = (raw.get("bdm") or {}).get(did)
        if d and d.get("created"):
            for c in cids:
                if c not in first_deal or d["created"] < first_deal[c]:
                    first_deal[c] = d["created"]
    for m in (raw.get("meetings") or {}).values():
        if m[3] and _meeting_link(meta, m)[0] == "sdr":
            fd = min((first_deal[c] for c in m[3] if c in first_deal), default=None)
            if fd is not None and m[0] > fd:  # booked after the deal already existed: not an SDR demo
                continue
            booker = _demo_credit(m, sdrs, leads, dsdr) or "__rr__"
            ev.append(("meet", m[0], booker, m[3][0]))
    dc = raw.get("deal_contacts") or {}
    for did, d in (raw.get("bdm") or {}).items():
        ent = d.get("entered") or {}
        if not ent:
            continue
        owner = d.get("co_id") if d.get("co_id") in sdrs else next((leads[c]["owner"] for c in dc.get(did, []) if c in leads), None)
    for cid, c in (raw.get("sdr_co") or {}).items():  # the company’s First Demo schedule / no show / Delivered, as in the HubSpot SDR reports
        for k, day in (("booked", c.get("ds")), ("noshow", c.get("dns")), ("delivered", min([d for d in (c.get("dd"), c.get("pdd")) if d], default=None))):
            if day:
                ev.append((k, day, c.get("owner"), "co" + cid))
    _OV_CACHE.update(key=key, ev=ev, sdrs=sdrs)
    return ev, sdrs


def _prev_range(preset, rng, today):
    """The period to compare with: the same stretch of the previous week/month/year (so far, for a period in progress)."""
    a, b = rng
    if preset in ("today", "yesterday"):
        return a - timedelta(days=1), a
    if preset in ("this_week", "last_week"):
        pa = a - timedelta(days=7)
    elif preset in ("this_month", "last_month"):
        pa = (a - timedelta(days=1)).replace(day=1)
    elif preset in ("this_year", "last_year"):
        pa = a.replace(year=a.year - 1)
    else:
        return a - (b - a), a
    if preset.startswith("this_"):  # only as far into the previous period as we are into this one
        return pa, pa + (min(b, today + timedelta(days=1)) - a)
    return pa, a


def _ev_source(raw):
    """Lead source of an Overview event's record: the contact's Lead source, or for a company the most common Lead source of its SDR leads."""
    leads = raw.get("sdr") or {}
    co = defaultdict(Counter)
    for r in leads.values():
        if r.get("co"):
            co[r["co"]][r.get("source") or "No source"] += 1
    co_src = {k: c.most_common(1)[0][0] for k, c in co.items()}

    def src(rid):
        rid = str(rid or "")
        if rid.startswith("co"):
            return co_src.get(rid[2:], "No source")
        return (leads.get(rid) or {}).get("source") or "No source"
    return src


def _sdr_overview(raw, args, today, cfg):
    meta = raw["meta"]
    ev, sdrs = sdr_events(raw, cfg)
    opts = [o for o in date_options("") if o[0] != "any"]
    opts = [[k, l.strip().capitalize()] for k, l in opts]
    pre = args.get("ppre") if args.get("ppre") in {o[0] for o in opts} else "this_week"
    rng = period(args, "ppre", pre, today, cfg) or date_range("this_week", today, cfg["week_starts_on"])
    prng = _prev_range(pre, rng, today)
    pick = picked(args, "sdrs")
    owners = sorted(sdrs, key=lambda o: _owner_name(meta, o))
    filters = [{"key": "sdrs", "label": "SDR", "options": [_opt("", "All SDRs")] + [_opt(o, _owner_name(meta, o)) for o in owners],
                "value": pick, "multi": True, "tabs": ["overview"]},
               date_filter("ppre", "Period", opts, pre, args, tabs=["overview"])]
    want = set(pick) if pick else sdrs
    cur, prev = defaultdict(Counter), Counter()
    for m, day, owner, _ in ev:
        if owner not in want or not day:
            continue
        if in_range(day, rng):
            cur[owner][m] += 1
        elif in_range(day, prng):
            prev[m] += 1
    tot = Counter()
    for c in cur.values():
        tot.update(c)
    O = lambda **kw: D(ov="1", **kw)
    plabel = {"today": "yesterday", "yesterday": "the day before", "this_week": "same point last week", "last_week": "the week before",
              "this_month": "same point last month", "last_month": "the month before", "this_year": "same point last year",
              "last_year": "the year before"}.get(pre, "the previous period")

    def note(k):
        p, c = prev[k], tot[k]
        if not p:
            return f"{p:,} {plabel}"
        ch = round(100 * (c - p) / p)
        return f"{'+' if ch >= 0 else ''}{ch}% vs {p:,} {plabel}"

    shown = tot["noshow"] + tot["delivered"]
    tiles = [{"label": l, "value": tot[k], "drill": O(m=k), "note": note(k), "help": SDR_OV_HELP[k],
              "tone": "hero" if k == "meet" else ("ok" if k == "delivered" else "bad" if k == "noshow" else None)} for k, l, _ in SDR_OV]
    tiles.append({"label": "Demo show-up rate", "value": round(100 * tot["delivered"] / shown, 1) if shown else None, "fmt": "pct",
                  "note": "Delivered ÷ (delivered + no show)", "help": "Of the deals that reached Demo Delivered or No Show in the period, the share delivered."})
    table = [{"label": _owner_name(meta, o), **{k: cur[o][k] for k, *_ in SDR_OV}, "drill": O(own=o)} for o in want if sum(cur[o].values())]
    table.sort(key=lambda r: (-r["meet"], -r["calls"], r["label"]))
    if table:
        table.append({"label": "Total", "_total": True, **{k: tot[k] for k, *_ in SDR_OV}})
    src_of = _ev_source(raw)
    by_src = defaultdict(Counter)
    for m, day, owner, rid in ev:
        if owner in want and day and in_range(day, rng):
            by_src[src_of(rid)][m] += 1
    src_table = sorted(({"label": k, **{m: c[m] for m, *_ in SDR_OV}, "drill": O(src=k)} for k, c in by_src.items()), key=lambda r: (-r["leads"], -r["calls"], r["label"]))
    if src_table:
        src_table.append({"label": "Total", "_total": True, **{k: tot[k] for k, *_ in SDR_OV}})
    # trend: by day for up to 31 days, by week up to 26 weeks, else by month
    days = (rng[1] - rng[0]).days
    unit = "day" if days <= 31 else "week" if days <= 26 * 7 else "month"

    def bucket(day):
        d = date.fromisoformat(day)
        return d if unit == "day" else _week_start(d, cfg) if unit == "week" else d.replace(day=1)
    last = min(rng[1], today + timedelta(days=1))  # don’t draw days that haven’t happened yet
    buckets = sorted({bucket((rng[0] + timedelta(days=i)).isoformat()) for i in range(max(1, (last - rng[0]).days))})
    tr = defaultdict(Counter)
    for m, day, owner, _ in ev:
        if owner in want and day and in_range(day, rng):
            tr[m][bucket(day)] += 1
    fmtb = (lambda d: d.strftime("%a %d")) if unit == "day" else (lambda d: d.strftime("%d %b")) if unit == "week" else (lambda d: d.strftime("%b %Y"))
    blocks = [
        {"type": "tiles", "title": "What the SDR team did", "tiles": tiles},
        {"type": "table", "title": "By SDR", "fold": "Show more: by SDR", "fold_key": "ov-by-sdr",
         "columns": [["label", "SDR"]] + [[k, l, "n", {"m": k}] for k, l, _ in SDR_OV], "rows": table,
         "help_cols": {l: SDR_OV_HELP[k] for k, l, _ in SDR_OV}},
        {"type": "table", "title": "By lead source", "fold": "Show more: by lead source", "fold_key": "ov-by-src",
         "columns": [["label", "Lead source"]] + [[k, l, "n", {"m": k}] for k, l, _ in SDR_OV], "rows": src_table,
         "help_cols": {l: SDR_OV_HELP[k] for k, l, _ in SDR_OV},
         "help": "The same numbers split by the lead’s Lead source. Calls, emails, WhatsApp, notes and meetings use the contact’s source; demos scheduled, no show and delivered use the most common source of the company’s SDR leads."},
        *_sdr_reach_blocks(raw, rng, want, O),
    ]
    blocks += _sdr_squad_overview_blocks(raw, args, today, cfg, pre, rng, pick)
    if meta.get("sdr_act_error"):
        blocks.insert(0, {"type": "message", "tone": "error", "text": f"SDR calls, emails, notes or WhatsApp couldn’t be read from HubSpot: {meta['sdr_act_error']}"})
    if not raw.get("sdr_co"):
        blocks.insert(0, {"type": "message", "tone": "warn", "text": "Company demo dates are read on the next pull. Until then Demos scheduled, No show and Demos delivered show 0."})
    who = "the SDR team" if not pick else ", ".join(_owner_name(meta, o) for o in pick[:3]) + ("…" if len(pick) > 3 else "")
    summary = [("t", f"{'The SDR team' if not pick else who}: "), ("n", tot["calls"]), ("t", " calls, "), ("n", tot["emails"]), ("t", " emails, "),
               ("n", tot["meet"]), ("t", " demo meetings booked and "), ("n", tot["delivered"]), ("t", " demos delivered "), ("b", _label(pre, "")), ("t", ".")]
    return {"id": "overview", "title": "Overview", "blocks": blocks}, filters, summary, rng


SDR_SEGS = [("ph", "Leads with a phone number", "Every lead with a phone number"), ("em", "Leads with email only", "Email and no phone number")]


def _seg_ok(r, seg):
    ph, em = r.get("ph"), r.get("em")
    return {"ph": bool(ph), "em": em and not ph, "sa": ph == "sa", "nsa": ph == "other"}.get(seg, False)


def _sdr_contact_acts(raw):
    """{contact id: [(type, day)]} for calls and emails by the SDR team."""
    out = defaultdict(list)
    for v in (raw.get("sdr_acts") or {}).values():
        if v[0] in ("c", "e"):
            for c in v[3]:
                out[c].append((v[0], v[2]))
    return out


def _sdr_reach_blocks(raw, rng, want, O):
    """Leads assigned in the period by contact details: phone only (Saudi / non-Saudi) and email only, with how many were reached."""
    leads = raw.get("sdr") or {}
    acts = _sdr_contact_acts(raw)
    if not any("ph" in r for r in leads.values()):
        return [{"type": "message", "tone": "warn", "text": "Phone numbers and emails are read on the next pull. Until then the phone and email blocks are empty."}]
    blocks = []
    for seg, title, sub in SDR_SEGS:
        L = [c for c, r in leads.items() if r.get("owner") in want and in_range(r.get("assigned") or r.get("created"), rng) and _seg_ok(r, seg)]
        kind = "e" if seg == "em" else "c"
        word = "email" if seg == "em" else "call"
        reached = [c for c in L if any(t == kind for t, _ in acts.get(c, []))]
        n_acts = sum(1 for c in L for t, _ in acts.get(c, []) if t == kind)
        if seg == "ph":
            sa = sum(1 for c in L if leads[c].get("ph") == "sa")
            sub = f"{sa:,} Saudi · {len(L) - sa:,} other countries"
        blocks.append({"type": "tiles", "title": title, "tiles": [
            {"label": "Leads", "value": len(L), "drill": O(seg=seg, sm="leads"), "note": sub,
             "help": ("Leads with a phone number (with or without an email)" if seg == "ph" else "Leads with an email and no phone number") +
                     ", assigned to the picked SDRs in the period. Saudi: +966, 00966 or 05…"},
            {"label": "Emailed" if seg == "em" else "Called", "value": len(reached), "tone": "ok", "drill": O(seg=seg, sm="reached"),
             "note": f"{round(100 * len(reached) / len(L))}% of these leads" if L else "No leads",
             "help": f"Leads with at least one {'one-to-one email' if seg == 'em' else 'call'} by the SDR team (any date)."},
            {"label": f"Not {'emailed' if seg == 'em' else 'called'}", "value": len(L) - len(reached), "tone": "warn" if len(L) > len(reached) else None,
             "drill": O(seg=seg, sm="not")},
            {"label": "Emails sent" if seg == "em" else "Calls", "value": n_acts, "drill": O(seg=seg, sm="acts"),
             "note": f"{round(n_acts / len(L), 1)} per lead" if L else "",
             "help": f"Every {word} the SDR team made to these leads (any date)."}]})
    return blocks


def sdr_ov_drill(raw, args, spec, page, cfg):
    """The records behind a number on the SDR Overview: contacts for leads, activities and meetings; deals for demo stages."""
    today = datetime.now(ZoneInfo(cfg["timezone"])).date()
    meta = raw["meta"]
    _, _, _, rng = _sdr_overview(raw, args, today, cfg)
    ev, sdrs = sdr_events(raw, cfg)
    pick = picked(args, "sdrs")
    want = {spec["own"]} if spec.get("own") else (set(pick) if pick else sdrs)
    metric = spec.get("m")
    if spec.get("seg"):  # the phone / email blocks
        leads = raw.get("sdr") or {}
        L = {c for c, r in leads.items() if r.get("owner") in want and in_range(r.get("assigned") or r.get("created"), rng) and _seg_ok(r, spec["seg"])}
        kind = "e" if spec["seg"] == "em" else "c"
        acts = _sdr_contact_acts(raw)
        sm = spec.get("sm")
        if sm == "acts":
            rows = [("emails" if kind == "e" else "calls", day, leads[c]["owner"], c) for c in L for t, day in acts.get(c, []) if t == kind]
        else:
            hit = {c for c in L if any(t == kind for t, _ in acts.get(c, []))}
            pick_ = hit if sm == "reached" else (L - hit) if sm == "not" else L
            rows = [("leads", leads[c].get("assigned") or leads[c].get("created"), leads[c]["owner"], c) for c in pick_]
    else:
        rows = [e for e in ev if e[2] in want and e[1] and in_range(e[1], rng) and (not metric or e[0] == metric) and e[3]]
        if spec.get("src"):
            src_of = _ev_source(raw)
            rows = [e for e in rows if src_of(e[3]) == spec["src"]]
    rows.sort(key=lambda e: e[1], reverse=True)
    labels = {k: l for k, l, _ in SDR_OV}
    items = [{"id": e[3][2:] if str(e[3]).startswith("co") else e[3], "day": e[1], "what": labels[e[0]], "sdr": _owner_name(meta, e[2]),
              "kind": "company" if str(e[3]).startswith("co") else "contact",
              **({"name": (raw.get("sdr_co") or {}).get(e[3][2:], {}).get("name")} if str(e[3]).startswith("co") else {})} for e in rows]
    start = max(0, page) * PAGE
    return {"total": len(items), "page": page, "pages": (len(items) + PAGE - 1) // PAGE, "items": items[start:start + PAGE], "sorted": True,
            "note": "Newest first. Demos scheduled, No show and Demos delivered list companies; everything else lists contacts.",
            "columns": [["day", "Date"], ["what", "What"], ["sdr", "SDR"]]}


# ---------------------------------------------------------------- SDR: By SDR tab (assignment, reach and activity in a period)
ACT_TYPES = [("c", "Calls"), ("e", "Emails"), ("n", "Notes"), ("w", "WhatsApp"), ("s", "SMS"), ("m", "Demo meetings")]


def _sdr_team_data(raw, args, today, cfg):
    meta = raw["meta"]
    leads = raw.get("sdr") or {}
    ev, sdrs = sdr_events(raw, cfg)
    opts = [[k, l.strip().capitalize()] for k, l in date_options("") if k != "any"]
    pre = args.get("bpre") if args.get("bpre") in {o[0] for o in opts} else "today"
    rng = period(args, "bpre", pre, today, cfg) or date_range("today", today, cfg["week_starts_on"])
    who, src, typ = picked(args, "bsdr"), picked(args, "bsrc"), picked(args, "bact")
    want = set(who) if who else sdrs
    srcs = Counter(r.get("source") or "No source" for r in leads.values() if r.get("owner") in sdrs)
    filters = [date_filter("bpre", "Period", opts, pre, args, tabs=["team"]),
               {"key": "bsdr", "label": "SDR", "options": [_opt("", "All SDRs")] + sorted((_opt(o, _owner_name(meta, o)) for o in sdrs), key=lambda x: x[1]),
                "value": who, "multi": True, "tabs": ["team"]},
               {"key": "bsrc", "label": "Lead source", "options": [_opt("", "Every lead source")] + [_opt(k, k) for k, _ in srcs.most_common()],
                "value": src, "multi": True, "tabs": ["team"]},
               {"key": "bact", "label": "Activity", "options": [_opt("", "Any activity")] + [_opt(k, l) for k, l in ACT_TYPES],
                "value": typ, "multi": True, "tabs": ["team"]}]
    src_ok = lambda c: not src or ((leads.get(c) or {}).get("source") or "No source") in src
    ctx = sdr_context(raw)
    L = []
    for c, r in leads.items():
        if r.get("owner") in want and in_range(r.get("assigned") or r.get("created"), rng) and src_ok(c):
            L.append({"id": c, "owner": r.get("owner"), "source": r.get("source") or "No source", "day": r.get("assigned") or r.get("created"),
                      "created": r.get("created"), "age": "new" if in_range(r.get("created"), rng) else "old",
                      "group": sdr_stage(c, r.get("status"), ctx), "resp_ms": _first_response(r, ctx["times"].get(c))})
    A = []  # (type, day, owner, contact)
    for v in (raw.get("sdr_acts") or {}).values():
        if v[1] in want and in_range(v[2], rng) and v[3] and src_ok(v[3][0]):
            A.append((v[0], v[2], v[1], v[3][0]))
    users = meta.get("owner_users") or {}
    seen = {(t, o, c, d) for t, d, o, c in A if t == "w"}
    for t in (raw.get("wa_threads") or {}).values():
        for a in t.get("agent") or []:
            o, d, c = users.get(str(a[1])), (a[2] if len(a) > 2 else None), t.get("contact")
            if o in want and d and in_range(d, rng) and c and src_ok(c) and ("w", o, c, d) not in seen:
                seen.add(("w", o, c, d))
                A.append(("w", d, o, c))
    for m, d, o, c in ev:
        if m == "meet" and o in want and d and in_range(d, rng) and c and src_ok(c):
            A.append(("m", d, o, c))
    return {"filters": filters, "pre": pre, "rng": rng, "want": want, "typ": typ, "L": L, "A": A}


def _sdr_team_section(raw, args, today, cfg):
    meta = raw["meta"]
    d = _sdr_team_data(raw, args, today, cfg)
    L, A, typ = d["L"], d["A"], d["typ"]
    B = lambda **kw: D(bt="1", **kw)
    owners = sorted({x["owner"] for x in L} | {a[2] for a in A}, key=lambda o: _owner_name(meta, o))
    # 1. assigned vs called vs emailed
    r1 = []
    for o in owners:
        la = [x for x in L if x["owner"] == o]
        ca = [a for a in A if a[2] == o and a[0] == "c"]
        ea = [a for a in A if a[2] == o and a[0] == "e"]
        r1.append({"label": _owner_name(meta, o), "assigned": len(la), "new": sum(1 for x in la if x["age"] == "new"), "old": sum(1 for x in la if x["age"] == "old"), "calls": len(ca), "called": len({a[3] for a in ca}),
                   "emails": len(ea), "emailed": len({a[3] for a in ea}), "drill": B(k="lead", own=o)})
    r1.sort(key=lambda x: (-x["assigned"], -x["calls"]))
    if r1:
        ca, ea = [a for a in A if a[0] == "c"], [a for a in A if a[0] == "e"]
        r1.append({"label": "Total", "_total": True, "assigned": len(L), "new": sum(1 for x in L if x["age"] == "new"), "old": sum(1 for x in L if x["age"] == "old"), "calls": len(ca), "called": len({a[3] for a in ca}),
                   "emails": len(ea), "emailed": len({a[3] for a in ea})})
    # 2. each SDR's leads (assigned in the period)
    r2 = []
    for o in owners:
        la = [x for x in L if x["owner"] == o]
        if la:
            g = Counter(x["group"] for x in la)
            r2.append({"label": _owner_name(meta, o), "total": len(la), **{k: g[k] for k, *_ in SDR_STAGES}, "resp_h": _hours(x["resp_ms"] for x in la), "drill": B(k="lead", own=o)})
    r2.sort(key=lambda x: -x["total"])
    if r2:
        g = Counter(x["group"] for x in L)
        r2.append({"label": "Total", "_total": True, "total": len(L), **{k: g[k] for k, *_ in SDR_STAGES}, "resp_h": _hours(x["resp_ms"] for x in L)})
    # 3. by lead source
    by_src = defaultdict(list)
    for x in L:
        by_src[x["source"]].append(x)
    r3 = []
    for sname, xs in sorted(by_src.items(), key=lambda kv: -len(kv[1])):
        g = Counter(x["group"] for x in xs)
        r3.append({"label": sname, "total": len(xs), **{k: g[k] for k, *_ in SDR_STAGES}, "resp_h": _hours(x["resp_ms"] for x in xs), "drill": B(k="lead", src=sname)})
    if r3:
        g = Counter(x["group"] for x in L)
        r3.append({"label": "Total", "_total": True, "total": len(L), **{k: g[k] for k, *_ in SDR_STAGES}, "resp_h": _hours(x["resp_ms"] for x in L)})
    sdr_cols = [o for o in owners if any(x["owner"] == o for x in L)]
    r4 = [{"label": sname, **{f"o{i}": sum(1 for x in xs if x["owner"] == o) for i, o in enumerate(sdr_cols)}, "total": len(xs), "drill": B(k="lead", src=sname)}
          for sname, xs in sorted(by_src.items(), key=lambda kv: -len(kv[1]))]
    if r4:
        r4.append({"label": "Total", "_total": True, **{f"o{i}": sum(1 for x in L if x["owner"] == o) for i, o in enumerate(sdr_cols)}, "total": len(L)})
    # 4. SDR activity, by the picked activity types (any activity = In progress)
    types = [t for t, _ in ACT_TYPES if not typ or t in typ]
    AT = [a for a in A if a[0] in types]
    r5 = []
    for o in owners:
        xs = [a for a in AT if a[2] == o]
        if xs or not typ:
            c = Counter(a[0] for a in xs)
            r5.append({"label": _owner_name(meta, o), **{t: c[t] for t in types}, "all": len(xs), "leads": len({a[3] for a in xs}), "drill": B(k="act", own=o)})
    r5.sort(key=lambda x: -x["all"])
    if r5:
        c = Counter(a[0] for a in AT)
        r5.append({"label": "Total", "_total": True, **{t: c[t] for t in types}, "all": len(AT), "leads": len({a[3] for a in AT})})
    tl = dict(ACT_TYPES)
    plabel = _label(d["pre"], "")
    blocks = [
        {"type": "table", "title": f"Assigned vs called vs emailed ({plabel})", "rows": r1,
         "columns": [["label", "SDR"], ["assigned", "Assigned", "n", {"k": "lead"}], ["new", "New leads", "n", {"k": "lead", "age": "new"}],
                     ["old", "Old leads", "n", {"k": "lead", "age": "old"}], ["calls", "Calls", "n", {"k": "act", "typ": "c"}], ["called", "Leads called", "n", {"k": "act", "typ": "c", "u": "1"}],
                     ["emails", "Emails", "n", {"k": "act", "typ": "e"}], ["emailed", "Leads emailed", "n", {"k": "act", "typ": "e", "u": "1"}]],
         "help_cols": {"Assigned": "Leads assigned to the SDR in the period (lead source filter applies).",
                       "New leads": "Assigned in the period and also created in the period.",
                       "Old leads": "Assigned in the period but created before it (reassigned or older contacts).", "Calls": "Calls the SDR made in the period.",
                       "Leads called": "Different contacts the SDR called in the period.", "Emails": "One-to-one emails the SDR sent in the period.",
                       "Leads emailed": "Different contacts the SDR emailed in the period."},
         "help": "Everything is counted inside the period. Calls and emails can be to leads assigned earlier. The Lead source filter keeps only leads (and calls and emails to leads) from those sources."},
        {"type": "table", "title": "SDR activity", "rows": r5,
         "columns": [["label", "SDR"]] + [[t, tl[t], "n", {"k": "act", "typ": t}] for t in types] + [["all", "All activity", "n", {"k": "act"}], ["leads", "Leads worked (in progress)", "n", {"k": "act", "u": "1"}]],
         "help": "Calls, one-to-one emails, notes, WhatsApp, SMS and demo meetings by each SDR in the period. Use the Activity filter to pick which count; any of them puts a lead In progress.",
         "help_cols": {"Leads worked (in progress)": "Different contacts with at least one of the picked activities in the period."}},
        {"type": "table", "title": "Leads by lead source", "rows": r3,
         "columns": [["label", "Lead source"], ["total", "Assigned", "n", {}]] + [[k, l, "n", {"grp": k}] for k, l, _ in SDR_STAGES] + [["resp_h", "Avg response", "hours"]],
         "help": "Leads assigned in the period, by lead source, and the stage each is in now."},
        {"type": "table", "title": "Lead source assignment by SDR", "rows": r4,
         "columns": [["label", "Lead source"]] + [[f"o{i}", _owner_name(meta, o), "n", {"own": o}] for i, o in enumerate(sdr_cols)] + [["total", "Total", "n", {}]],
         "help": "How many leads from each source were assigned to each SDR in the period."},
        {"type": "table", "title": "Each SDR’s leads", "rows": r2,
         "columns": [["label", "SDR"], ["total", "Leads", "n", {}]] + [[k, l, "n", {"grp": k}] for k, l, _ in SDR_STAGES] + [["resp_h", "Avg response", "hours"]],
         "help": "Leads assigned in the period and the stage each is in now."},
    ]
    summary = [("n", len(L)), ("t", " leads assigned "), ("b", plabel), ("t", "; "), ("n", sum(1 for a in A if a[0] == "c")), ("t", " calls and "),
               ("n", sum(1 for a in A if a[0] == "e")), ("t", " emails by the SDR team.")]
    return {"id": "team", "title": "By SDR", "blocks": blocks}, d["filters"], summary


def _sdr_created_data(raw, args, today, cfg):
    """Leads by their create date, with SDR / create date / lead source / lead status filters (tab "By create date")."""
    meta = raw["meta"]
    leads = raw.get("sdr") or {}
    sdrs = _sdr_owner_ids(meta, cfg) | {r.get("owner") for r in leads.values() if r.get("owner")}
    opts = [[k, l.strip().capitalize()] for k, l in date_options("")]
    pre = args.get("kpre") if args.get("kpre") in {o[0] for o in opts} else "this_month"
    rng = period(args, "kpre", pre, today, cfg)
    who, src, sts = picked(args, "ksdr"), picked(args, "ksrc"), picked(args, "ksts")
    want = set(who) if who else sdrs
    ctx = sdr_context(raw)
    base = [(c, r) for c, r in leads.items() if r.get("owner") in want and in_range(r.get("created"), rng)]
    srcs = Counter(r.get("source") or "No source" for _, r in base)
    stc = Counter(r.get("status") or "No status" for _, r in base)
    filters = [{"key": "ksdr", "label": "SDR", "options": [_opt("", "All SDRs")] + sorted((_opt(o, _owner_name(meta, o)) for o in sdrs if o), key=lambda x: x[1]),
                "value": who, "multi": True, "tabs": ["created"]},
               date_filter("kpre", "Create date", opts, pre, args, tabs=["created"]),
               {"key": "ksrc", "label": "Lead source", "options": [_opt("", "Every lead source")] + [_opt(k, k) for k, _ in srcs.most_common()],
                "value": src, "multi": True, "tabs": ["created"]},
               {"key": "ksts", "label": "Lead status", "options": [_opt("", "Every lead status")] + [_opt(k, k) for k, _ in stc.most_common()],
                "value": sts, "multi": True, "tabs": ["created"]}]
    L = []
    for c, r in base:
        so, st = r.get("source") or "No source", r.get("status") or "No status"
        if (src and so not in src) or (sts and st not in sts):
            continue
        L.append({"id": c, "owner": r.get("owner"), "source": so, "status": st, "day": r.get("created"), "created": r.get("created"),
                  "group": sdr_stage(c, r.get("status"), ctx), "resp_ms": _first_response(r, ctx["times"].get(c)), "age": "new"})
    return {"filters": filters, "pre": pre, "L": L}


def _sdr_created_section(raw, args, today, cfg):
    meta = raw["meta"]
    d = _sdr_created_data(raw, args, today, cfg)
    L = d["L"]
    B = lambda **kw: D(bt="1", cr="1", k="lead", **kw)
    g = Counter(x["group"] for x in L)
    tone = {k: t for k, _, t in SDR_STAGES}

    def rows_by(key, label_of, drill_key):
        by = defaultdict(list)
        for x in L:
            by[x[key]].append(x)
        out = []
        for k, xs in sorted(by.items(), key=lambda kv: -len(kv[1])):
            c = Counter(x["group"] for x in xs)
            out.append({"label": label_of(k), "total": len(xs), **{s: c[s] for s, *_ in SDR_STAGES}, "resp_h": _hours(x["resp_ms"] for x in xs), "drill": B(**{drill_key: k})})
        if out:
            out.append({"label": "Total", "_total": True, "total": len(L), **{s: g[s] for s, *_ in SDR_STAGES}, "resp_h": _hours(x["resp_ms"] for x in L)})
        return out

    stage_cols = lambda first: [["label", first], ["total", "Leads", "n", {}]] + [[k, l, "n", {"grp": k}] for k, l, _ in SDR_STAGES] + [["resp_h", "Avg response", "hours"]]
    plabel = _label(d["pre"], "created")
    blocks = [
        {"type": "tiles", "title": f"Leads created ({plabel})", "tiles": [
            {"label": "Leads created", "value": len(L), "tone": "hero", "note": "Owned by the SDR team", "drill": B()}]
            + [{"label": l, "value": g[k], "tone": "ok" if k == "demo" else "warn" if k == "untouched" else None, "drill": B(grp=k),
                "note": f"{_pct(g[k], len(L)) or 0}% of leads"} for k, l, _ in SDR_STAGES]},
        {"type": "table", "title": "By SDR", "rows": rows_by("owner", lambda o: _owner_name(meta, o), "own"), "columns": stage_cols("SDR"),
         "help": "Leads created in the period, by contact owner, and the stage each is in now."},
        {"type": "table", "title": "By lead status", "rows": rows_by("status", lambda v: v, "sts"), "columns": stage_cols("Lead status")},
        {"type": "table", "title": "By lead source", "rows": rows_by("source", lambda v: v, "src"), "columns": stage_cols("Lead source")},
    ]
    summary = [("n", len(L)), ("t", " SDR leads created "), ("b", plabel), ("t", "; "), ("n", g["untouched"]), ("t", " still untouched, "),
               ("n", g["demo"]), ("t", " with a demo booked.")]
    return {"id": "created", "title": "By create date", "blocks": blocks}, d["filters"], summary


def _sdr_all_acts(raw, cfg):
    """Every SDR activity as (type, day, owner, contact): calls, 1-to-1 emails, notes, WhatsApp, SMS and SDR demo meetings."""
    meta = raw["meta"]
    ev, sdrs = sdr_events(raw, cfg)
    A, seen = [], set()
    for v in (raw.get("sdr_acts") or {}).values():
        if v[3]:
            if v[0] == "w":
                if (v[1], v[3][0], v[2]) in seen:
                    continue
                seen.add((v[1], v[3][0], v[2]))
            A.append((v[0], v[2], v[1], v[3][0]))
    users = meta.get("owner_users") or {}
    for t in (raw.get("wa_threads") or {}).values():
        for a in t.get("agent") or []:
            o, d, c = users.get(str(a[1])), (a[2] if len(a) > 2 else None), t.get("contact")
            if o in sdrs and d and c and (o, c, d) not in seen:
                seen.add((o, c, d))
                A.append(("w", d, o, c))
    for m, d, o, c in ev:
        if m == "meet" and d and c and o in sdrs:
            A.append(("m", d, o, c))
    return A, sdrs


SQ_PREV = {"today": "yesterday", "yesterday": "the day before", "this_week": "same point last week", "last_week": "the week before",
           "this_month": "same point last month", "last_month": "the month before", "this_year": "same point last year", "last_year": "the year before"}
# report number: (title, date word, which date counts leads, layout)
SQ_GROUPS = {1: ("Assigned leads by SDR", "Assigned", "assigned", "sdr"),
             2: ("SDR activity on all leads", "Activity", None, "act"),
             3: ("Assigned leads by lead source", "Assigned", "assigned", "src"),
             4: ("Lead source assignment by SDR", "Assigned", "assigned", "grid"),
             5: ("New leads by SDR (create date)", "Created", "created", "sdr"),
             6: ("New leads by lead source (create date)", "Created", "created", "src"),
             7: ("Lead source by SDR (create date)", "Created", "created", "grid")}
SQ_ORDER = [2, 1, 3, 4, 5, 6, 7]


def _sq_count(raw, cfg, rng, want, src, typ, A, leads, basis):
    """Leads assigned (or created) in rng, the owning SDR's activity on them in rng, and all SDR activity in rng."""
    src_of = lambda c: (leads.get(c) or {}).get("source") or "No source"
    src_ok = lambda c: not src or src_of(c) in src
    L = []
    ctx = sdr_context(raw)
    for c, r in leads.items():
        day = r.get("created") if basis == "created" else (r.get("assigned") or r.get("created"))
        if r.get("owner") in want and in_range(day, rng) and src_ok(c):
            L.append({"id": c, "owner": r["owner"], "source": src_of(c), "day": day, "created": r.get("created"), "assigned": r.get("assigned"),
                      "age": "new" if in_range(r.get("created"), rng) else "old",
                      "group": sdr_stage(c, r.get("status"), ctx), "resp_ms": _first_response(r, ctx["times"].get(c))})
    mine = {x["id"]: x["owner"] for x in L}
    AS = [a for a in A if mine.get(a[3]) == a[2] and in_range(a[1], rng)]
    types = [t for t, _ in ACT_TYPES if not typ or t in typ]
    AV = [a for a in A if a[2] in want and a[0] in types and in_range(a[1], rng) and src_ok(a[3])]
    return L, AS, AV, types


def _sdr_squad_data(raw, args, today, cfg, g, ov=None):
    """One SDR Team report with its own filters. ov = {"pre", "rng", "who"} uses the Overview's period and SDRs instead."""
    meta = raw["meta"]
    leads = raw.get("sdr") or {}
    A, sdrs = _sdr_all_acts(raw, cfg)
    title, verb, basis, _ = SQ_GROUPS[g]
    opts = [[k, l] for k, l in date_options(verb) if k != "any"]
    pk = f"t{g}pre"
    if ov:
        pre, rng, who, src, typ = ov["pre"], ov["rng"], ov["who"], [], []
    else:
        pre = args.get(pk) if args.get(pk) in {o[0] for o in opts} else "today"
        rng = period(args, pk, pre, today, cfg) or date_range("today", today, cfg["week_starts_on"])
        who, src = picked(args, f"t{g}sdr"), picked(args, f"t{g}src")
        typ = picked(args, f"t{g}act") if SQ_GROUPS[g][3] == "act" else []
    prng = _prev_range(pre, rng, today)
    want = set(who) if who else sdrs
    srcs = Counter(r.get("source") or "No source" for r in leads.values() if r.get("owner") in sdrs)
    filters = [date_filter(pk, f"{verb} date", opts, pre, args),
               {"key": f"t{g}sdr", "label": "SDR team", "options": [_opt("", "All SDRs")] + sorted((_opt(o, _owner_name(meta, o)) for o in sdrs if o), key=lambda x: x[1]),
                "value": who, "multi": True},
               {"key": f"t{g}src", "label": "Lead source", "options": [_opt("", "Every lead source")] + [_opt(k, k) for k, _ in srcs.most_common()],
                "value": src, "multi": True}]
    if SQ_GROUPS[g][3] == "act":
        filters.append({"key": f"t{g}act", "label": "Activity type", "options": [_opt("", "Any activity")] + [_opt(k, l) for k, l in ACT_TYPES], "value": typ, "multi": True})
    L, AS, AV, types = _sq_count(raw, cfg, rng, want, src, typ, A, leads, basis)
    pL, pAS, pAV, _ = _sq_count(raw, cfg, prng, want, src, typ, A, leads, basis)
    owner_of = lambda c: (leads.get(c) or {}).get("owner")
    return {"filters": filters, "pre": pre, "types": types, "L": L, "AS": AS, "AV": AV, "pL": pL, "pAS": pAS, "pAV": pAV, "owner_of": owner_of,
            "plabel": SQ_PREV.get(pre, "the previous period"), "basis": basis}


def _sq_group(raw, args, today, cfg, g, ov=None):
    """One SDR Team report as a card: filters, comparison tiles, and its table (folded away; tiles only on the Overview)."""
    meta = raw["meta"]
    tl = dict(ACT_TYPES)
    TY = [t for t, _ in ACT_TYPES]
    title, verb, basis, kind = SQ_GROUPS[g]
    d = _sdr_squad_data(raw, args, today, cfg, g, ov)
    B = lambda **kw: D(bt="1", tm="1", g=str(g), **({"ovp": "1"} if ov else {}), **kw)
    L, AS, AV, types, owner_of, pl = d["L"], d["AS"], d["AV"], d["types"], d["owner_of"], d["plabel"]
    created = basis == "created"
    noun = "created" if created else "assigned"

    def cmp_tile(label, cur, prev, drill, tone=None, help_=None):
        if prev:
            ch = round(100 * (cur - prev) / prev)
            note = f"{'+' if ch >= 0 else ''}{ch}% vs {prev:,} {pl}"
        else:
            note = f"{prev:,} {pl}"
        t = {"label": label, "value": cur, "note": note, "drill": drill}
        if tone:
            t["tone"] = tone
        if help_:
            t["help"] = help_
        return t

    lead_help = {"Assigned": "Leads assigned in the period.", "Created": "Leads created in the period (owned by the SDR team).",
                 "New leads": "Assigned in the period and also created in it.", "Old leads": "Assigned in the period but created before it.",
                 "Total activity": "All activity by the owning SDR on these leads, inside the period."}
    age_cols = [] if created else [["new", "New leads", "n", {"k": "lead", "age": "new"}], ["old", "Old leads", "n", {"k": "lead", "age": "old"}]]

    def lead_row(label, xs, acts, drill):
        c = Counter(a[0] for a in acts)
        return {"label": label, "assigned": len(xs), "new": sum(1 for x in xs if x["age"] == "new"), "old": sum(1 for x in xs if x["age"] == "old"),
                **{t: c[t] for t in TY}, "all": len(acts), "lc": len({a[3] for a in acts if a[0] == "c"}), "le": len({a[3] for a in acts if a[0] == "e"}), "drill": drill}

    def lead_tiles(short=False):
        pL, pAS = d["pL"], d["pAS"]
        new = lambda xs: sum(1 for x in xs if x["age"] == "new")
        tiles = [cmp_tile(f"Leads {noun}", len(L), len(pL), B(k="lead"), "hero")]
        if not created:
            tiles += [cmp_tile("New leads", new(L), new(pL), B(k="lead", age="new"), help_="Assigned in the period and also created in it."),
                      cmp_tile("Old leads", len(L) - new(L), len(pL) - new(pL), B(k="lead", age="old"), help_="Assigned in the period but created before it.")]
        if not short:
            tiles += [cmp_tile("Activity on these leads", len(AS), len(d["pAS"]), B(k="act", sc="as"),
                               help_="Calls, emails, notes, WhatsApp, SMS and demo meetings by the owning SDR on these leads, inside the period."),
                      cmp_tile("Leads worked", len({a[3] for a in AS}), len({a[3] for a in pAS}), B(k="act", sc="as", u="1"), help_="Leads with at least one activity in the period.")]
        return {"type": "tiles", "tiles": tiles}

    lead_cols = lambda first: [["label", first], ["assigned", "Created" if created else "Assigned", "n", {"k": "lead"}]] + age_cols + \
        [[t, tl[t], "n", {"k": "act", "sc": "as", "typ": t}] for t in TY] + [["all", "Total activity", "n", {"k": "act", "sc": "as"}],
                                                                          ["lc", "Leads called", "n", {"k": "act", "sc": "as", "typ": "c", "u": "1"}],
                                                                          ["le", "Leads emailed", "n", {"k": "act", "sc": "as", "typ": "e", "u": "1"}]]
    lead_help["Leads called"] = "Different leads with at least one call by their SDR in the period."
    lead_help["Leads emailed"] = "Different leads with at least one one-to-one email by their SDR in the period."
    owners = sorted({x["owner"] for x in L}, key=lambda o: _owner_name(meta, o))
    by_src = defaultdict(list)
    for x in L:
        by_src[x["source"]].append(x)
    plabel = _label(d["pre"], "")

    def progress(first, groups):
        """The stage each of these leads is in now, and the average time to the first SDR activity."""
        rows = []
        for label, xs, drill in groups:
            c = Counter(x["group"] for x in xs)
            rows.append({"label": label, "total": len(xs), **{k: c[k] for k, *_ in SDR_STAGES}, "resp_h": _hours(x["resp_ms"] for x in xs), "drill": drill})
        rows.sort(key=lambda x: -x["total"])
        if rows:
            c = Counter(x["group"] for x in L)
            rows.append({"label": "Total", "_total": True, "total": len(L), **{k: c[k] for k, *_ in SDR_STAGES}, "resp_h": _hours(x["resp_ms"] for x in L)})
        return {"type": "table", "title": f"Progress by {_lc(first) if first != 'SDR' else 'SDR'}", "rows": rows,
                "columns": [["label", first], ["total", "Leads", "n", {"k": "lead"}]] + [[k, l, "n", {"k": "lead", "grp": k}] for k, l, _ in SDR_STAGES]
                           + [["resp_h", "Avg response", "hours"]],
                "help": f"The stage each lead {noun} in the period is in now (Untouched, In progress, Demo booked, Follow up, Disqualified), and the average time from the lead being assigned to the SDR’s first activity."}
    if kind == "sdr":
        rows = sorted((lead_row(_owner_name(meta, o), [x for x in L if x["owner"] == o], [a for a in AS if a[2] == o], B(k="lead", own=o)) for o in owners),
                      key=lambda x: -x["assigned"])
        if rows:
            rows.append({**lead_row("Total", L, AS, None), "_total": True})
        tiles = lead_tiles()
        table = {"type": "table", "title": "By SDR", "rows": rows, "columns": lead_cols("SDR"), "help_cols": lead_help,
                 "help": f"{'Leads created in the period, by the SDR who owns them' if created else 'Leads assigned to each SDR in the period'}, and the calls, emails, notes, WhatsApp, SMS and demo meetings that SDR did on those leads inside the same period."}
        summ = f"{len(L):,} leads {noun} {plabel}; {len(AS):,} activities on them by their SDR."
        prog = progress("SDR", [(_owner_name(meta, o), [x for x in L if x["owner"] == o], B(k="lead", own=o)) for o in owners])
    elif kind == "act":
        rows = []
        for o in sorted({a[2] for a in AV}, key=lambda o: _owner_name(meta, o)):
            xs = [a for a in AV if a[2] == o]
            c = Counter(a[0] for a in xs)
            own = sum(1 for a in xs if owner_of(a[3]) == o)
            rows.append({"label": _owner_name(meta, o), **{t: c[t] for t in types}, "all": len(xs), "leads": len({a[3] for a in xs}),
                         "lc": len({a[3] for a in xs if a[0] == "c"}), "le": len({a[3] for a in xs if a[0] == "e"}),
                         "own": own, "other": len(xs) - own, "drill": B(k="act", sc="all", own=o)})
        rows.sort(key=lambda x: -x["all"])
        ownc = lambda xs: sum(1 for a in xs if owner_of(a[3]) == a[2])
        if rows:
            c = Counter(a[0] for a in AV)
            rows.append({"label": "Total", "_total": True, **{t: c[t] for t in types}, "all": len(AV), "leads": len({a[3] for a in AV}),
                         "lc": len({a[3] for a in AV if a[0] == "c"}), "le": len({a[3] for a in AV if a[0] == "e"}), "own": ownc(AV), "other": len(AV) - ownc(AV)})
        pAV = d["pAV"]
        tl_ = [cmp_tile("Total activity", len(AV), len(pAV), B(k="act", sc="all"), "hero"),
               cmp_tile("Leads worked", len({a[3] for a in AV}), len({a[3] for a in pAV}), B(k="act", sc="all", u="1"), help_="Different contacts with at least one activity."),
               cmp_tile("On their own leads", ownc(AV), ownc(pAV), B(k="act", sc="all", ow="own"), help_="Activity on contacts the SDR owns."),
               cmp_tile("On other leads", len(AV) - ownc(AV), len(pAV) - ownc(pAV), B(k="act", sc="all", ow="other"), help_="Activity on contacts owned by someone else, or by no one.")]
        pc, cc = Counter(a[0] for a in pAV), Counter(a[0] for a in AV)
        tl_ += [cmp_tile(tl[t], cc[t], pc[t], B(k="act", sc="all", typ=t)) for t in types]
        tiles = {"type": "tiles", "tiles": tl_}
        table = {"type": "table", "title": "By SDR", "rows": rows,
                 "columns": [["label", "SDR"]] + [[t, tl[t], "n", {"k": "act", "sc": "all", "typ": t}] for t in types]
                            + [["all", "Total activity", "n", {"k": "act", "sc": "all"}], ["leads", "Leads worked", "n", {"k": "act", "sc": "all", "u": "1"}]]
                            + ([["lc", "Leads called", "n", {"k": "act", "sc": "all", "typ": "c", "u": "1"}]] if "c" in types else [])
                            + ([["le", "Leads emailed", "n", {"k": "act", "sc": "all", "typ": "e", "u": "1"}]] if "e" in types else [])
                            + [["own", "On their own leads", "n", {"k": "act", "sc": "all", "ow": "own"}], ["other", "On other leads", "n", {"k": "act", "sc": "all", "ow": "other"}]],
                 "help": "Every activity each SDR did in the period, on any contact, whenever it was assigned.",
                 "help_cols": {"Leads worked": "Different contacts with at least one activity.", "Leads called": "Different contacts called at least once.",
                               "Leads emailed": "Different contacts sent at least one one-to-one email.", "On their own leads": "Activity on contacts the SDR owns.",
                               "On other leads": "Activity on contacts owned by someone else, or by no one."}}
        summ = f"{len(AV):,} SDR activities {plabel}; {len(AV) - ownc(AV):,} of them on other people’s leads."
    elif kind == "src":
        rows = []
        for sname, xs in sorted(by_src.items(), key=lambda kv: -len(kv[1])):
            ids = {x["id"] for x in xs}
            rows.append(lead_row(sname, xs, [a for a in AS if a[3] in ids], B(k="lead", src=sname)))
        if rows:
            rows.append({**lead_row("Total", L, AS, None), "_total": True})
        tiles = lead_tiles()
        table = {"type": "table", "title": "By lead source", "rows": rows, "columns": lead_cols("Lead source"), "help_cols": lead_help,
                 "help": f"Leads {noun} in the period by lead source, and their SDR’s activity on them inside the period."}
        summ = f"{len(L):,} leads {noun} {plabel} from {len(by_src):,} lead sources."
        prog = progress("Lead source", [(sn, xs, B(k="lead", src=sn)) for sn, xs in by_src.items()])
    else:
        rows = [{"label": sname, **{f"o{i}": sum(1 for x in xs if x["owner"] == o) for i, o in enumerate(owners)}, "total": len(xs),
                 "new": sum(1 for x in xs if x["age"] == "new"), "old": sum(1 for x in xs if x["age"] == "old"), "drill": B(k="lead", src=sname)}
                for sname, xs in sorted(by_src.items(), key=lambda kv: -len(kv[1]))]
        if rows:
            rows.append({"label": "Total", "_total": True, **{f"o{i}": sum(1 for x in L if x["owner"] == o) for i, o in enumerate(owners)}, "total": len(L),
                         "new": sum(1 for x in L if x["age"] == "new"), "old": sum(1 for x in L if x["age"] == "old")})
        tiles = lead_tiles(short=True)
        table = {"type": "table", "title": "Lead source by SDR", "rows": rows, "help_cols": lead_help,
                 "columns": [["label", "Lead source"]] + [[f"o{i}", _owner_name(meta, o), "n", {"k": "lead", "own": o}] for i, o in enumerate(owners)]
                            + [["total", "Total", "n", {"k": "lead"}]] + age_cols,
                 "help": f"How many leads from each source {'were created for' if created else 'went to'} each SDR in the period."}
        summ = f"{len(L):,} leads {noun} {plabel} across {len(owners):,} SDRs."
    if ov:
        link = {"tab": "steam", "anchor": f"sq{g}", "label": "Show more", "params": ov["params"](g)}
        return {"type": "group", "id": f"ovsq{g}", "title": title, "summary": summ, "blocks": [tiles], "link": link}, d
    src_prog = progress("Lead source", [(sn, xs, B(k="lead", src=sn)) for sn, xs in by_src.items()])  # how each lead source is doing
    inner = [tiles, table] + ([prog, src_prog] if kind == "sdr" else [prog] if kind == "src" else [src_prog] if kind == "grid" else [])
    return {"type": "group", "id": f"sq{g}", "title": title, "summary": summ, "filters": d["filters"], "blocks": inner, "fold": "Show table"}, d


def _sdr_squad_section(raw, args, today, cfg):
    groups, ds = [], {}
    for g in SQ_ORDER:
        blk, ds[g] = _sq_group(raw, args, today, cfg, g)
        groups.append(blk)
    d1, d2 = ds[1], ds[2]
    summary = [("n", len(d1["L"])), ("t", " leads assigned "), ("b", _label(d1["pre"], "")), ("t", "; "), ("n", len(d2["AV"])), ("t", " SDR activities "),
               ("b", _label(d2["pre"], "")), ("t", ". Each report has its own filters; click Show table to open its table.")]
    return {"id": "steam", "title": "SDR Team", "blocks": groups}, [], summary


def _sdr_squad_overview_blocks(raw, args, today, cfg, pre, rng, pick):
    """The SDR Team reports' tiles on the Overview, for the Overview's period and SDRs, each with a Show more link to the full report."""
    def params(g):
        p = {f"t{g}pre": pre, f"t{g}sdr": "|".join(pick)}
        if pre == "custom":
            p[f"t{g}pre_from"], p[f"t{g}pre_to"] = str(args.get("ppre_from") or ""), str(args.get("ppre_to") or "")
        return p
    ov = {"pre": pre, "rng": rng, "who": pick, "params": params}
    out = [{"type": "message", "text": "SDR Team reports for the period and SDRs picked above. Click Show more on any of them to open the full report with its table."}]
    for g in SQ_ORDER:
        out.append(_sq_group(raw, args, today, cfg, g, ov)[0])
    return out


def sdr_team_drill(raw, args, spec, page, cfg):
    today = datetime.now(ZoneInfo(cfg["timezone"])).date()
    meta = raw["meta"]
    if spec.get("tm") == "1":
        g = int(spec.get("g")) if str(spec.get("g") or "") in {str(k) for k in SQ_GROUPS} else 1
        ov = None
        if spec.get("ovp") == "1":  # opened from the Overview: same period and SDRs as the Overview
            opts = [o[0] for o in date_options("") if o[0] != "any"]
            pre = args.get("ppre") if args.get("ppre") in opts else "this_week"
            ov = {"pre": pre, "rng": period(args, "ppre", pre, today, cfg) or date_range("this_week", today, cfg["week_starts_on"]), "who": picked(args, "sdrs")}
        d = _sdr_squad_data(raw, args, today, cfg, g, ov)
        tl = dict(ACT_TYPES)
        if spec.get("k") == "act":
            xs = d["AS"] if spec.get("sc") == "as" else d["AV"]
            if spec.get("sc") == "as":
                ids = {x["id"] for x in d["L"] if (not spec.get("own") or x["owner"] == spec["own"]) and (not spec.get("src") or x["source"] == spec["src"])
                       and (not spec.get("age") or x["age"] == spec["age"])}
                xs = [a for a in xs if a[3] in ids]
            elif spec.get("own"):
                xs = [a for a in xs if a[2] == spec["own"]]
            if spec.get("typ"):
                xs = [a for a in xs if a[0] == spec["typ"]]
            if spec.get("ow"):
                xs = [a for a in xs if (d["owner_of"](a[3]) == a[2]) == (spec["ow"] == "own")]
            if spec.get("u") == "1":
                firsts = {}
                for a in sorted(xs, key=lambda a: a[1], reverse=True):
                    firsts.setdefault(a[3], a)
                xs = list(firsts.values())
            xs = sorted(xs, key=lambda a: a[1], reverse=True)
            items = [{"id": a[3], "day": a[1], "what": tl.get(a[0], a[0]), "sdr": _owner_name(meta, a[2]), "lowner": _owner_name(meta, d["owner_of"](a[3]))} for a in xs]
            cols = [["day", "Date"], ["what", "Activity"], ["sdr", "By SDR"], ["lowner", "Contact owner"]]
        else:
            worked = {a[3] for a in d["AS"]}
            xs = [x for x in d["L"] if (not spec.get("own") or x["owner"] == spec["own"]) and (not spec.get("src") or x["source"] == spec["src"])
                  and (not spec.get("age") or x["age"] == spec["age"]) and (spec.get("nw") != "1" or x["id"] not in worked)
                  and (not spec.get("grp") or x["group"] == spec["grp"])]
            xs.sort(key=lambda x: x["day"] or "", reverse=True)
            stl = {k: l for k, l, _ in SDR_STAGES}
            items = [{"id": x["id"], "assigned": x.get("assigned") or "—", "created": x["created"], "sdr": _owner_name(meta, x["owner"]), "source": x["source"],
                      "age": "New" if x["age"] == "new" else "Old", "stage": stl.get(x["group"], "—"),
                      "resp": f"{round(x['resp_ms'] / 3_600_000, 1)} h" if x.get("resp_ms") else "—"} for x in xs]
            cols = ([["created", "Created"], ["assigned", "Assigned"]] if d["basis"] == "created" else [["assigned", "Assigned"], ["created", "Created"], ["age", "New / old"]]) \
                + [["sdr", "SDR"], ["source", "Lead source"], ["stage", "Stage now"], ["resp", "First response"]]
        start = max(0, page) * PAGE
        return {"total": len(items), "page": page, "pages": (len(items) + PAGE - 1) // PAGE, "items": items[start:start + PAGE], "sorted": True,
                "note": "Newest first.", "columns": cols}
    if spec.get("cr") == "1":
        cd = _sdr_created_data(raw, args, today, cfg)
        stages = {k: l for k, l, _ in SDR_STAGES}
        xs = [x for x in cd["L"] if (not spec.get("own") or x["owner"] == spec["own"]) and (not spec.get("src") or x["source"] == spec["src"])
              and (not spec.get("sts") or x["status"] == spec["sts"]) and (not spec.get("grp") or x["group"] == spec["grp"])]
        xs.sort(key=lambda x: x["day"] or "", reverse=True)
        items = [{"id": x["id"], "created": x["created"], "sdr": _owner_name(meta, x["owner"]), "source": x["source"], "status": x["status"],
                  "stage": stages.get(x["group"], "—"), "resp": f"{round(x['resp_ms'] / 3_600_000, 1)} h" if x["resp_ms"] else "—"} for x in xs]
        start = max(0, page) * PAGE
        return {"total": len(items), "page": page, "pages": (len(items) + PAGE - 1) // PAGE, "items": items[start:start + PAGE], "sorted": True,
                "note": "Newest first.", "columns": [["created", "Created"], ["sdr", "SDR"], ["source", "Lead source"], ["status", "Lead status"],
                                                     ["stage", "Stage"], ["resp", "First response"]]}
    d = _sdr_team_data(raw, args, today, cfg)
    stages = {k: l for k, l, _ in SDR_STAGES}
    tl = dict(ACT_TYPES)
    if spec.get("k") == "act":
        types = [spec["typ"]] if spec.get("typ") else [t for t, _ in ACT_TYPES if not d["typ"] or t in d["typ"]]
        xs = [a for a in d["A"] if a[0] in types and (not spec.get("own") or a[2] == spec["own"])]
        if spec.get("u") == "1":  # one row per contact
            firsts = {}
            for a in sorted(xs, key=lambda a: a[1], reverse=True):
                firsts.setdefault(a[3], a)
            xs = list(firsts.values())
        xs.sort(key=lambda a: a[1], reverse=True)
        items = [{"id": a[3], "day": a[1], "what": tl.get(a[0], a[0]), "sdr": _owner_name(meta, a[2])} for a in xs]
        cols = [["day", "Date"], ["what", "Activity"], ["sdr", "SDR"]]
    else:
        xs = [x for x in d["L"] if (not spec.get("own") or x["owner"] == spec["own"]) and (not spec.get("src") or x["source"] == spec["src"])
              and (not spec.get("grp") or x["group"] == spec["grp"]) and (not spec.get("age") or x["age"] == spec["age"])]
        xs.sort(key=lambda x: x["day"], reverse=True)
        items = [{"id": x["id"], "day": x["day"], "created": x["created"], "sdr": _owner_name(meta, x["owner"]), "source": x["source"], "stage": stages.get(x["group"], "—"),
                  "resp": f"{round(x['resp_ms'] / 3_600_000, 1)} h" if x["resp_ms"] else "—"} for x in xs]
        cols = [["day", "Assigned"], ["created", "Created"], ["sdr", "SDR"], ["source", "Lead source"], ["stage", "Stage"], ["resp", "First response"]]
    start = max(0, page) * PAGE
    return {"total": len(items), "page": page, "pages": (len(items) + PAGE - 1) // PAGE, "items": items[start:start + PAGE], "sorted": True,
            "note": "Newest first.", "columns": cols}


def compute_sdr(raw, args, today, cfg):
    meta = raw["meta"]
    rows, filters, cpre, apre = filter_sdr(raw, args, today, cfg)
    for f in filters:
        f["hide_tabs"] = ["meetings"]
    ov_sec, ov_filters, ov_summary, _ = _sdr_overview(raw, args, today, cfg)
    sq_sec, sq_filters, sq_summary = _sdr_squad_section(raw, args, today, cfg)
    inc_sec, inc_filters, inc_summary = _sdr_incentive_section(raw, args, today, cfg)
    tk_grp = _sdr_tasks_group(raw, args, today, cfg)
    tk_sec = {"id": "tasks", "title": "SDR Tasks", "blocks": [tk_grp] + ([_sdr_tasks_group(raw, args, today, cfg, pk, part)
                                                                        for pk, part in (("tks", "sdr"), ("tkc", "csrc"), ("tkl", "lsrc"), ("tka", "asdr"), ("tkb", "alsrc"))]
                                                                       if tk_grp.get("filters") else [])}
    tk_summary = [("t", tk_grp.get("summary") or "")]
    for f in filters:
        f["hide_tabs"] = ["meetings", "overview", "team", "created", "steam", "incentive", "tasks"]
    filters = ov_filters + sq_filters + inc_filters + filters
    groups = Counter(r["group"] for r in rows)
    tiers = Counter(r["tier"] for r in rows)
    resp = _hours(r["resp_ms"] for r in rows)
    per = defaultdict(list)
    for r in rows:
        per[r["owner"]].append(r)
    team = []
    for oid, rs in per.items():
        g = Counter(r["group"] for r in rs)
        team.append({"label": _owner_name(meta, oid), "total": len(rs), **{k: g[k] for k, *_ in SDR_STAGES}, "resp_h": _hours(r["resp_ms"] for r in rs), "drill": D(owner=oid)})
    team.sort(key=lambda x: -x["total"])
    if team:  # the team’s average response, not a sum
        team.append({"label": "Total", "_total": True, "total": len(rows), **{k: groups[k] for k, *_ in SDR_STAGES}, "resp_h": resp})

    return {
        "filters": filters,
        "summary": [("n", len(rows)), ("t", " leads were created "), ("b", _label(cpre, "created")), ("t", " and assigned "), ("b", _label(apre, "assigned")),
                    ("t", " to the SDR team. "), ("n", groups["untouched"]), ("t", " are still untouched and "), ("n", groups["demo"]), ("t", " have a demo booked.")],
        "sections": [
            ov_sec,
            sq_sec,
            tk_sec,
            inc_sec,
        ],
        "summary_by_tab": {"overview": ov_summary, "steam": sq_summary, "tasks": tk_summary, "incentive": inc_summary},
        "notes": ["Overview: every number is counted on its own date (assigned, call, email, meeting booked, deal entered the stage) inside the picked period, for the picked SDRs. Other tabs use the lead create and assign dates.",
                  "Leads are contacts whose owner’s main HubSpot team is SDRs, created in the picked create-date range and, if picked, assigned in the assign-date range.",
                  "Each lead is in one stage, checked in this order: Disqualified (Lead Status NQL, Not Interested, Demo Lost, Close Lost, Incomplete Contact Details, Third Call Done, No Answer, Unresponsive, Exhausted, Wrong Number, ANB Rejected); Follow up (Lead Status Follow Up, or a deal in Demo Scheduled or No Show); Demo booked (an SDR demo meeting booked on or before the day the first deal was created, or with no deal yet, as in the Meetings report); In progress (a call, one-to-one email, note, WhatsApp, SMS or demo meeting by the SDR team); Untouched (none of these).",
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
        "owner": ([_opt("", "All deal owners")] + sorted((_opt(o or "__none__", _owner_name(meta, o)) for o in owners), key=lambda x: x[1]), "Deal owner"),
        "source": (_choices(Counter(r["source"] for r in base), "All lead sources", "No source"), "Lead source"),
        "contact_owner": (_choices(Counter(r["contact_owner"] for r in base), "All contact owners", "No contact owner"), "Contact owner"),
        "stage": ([_opt("", "All stages")] + [_opt(sid or "__none__", f"{stage_label(sid)} ({stages.get(sid, {}).get('pipeline', '—')})" if sid else "No stage")
                                             for sid in sorted({r["stage_id"] for r in base}, key=lambda s: (stages.get(s, {}).get("pipeline", ""), stages.get(s, {}).get("order", 99)))], "Deal stage"),
        "tier": ([_opt("", "All tiers"), _opt("KA", "KA"), _opt("SMB", "SMB"), _opt("__none__", "No tier")], "Client tier"),
    }
    field = {"owner": "owner", "source": "source", "contact_owner": "contact_owner", "stage": "stage_id", "tier": "tier"}
    rows = base
    for key, (opts, label) in picks.items():
        val = picked(args, key)
        filters.append({"key": key, "label": label, "options": opts, "value": val, "multi": True, "hide_tabs": ["overview"]})
        rows = [r for r in rows if _match(r[field[key]], val)]
    return rows, filters, cpre, apre


BD_OV = [("deals", "Deals created", "slate"), ("calls", "Calls", "slate"), ("emails", "Emails", "slate"), ("wa", "WhatsApp", "slate"), ("notes", "Notes", "slate"),
         ("meet", "Meetings", "ok"), ("booked", "Demos scheduled", "slate"), ("noshow", "No show", "bad"), ("delivered", "Demos delivered", "ok"),
         ("won", "Won", "ok"), ("lost", "Lost", "bad")]
BD_OV_HELP = {
    "deals": "Deals owned by the BD, counted on the day they were created.",
    "calls": "Calls the BD logged on a deal, on the call’s date.",
    "emails": "One-to-one emails the BD sent from their own email domain, logged on a deal. Sequence and automated emails aren’t counted.",
    "wa": "WhatsApp messages the BD logged on a deal, once per deal per day.",
    "notes": "Notes the BD wrote on a deal, on the note’s date.",
    "meet": "Meetings the BD owns that are linked to a deal, on the meeting’s date.",
    "booked": "The BD’s deals that entered Demo Scheduled in the period.",
    "noshow": "The BD’s deals that entered No Show in the period.",
    "delivered": "The BD’s deals that entered Demo Delivered (or Demo Delivered (Partners)) in the period.",
    "won": "The BD’s deals that closed in a won stage in the period (by Close date).",
    "lost": "The BD’s deals that closed in a lost stage in the period (by Close date).",
}
_BD_CACHE = {}
BD_DEMO = ["Demo Scheduled", "No Show", "Demo Delivered", "Negotiation", "Long-Term Nurture", "Demo Lost", "Demo Won"]
BD_ONB = ["Account Created", "KYB Complete/Pending Approval", "KYB Approved", "Card Order", "Wallet Top Up", "Active Customer / First Transaction made"]
BD_AFTER_ACCOUNT = BD_ONB + ["ANB/AML/KYB Rejected", "KYB Suspended"]  # stages a deal only reaches after its account was created


def _norm_label(x):
    return " ".join(str(x or "").split()).lower()


def _bd_stage_ids(meta, labels, pipe="BD"):
    """Stage ids of the given labels in a pipeline, in the given order."""
    st = meta.get("stages") or {}
    out = []
    for l in labels:
        out += [sid for sid, x in st.items() if _norm_label(x.get("label")) == _norm_label(l) and (x.get("pipeline") in (pipe, None))]
    return out


def _bd_cohort(raw, cfg, want, rng):
    """The BDs’ deals created in the period, with how far each got: had a demo, won the demo, account created, first transaction."""
    meta = raw["meta"]
    won_ids = set(_bd_stage_ids(meta, ["Demo Won"] + BD_AFTER_ACCOUNT))
    acc_ids = set(_bd_stage_ids(meta, BD_AFTER_ACCOUNT))
    act_ids = set(_bd_stage_ids(meta, ["Active Customer / First Transaction made"]))
    out = []
    for did, d in (raw.get("bdm") or {}).items():
        if d.get("owner") not in want or not in_range(d.get("created"), rng):
            continue
        sid = d.get("stage_id")
        out.append({"id": did, "owner": d["owner"], "demo": bool((d.get("entered") or {}).get("booked")) or sid in won_ids,
                    "won": sid in won_ids, "acc": sid in acc_ids, "active": sid in act_ids})
    return out


def bd_events(raw, cfg):
    """Every BD event as (metric, day, owner, deal id). Everything points at a deal."""
    key = (id(raw), raw.get("synced_at"))
    if _BD_CACHE.get("key") == key:
        return _BD_CACHE["ev"], _BD_CACHE["bds"]
    meta = raw["meta"]
    deals = raw.get("bdm") or {}
    team = str((cfg.get("teams") or {}).get("bdm") or "")
    bds = _bd_owner_ids(meta) | {d.get("owner") for d in deals.values() if d.get("owner") and d.get("team") == team}
    bds.discard(None)
    ev = []
    for did, d in deals.items():
        o = d.get("owner")
        if o not in bds:
            continue
        ev.append(("deals", d.get("created"), o, did))
        ent = d.get("entered") or {}
        for k in ("booked", "noshow", "delivered"):
            if ent.get(k):
                ev.append((k, ent[k], o, did))
        if d.get("closed_on") and (d.get("won") or d.get("lost")):
            ev.append(("won" if d.get("won") else "lost", d["closed_on"], o, did))
    seen = set()
    for v in (raw.get("bd_acts") or {}).values():
        t, owner, day, dids = v[0], v[1], v[2], v[3]
        if not dids or t not in ("c", "e", "n", "w", "m"):
            continue
        if t == "w":
            k = (owner, dids[0], day)
            if k in seen:
                continue
            seen.add(k)
        ev.append(({"c": "calls", "e": "emails", "n": "notes", "w": "wa", "m": "meet"}[t], day, owner, dids[0]))
    _BD_CACHE.update(key=key, ev=ev, bds=bds)
    return ev, bds


def _bd_overview(raw, args, today, cfg):
    meta = raw["meta"]
    deals = raw.get("bdm") or {}
    ev, bds = bd_events(raw, cfg)
    opts = [[k, l.strip().capitalize()] for k, l in date_options("") if k != "any"]
    pre = args.get("bpre") if args.get("bpre") in {o[0] for o in opts} else "this_week"
    rng = period(args, "bpre", pre, today, cfg) or date_range("this_week", today, cfg["week_starts_on"])
    prng = _prev_range(pre, rng, today)
    pick = picked(args, "bds")
    owners = sorted(bds, key=lambda o: _owner_name(meta, o))
    filters = [{"key": "bds", "label": "BD", "options": [_opt("", "All BDs")] + [_opt(o, _owner_name(meta, o)) for o in owners],
                "value": pick, "multi": True, "tabs": ["overview"]},
               date_filter("bpre", "Period", opts, pre, args, tabs=["overview"])]
    want = set(pick) if pick else bds
    cur, prev = defaultdict(Counter), Counter()
    for m, day, owner, _ in ev:
        if owner not in want or not day:
            continue
        if in_range(day, rng):
            cur[owner][m] += 1
        elif in_range(day, prng):
            prev[m] += 1
    tot = Counter()
    for c in cur.values():
        tot.update(c)
    O = lambda **kw: D(bov="1", **kw)
    plabel = SQ_PREV.get(pre, "the previous period")

    def note(k):
        p, c = prev[k], tot[k]
        if not p:
            return f"{p:,} {plabel}"
        ch = round(100 * (c - p) / p)
        return f"{'+' if ch >= 0 else ''}{ch}% vs {p:,} {plabel}"
    shown = tot["noshow"] + tot["delivered"]
    closed = tot["won"] + tot["lost"]
    tiles = [{"label": l, "value": tot[k], "drill": O(m=k), "note": note(k), "help": BD_OV_HELP[k],
              **({"tone": "hero"} if k == "deals" else {"tone": "ok"} if k in ("delivered", "won") else {"tone": "bad"} if k in ("noshow", "lost") else {})} for k, l, _ in BD_OV]
    tiles.append({"label": "Demo show-up rate", "value": round(100 * tot["delivered"] / shown, 1) if shown else None, "fmt": "pct",
                  "note": "Delivered ÷ (delivered + no show)", "help": "Of the deals that reached Demo Delivered or No Show in the period, the share delivered."})
    tiles.append({"label": "Win rate", "value": round(100 * tot["won"] / closed, 1) if closed else None, "fmt": "pct",
                  "note": "Won ÷ (won + lost)", "help": "Of the deals closed in the period, the share won."})
    table = [{"label": _owner_name(meta, o), **{k: cur[o][k] for k, *_ in BD_OV}, "drill": O(own=o)} for o in want if sum(cur[o].values())]
    table.sort(key=lambda r: (-r["deals"], -r["calls"], r["label"]))
    if table:
        table.append({"label": "Total", "_total": True, **{k: tot[k] for k, *_ in BD_OV}})
    by_src = defaultdict(Counter)
    for m, day, owner, did in ev:
        if owner in want and day and in_range(day, rng):
            by_src[(deals.get(did) or {}).get("source") or "No source"][m] += 1
    src_table = sorted(({"label": k, **{m: c[m] for m, *_ in BD_OV}, "drill": O(src=k)} for k, c in by_src.items()), key=lambda r: (-r["deals"], -r["calls"], r["label"]))
    if src_table:
        src_table.append({"label": "Total", "_total": True, **{k: tot[k] for k, *_ in BD_OV}})
    blocks = [
        {"type": "tiles", "title": "What the BD team did", "tiles": tiles},
        {"type": "table", "title": "By BD", "fold": "Show more: by BD", "fold_key": "bov-by-bd",
         "columns": [["label", "BD"]] + [[k, l, "n", {"m": k}] for k, l, _ in BD_OV], "rows": table, "help_cols": {l: BD_OV_HELP[k] for k, l, _ in BD_OV}},
        {"type": "table", "title": "By lead source", "fold": "Show more: by lead source", "fold_key": "bov-by-src",
         "columns": [["label", "Lead source"]] + [[k, l, "n", {"m": k}] for k, l, _ in BD_OV], "rows": src_table,
         "help_cols": {l: BD_OV_HELP[k] for k, l, _ in BD_OV}, "help": "The same numbers by the deal’s Lead source."},
    ]
    stg = meta.get("stages") or {}

    def snapshot(title, labels, key, help_):
        """Where the BDs’ deals are right now, one column per stage."""
        sids = _bd_stage_ids(meta, labels)
        idx = {sid: i for i, sid in enumerate(sids)}
        per = defaultdict(Counter)
        for d in deals.values():
            if d.get("owner") in want and d.get("stage_id") in idx:
                per[d["owner"]][labels[[_norm_label(l) for l in labels].index(_norm_label(stg[d["stage_id"]]["label"]))]] += 1
        rows = sorted(({"label": _owner_name(meta, o), "total": sum(c.values()), **{f"s{i}": c[l] for i, l in enumerate(labels)}, "drill": O(snap=key, own=o)}
                       for o, c in per.items()), key=lambda r: -r["total"])
        if rows:
            t = Counter()
            for c in per.values():
                t.update(c)
            rows.append({"label": "Total", "_total": True, "total": sum(t.values()), **{f"s{i}": t[l] for i, l in enumerate(labels)}})
        return {"type": "table", "title": title, "fold": f"Show more: {title.lower()}", "fold_key": f"bov-{key}", "rows": rows,
                "columns": [["label", "BD"], ["total", "Total deals", "n", {}]] + [[f"s{i}", l, "n", {"sl": l}] for i, l in enumerate(labels)],
                "help": help_}
    blocks.append(snapshot("Deals in demo", BD_DEMO, "demo",
                           "The BD’s deals in the BD pipeline that are in a demo stage right now, from Demo Scheduled to Demo Won. The Period doesn’t apply: this is where they are today."))
    blocks.append(snapshot("Deals in onboarding", BD_ONB, "onb",
                           "The BD’s deals in the BD pipeline that are onboarding right now, from Account Created to Active Customer / First Transaction made. The Period doesn’t apply."))
    # who is the top BD: activity, demo won rate, account to first transaction rate
    coh = _bd_cohort(raw, cfg, want, rng)
    rk = []
    for o in want:
        xs = [x for x in coh if x["owner"] == o]
        acts = sum(cur[o][k] for k in ("calls", "emails", "wa", "notes", "meet"))
        if not xs and not acts:
            continue
        dm, wn, ac, av = (sum(1 for x in xs if x[k]) for k in ("demo", "won", "acc", "active"))
        rk.append({"label": _owner_name(meta, o), "acts": acts, "deals": len(xs), "demo": dm, "won": wn, "wrate": round(100 * wn / dm, 1) if dm else None,
                   "acc": ac, "active": av, "arate": round(100 * av / ac, 1) if ac else None, "drill": O(rk="deals", own=o)})
    top = lambda k: max((r for r in rk if r[k] is not None and not r.get("_total")), key=lambda r: r[k], default=None)
    rk.sort(key=lambda r: (-(r["wrate"] or 0), -r["active"], -r["acts"]))
    if rk:
        T = lambda k: sum(r[k] for r in rk)
        rk.append({"label": "Total", "_total": True, "acts": T("acts"), "deals": T("deals"), "demo": T("demo"), "won": T("won"),
                   "wrate": round(100 * T("won") / T("demo"), 1) if T("demo") else None, "acc": T("acc"), "active": T("active"),
                   "arate": round(100 * T("active") / T("acc"), 1) if T("acc") else None})
    tops = [("acts", "Top BD by activity", "activities", None), ("active", "Top BD by active transactions", "deals with a first transaction", None),
            ("wrate", "Top BD by demo won rate", "of demos won", "pct"), ("arate", "Top BD by account → first transaction", "of accounts transacting", "pct")]
    tt = []
    for k, l, unit, fmt in tops:
        r = top(k)
        tt.append({"label": l, "value": r["label"] if r else "—", "fmt": "text",
                   "note": (f"{r[k]}% {unit}" if fmt == "pct" else f"{r[k]:,} {unit}") if r else "No data yet"})
    blocks.append({"type": "group", "id": "bdrank", "title": "Who is the top BD", "fold": "Show more",
                   "summary": f"Deals created {_label(pre, '')} by each BD, how far they got, and the BD’s activity in the same period.",
                   "blocks": [{"type": "tiles", "tiles": tt},
                              {"type": "table", "title": "BD ranking", "rows": rk,
                               "columns": [["label", "BD"], ["acts", "Activities", "n"], ["deals", "Deals created", "n", {"rk": "deals"}], ["demo", "Had a demo", "n", {"rk": "demo"}],
                                           ["won", "Demo won", "n", {"rk": "won"}], ["wrate", "Demo → won", "pct"], ["acc", "Account created", "n", {"rk": "acc"}],
                                           ["active", "First transaction", "n", {"rk": "active"}], ["arate", "Account → first transaction", "pct"]],
                               "help_cols": {"Activities": "Calls, emails, WhatsApp, notes and meetings the BD logged on deals in the period.",
                                             "Had a demo": "Deals created in the period that entered Demo Scheduled (or got further).",
                                             "Demo won": "Of those, deals now in Demo Won or any later stage (Account Created onwards).",
                                             "Demo → won": "Demo won ÷ had a demo.",
                                             "Account created": "Deals now in Account Created or any later stage.",
                                             "First transaction": "Deals now in Active Customer / First Transaction made.",
                                             "Account → first transaction": "First transaction ÷ account created."},
                               "help": "Deals created in the Period by each BD, and how far they have got today. Sorted by demo won rate, then first transactions, then activity."}]})
    if meta.get("bd_act_error"):
        blocks.insert(0, {"type": "message", "tone": "error", "text": f"BD calls, emails, notes, WhatsApp or meetings couldn’t be read from HubSpot: {meta['bd_act_error']}"})
    elif "bd_acts" not in raw:
        blocks.insert(0, {"type": "message", "tone": "warn", "text": "BD calls, emails, notes, WhatsApp and meetings are read on the next pull."})
    summary = [("n", tot["deals"]), ("t", " deals created, "), ("n", tot["calls"]), ("t", " calls, "), ("n", tot["meet"]), ("t", " meetings, "),
               ("n", tot["delivered"]), ("t", " demos delivered and "), ("n", tot["won"]), ("t", " won "), ("b", _label(pre, "")), ("t", ".")]
    return {"id": "overview", "title": "Overview", "blocks": blocks}, filters, summary, rng


def bd_ov_drill(raw, args, spec, page, cfg):
    """The deals behind a number on the BD Overview."""
    today = datetime.now(ZoneInfo(cfg["timezone"])).date()
    meta = raw["meta"]
    deals = raw.get("bdm") or {}
    stages = meta.get("stages") or {}
    _, _, _, rng = _bd_overview(raw, args, today, cfg)
    ev, bds = bd_events(raw, cfg)
    pick = picked(args, "bds")
    want = {spec["own"]} if spec.get("own") else (set(pick) if pick else bds)
    if spec.get("snap") or spec.get("rk"):
        if spec.get("snap"):
            labels = BD_DEMO if spec["snap"] == "demo" else BD_ONB
            if spec.get("sl"):
                labels = [spec["sl"]]
            sids = set(_bd_stage_ids(meta, labels))
            xs = [(did, d) for did, d in deals.items() if d.get("owner") in want and d.get("stage_id") in sids]
        else:
            k = spec["rk"]
            ok = {x["id"] for x in _bd_cohort(raw, cfg, want, rng) if k == "deals" or x[k]}
            xs = [(did, deals[did]) for did in ok]
        xs.sort(key=lambda t: t[1].get("created") or "", reverse=True)
        items = [{"id": did, "kind": "deal", "day": d.get("created"), "bd": _owner_name(meta, d.get("owner")), "pipeline": d.get("pipeline") or "—",
                  "stage": (stages.get(d.get("stage_id") or "") or {}).get("label", "—")} for did, d in xs]
        start = max(0, page) * PAGE
        return {"total": len(items), "page": page, "pages": (len(items) + PAGE - 1) // PAGE, "items": items[start:start + PAGE], "sorted": True,
                "note": "Deals, newest first.", "columns": [["day", "Created"], ["bd", "BD"], ["pipeline", "Pipeline"], ["stage", "Stage now"]]}
    rows = [e for e in ev if e[2] in want and e[1] and in_range(e[1], rng) and (not spec.get("m") or e[0] == spec["m"])
            and (not spec.get("src") or ((deals.get(e[3]) or {}).get("source") or "No source") == spec["src"])]
    rows.sort(key=lambda e: e[1], reverse=True)
    labels = {k: l for k, l, _ in BD_OV}
    items = [{"id": e[3], "kind": "deal", "day": e[1], "what": labels[e[0]], "bd": _owner_name(meta, e[2]),
              "pipeline": (deals.get(e[3]) or {}).get("pipeline") or "—",
              "stage": (stages.get((deals.get(e[3]) or {}).get("stage_id") or "") or {}).get("label", "—")} for e in rows]
    start = max(0, page) * PAGE
    return {"total": len(items), "page": page, "pages": (len(items) + PAGE - 1) // PAGE, "items": items[start:start + PAGE], "sorted": True,
            "note": "Deals, newest first. An activity shows the deal it was logged on.",
            "columns": [["day", "Date"], ["what", "What"], ["bd", "BD"], ["pipeline", "Pipeline"], ["stage", "Stage now"]]}


def _bd_pipeline_section(meta, rows, pipe, amounts):
    """One pipeline tab: the deals created (and assigned) in the picked dates, in this pipeline."""
    stages = meta["stages"]
    P = lambda **kw: D(pipeline=pipe, **kw)

    def stage_label(sid):
        return stages.get(sid, {}).get("label", "No stage") if sid else "No stage"
    won = [r for r in rows if r["won"]]
    lost = [r for r in rows if r["lost"]]
    open_ = [r for r in rows if not r["won"] and not r["lost"]]
    rate = round(100 * len(won) / (len(won) + len(lost)), 1) if (won or lost) else None
    per = defaultdict(list)
    for r in rows:
        per[r["owner"]].append(r)
    team = sorted(({"label": _owner_name(meta, o), "total": len(rs), "open": sum(1 for r in rs if not r["won"] and not r["lost"]),
                    "won": sum(1 for r in rs if r["won"]), "lost": sum(1 for r in rs if r["lost"]),
                    "won_amount": round(sum(r["amount"] for r in rs if r["won"])), "drill": P(owner=o), "_o": o} for o, rs in per.items()), key=lambda x: -x["total"])
    if team:
        team.append({"label": "Total", "_total": True, "total": len(rows), "open": len(open_), "won": len(won), "lost": len(lost),
                     "won_amount": round(sum(r["amount"] for r in won))})
    by_stage = defaultdict(Counter)
    for r in rows:
        by_stage[r["stage_id"]][r["tier"]] += 1
    stage_rows = sorted(({"label": stage_label(sid), "KA": c["KA"], "SMB": c["SMB"], "none": c[None], "total": sum(c.values()), "drill": P(stage_id=sid),
                          "_o": stages.get(sid, {}).get("order", 99)} for sid, c in by_stage.items()), key=lambda x: x["_o"])
    for x in stage_rows:
        x.pop("_o")
    if stage_rows:
        t = Counter(r["tier"] for r in rows)
        stage_rows.append({"label": "Total", "_total": True, "KA": t["KA"], "SMB": t["SMB"], "none": t[None], "total": len(rows)})
    tiers = Counter(r["tier"] for r in rows)
    tiles = [{"label": "Deals created", "value": len(rows), "note": f"In the {pipe} pipeline", "tone": "hero", "drill": P()},
             {"label": "Open", "value": len(open_), "note": "Not won or lost yet", "drill": P(outcome="open")},
             {"label": "Won", "value": len(won), "note": "In a won stage", "tone": "ok", "drill": P(outcome="won")},
             {"label": "Lost", "value": len(lost), "note": "In a closed, not-won stage", "tone": "bad", "drill": P(outcome="lost")},
             {"label": "Win rate", "value": rate, "fmt": "pct", "note": "Won out of won and lost"}]
    if amounts:
        tiles += [{"label": "Won amount", "value": round(sum(r["amount"] for r in won)), "fmt": "sar", "note": "SAR", "tone": "ok"},
                  {"label": "Open amount", "value": round(sum(r["amount"] for r in open_)), "fmt": "sar", "note": "SAR"}]
    # every stage of this pipeline, in pipeline order (plus any stage a deal sits in that isn’t listed)
    sids = sorted({sid for sid, st in stages.items() if st.get("pipeline") == pipe} | {r["stage_id"] for r in rows},
                  key=lambda x: (stages.get(x, {}).get("order", 99), stage_label(x)))
    for t in team:
        rs = rows if t.get("_total") else per[t.pop("_o")]
        c = Counter(r["stage_id"] for r in rs)
        t.update({f"st{i}": c[sid] for i, sid in enumerate(sids)})
    team_cols = [["label", "Deal owner"], ["total", "Total deals", "n", {}]] + [[f"st{i}", stage_label(sid), "n", {"stage_id": sid or "__none__"}] for i, sid in enumerate(sids)]
    blocks = [
        {"type": "tiles", "title": "Deals", "tiles": tiles},
        {"type": "tiles", "title": "Client tier", "tiles": [
            {"label": "KA deals", "value": tiers["KA"], "note": "Client Tier KA", "drill": P(tier="KA")},
            {"label": "SMB deals", "value": tiers["SMB"], "note": "Client Tier SMB", "drill": P(tier="SMB")},
            {"label": "No tier", "value": tiers[None], "note": "Client Tier empty", "tone": "warn", "drill": P(tier=None)}]},
        {"type": "table", "title": "Deals by stage and client tier", "fold": "Show more: deals by stage", "fold_key": f"bdp-{pipe}-stage",
         "columns": [["label", "Deal stage"], ["KA", "KA", "n", {"tier": "KA"}], ["SMB", "SMB", "n", {"tier": "SMB"}], ["none", "No tier", "n", {"tier": "__none__"}],
                     ["total", "Total", "n", {}]], "rows": stage_rows},
        {"type": "table", "title": "Deals by owner", "fold": "Show more: deals by owner", "fold_key": f"bdp-{pipe}-owner", "columns": team_cols, "rows": team},
        {"type": "bars", "title": "Deals by lead source", "fold": "Show more: deals by lead source", "fold_key": f"bdp-{pipe}-src",
         "rows": [{**x, "drill": {**x["drill"], "pipeline": pipe}} if x.get("drill") is not None else x for x in _bars_drill(Counter(r["source"] for r in rows), "source", "No source")]},
        {"type": "bars", "title": "Deals by contact owner", "fold": "Show more: deals by contact owner", "fold_key": f"bdp-{pipe}-co",
         "rows": [{**x, "drill": {**x["drill"], "pipeline": pipe}} if x.get("drill") is not None else x for x in _bars_drill(Counter(r["contact_owner"] for r in rows), "contact_owner", "No contact owner")]},
    ]
    return blocks, len(rows), len(won), len(open_)


def compute_bdm(raw, args, today, cfg):
    meta = raw["meta"]
    rows, filters, cpre, apre = filter_bdm(raw, args, today, cfg)
    ov_sec, ov_filters, ov_summary, _ = _bd_overview(raw, args, today, cfg)
    for f in filters:  # the deal filters belong to the pipeline tabs; the Overview has its own BD and Period filters
        f["hide_tabs"] = ["overview"]
    pipes = Counter(d.get("pipeline") for d in (raw.get("bdm") or {}).values() if d.get("pipeline"))
    sections, by_tab = [ov_sec], {"overview": ov_summary}
    for f in ov_filters:  # the Demo QA tab has its own filters in each report
        if "tabs" not in f:
            f.setdefault("hide_tabs", []).append("qa")
    for i, (pipe, _) in enumerate(pipes.most_common()):
        pr = [r for r in rows if r.get("pipeline") == pipe]
        blocks, n, w, o = _bd_pipeline_section(meta, pr, pipe, cfg["include_amounts"])
        tid = f"pl{i}"
        sections.append({"id": tid, "title": f"{pipe} pipeline", "blocks": blocks})
        by_tab[tid] = [("n", n), ("t", f" deals in the {pipe} pipeline created "), ("b", _label(cpre, "")), ("t", "; "), ("n", w), ("t", " won and "),
                       ("n", o), ("t", " still open.")]
    qa_sec, qa_summary = _demo_qa_section(raw, args, today, cfg)
    sections.insert(1, qa_sec)
    by_tab["qa"] = qa_summary
    for f in filters:
        f["hide_tabs"] = f.get("hide_tabs", []) + ["qa"]
    return {
        "filters": ov_filters + filters,
        "summary": ov_summary,
        "summary_by_tab": by_tab,
        "sections": sections,
        "notes": ["Every number is a deal. Overview: deals owned by the BD team, their stage changes and close dates, and the calls, emails, notes, WhatsApp and meetings BDs logged on deals.",
                  "Pipeline tabs: every deal in that pipeline created in the picked create-date range and, if picked, assigned in the assign-date range.",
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
                     "activated": "yes" if active and (r.get("first_tx") or r.get("last_tx")) else "no",
                     "ftx_month": (r.get("first_tx") or "")[:7] or None, "requests": r.get("requests") or []})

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
    for f in filters:  # the TPV and Auth & Transactions reports are about payments, not when the record was created or assigned
        f["hide_tabs"] = ["tpv", "atx", "cmeet", "mcc", "cards", "mqa"]
    rows = base
    for key, (opts, label) in picks.items():
        val = picked(args, key)
        filters.append({"key": key, "label": label, "options": opts, "value": val, "multi": True, "hide_tabs": ["tpv", "atx", "cmeet", "mcc", "cards", "mqa"]})
        rows = [r for r in rows if _match(r[key], val)]
    return rows, filters, cpre, apre


def _csm_owner_ids(meta):
    teams = {str(t) for t in (meta.get("csm_teams") or [])} or {str(_TEAMS.get("csm") or ""), "94826426"} - {""}
    return {o for o, ts in (meta.get("owner_teams") or {}).items() if teams & {str(t) for t in ts}}


def _is_csm_meeting(meta, m, csm_owners=None):
    """A CSM meeting: named “… Client Success Manager”, or booked online through a CSM’s own meeting link
    (“Meeting with your Client Success Manager” – ahmad-faraj, batool-bani-hamad, kamal-alolyan, …)."""
    name = _meeting_name(m)
    if name in CSM_MEETING_NAMES or "client success manager" in name:
        return True
    owners = csm_owners if csm_owners is not None else _csm_owner_ids(meta)
    return (m[4] if len(m) > 4 else None) == "MEETINGS_PUBLIC" and (m[5] if len(m) > 5 else None) in owners


def _csm_stage_label(st):
    import hs_health
    return hs_health.CSM_STAGES.get(st, st) if st else "No stage"


def _contact_csm_stages(raw):
    """{contact: {CSM stage labels of its CSM records}}."""
    out = {}
    for rid, cids in (raw.get("csm_contacts") or {}).items():
        lab = _csm_stage_label(((raw.get("csm") or {}).get(rid) or {}).get("stage"))
        for c in cids or []:
            out.setdefault(c, set()).add(lab)
    return out


def _stage_filter(key, labels, value):
    return {"key": key, "label": "CSM stage", "options": [_opt("", "All stages")] + [_opt(l, l) for l in labels], "value": value, "multi": True}


def _vs_note(cur, prev, pl, show):
    if not show:
        return ""
    ch = _chg(cur, prev)
    return f"{'+' if ch >= 0 else ''}{ch}% vs {prev:,} {pl}" if ch is not None else f"vs {prev:,} {pl}"


def csm_meetings(raw, args, today, cfg, pk="cm", prev=False):
    """“Darb: Meet your Client Success Manager” meetings booked in the picked range, by owner. pk is the report’s own filter keys."""
    meta = raw["meta"]
    opts = date_options("Booked")
    mpre = args.get(f"{pk}pre") if args.get(f"{pk}pre") in {o[0] for o in opts} else "this_month"
    rng = period(args, f"{pk}pre", mpre, today, cfg)
    if prev:
        rng = _prev_range(mpre, rng, today) if rng and mpre not in ("any", "custom") else False
    stages = _contact_csm_stages(raw)
    base = []
    csm_owners = _csm_owner_ids(meta)
    kick = _kickoff_first(raw)
    for mid, m in (raw.get("meetings") or {}).items():
        if rng is False or not m[3] or not in_range(m[0], rng) or not _is_csm_meeting(meta, m, csm_owners):
            continue
        owner = m[5] if len(m) > 5 else None
        base.append({"stages": set().union(*(stages.get(c) or {"No CSM record"} for c in m[3])), "id": m[3][0], "mid": mid, "day": m[0], "start": m[1], "outcome": m[2] or "SCHEDULED", "owner": owner,
                     "how": MEET_HOW.get(m[4] or "", (m[4] or "Unknown").replace("_", " ").capitalize()),
                     "before": False, "led": False, "dstage": "",  # deal fields aren’t used here
                     "seq": any(d <= m[0] for c in m[3] for d in kick.get(c, []))})
    own_opts = [_opt("", "Every CSM")] + sorted((_opt(o or "__none__", _owner_name(meta, o)) for o in {r["owner"] for r in base}), key=lambda x: x[1])
    own, stg = picked(args, f"{pk}own"), picked(args, f"{pk}stg")
    all_stg = sorted({l for v in stages.values() for l in v}) + ["No CSM record"]
    filters = [date_filter(f"{pk}pre", "Meeting booked", opts, mpre, args),
               {"key": f"{pk}own", "label": "CSM", "options": own_opts, "value": own, "multi": True},
               _stage_filter(f"{pk}stg", all_stg, stg)]
    return [r for r in base if _match(r["owner"], own) and (not stg or r["stages"] & set(stg))], filters, mpre


def _csm_meetings_section(raw, args, today, cfg):
    """The Meetings tab: every report has its own filters (no filter bar for the whole tab)."""
    meta = raw["meta"]
    rows, filters, mpre = csm_meetings(raw, args, today, cfg)
    prows = csm_meetings(raw, args, today, cfg, prev=True)[0]
    M = lambda **kw: D(cmtg="1", pk="cm", **kw)
    st, pst = _meet_stats(rows), _meet_stats(prows)
    pl, show = SQ_PREV.get(mpre, "the previous period"), mpre not in ("any", "custom")
    g = defaultdict(list)
    for r in rows:
        g[r["owner"]].append(r)
    table = sorted(({"label": _owner_name(meta, o), **_meet_stats(xs), "drill": M(own=o or "__none__")} for o, xs in g.items()), key=lambda x: -x["n"])
    if table:
        table.append({"label": "Total", "_total": True, **st})
    cols = [["label", "CSM"], ["n", "Booked", "n", {}], ["done", "Completed", "n", {"out": "COMPLETED"}], ["noshow", "No show", "n", {"out": "NO_SHOW"}],
            ["cancel", "Canceled", "n", {"out": "CANCELED"}], ["sched", "Still scheduled", "n", {"out": "SCHEDULED"}], ["show", "Show rate", "pct"]]
    vs = lambda k: _vs_note(st[k], pst[k], pl, show)
    meet_group = {"type": "group", "id": "csmmeet", "title": "“Meet your Client Success Manager” meetings", "filters": filters, "fold": "Show table",
                  "summary": f"{st['n']:,} CSM meetings booked {_label(mpre, '')}; {st['done']:,} completed.",
                  "blocks": [
        {"type": "tiles", "tiles": [
            {"label": "Meetings booked", "value": st["n"], "tone": "hero", "drill": M(), "note": " · ".join(x for x in (vs("n"), f"{st['link']:,} through the meeting link") if x),
             "help": "CSM meetings booked in the picked range: named “… Client Success Manager”, or booked through any CSM’s own meeting link (Meeting with your Client Success Manager)."},
            {"label": "Completed", "value": st["done"], "tone": "ok", "drill": M(out="COMPLETED"), "note": vs("done")},
            {"label": "No show", "value": st["noshow"], "tone": "bad", "drill": M(out="NO_SHOW"), "note": vs("noshow")},
            {"label": "Canceled", "value": st["cancel"], "drill": M(out="CANCELED"), "note": vs("cancel")},
            {"label": "Still scheduled", "value": st["sched"], "drill": M(out="SCHEDULED"), "note": "No outcome yet, or rescheduled"},
            {"label": "Show rate", "value": st["show"], "fmt": "pct", "help": "Completed ÷ (Completed + No show)."}]},
        {"type": "table", "title": "CSM meetings by CSM", "columns": cols, "rows": table,
         "help_cols": {"Booked": "Meetings owned by this person.", "Show rate": "Completed ÷ (Completed + No show).", "Still scheduled": "No outcome yet, or rescheduled."}}]}
    blocks = [meet_group,
              *_csm_kickoff_blocks(raw, args, today, cfg),
              *_csm_email_blocks(raw, args, today, cfg),
              *_csm_seq_split_blocks(raw, args, today, cfg)]
    if not any(len(m) > 8 for m in (raw.get("meetings") or {}).values()) and raw.get("meetings"):
        blocks.insert(0, {"type": "message", "tone": "warn", "text": "Meeting names are read on the next pull. Until then this report is empty."})
    summary = [("n", st["n"]), ("t", " “Meet your Client Success Manager” meetings booked "), ("b", _label(mpre, "booked")), ("t", "; "),
               ("n", st["done"]), ("t", " completed.")]
    return {"id": "cmeet", "title": "Meetings", "blocks": blocks}, [], summary


def _kickoff_first(raw):
    """{contact: [days a “CSM - <name>” kick-off sequence email went to it]}."""
    names = raw["meta"].get("seq_names") or {}
    sids = {sid for sid, n in names.items() if n.strip().lower().startswith("csm -")}
    out = defaultdict(list)
    for e in (raw.get("seq_emails") or {}).values():
        if e[1] in sids and e[6]:
            out[e[6]].append(e[0])
    return out


def csm_kickoff(raw, args, today, cfg, prev=False):
    """The CSM kick-off workflow: each CSM record’s contact is enrolled in “CSM - <name>”. Per contact: its first email from
    that sequence (in the Meetings tab’s period), whether it opened or replied, and its first “Meet your Client Success
    Manager” meeting booked on or after that email."""
    import hs_health
    meta = raw["meta"]
    opts = date_options("Sent")
    mpre = args.get("kopre") if args.get("kopre") in {o[0] for o in opts} else "this_month"
    rng = period(args, "kopre", mpre, today, cfg)
    if prev:  # the period to compare with
        rng = _prev_range(mpre, rng, today) if rng else None
    names = meta.get("seq_names") or {}
    seqs = {sid: n.split("-", 1)[1].strip() for sid, n in names.items() if n.strip().lower().startswith("csm -")}
    stage_of = {}  # contact -> CSM stage label(s) of its CSM record(s)
    for rid, cids in (raw.get("csm_contacts") or {}).items():
        st = ((raw.get("csm") or {}).get(rid) or {}).get("stage")
        lab = hs_health.CSM_STAGES.get(st, st) if st else "No stage"
        for c in cids or []:
            stage_of.setdefault(c, set()).add(lab)
    want_csm, want_stg = picked(args, "kocsm"), picked(args, "kostg")
    per = {}  # (sid, contact) -> facts
    for e in (raw.get("seq_emails") or {}).values():
        sid, cid = e[1], e[6]
        if sid not in seqs or not cid:
            continue
        f = per.setdefault((sid, cid), {"first": e[0], "emails": 0, "opened": False, "replied": False})
        f["first"] = min(f["first"], e[0])
        f["emails"] += 1
        f["opened"] |= e[3] > 0
        f["replied"] |= e[5] > 0
    meets = defaultdict(list)
    csm_owners = _csm_owner_ids(meta)
    for m in (raw.get("meetings") or {}).values():
        if _is_csm_meeting(meta, m, csm_owners):
            for c in m[3] or []:
                meets[c].append((m[0], m[2] or "SCHEDULED"))
    rows = []
    for (sid, cid), f in per.items():
        if (rng is None and prev) or not in_range(f["first"], rng):
            continue
        if want_csm and seqs[sid] not in want_csm:
            continue
        stg = sorted(stage_of.get(cid) or {"No CSM record"})
        if want_stg and not set(stg) & set(want_stg):
            continue
        after = sorted(x for x in meets.get(cid, []) if x[0] >= f["first"])
        rows.append({"sid": sid, "csm": seqs[sid], "id": cid, **f, "stage": " · ".join(stg),
                     "meet": after[0][0] if after else None, "outcome": after[0][1] if after else None})
    all_stg = sorted({l for v in stage_of.values() for l in v}) + ["No CSM record"]
    filters = [date_filter("kopre", "Sequence sent date", opts, mpre, args),
               {"key": "kocsm", "label": "CSM", "options": [_opt("", "All CSMs")] + [_opt(n, n) for n in sorted(set(seqs.values()))], "value": want_csm, "multi": True},
               {"key": "kostg", "label": "CSM stage", "options": [_opt("", "All stages")] + [_opt(l, l) for l in all_stg], "value": want_stg, "multi": True}]
    return rows, mpre, filters


def csm_email_split(raw, args, today, cfg, prev=False):
    """CSM accounts created in the period, and whether any of their contacts received a “CSM - <name>” kick-off email.
    Its own filters: CSM record create date (cepre), CSM (ceown), CSM stage (cestg)."""
    meta = raw["meta"]
    opts = date_options("Created")
    mpre = args.get("cepre") if args.get("cepre") in {o[0] for o in opts} else "this_month"
    rng = period(args, "cepre", mpre, today, cfg)
    if prev:
        rng = _prev_range(mpre, rng, today) if rng and mpre not in ("any", "custom") else False
    own, stg = picked(args, "ceown"), picked(args, "cestg")
    kick = _kickoff_first(raw)
    links = raw.get("csm_contacts") or {}
    csm_owners = _csm_owner_ids(meta)
    booked = {}  # contact -> first CSM meeting day
    for m in (raw.get("meetings") or {}).values():
        if _is_csm_meeting(meta, m, csm_owners):
            for c in m[3] or []:
                if m[0] and (c not in booked or m[0] < booked[c]):
                    booked[c] = m[0]
    opened = _kickoff_opened(raw)
    out = []
    for rid, r in (raw.get("csm") or {}).items():
        if rng is False or not in_range(r.get("created"), rng):
            continue
        if not _match(r.get("owner"), own) or (stg and _csm_stage_label(r.get("stage")) not in stg):
            continue
        cids = links.get(rid)
        days = sorted(d for c in (cids or []) for d in kick.get(c, []))
        mdays = sorted(booked[c] for c in (cids or []) if c in booked)
        out.append({"id": rid, "owner": r.get("owner"), "created": r.get("created"), "stage": r.get("stage"), "linked": cids is not None,
                    "emailed": bool(days), "first": days[0] if days else None, "booked": bool(mdays), "meet": mdays[0] if mdays else None,
                    "opened": any(c in opened for c in (cids or [])), "tx": bool(r.get("first_tx"))})
    return out, mpre


def _kickoff_opened(raw):
    """Contacts that opened at least one “CSM - <name>” kick-off email."""
    names = raw["meta"].get("seq_names") or {}
    sids = {sid for sid, n in names.items() if n.strip().lower().startswith("csm -")}
    return {e[6] for e in (raw.get("seq_emails") or {}).values() if e[1] in sids and e[6] and e[3] > 0}


def _days_between(a, b):
    try:
        return (date.fromisoformat(b) - date.fromisoformat(a)).days
    except (TypeError, ValueError):
        return None


def _csm_compare_block(rows, E):
    """Received the kick-off email vs not: side by side, for the same new CSM accounts."""
    def line(label, xs, e=None):
        n = len(xs)
        b = [x for x in xs if x["booked"]]
        to_mail = [d for x in xs for d in [_days_between(x["created"], x["first"])] if d is not None and d >= 0]
        mail_meet = [d for x in xs for d in [_days_between(x["first"], x["meet"])] if d is not None and d >= 0]
        to_meet = [d for x in b for d in [_days_between(x["created"], x["meet"])] if d is not None and d >= 0]
        pct = lambda k: round(100 * k / n, 1) if n else None
        return {"label": label, "n": n, "opened": sum(1 for x in xs if x["opened"]) if e != "0" else None, "booked": len(b), "brate": pct(len(b)),
                "to_mail": round(sum(to_mail) / len(to_mail), 1) if to_mail else None, "mail_meet": round(sum(mail_meet) / len(mail_meet), 1) if mail_meet else None,
                "to_meet": round(sum(to_meet) / len(to_meet), 1) if to_meet else None, "tx": sum(1 for x in xs if x["tx"]), "txrate": pct(sum(1 for x in xs if x["tx"])),
                **({"drill": E(e=e)} if e else {})}
    yes, no = [r for r in rows if r["emailed"]], [r for r in rows if not r["emailed"]]
    return {"type": "table", "title": "Received the kick-off email vs not: side by side", "rows": [line("Received email", yes, "1"), line("Not received", no, "0"), {**line("All new accounts", rows), "_total": True}],
            "columns": [["label", "Group"], ["n", "New accounts", "n", {}], ["opened", "Opened email", "n"], ["booked", "Booked CSM meeting", "n", {"b": "1"}],
                        ["brate", "Booking rate", "pct"], ["to_mail", "Days to first email", "n"], ["mail_meet", "Days email → meeting", "n"],
                        ["to_meet", "Days account → meeting", "n"], ["tx", "Transacting", "n"], ["txrate", "Transacting rate", "pct"]],
            "help": "The same new CSM accounts (created in the period), split by whether any of their contacts got the kick-off email. Compare the booking rate and the transacting rate of the two groups.",
            "help_cols": {"Opened email": "Accounts where a contact opened at least one kick-off email.",
                          "Booked CSM meeting": "Accounts where a contact has a CSM meeting (any time).", "Booking rate": "Booked ÷ new accounts.",
                          "Days to first email": "Average days from the CSM record being created to its first kick-off email.",
                          "Days email → meeting": "Average days from the first kick-off email to the first CSM meeting booked.",
                          "Days account → meeting": "Average days from the CSM record being created to the first CSM meeting booked.",
                          "Transacting": "Accounts with a first transaction date on the CSM record.", "Transacting rate": "Transacting ÷ new accounts."}}


def _csm_email_blocks(raw, args, today, cfg):
    meta = raw["meta"]
    if not raw.get("csm_contacts"):
        return [{"type": "message", "tone": "warn", "text": "CSM accounts are linked to their contacts on the next pull; the kick-off email split appears after it."}]
    rows, mpre = csm_email_split(raw, args, today, cfg)
    prows = csm_email_split(raw, args, today, cfg, prev=True)[0]
    E = lambda **kw: D(cmtg="1", ce="1", **kw)
    owners = sorted({r.get("owner") for r in (raw.get("csm") or {}).values()}, key=lambda o: _owner_name(meta, o))
    labels = sorted({_csm_stage_label(r.get("stage")) for r in (raw.get("csm") or {}).values()})
    opts = date_options("Created")
    efilters = [date_filter("cepre", "CSM record created", opts, mpre, args),
                {"key": "ceown", "label": "CSM", "options": [_opt("", "Every CSM")] + [_opt(o or "__none__", _owner_name(meta, o)) for o in owners],
                 "value": picked(args, "ceown"), "multi": True},
                _stage_filter("cestg", labels, picked(args, "cestg"))]
    pl, show = SQ_PREV.get(mpre, "the previous period"), mpre not in ("any", "custom")
    g = defaultdict(list)
    for r in rows:
        g[r["owner"]].append(r)

    def st(xs):
        n, e = len(xs), sum(1 for x in xs if x["emailed"])
        return {"n": n, "yes": e, "no": n - e, "pct": round(100 * e / n, 1) if n else None,
                "booked": sum(1 for x in xs if x["booked"]), "booked_yes": sum(1 for x in xs if x["booked"] and x["emailed"])}
    table = sorted(({"label": _owner_name(meta, o), **st(xs), "drill": E(own=o or "__none__")} for o, xs in g.items()), key=lambda x: -x["n"])
    t, pt = st(rows), st(prows)
    vs = lambda k: _vs_note(t[k], pt[k], pl, show)
    if table:
        table.append({"label": "Total", "_total": True, **t})
    return [{"type": "group", "id": "csmkoe", "title": "New CSM accounts: kick-off email received or not", "filters": efilters, "fold": "Show table",
             "summary": f"{t['n']:,} CSM accounts created {_label(mpre, '')}; {t['yes']:,} received the kick-off email, {t['no']:,} still to receive it.",
             "blocks": [
        {"type": "tiles", "tiles": [
            {"label": "New CSM accounts", "value": t["n"], "tone": "hero", "drill": E(), "note": vs("n"), "help": "CSM records created in the picked period."},
            {"label": "Received kick-off email", "value": t["yes"], "tone": "ok", "drill": E(e="1"),
             "note": " · ".join(x for x in (f"{t['pct']}% of new accounts" if t["pct"] is not None else "", vs("yes")) if x),
             "help": "At least one contact on the CSM record got an email from a “CSM - <name>” kick-off sequence."},
            {"label": "No kick-off email yet", "value": t["no"], "tone": "warn" if t["no"] else None, "drill": E(e="0"),
             "note": "Still to receive it", "help": "No contact on the CSM record has received a kick-off sequence email. These are the ones left."},
            {"label": "Booked a CSM meeting", "value": t["booked"], "drill": E(b="1"), "note": " · ".join(x for x in (f"{t['booked_yes']:,} of them after the email", vs("booked")) if x),
             "help": "A contact on the CSM record has a CSM meeting (name “… Client Success Manager”, or booked through a CSM’s meeting link)."}]},
        _csm_compare_block(rows, E),
        {"type": "table", "title": "New CSM accounts by CSM: kick-off email received or not", "rows": table,
         "columns": [["label", "CSM (record owner)"], ["n", "New accounts", "n", {}], ["yes", "Received email", "n", {"e": "1"}],
                     ["no", "Not received (left)", "n", {"e": "0"}], ["pct", "% received", "pct"], ["booked", "Booked CSM meeting", "n", {"b": "1"}]],
         "help": "CSM records created in the period, by owner, split by whether any of their contacts got the CSM kick-off sequence email."}]},
        _csm_email_mom(raw, args, owners, labels)]


def _csm_month_rows(raw, own=None, stg=None):
    """Every CSM record with its created month and whether any contact got a kick-off email (all time)."""
    kick = _kickoff_first(raw)
    links = raw.get("csm_contacts") or {}
    meta = raw["meta"]
    csm_owners = _csm_owner_ids(meta)
    booked = set()
    for m in (raw.get("meetings") or {}).values():
        if _is_csm_meeting(meta, m, csm_owners):
            booked.update(m[3] or [])
    out = []
    for rid, r in (raw.get("csm") or {}).items():
        if not r.get("created"):
            continue
        if not _match(r.get("owner"), own or []) or (stg and _csm_stage_label(r.get("stage")) not in stg):
            continue
        cids = links.get(rid) or []
        out.append({"id": rid, "month": r["created"][:7], "owner": r.get("owner"), "emailed": any(kick.get(c) for c in cids),
                    "booked": any(c in booked for c in cids)})
    return out


def _csm_email_mom(raw, args, owners, labels):
    """Month over month: new CSM accounts each month, how many got the kick-off email and how many are left. Own filters: CSM, CSM stage."""
    meta = raw["meta"]
    own, stg = picked(args, "cmoown"), picked(args, "cmostg")
    E = lambda **kw: D(cmtg="1", ce="1", mom="1", **kw)
    rows = _csm_month_rows(raw, own, stg)
    months = sorted({r["month"] for r in rows})[-12:]
    table = []
    for mo in reversed(months):
        xs = [r for r in rows if r["month"] == mo]
        n, e = len(xs), sum(1 for x in xs if x["emailed"])
        table.append({"label": date.fromisoformat(mo + "-01").strftime("%b %Y"), "n": n, "yes": e, "no": n - e,
                      "pct": round(100 * e / n, 1) if n else None, "booked": sum(1 for x in xs if x["booked"]), "drill": E(mo=mo)})
    if table:
        xs = [r for r in rows if r["month"] in months]
        n, e = len(xs), sum(1 for x in xs if x["emailed"])
        table.append({"label": "Total", "_total": True, "n": n, "yes": e, "no": n - e, "pct": round(100 * e / n, 1) if n else None,
                      "booked": sum(1 for x in xs if x["booked"])})
    cur = table[0] if len(table) > 1 else None
    last = table[1] if len(table) > 2 else None
    tiles = [{"label": f"New CSM accounts, {cur['label']}" if cur else "New CSM accounts", "value": cur["n"] if cur else 0, "tone": "hero", "drill": cur["drill"] if cur else None,
              "note": (_vs_note(cur["n"], last["n"], f"in {last['label']}", True) if cur and last else "")},
             {"label": "Received email", "value": cur["yes"] if cur else 0, "tone": "ok", "drill": E(mo=months[-1], e="1") if cur else None,
              "note": (f"{cur['pct']}% · " if cur and cur["pct"] is not None else "") + (f"{last['pct']}% in {last['label']}" if last and last["pct"] is not None else "")},
             {"label": "Not received (left)", "value": cur["no"] if cur else 0, "tone": "warn" if cur and cur["no"] else None, "drill": E(mo=months[-1], e="0") if cur else None}]
    filters = [{"key": "cmoown", "label": "CSM", "options": [_opt("", "Every CSM")] + [_opt(o or "__none__", _owner_name(meta, o)) for o in owners], "value": own, "multi": True},
               _stage_filter("cmostg", labels, stg)]
    return {"type": "group", "id": "csmmom", "title": "Month over month: new CSM accounts with and without the kick-off email", "filters": filters, "fold": "Show table",
            "summary": (f"{cur['n']:,} CSM accounts created in {cur['label']}, {cur['yes']:,} with the kick-off email." if cur else "No CSM accounts yet."),
            "blocks": [{"type": "tiles", "tiles": tiles}, {"type": "table", "title": "Month over month", "rows": table,
            "columns": [["label", "Month created"], ["n", "New CSM accounts", "n", {}], ["yes", "Received email", "n", {"e": "1"}],
                        ["no", "Not received (left)", "n", {"e": "0"}], ["pct", "% received", "pct"], ["booked", "Booked CSM meeting", "n", {"b": "1"}]],
            "help": "Each row is the month the CSM records were created (last 12 months, newest first). Received email: at least one of the record’s contacts got a “CSM - <name>” kick-off sequence email, at any time since. Not received (left): none yet. Months are fixed (last 12), so this report has no date filter."}]}


def csm_email_drill(raw, args, spec, page, cfg):
    today = datetime.now(ZoneInfo(cfg["timezone"])).date()
    meta = raw["meta"]
    if spec.get("mo"):  # the month-over-month table: every record created that month
        kick = _kickoff_first(raw)
        links = raw.get("csm_contacts") or {}
        base = {r["id"]: r for r in _csm_month_rows(raw, picked(args, "cmoown"), picked(args, "cmostg")) if r["month"] == spec["mo"]}
        rows = []
        for rid, x in base.items():
            r = raw["csm"][rid]
            days = sorted(d for c in (links.get(rid) or []) for d in kick.get(c, []))
            rows.append({"id": rid, "owner": r.get("owner"), "created": r.get("created"), "stage": r.get("stage"), "linked": rid in links,
                         "emailed": x["emailed"], "first": days[0] if days else None, "booked": x["booked"]})
    else:
        rows, _ = csm_email_split(raw, args, today, cfg)
    if spec.get("own"):
        rows = [r for r in rows if (r["owner"] or "__none__") == spec["own"]]
    if spec.get("e") in ("0", "1"):
        rows = [r for r in rows if r["emailed"] == (spec["e"] == "1")]
    if spec.get("b") == "1":
        rows = [r for r in rows if r["booked"]]
    rows.sort(key=lambda r: r["created"] or "", reverse=True)
    items = [{"id": r["id"], "created": r["created"], "owner": _owner_name(meta, r["owner"]), "stage": r["stage"] or "—",
              "email": r["first"] or ("No" if r["linked"] else "Not linked yet"), "booked": "Yes" if r["booked"] else "No"} for r in rows]
    start = max(0, page) * PAGE
    return {"total": len(items), "page": page, "pages": (len(items) + PAGE - 1) // PAGE, "items": items[start:start + PAGE], "sorted": True,
            "note": "CSM records, newest first.",
            "columns": [["created", "Created"], ["owner", "CSM"], ["stage", "CSM stage"], ["email", "First kick-off email"], ["booked", "CSM meeting"]]}


def _csm_seq_split_blocks(raw, args, today, cfg):
    """CSM meetings booked in the period, split by whether the contact got a CSM kick-off sequence email first. Own filters (cs*)."""
    meta = raw["meta"]
    rows, filters, mpre = csm_meetings(raw, args, today, cfg, pk="cs")
    prows = csm_meetings(raw, args, today, cfg, pk="cs", prev=True)[0]
    M = lambda **kw: D(cmtg="1", pk="cs", **kw)
    pl, show = SQ_PREV.get(mpre, "the previous period"), mpre not in ("any", "custom")
    w = [r for r in rows if r["seq"]]
    pw = sum(1 for r in prows if r["seq"])
    g = defaultdict(list)
    for r in rows:
        g[r["owner"]].append(r)
    table = []
    for o, xs in sorted(g.items(), key=lambda kv: -len(kv[1])):
        a = sum(1 for x in xs if x["seq"])
        table.append({"label": _owner_name(meta, o), "n": len(xs), "with": a, "without": len(xs) - a,
                      "share": round(100 * a / len(xs), 1) if xs else None, "drill": M(own=o or "__none__")})
    if table:
        table.append({"label": "Total", "_total": True, "n": len(rows), "with": len(w), "without": len(rows) - len(w),
                      "share": round(100 * len(w) / len(rows), 1) if rows else None})
    return [{"type": "group", "id": "csmsplit", "title": "CSM meetings: after a kick-off email vs without one", "filters": filters, "fold": "Show table",
             "summary": f"{len(rows):,} CSM meetings booked {_label(mpre, '')}; {len(w):,} came after a kick-off email.",
             "blocks": [
        {"type": "tiles", "tiles": [
            {"label": "CSM meetings booked", "value": len(rows), "tone": "hero", "drill": M(), "note": _vs_note(len(rows), len(prows), pl, show)},
            {"label": "After a kick-off email", "value": len(w), "tone": "ok", "drill": M(seq="1"),
             "note": " · ".join(x for x in (f"{round(100 * len(w) / len(rows))}% of CSM meetings" if rows else "", _vs_note(len(w), pw, pl, show)) if x),
             "help": "CSM meetings booked in the period where the contact had received a “CSM - <name>” kick-off sequence email on or before the booking day."},
            {"label": "Without a kick-off email", "value": len(rows) - len(w), "drill": M(seq="0"),
             "note": " · ".join(x for x in (f"{round(100 * (len(rows) - len(w)) / len(rows))}% of CSM meetings" if rows else "",
                                             _vs_note(len(rows) - len(w), len(prows) - pw, pl, show)) if x),
             "help": "CSM meetings booked in the period with no kick-off sequence email to the contact before the booking."}]},
        {"type": "table", "title": "CSM meetings with and without a kick-off email, by CSM", "rows": table,
         "columns": [["label", "CSM (meeting owner)"], ["n", "Meetings booked", "n", {}], ["with", "After kick-off email", "n", {"seq": "1"}],
                     ["without", "Without kick-off email", "n", {"seq": "0"}], ["share", "Share after email", "pct"]],
         "help": "CSM meetings: named “… Client Success Manager”, or booked through a CSM’s own meeting link (Meeting with your Client Success Manager)."}]}]


def _csm_kickoff_blocks(raw, args, today, cfg):
    if not (raw["meta"].get("seq_names") or {}):
        return [{"type": "message", "tone": "warn", "text": "Sequence names come from the Marketing pull; the kick-off breakdown appears once they’re read."}]
    rows, mpre, kfilters = csm_kickoff(raw, args, today, cfg)
    K = lambda **kw: D(cmtg="1", ko="1", **kw)

    def stats(xs):
        n = len(xs)
        booked = sum(1 for x in xs if x["meet"])
        return {"n": n, "emails": sum(x["emails"] for x in xs), "opened": sum(x["opened"] for x in xs), "replied": sum(x["replied"] for x in xs),
                "booked": booked, "done": sum(1 for x in xs if x["outcome"] == "COMPLETED"), "noshow": sum(1 for x in xs if x["outcome"] == "NO_SHOW"),
                "rate": round(100 * booked / n, 1) if n else None}
    g = defaultdict(list)
    for r in rows:
        g[r["csm"]].append(r)
    table = sorted(({"label": k, **stats(v), "drill": K(csm=k)} for k, v in g.items()), key=lambda x: -x["n"])
    tot = stats(rows)
    pt = stats(csm_kickoff(raw, args, today, cfg, prev=True)[0])
    pl = SQ_PREV.get(mpre, "the previous period")
    has_prev = mpre not in ("any", "custom")

    def vs(k):
        if not has_prev:
            return ""
        ch = _chg(tot[k], pt[k])
        return (f"{'+' if ch >= 0 else ''}{ch}% vs {pt[k]:,} {pl}" if ch is not None else f"vs {pt[k]:,} {pl}")
    if table:
        table.append({"label": "Total", "_total": True, **tot})
    return [{"type": "group", "id": "kickoff", "title": "CSM kick-off sequences",
             "summary": f"{tot['n']:,} contacts got their first kick-off email {_label(mpre, '')}; {tot['booked']:,} booked a CSM meeting"
                        + (f" ({tot['rate']}%)." if tot["rate"] is not None else "."),
             "filters": kfilters, "fold": "Show table", "blocks": [
        {"type": "tiles", "tiles": [
            {"label": "Contacts enrolled", "value": tot["n"], "tone": "hero", "drill": K(), "note": vs("n"), "help": "Contacts whose first email from a “CSM - <name>” sequence went out in the period (the CSM kick-off workflow)."},
            {"label": "Opened", "value": tot["opened"], "drill": K(f="opened"), "note": " · ".join(x for x in (f"{round(100 * tot['opened'] / tot['n'])}% of enrolled" if tot["n"] else "", vs("opened")) if x)},
            {"label": "Replied", "value": tot["replied"], "drill": K(f="replied"), "note": f"{round(100 * tot['replied'] / tot['n'])}% of enrolled" if tot["n"] else "",
             "help": "HubSpot’s reply count on the sequence emails. HubSpot records few replies there (replies usually arrive as separate incoming emails), so treat this as a minimum."},
            {"label": "Booked a CSM meeting", "value": tot["booked"], "tone": "ok", "drill": K(f="booked"),
             "note": " · ".join(x for x in (f"{tot['rate']}% of enrolled" if tot["rate"] is not None else "", vs("booked")) if x),
             "help": "Enrolled contacts with a “Darb: Meet your Client Success Manager” meeting booked on or after their first kick-off email."},
            {"label": "Meeting completed", "value": tot["done"], "drill": K(f="done"), "note": "" if tot["done"] else "Outcome not set on CSM meetings",
             "help": "From the meeting outcome. CSMs currently leave CSM meetings on Scheduled (or blank), so this stays 0 until outcomes are set."},
            {"label": "No show", "value": tot["noshow"], "tone": "bad", "drill": K(f="noshow"), "note": "" if tot["noshow"] else "Outcome not set on CSM meetings",
             "help": "From the meeting outcome. CSMs currently leave CSM meetings on Scheduled (or blank), so this stays 0 until outcomes are set."}]},
        {"type": "table", "title": "CSM kick-off breakdown, by CSM sequence", "rows": table,
         "columns": [["label", "CSM (sequence)"], ["n", "Enrolled", "n", {}], ["emails", "Emails sent", "n"], ["opened", "Opened", "n", {"f": "opened"}],
                     ["replied", "Replied", "n", {"f": "replied"}], ["booked", "Booked meeting", "n", {"f": "booked"}], ["rate", "Booking rate", "pct"],
                     ["done", "Completed", "n", {"f": "done"}], ["noshow", "No show", "n", {"f": "noshow"}]],
         "help": "The CSM kick-off workflow branches each CSM record by owner and enrolls its contact in that CSM’s sequence (CSM - Ahmad Faraj, CSM - Bander Elhaj, …). "
                 "Contacts are counted in the period their first kick-off email went out.",
         "help_cols": {"Enrolled": "Contacts whose first email from this sequence went out in the period.", "Opened": "Contacts who opened at least one email from it.",
                       "Replied": "Contacts who replied.", "Booked meeting": "Contacts with a “Meet your Client Success Manager” meeting booked on or after the first email.",
                       "Booking rate": "Booked meeting ÷ enrolled."}},
    ]}]


def csm_meet_drill(raw, args, spec, page, cfg):
    today = datetime.now(ZoneInfo(cfg["timezone"])).date()
    meta = raw["meta"]
    if spec.get("ko") == "1":  # the kick-off breakdown
        ks, _, _ = csm_kickoff(raw, args, today, cfg)
        if spec.get("csm"):
            ks = [k for k in ks if k["csm"] == spec["csm"]]
        f = spec.get("f")
        if f in ("opened", "replied"):
            ks = [k for k in ks if k[f]]
        elif f == "booked":
            ks = [k for k in ks if k["meet"]]
        elif f == "done":
            ks = [k for k in ks if k["outcome"] == "COMPLETED"]
        elif f == "noshow":
            ks = [k for k in ks if k["outcome"] == "NO_SHOW"]
        ks.sort(key=lambda k: k["first"], reverse=True)
        outs = {k: l for k, l, _ in MEET_OUT}
        items = [{"id": k["id"], "first": k["first"], "csm": k["csm"], "emails": k["emails"], "opened": "Yes" if k["opened"] else "No",
                  "replied": "Yes" if k["replied"] else "No", "stage": k["stage"], "meet": k["meet"] or "—", "outcome": outs.get(k["outcome"], "—") if k["outcome"] else "—"} for k in ks]
        start = max(0, page) * PAGE
        return {"total": len(items), "page": page, "pages": (len(items) + PAGE - 1) // PAGE, "items": items[start:start + PAGE], "sorted": True,
                "note": "One row per enrolled contact, newest first.",
                "columns": [["first", "First kick-off email"], ["csm", "CSM sequence"], ["stage", "CSM stage"], ["emails", "Emails"], ["opened", "Opened"], ["replied", "Replied"],
                            ["meet", "CSM meeting booked"], ["outcome", "Outcome"]]}
    rows, _, _ = csm_meetings(raw, args, today, cfg, pk=spec.get("pk") or "cm")
    if spec.get("seq") in ("0", "1"):
        rows = [r for r in rows if r["seq"] == (spec["seq"] == "1")]
    if "own" in spec:
        rows = [r for r in rows if (r["owner"] or "__none__") == spec["own"]]
    if spec.get("out"):
        rows = [r for r in rows if r["outcome"] == spec["out"] or (spec["out"] == "SCHEDULED" and r["outcome"] == "RESCHEDULED")]
    rows.sort(key=lambda r: r["day"], reverse=True)
    outs = {k: l for k, l, _ in MEET_OUT}
    items = [{"id": r["id"], "day": r["day"], "start": r["start"] or "—", "owner": _owner_name(meta, r["owner"]), "how": r["how"],
              "outcome": outs.get(r["outcome"], r["outcome"].capitalize()), "seq": "Yes" if r["seq"] else "No"} for r in rows]
    start = max(0, page) * PAGE
    return {"total": len(items), "page": page, "pages": (len(items) + PAGE - 1) // PAGE, "items": items[start:start + PAGE],
            "note": "One row per meeting, newest booking first. The name is the meeting’s first contact.", "sorted": True,
            "columns": [["day", "Booked"], ["start", "Meeting date"], ["owner", "CSM"], ["how", "How booked"], ["outcome", "Outcome"], ["seq", "Kick-off email first"]]}


def _csm_activation_blocks(rows, meta, today):
    """Activations (first transaction date) per month for each CSM, last 6 months, newest first."""
    months = []
    m = today.replace(day=1)
    for _ in range(6):
        months.append(m.strftime("%Y-%m"))
        m = (m - timedelta(days=1)).replace(day=1)
    per = defaultdict(Counter)
    for r in rows:
        if r.get("ftx_month") in months:
            per[r["owner"]][r["ftx_month"]] += 1
    lbl = lambda mo: date.fromisoformat(mo + "-01").strftime("%b %Y") + (" (so far)" if mo == months[0] else "")
    table = sorted(({"label": _owner_name(meta, o), **{f"m{i}": c[mo] for i, mo in enumerate(months)}, "total": sum(c.values()), "drill": D(owner=o)}
                    for o, c in per.items()), key=lambda x: -x["total"])
    if table:
        tot = Counter()
        for c in per.values():
            tot.update(c)
        table.append({"label": "Total", "_total": True, **{f"m{i}": tot[mo] for i, mo in enumerate(months)}, "total": sum(tot.values())})
    chrono = list(reversed(months))
    return [
        {"type": "table", "title": "Activations per month, by CSM (first transaction date)", "rows": table,
         "columns": [["label", "CSM"]] + [[f"m{i}", lbl(mo), "n", {"ftx_month": mo}] for i, mo in enumerate(months)] + [["total", "Last 6 months", "n", {}]],
         "help": "CSM records whose First Transaction Date falls in each month, by CSM (record owner). The other filters above still apply."},
        {"type": "lines", "title": "Activations per month (all CSMs)", "labels": [date.fromisoformat(mo + "-01").strftime("%b %Y") for mo in chrono],
         "series": [{"name": "Activations", "tone": "ok", "values": [sum(per[o][mo] for o in per) for mo in chrono]}]},
    ]


def _csm_request_blocks(rows, meta):
    """Product Requests on the CSM records: how many accounts asked for each product, and by CSM."""
    c = Counter(x for r in rows for x in r.get("requests") or [])
    asked = [r for r in rows if r.get("requests")]
    if not c:
        return [{"type": "message", "tone": "warn", "text": "No Product Requests on these CSM records yet (or they’re read on the next pull)."}]
    per = defaultdict(Counter)
    for r in asked:
        for x in r["requests"]:
            per[r["owner"]][x] += 1
    top = [k for k, _ in c.most_common()]
    table = sorted(({"label": _owner_name(meta, o), **{f"p{i}": cc[k] for i, k in enumerate(top)}, "accounts": sum(1 for r in asked if r["owner"] == o),
                     "drill": D(owner=o)} for o, cc in per.items()), key=lambda x: -x["accounts"])
    table.append({"label": "Total", "_total": True, **{f"p{i}": c[k] for i, k in enumerate(top)}, "accounts": len(asked)})
    return [
        {"type": "tiles", "title": "Product requests", "tiles": [
            {"label": "Accounts with a request", "value": len(asked), "tone": "hero", "note": f"of {len(rows):,} CSM accounts",
             "help": "CSM records with at least one value in Product Requests."},
            {"label": "Requests", "value": sum(c.values()), "note": f"{len(c)} different products"},
            {"label": "Most requested", "value": c[top[0]], "note": top[0]}]},
        {"type": "bars", "title": "Product requests overall", "rows": [{"label": k, "value": v, "drill": D(requests=k)} for k, v in c.most_common()],
         "help": "How many CSM accounts requested each product (an account can request several)."},
        {"type": "table", "title": "Product requests by CSM", "compact": True, "rows": table,
         "columns": [["label", "CSM"], ["accounts", "Accounts with a request", "n", {}]] + [[f"p{i}", k, "n", {"requests": k}] for i, k in enumerate(top)]},
    ]


def compute_csm(raw, args, today, cfg):
    meta = raw["meta"]
    rows, filters, cpre, apre = filter_csm(raw, args, today, cfg)
    tpv_accounts, tpv_filters, _ = _tpv_accounts(raw, args, today, cfg)
    cmeet_sec, cmeet_filters, cmeet_summary = _csm_meetings_section(raw, args, today, cfg)
    filters = filters + tpv_filters + cmeet_filters
    tpv_blocks, tpv_last = _csm_tpv_blocks(raw, args, today, cfg, tpv_accounts)
    atx_blocks, atx_last = _csm_atx_blocks(raw, args, today, cfg, tpv_accounts)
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

    mqa_sec, mqa_summary = _demo_qa_section(raw, args, today, cfg, team="csm")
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
                *_csm_activation_blocks(rows, meta, today),
                *_csm_request_blocks(rows, meta),
            ]},
            {"id": "churn", "title": "Churn reasons", "blocks": [
                {"type": "table", "title": "Every churn reason by client tier", "columns": [["label", "Churn reason"], ["KA", "KA", "n", {"tier": "KA"}], ["SMB", "SMB", "n", {"tier": "SMB"}], ["none", "No tier", "n", {"tier": "__none__"}], ["total", "Accounts", "n", {}], ["tpv", "Monthly TPV", "sar"]], "rows": churn_rows}]},
            {"id": "tpv", "title": "TPV", "blocks": tpv_blocks},
            {"id": "atx", "title": "Auth & Transactions", "blocks": atx_blocks},
            cmeet_sec,
            _csm_mcc_section(raw, args, today, cfg),
            _csm_cards_section(raw, args, today, cfg),
            mqa_sec,
        ],
        "summary_by_tab": {"mqa": mqa_summary, "tpv": [("n", len(tpv_accounts)), ("t", " CSM accounts; "), ("n", round(tpv_last)), ("t", " SAR TPV last month.")],
                           "atx": [("n", len(tpv_accounts)), ("t", " CSM accounts; "), ("n", round(atx_last)), ("t", " transactions last month.")],
                           "cmeet": cmeet_summary},
        "notes": ["Accounts are records of the CSMs object whose owner’s main HubSpot team is CSMs, created in the picked create-date range and, if picked, assigned in the assign-date range.",
                  "Onboarding: KYB Approved, First Card Ordered, Wallet Funded. Churn risk: the 3+ and 14+ day stages. Churned or lost: Churned (30+ Days) and Customer Lost.",
                  "Monthly TPV and Active Cards are summed from each record’s own fields.",
                  "Activation rate: accounts with Client status Active that have a first or last transaction date, out of all accounts with Client status Active."],
    }



# ---------------------------------------------------------------- CSM → TPV
TPV_PERIODS = [("week", "Weekly"), ("month", "Monthly"), ("quarter", "Quarterly"), ("year", "Yearly")]
TPV_WORD = {"week": "week", "month": "month", "quarter": "quarter", "year": "year"}


def _tpv_accounts(raw, args, today, cfg):
    """The CSM accounts for the TPV report: the CSM filters (owner, stage, tier; not dates or churn), then the
    company name, client ID and CRN filters. Returns (accounts, extra filters, period)."""
    import tpv as T
    info = raw.get("tpv") or {}
    recs = info.get("records") or {}
    base_args = {}  # TPV uses only its own filters: company name, client ID and CRN
    rows, _, _, _ = filter_csm(raw, base_args, today, cfg)
    per = args.get("tper") if args.get("tper") in dict(TPV_PERIODS) else "month"
    accounts = []
    for r in rows:
        c = recs.get(r["id"])
        if c is None:
            continue
        # "company" is the key the saved history is kept under: the CSM record itself
        accounts.append({"csm": r["id"], "company": r["id"], "owner": r["owner"], "stage": r["stage"], "tier": r.get("tier"), **c})
    names = Counter(a["name"] or "__none__" for a in accounts)
    cids = Counter(a["client_id"] or "__none__" for a in accounts)
    crns = Counter(a["crn"] or "__none__" for a in accounts)
    num_sort = lambda k: (0, int(k)) if str(k).isdigit() else (1, str(k))
    extra = [{"key": "tname", "label": "Company name", "multi": True, "tabs": ["tpv", "atx"], "value": picked(args, "tname"),
              "options": [_opt("", "All companies")] + [_opt(k, "No name" if k == "__none__" else k) for k in sorted(names, key=lambda x: str(x).lower())]},
             {"key": "tcid", "label": "Client ID", "multi": True, "tabs": ["tpv", "atx"], "value": picked(args, "tcid"),
              "options": [_opt("", "All client IDs")] + [_opt(k, "No client ID" if k == "__none__" else k) for k in sorted(cids, key=num_sort)]},
             {"key": "tcrn", "label": "CRN", "multi": True, "tabs": ["tpv", "atx"], "value": picked(args, "tcrn"),
              "options": [_opt("", "All CRNs")] + [_opt(k, "No CRN" if k == "__none__" else k) for k in sorted(crns, key=num_sort)]}]
    for key, field in (("tname", "name"), ("tcid", "client_id"), ("tcrn", "crn")):
        val = picked(args, key)
        if val:
            accounts = [a for a in accounts if _match(a[field], val)]
    return accounts, extra, per


def _tpv_series(raw, accounts, per, today, cfg, n=12):
    """[(period start, total TPV or None, accounts with TPV)] for the last n completed periods plus the current one."""
    import tpv as T
    series = ((raw.get("tpv") or {}).get("series") or {}).get(per) or {}
    cur = T.period_start(today, per, cfg["week_starts_on"])
    prev_start = T.previous_start(cur, per)
    starts = [cur]
    for _ in range(n):
        starts.append(T.previous_start(starts[-1], per))
    starts = list(reversed(starts))
    out = []
    for st in starts:
        key = st.isoformat()
        if st == cur:
            vals = [a[per]["this"] for a in accounts if a[per]["this"] is not None]
        elif st == prev_start:  # the last completed period: the value HubSpot holds now
            vals = [a[per]["last"] if a[per]["last"] is not None else series.get(a["company"], {}).get(key) for a in accounts]
            vals = [v for v in vals if v is not None]
        else:
            vals = [series.get(a["company"], {}).get(key) for a in accounts]
            vals = [v for v in vals if v is not None]
        out.append((key, round(sum(vals)) if vals else None, sum(1 for v in vals if v > 0)))
    return out


def _chart_from(ser, i):
    """Index of the first period that has data, so charts start there instead of a flat run of empty periods."""
    for n, row in enumerate(ser):
        if row[i] is not None:
            return min(n, len(ser) - 2)
    return len(ser) - 2


def _chg(a, b):
    return None if a is None or not b else round((a - b) / b * 100, 1)


def _tpv_band(last, before):
    if last is None and before is None:
        return None
    last = last or 0
    if before is None:
        return "new"
    if before > 0 and last == 0:
        return "stopped"
    if before == 0 and last > 0:
        return "started"
    if before and last >= before * 1.1:
        return "up"
    if before and last <= before * 0.9:
        return "down"
    return "flat"


TPV_BANDS = [("up", "Growing (10%+ up)", "ok"), ("flat", "Steady (within 10%)", None), ("down", "Declining (10%+ down)", "bad"),
             ("stopped", "Stopped (TPV before, none last period)", "bad"), ("started", "Started (none before, some last period)", "ok"),
             ("new", "No earlier history yet", None)]


TPV_LOCAL = [("owner", "CSM", "All CSMs"), ("stage", "Stage", "All stages"), ("tier", "Client tier", "All tiers")]


def _tpv_local(raw, args, accounts, per, prefix=""):
    """A period block’s own filters (CSM, stage, tier), and the accounts that pass them. Keys are per period, e.g. week_owner."""
    meta = raw["meta"]
    filters, out = [], accounts
    for key, label, all_label in TPV_LOCAL:
        k = f"{prefix}{per}_{key}"
        c = Counter((a.get(key) or "__none__") for a in accounts)
        if key == "owner":
            opts = sorted(((o, _owner_name(meta, None if o == "__none__" else o)) for o in c), key=lambda x: x[1])
        elif key == "stage":
            opts = [(st, "No stage" if st == "__none__" else st) for st in sorted(c, key=lambda x: CSM_ORDER.index(x) if x in CSM_ORDER else 99)]
        else:
            opts = [(t, "No tier" if t == "__none__" else t) for t in sorted(c)]
        val = picked(args, k)
        filters.append({"key": k, "label": label, "multi": True, "value": val, "options": [_opt("", all_label)] + [_opt(v, t) for v, t in opts]})
        if val:
            out = [a for a in out if _match(a.get(key), val)]
    return out, filters


def _tpv_period_facts(raw, accounts, per, today, cfg):
    """Everything one period’s block needs: totals for this, last and the period before, and the series."""
    import tpv as T
    ser = _tpv_series(raw, accounts, per, today, cfg)
    series = ((raw.get("tpv") or {}).get("series") or {}).get(per) or {}
    bkey = ser[-3][0]
    f = {"ser": ser, "bkey": bkey,
         "this": sum(a[per]["this"] or 0 for a in accounts), "last": sum(a[per]["last"] or 0 for a in accounts), "before": ser[-3][1],
         "tx_this": sum(a[per]["this_tx"] or 0 for a in accounts), "tx_last": sum(a[per]["last_tx"] or 0 for a in accounts),
         "act_this": sum(1 for a in accounts if (a[per]["this"] or 0) > 0), "act_last": sum(1 for a in accounts if (a[per]["last"] or 0) > 0),
         "bands": Counter(b for b in (_tpv_band(a[per]["last"], series.get(a["company"], {}).get(bkey)) for a in accounts) if b)}
    f["chg"] = _chg(f["this"], f["last"])  # same as HubSpot's This … % change: this period so far vs the whole last period
    return f


def _tpv_period_blocks(raw, meta, accounts, per, f):
    import tpv as T
    word, W = TPV_WORD[per], TPV_WORD[per].capitalize()
    adj = dict(TPV_PERIODS)[per]
    ser = f["ser"]
    series = ((raw.get("tpv") or {}).get("series") or {}).get(per) or {}
    pop = f["chg"]
    blocks = [{"type": "tiles", "title": "", "tiles": [
        {"label": f"This {word} so far", "value": round(f["this"]), "fmt": "sar", "tone": "hero", "note": f"{T.label(ser[-1][0], per)} to date · {f['act_this']:,} accounts transacting",
         "drill": D(tpv="this", tp=per), "help": f"Sum of the CSM records’ This {W} TPV: the current calendar {word} so far (Asia/Riyadh). Click to list the accounts."},
        {"label": f"Last {word}", "value": round(f["last"]), "fmt": "sar", "note": f"{T.label(ser[-2][0], per)} · {f['act_last']:,} accounts transacting", "drill": D(tpv="last", tp=per),
         "help": f"Sum of the CSM records’ Last {W} TPV: the whole previous calendar {word}. Click to list the accounts."},
        {"label": f"{W} over {word}", "value": pop, "fmt": "pct", "tone": ("ok" if pop >= 0 else "bad") if pop is not None else None,
         "note": f"This {word} so far vs last {word}" if pop is not None else f"No TPV last {word}",
         "help": f"Same as HubSpot’s This {W} % change: (this {word} so far − last {word}) ÷ last {word}. Early in a {word} it reads low because the {word} isn’t finished."},
        {"label": f"Accounts transacting last {word}", "value": f["act_last"], "note": f"{f['act_this']:,} this {word} so far", "drill": D(tpv="last", tp=per),
         "help": f"CSM accounts with Last {W} TPV above 0. Click to list them."},
        {"label": "Avg TPV per transacting account", "value": round(f["last"] / f["act_last"]) if f["act_last"] else None, "fmt": "sar", "note": f"Last {word}",
         "help": f"Last {word}’s TPV ÷ accounts with TPV above 0 last {word}."}]},
        {"type": "lines", "title": f"{adj} TPV, {word} over {word} (SAR)", "labels": [T.label(k, per).replace("Week of ", "") for k, _, _ in ser[_chart_from(ser, 1):]],
         "series": [{"name": "TPV (SAR)", "tone": "ok", "values": [v or 0 for _, v, _ in ser[_chart_from(ser, 1):]]}],
         "help": "Starts at the first period with TPV on record; earlier periods have no history yet, so they aren’t drawn as 0."}]
    by = defaultdict(list)
    for a in accounts:
        by[a["owner"]].append(a)
    rows_ = []
    for o, as_ in by.items():
        bv = [series.get(a["company"], {}).get(f["bkey"]) for a in as_]
        bv = sum(v for v in bv if v is not None) if any(v is not None for v in bv) else None
        l = sum(a[per]["last"] or 0 for a in as_)
        t = sum(a[per]["this"] or 0 for a in as_)
        rows_.append({"label": _owner_name(meta, o), "n": len(as_), "this": round(t), "last": round(l),
                      "before": round(bv) if bv is not None else None, "chg": _chg(t, l), "acc": sum(1 for a in as_ if (a[per]["last"] or 0) > 0),
                      "drill": D(tpv="all", tp=per, owner=o)})
    rows_.sort(key=lambda r: -r["last"])
    blocks.append({"type": "table", "title": f"{adj} TPV by CSM", "compact": True,
                   "help_cols": {"CSM": "The CSM record’s owner.", "Accounts": "CSM accounts with a linked company.", f"This {word} so far": f"TPV this {word} to date.",
                                 f"Last {word}": f"TPV in the whole last {word}.",
                                 "Change": f"This {word} so far vs last {word} (HubSpot’s This {W} % change).", f"Transacting last {word}": f"Accounts with TPV above 0 last {word}."},
                   "columns": [["label", "CSM"], ["n", "Accounts", "n", {}], ["this", f"This {word} so far", "sar", {"tpv": "this"}], ["last", f"Last {word}", "sar", {"tpv": "last"}],
                               ["chg", "Change", "pct"], ["acc", f"Transacting last {word}", "n", {"tpv": "last"}]], "rows": rows_})
    return blocks


def _r14(raw, accounts, today):
    """Each account’s TPV and transactions over the last 15 days and the 15 days before, from the daily All Time values."""
    import tpv as T
    info = raw.get("tpv") or {}
    daily, since = info.get("daily") or {}, info.get("daily_from")
    return [(a, *T.rolling(daily, a["csm"], today, 15, since)) for a in accounts]


def _r14_group(raw, today, accounts):
    meta = raw["meta"]
    info = raw.get("tpv") or {}
    import tpv as T
    if not info.get("daily") or info.get("daily_v") != T.DAILY_V:  # nothing saved yet, or saved by the earlier (wrong) version: wait for the next pull
        return {"type": "message", "tone": "warn", "text": "Last 15 days TPV starts saving at the next pull (Pull changes now). "
                "It shows the last 15 days from 15 days after that, and the comparison with the 15 days before from 30 days after."}
    rs = _r14(raw, accounts, today)
    since = info.get("daily_from") or today.isoformat()
    ready_cur = (today - timedelta(days=15)).isoformat() >= since
    ready_prev = (today - timedelta(days=30)).isoformat() >= since
    tot = lambda i: sum(r[i] for r in rs if r[i] is not None) if (ready_cur if i in (1, 2) else ready_prev) else None
    t, tx, p, px = tot(1), tot(2), tot(3), tot(4)
    if not ready_cur:
        sd = date.fromisoformat(since)
        return {"type": "group", "id": "r14", "title": "Last 15 days TPV (rolling)",
                "summary": f"Building up: the dashboard started saving each account’s All Time TPV every day on {sd.strftime('%d %b %Y')}.",
                "blocks": [{"type": "message", "tone": "warn", "text":
                            f"HubSpot keeps only the last ~20 changes of All Time TPV (about two days), so the past can’t be rebuilt from it. "
                            f"The last 15 days show from {(sd + timedelta(days=15)).strftime('%d %b')}, and the comparison with the 15 days before from "
                            f"{(sd + timedelta(days=30)).strftime('%d %b')}. Until then, the Weekly block below has This week vs Last week."}]}
    R = lambda **kw: D(tpv="r14", **kw)
    ch, chx = (_chg(t, p) if p is not None else None), (_chg(tx, px) if px is not None else None)
    tiles = [{"label": "TPV, last 15 days", "value": round(t), "fmt": "sar", "tone": "hero", "drill": R(),
              "note": f"{(today - timedelta(days=14)).strftime('%d %b')} – {today.strftime('%d %b')} (today so far)",
              "help": "All Time TPV now minus All Time TPV 15 days ago, for the accounts in view: a rolling 15 days, not calendar weeks."},
             {"label": "TPV, the 15 days before", "value": round(p) if p is not None else None, "fmt": "sar", "drill": R(w="prev"),
              "note": f"{(today - timedelta(days=29)).strftime('%d %b')} – {(today - timedelta(days=15)).strftime('%d %b')}"},
             {"label": "TPV change", "value": ch, "fmt": "pct", "note": "Last 15 days vs the 15 before", **({"tone": "ok" if ch >= 0 else "bad"} if ch is not None else {})},
             {"label": "Transactions, last 15 days", "value": round(tx), "drill": R(), "note": f"vs {round(px):,} the 15 days before" if px is not None else "the 15 days before: not known yet"},
             {"label": "Transactions change", "value": chx, "fmt": "pct", "note": "Last 15 days vs the 15 before", **({"tone": "ok" if chx >= 0 else "bad"} if chx is not None else {})},
             {"label": "Accounts transacting, last 15 days", "value": sum(1 for r in rs if (r[2] or 0) > 0), "drill": R(act="1"),
              "note": f"vs {sum(1 for r in rs if (r[4] or 0) > 0):,} the 15 days before" if ready_prev else "the 15 days before: not known yet"}]
    per = defaultdict(lambda: [0, 0, 0, 0])
    for a, *v in rs:
        for i in range(4):
            per[a["owner"]][i] += v[i] or 0
    if not ready_prev:
        for v in per.values():
            v[2] = v[3] = None
    pc = lambda a, b: _chg(a, b) if b is not None else None
    rr = lambda x: round(x) if x is not None else None
    rows = sorted(({"label": _owner_name(meta, o), "t": round(v[0]), "p": rr(v[2]), "ch": pc(v[0], v[2]), "tx": round(v[1]), "px": rr(v[3]), "chx": pc(v[1], v[3]),
                    "drill": R(owner=o or "__none__")} for o, v in per.items()), key=lambda r: -r["t"])
    if rows:
        rows.append({"label": "Total", "_total": True, "t": round(t), "p": rr(p), "ch": ch, "tx": round(tx), "px": rr(px), "chx": chx})
    blocks = [{"type": "tiles", "tiles": tiles},
              {"type": "table", "title": "Last 15 days by CSM", "rows": rows,
               "columns": [["label", "CSM"], ["t", "TPV, last 15 days", "sar"], ["p", "TPV, 15 days before", "sar"], ["ch", "TPV change", "pct"],
                           ["tx", "Transactions, last 15 days", "n"], ["px", "Transactions, 15 days before", "n"], ["chx", "Transactions change", "pct"]],
               "help": "Rolling 15 days by CSM (record owner), against the 15 days before."}]
    wait = "" if ready_prev else (f" The comparison with the 15 days before shows from {(date.fromisoformat(since) + timedelta(days=30)).strftime('%d %b')}: "
                                  f"the dashboard has saved daily values since {date.fromisoformat(since).strftime('%d %b')}.")
    return {"type": "group", "id": "r14", "title": "Last 15 days TPV (rolling)",
            "summary": f"SAR {round(t):,} in the last 15 days" + (f" against SAR {round(p):,} in the 15 days before" if p is not None else "")
                       + (f" ({'+' if ch >= 0 else ''}{ch}%)." if ch is not None else ".") + wait, "blocks": blocks}


def _has15(accounts):
    return any((a.get("d15") or {}).get("t") is not None for a in accounts)


def _r15_group(raw, today, accounts):
    """Rolling 15 days, straight from the CSM records’ Last / Previous 15 Days fields (written by the payment sync)."""
    meta = raw["meta"]
    g = lambda a, k: (a.get("d15") or {}).get(k)
    S = lambda k: sum(g(a, k) or 0 for a in accounts)
    t, p, tx, px = S("t"), S("p"), S("tx"), S("px")

    def wauth(xs, rate, weight):  # auth rate of a group: each account’s rate weighted by its transactions
        num = sum((g(a, rate) or 0) * (g(a, weight) or 0) for a in xs if g(a, rate) is not None)
        den = sum(g(a, weight) or 0 for a in xs if g(a, rate) is not None)
        return round(num / den, 1) if den else None
    au, pau = wauth(accounts, "auth", "tx"), wauth(accounts, "pauth", "px")
    ch, chx = _chg(t, p), _chg(tx, px)
    R = lambda **kw: D(tpv="r15", **kw)
    tone = lambda c: {"tone": "ok" if c >= 0 else "bad"} if c is not None else {}
    tiles = [{"label": "TPV, last 15 days", "value": round(t), "fmt": "sar", "tone": "hero", "drill": R(), "help": "Sum of the CSM records’ Last 15 Days TPV: a rolling 15 days, not calendar weeks."},
             {"label": "TPV, previous 15 days", "value": round(p), "fmt": "sar", "drill": R(w="prev"), "help": "Sum of Previous 15 Days TPV: the 15 days before those."},
             {"label": "TPV change", "value": ch, "fmt": "pct", "note": "Last 15 days vs the previous 15", **tone(ch)},
             {"label": "Transactions, last 15 days", "value": round(tx), "drill": R(), "note": f"vs {round(px):,} the previous 15 days"},
             {"label": "Transactions change", "value": chx, "fmt": "pct", "note": "Last 15 days vs the previous 15", **tone(chx)},
             {"label": "Auth rate, last 15 days", "value": au, "fmt": "pct", "note": f"vs {pau}% the previous 15 days" if pau is not None else "Previous 15 days: no data",
              "help": "Each account’s Last 15 Days Auth rate, weighted by its transactions."},
             {"label": "Accounts transacting, last 15 days", "value": sum(1 for a in accounts if (g(a, "tx") or 0) > 0), "drill": R(act="1"),
              "note": f"vs {sum(1 for a in accounts if (g(a, 'px') or 0) > 0):,} the previous 15 days"}]
    per = defaultdict(list)
    for a in accounts:
        per[a["owner"]].append(a)
    rows = []
    for o, xs in per.items():
        st, sp, stx, spx = (sum(g(a, k) or 0 for a in xs) for k in ("t", "p", "tx", "px"))
        if not (st or sp or stx or spx):
            continue
        rows.append({"label": _owner_name(meta, o), "t": round(st), "p": round(sp), "ch": _chg(st, sp), "tx": round(stx), "px": round(spx), "chx": _chg(stx, spx),
                     "au": wauth(xs, "auth", "tx"), "pau": wauth(xs, "pauth", "px"), "drill": R(owner=o or "__none__")})
    rows.sort(key=lambda r: -r["t"])
    if rows:
        rows.append({"label": "Total", "_total": True, "t": round(t), "p": round(p), "ch": ch, "tx": round(tx), "px": round(px), "chx": chx, "au": au, "pau": pau})
    return {"type": "group", "id": "r14", "title": "Last 15 days TPV (rolling)",
            "summary": f"SAR {round(t):,} in the last 15 days against SAR {round(p):,} in the previous 15" + (f" ({'+' if ch >= 0 else ''}{ch}%)." if ch is not None else "."),
            "blocks": [{"type": "tiles", "tiles": tiles},
                       {"type": "table", "title": "Last 15 days by CSM", "rows": rows,
                        "columns": [["label", "CSM"], ["t", "TPV, last 15 days", "sar"], ["p", "TPV, previous 15 days", "sar"], ["ch", "TPV change", "pct"],
                                    ["tx", "Transactions, last 15 days", "n"], ["px", "Transactions, previous 15 days", "n"], ["chx", "Transactions change", "pct"],
                                    ["au", "Auth rate, last 15 days", "pct"], ["pau", "Auth rate, previous 15 days", "pct"]],
                        "help": "Rolling 15 days by CSM (record owner), from the Last / Previous 15 Days fields."}]}


SPEND_COLLAPSE = 0.8  # an account’s spending collapsed when its last 7 days TPV is at most 80% of the previous 7 days (down 20% or more)


def _r7_group(raw, today, accounts):
    """Rolling 7 days, from the CSM records’ Last / Previous 7 days TPV fields (TPV only: there are no 7-day transaction or auth fields)."""
    meta = raw["meta"]
    if not any((a.get("d7") or {}).get("t") is not None for a in accounts):
        return {"type": "message", "text": "Last 7 days TPV is read from the CSM records at the next pull (Pull changes now)."}
    g = lambda a, k: (a.get("d7") or {}).get(k)
    t, p = sum(g(a, "t") or 0 for a in accounts), sum(g(a, "p") or 0 for a in accounts)
    ch = _chg(t, p)
    R = lambda **kw: D(tpv="r7", **kw)
    tone = {"tone": "ok" if ch >= 0 else "bad"} if ch is not None else {}
    act, pact = sum(1 for a in accounts if (g(a, "t") or 0) > 0), sum(1 for a in accounts if (g(a, "p") or 0) > 0)
    grow = sum(1 for a in accounts if (g(a, "t") or 0) > (g(a, "p") or 0) and (g(a, "p") or 0) > 0)
    drop = sum(1 for a in accounts if (g(a, "p") or 0) > 0 and (g(a, "t") or 0) < (g(a, "p") or 0))
    coll = lambda a: (g(a, "p") or 0) > 0 and (g(a, "t") or 0) <= SPEND_COLLAPSE * (g(a, "p") or 0)  # spending collapsed: down 20% or more
    ncoll = sum(1 for a in accounts if coll(a))
    tiles = [{"label": "TPV, last 7 days", "value": round(t), "fmt": "sar", "tone": "hero", "drill": R(), "help": "Sum of the CSM records’ Last 7 days TPV: a rolling 7 days, not a calendar week."},
             {"label": "TPV, previous 7 days", "value": round(p), "fmt": "sar", "drill": R(w="prev"), "help": "Sum of Previous 7 days TPV: the 7 days before those."},
             {"label": "TPV change", "value": ch, "fmt": "pct", "note": "Last 7 days vs the previous 7", **tone},
             {"label": "Accounts with TPV, last 7 days", "value": act, "drill": R(act="1"), "note": f"vs {pact:,} the previous 7 days"},
             {"label": "Accounts growing", "value": grow, "tone": "ok", "drill": R(mv="up"), "note": "more TPV than the previous 7 days"},
             {"label": "Accounts declining", "value": drop, "tone": "bad" if drop else None, "drill": R(mv="down"), "note": "less TPV than the previous 7 days"},
             {"label": "Spending collapsed", "value": ncoll, "tone": "bad" if ncoll else None, "drill": R(mv="collapse"),
              "note": f"TPV down 20%+ · {round(100 * ncoll / max(1, pact))}% of accounts with TPV before",
              "help": "Accounts whose Last 7 days TPV is at least 20% below their Previous 7 days TPV (they had TPV in the previous 7 days)."}]
    per = defaultdict(list)
    for a in accounts:
        per[a["owner"]].append(a)
    rows = []
    for o, xs in per.items():
        st, sp = sum(g(a, "t") or 0 for a in xs), sum(g(a, "p") or 0 for a in xs)
        if not (st or sp):
            continue
        rows.append({"label": _owner_name(meta, o), "t": round(st), "p": round(sp), "ch": _chg(st, sp),
                     "act": sum(1 for a in xs if (g(a, "t") or 0) > 0), "coll": sum(1 for a in xs if coll(a)), "drill": R(owner=o or "__none__")})
    rows.sort(key=lambda r: -r["t"])
    if rows:
        rows.append({"label": "Total", "_total": True, "t": round(t), "p": round(p), "ch": ch, "act": act, "coll": ncoll, "drill": R()})
    crows = sorted(({"label": a["name"] or f"Account {a['csm']}", "csm": _owner_name(meta, a["owner"]), "t": round(g(a, "t") or 0), "p": round(g(a, "p") or 0),
                     "ch": _chg(g(a, "t") or 0, g(a, "p") or 0), "drill": R(mv="collapse", acc=a["csm"])} for a in accounts if coll(a)), key=lambda r: -(r["p"] - r["t"]))
    return {"type": "group", "id": "r7", "title": "Last 7 days TPV (rolling)", "fold": "Show more",
            "summary": f"SAR {round(t):,} in the last 7 days against SAR {round(p):,} in the previous 7" + (f" ({'+' if ch >= 0 else ''}{ch}%)." if ch is not None else "."),
            "blocks": [{"type": "tiles", "tiles": tiles},
                       {"type": "table", "title": "Last 7 days by CSM", "rows": rows,
                        "columns": [["label", "CSM"], ["t", "TPV, last 7 days", "sar", {}], ["p", "TPV, previous 7 days", "sar", {"w": "prev"}], ["ch", "TPV change", "pct"],
                                    ["act", "Accounts with TPV", "n", {"act": "1"}], ["coll", "Spending collapsed", "n", {"mv": "collapse"}]],
                        "help": "Rolling 7 days by CSM (record owner), from the Last / Previous 7 days TPV fields."},
                       {"type": "table", "title": "Spending collapsed accounts", "rows": crows,
                        "headline": f"{ncoll:,} accounts spent at least 20% less in the last 7 days than in the 7 days before." if ncoll else "No account’s spending collapsed.",
                        "help": "Accounts whose Last 7 days TPV is at least 20% below their Previous 7 days TPV, biggest drop first.",
                        "columns": [["label", "Account"], ["csm", "CSM"], ["p", "TPV, previous 7 days", "sar", {}], ["t", "TPV, last 7 days", "sar", {}], ["ch", "Change", "pct"]]}]}


def _csm_tpv_blocks(raw, args, today, cfg, accounts):
    """The TPV report: an overview of every period, then a block for each (weekly, monthly, quarterly, yearly)."""
    import tpv as T
    meta = raw["meta"]
    info = raw.get("tpv") or {}
    blocks = []
    if info.get("error"):
        blocks.append({"type": "message", "tone": "error", "text": f"TPV couldn’t be read from HubSpot: {info['error']}"})
    if not info.get("records"):
        return blocks + [{"type": "message", "text": "No TPV yet. It’s read from the CSM records at the next pull."}], 0
    if accounts and not any(a[p]["this"] is not None or a[p]["last"] is not None for a in accounts for p in T.PERIODS):
        blocks.append({"type": "message", "tone": "error", "text": "The CSM records’ TPV fields (This/Last Week, Month, Quarter and Year TPV) are empty in HubSpot, so everything here shows 0. "
                       "They fill in once the payment-system sync writes them; this report updates at the next pull after that."})
    rolling = [_r7_group(raw, today, accounts), _r15_group(raw, today, accounts) if _has15(accounts) else _r14_group(raw, today, accounts)]
    facts = {per: _tpv_period_facts(raw, accounts, per, today, cfg) for per, _ in TPV_PERIODS}
    overview = []
    for per, adj in TPV_PERIODS:
        f = facts[per]
        overview.append({"label": adj, "cur": T.label(f["ser"][-1][0], per), "this": round(f["this"]), "last": round(f["last"]),
                         "before": round(f["before"]) if f["before"] is not None else None, "chg": f["chg"], "acc": f["act_last"], "drill": D(tpv="last", tp=per)})
    blocks.append({"type": "tiles", "title": "TPV overview", "tiles": [
        {"label": f"{adj} change", "value": facts[per]["chg"], "fmt": "pct", "tone": ("ok" if facts[per]["chg"] >= 0 else "bad") if facts[per]["chg"] is not None else None,
         "note": f"This {TPV_WORD[per]} so far SAR {round(facts[per]['this']):,} vs last SAR {round(facts[per]['last']):,}",
         "help": f"HubSpot’s This {TPV_WORD[per].capitalize()} % change, for all accounts together: (this {TPV_WORD[per]} so far − last {TPV_WORD[per]}) ÷ last {TPV_WORD[per]}. Early in a {TPV_WORD[per]} it reads low because the {TPV_WORD[per]} isn’t finished."} for per, adj in TPV_PERIODS] + [
        {"label": "All-time TPV", "value": round(sum(a.get("all") or 0 for a in accounts)), "fmt": "sar", "tone": "hero", "note": f"{len(accounts):,} accounts",
         "help": "Sum of the CSM records’ All Time TPV: every qualifying payment, with no date limit."}]})
    blocks += rolling  # the overview on top, then the rolling 7 days, then the rolling 15 days
    blocks.append({"type": "table", "title": "Every period at a glance", "compact": True, "no_total": True,
                   "help_cols": {"Period": "Weekly, monthly, quarterly or yearly TPV.", "Current": "The period in progress.", "This period so far": "TPV of the period in progress, to date.",
                                 "Last period": "TPV of the whole previous period.",
                                 "Change": "This period so far vs the last period (HubSpot’s % change).", "Transacting last period": "Accounts with TPV above 0 in the last period."},
                   "columns": [["label", "Period"], ["cur", "Current"], ["this", "This period so far", "sar", {"tpv": "this"}], ["last", "Last period", "sar", {"tpv": "last"}],
                               ["chg", "Change", "pct"], ["acc", "Transacting last period", "n", {}]], "rows": overview})
    for per, adj in TPV_PERIODS:
        local, lf = _tpv_local(raw, args, accounts, per)
        lfacts = _tpv_period_facts(raw, local, per, today, cfg) if len(local) != len(accounts) else facts[per]
        inner = _tpv_period_blocks(raw, meta, local, per, lfacts)
        _mark_drills(inner, loc="1")
        word = TPV_WORD[per]
        chg = lfacts["chg"]
        blocks.append({"type": "group", "title": f"{adj} TPV", "filters": lf, "blocks": inner,
                       "summary": f"SAR {round(lfacts['last']):,} last {word} across {len(local):,} accounts" +
                                  (f"; this {word} so far is {'+' if chg >= 0 else ''}{chg}% against it." if chg is not None else ".") +
                                  " Filter by CSM, stage or tier to narrow this block."})
    blocks.append({"type": "table", "title": "Accounts by change, last period vs the period before", "compact": True, "no_total": True,
                   "help_cols": {"Change": "Growing: 10% or more up. Declining: 10% or more down. Steady: within 10%. Stopped: TPV before, none last period. Started: none before, some last period.",
                                 **{adj: f"Accounts, comparing last {TPV_WORD[per]} with the {TPV_WORD[per]} before. Click to list them." for per, adj in TPV_PERIODS}},
                   "columns": [["label", "Change"]] + [[per, adj, "n", {"tp": per}] for per, adj in TPV_PERIODS],
                   "rows": [{"label": lbl, **{per: facts[per]["bands"].get(k, 0) for per, _ in TPV_PERIODS}, "drill": D(tpv="band", band=k)}
                            for k, lbl, _ in TPV_BANDS if any(facts[per]["bands"].get(k) for per, _ in TPV_PERIODS)]})
    return blocks, facts["month"]["last"]


def csm_tpv_drill(raw, args, spec, page, cfg):
    """The accounts behind a TPV number, with their figures for the chosen period."""
    import tpv as T
    today = datetime.now(ZoneInfo(cfg["timezone"])).date()
    accounts, _, _ = _tpv_accounts(raw, args, today, cfg)
    per = spec.get("tp") if spec.get("tp") in dict(TPV_PERIODS) else "month"
    if spec.get("loc"):  # a number inside a period block: that block’s CSM, stage and tier filters apply
        accounts, _ = _tpv_local(raw, args, accounts, per)
    meta = raw["meta"]
    if spec.get("tpv") == "r7":  # the rolling 7 days, from the CSM records’ own fields
        g = lambda a, k: (a.get("d7") or {}).get(k)
        xs = [a for a in accounts if "owner" not in spec or (a["owner"] or "__none__") == spec["owner"]]
        if spec.get("act") == "1":
            xs = [a for a in xs if (g(a, "t") or 0) > 0]
        if spec.get("mv") == "up":
            xs = [a for a in xs if (g(a, "t") or 0) > (g(a, "p") or 0) and (g(a, "p") or 0) > 0]
        elif spec.get("mv") == "down":
            xs = [a for a in xs if (g(a, "p") or 0) > 0 and (g(a, "t") or 0) < (g(a, "p") or 0)]
        elif spec.get("mv") == "collapse":
            xs = [a for a in xs if (g(a, "p") or 0) > 0 and (g(a, "t") or 0) <= SPEND_COLLAPSE * (g(a, "p") or 0)]
        if spec.get("acc"):
            xs = [a for a in xs if a["csm"] == spec["acc"]]
        k = "p" if spec.get("w") == "prev" else "t"
        xs = [a for a in xs if g(a, "t") or g(a, "p")]
        xs.sort(key=lambda a: -(g(a, k) or 0))
        portal = meta.get("portal") or str(cfg.get("portal_id") or "")
        type_id = meta.get("csm_type") or cfg.get("csm_type_id")
        items = [{"id": a["csm"], "name": a["name"] or f"Account {a['csm']}",
                  "url": f"https://app.hubspot.com/contacts/{portal}/record/{type_id}/{a['csm']}" if portal and type_id else None,
                  "owner": _owner_name(meta, a["owner"]), "cid": a["client_id"] or "—", "t": round(g(a, "t") or 0), "p": round(g(a, "p") or 0),
                  "ch": _chg(g(a, "t") or 0, g(a, "p") or 0)} for a in xs]
        start = max(0, page) * PAGE
        return {"total": len(items), "page": page, "pages": (len(items) + PAGE - 1) // PAGE, "items": items[start:start + PAGE], "named": True, "sorted": True,
                "note": "Largest first.", "columns": [["owner", "CSM"], ["cid", "Client ID"], ["t", "TPV, last 7 days", "sar"], ["p", "TPV, previous 7 days", "sar"],
                                                      ["ch", "Change", "pct"]]}
    if spec.get("tpv") == "r15":  # the rolling 15 days, from the CSM records’ own fields
        g = lambda a, k: (a.get("d15") or {}).get(k)
        xs = [a for a in accounts if "owner" not in spec or (a["owner"] or "__none__") == spec["owner"]]
        if spec.get("act") == "1":
            xs = [a for a in xs if (g(a, "tx") or 0) > 0]
        k = "p" if spec.get("w") == "prev" else "t"
        xs = [a for a in xs if g(a, "t") or g(a, "p")]
        xs.sort(key=lambda a: -(g(a, k) or 0))
        portal = meta.get("portal") or str(cfg.get("portal_id") or "")
        type_id = meta.get("csm_type") or cfg.get("csm_type_id")
        items = [{"id": a["csm"], "name": a["name"] or f"Account {a['csm']}",
                  "url": f"https://app.hubspot.com/contacts/{portal}/record/{type_id}/{a['csm']}" if portal and type_id else None,
                  "owner": _owner_name(meta, a["owner"]), "cid": a["client_id"] or "—", "t": round(g(a, "t") or 0), "p": round(g(a, "p") or 0),
                  "ch": _chg(g(a, "t") or 0, g(a, "p") or 0), "tx": round(g(a, "tx") or 0), "au": g(a, "auth")} for a in xs]
        start = max(0, page) * PAGE
        return {"total": len(items), "page": page, "pages": (len(items) + PAGE - 1) // PAGE, "items": items[start:start + PAGE], "named": True, "sorted": True,
                "note": "Largest first.", "columns": [["owner", "CSM"], ["cid", "Client ID"], ["t", "TPV, last 15 days", "sar"], ["p", "TPV, previous 15 days", "sar"],
                                                      ["ch", "Change", "pct"], ["tx", "Transactions, last 15 days", "n"], ["au", "Auth rate, last 15 days", "pct"]]}
    if spec.get("tpv") == "r14":  # the rolling 15 days
        rs = _r14(raw, accounts, today)
        if "owner" in spec:
            rs = [r for r in rs if (r[0]["owner"] or "__none__") == spec["owner"]]
        if spec.get("act") == "1":
            rs = [r for r in rs if (r[2] or 0) > 0]
        k = 3 if spec.get("w") == "prev" else 1
        rs = [r for r in rs if r[1] or r[3]]
        rs.sort(key=lambda r: -(r[k] or 0))
        portal = meta.get("portal") or str(cfg.get("portal_id") or "")
        type_id = meta.get("csm_type") or cfg.get("csm_type_id")
        items = [{"id": a["csm"], "name": a["name"] or f"Account {a['csm']}",
                  "url": f"https://app.hubspot.com/contacts/{portal}/record/{type_id}/{a['csm']}" if portal and type_id else None,
                  "owner": _owner_name(meta, a["owner"]), "cid": a["client_id"] or "—", "t": round(t or 0), "p": round(p) if p is not None else None,
                  "ch": _chg(t or 0, p) if p is not None else None, "tx": round(tx or 0)}
                 for a, t, tx, p, px in rs]
        start = max(0, page) * PAGE
        return {"total": len(items), "page": page, "pages": (len(items) + PAGE - 1) // PAGE, "items": items[start:start + PAGE], "named": True, "sorted": True,
                "note": "Largest first.", "columns": [["owner", "CSM"], ["cid", "Client ID"], ["t", "TPV, last 15 days", "sar"], ["p", "TPV, 15 days before", "sar"],
                                                      ["ch", "Change", "pct"], ["tx", "Transactions, last 15 days", "n"]]}
    series = ((raw.get("tpv") or {}).get("series") or {}).get(per) or {}
    cur = T.period_start(today, per, cfg["week_starts_on"])
    bkey = T.previous_start(T.previous_start(cur, per), per).isoformat()
    if "owner" in spec:
        o = spec["owner"]
        accounts = [a for a in accounts if (a["owner"] or "__none__") == o]
    what = spec.get("tpv")
    if what == "this":
        accounts = [a for a in accounts if (a[per]["this"] or 0) > 0]
    elif what == "last":
        accounts = [a for a in accounts if (a[per]["last"] or 0) > 0]
    elif what == "band":
        accounts = [a for a in accounts if _tpv_band(a[per]["last"], series.get(a["company"], {}).get(bkey)) == spec.get("band")]
    portal = meta.get("portal") or str(cfg.get("portal_id") or "")
    type_id = meta.get("csm_type") or cfg.get("csm_type_id")
    accounts.sort(key=lambda a: -(a[per]["last"] or 0))
    w = TPV_WORD[per]
    items_all = []
    for a in accounts:
        b = series.get(a["company"], {}).get(bkey)
        items_all.append({"id": a["csm"], "name": a["name"] or f"Account {a['csm']}", "url": f"https://app.hubspot.com/contacts/{portal}/record/{type_id}/{a['csm']}" if portal and type_id else None,
                          "owner": _owner_name(meta, a["owner"]), "cid": a["client_id"] or "—", "crn": a["crn"] or "—", "stage": a["stage"] or "—",
                          "this": a[per]["this"], "last": a[per]["last"], "before": b, "chg": _chg(a[per]["this"], a[per]["last"]), "all": a.get("all")})
    start = max(0, page) * PAGE
    return {"total": len(items_all), "page": page, "pages": (len(items_all) + PAGE - 1) // PAGE, "items": items_all[start:start + PAGE], "named": True,
            "note": f"Sorted by last {w}’s TPV, largest first.", "sorted": True,
            "columns": [["owner", "CSM"], ["cid", "Client ID"], ["crn", "CRN"], ["stage", "CSM stage"], ["this", f"This {w} so far", "sar"], ["last", f"Last {w}", "sar"],
                        ["chg", "Change", "pct"], ["all", "All-time TPV", "sar"]]}


# ---------------------------------------------------------------- CSM → Auth & Transactions
AUTH_BANDS = [("hi", "95% and above", "ok"), ("good", "80% to 95%", None), ("mid", "50% to 80%", "warn"), ("low", "Under 50%", "bad"), ("none", "No auth rate", None)]


def _auth_band(v):
    if v is None:
        return "none"
    return "hi" if v >= 95 else "good" if v >= 80 else "mid" if v >= 50 else "low"


def _avg(xs):
    xs = [x for x in xs if x is not None]
    return round(sum(xs) / len(xs), 1) if xs else None


def _pp(a, b):
    return None if a is None or b is None else round(a - b, 1)


def _atx_series(raw, accounts, per, today, cfg, n=12):
    """[(period start, transactions, average auth rate)] for the last n completed periods plus the current one."""
    import tpv as T
    info = raw.get("tpv") or {}
    stx = (info.get("series_tx") or {}).get(per) or {}
    sau = (info.get("series_auth") or {}).get(per) or {}
    cur = T.period_start(today, per, cfg["week_starts_on"])
    prev = T.previous_start(cur, per)
    starts = [cur]
    for _ in range(n):
        starts.append(T.previous_start(starts[-1], per))
    out = []
    for st in reversed(starts):
        key = st.isoformat()
        if st == cur:
            tx = [a[per]["this_tx"] for a in accounts]
            au = [a[per]["this_auth"] for a in accounts]
        elif st == prev:
            tx = [a[per]["last_tx"] if a[per]["last_tx"] is not None else stx.get(a["csm"], {}).get(key) for a in accounts]
            au = [a[per]["last_auth"] if a[per]["last_auth"] is not None else sau.get(a["csm"], {}).get(key) for a in accounts]
        else:
            tx = [stx.get(a["csm"], {}).get(key) for a in accounts]
            au = [sau.get(a["csm"], {}).get(key) for a in accounts]
        txv = [x for x in tx if x is not None]
        out.append((key, round(sum(txv)) if txv else None, _avg(au)))
    return out


def _atx_facts(raw, accounts, per, today, cfg):
    ser = _atx_series(raw, accounts, per, today, cfg)
    f = {"ser": ser, "tx_this": sum(a[per]["this_tx"] or 0 for a in accounts), "tx_last": sum(a[per]["last_tx"] or 0 for a in accounts), "tx_before": ser[-3][1],
         "au_this": _avg(a[per]["this_auth"] for a in accounts), "au_last": _avg(a[per]["last_auth"] for a in accounts), "au_before": ser[-3][2],
         "n_auth": sum(1 for a in accounts if a[per]["last_auth"] is not None),
         "bands": Counter(_auth_band(a[per]["last_auth"]) for a in accounts)}
    f["tx_chg"] = _chg(f["tx_last"], f["tx_before"])
    f["au_chg"] = _pp(f["au_last"], f["au_before"])
    return f


def _atx_period_blocks(raw, meta, accounts, per, f, part):
    """One period’s block for one part: part "tx" (transactions) or "auth" (auth rate)."""
    import tpv as T
    word, W = TPV_WORD[per], TPV_WORD[per].capitalize()
    ser = f["ser"]
    info = raw.get("tpv") or {}
    stx = (info.get("series_tx") or {}).get(per) or {}
    sau = (info.get("series_auth") or {}).get(per) or {}
    bkey = ser[-3][0]
    labels = [T.label(k, per).replace("Week of ", "") for k, _, _ in ser]
    tone = lambda v: ("ok" if v >= 0 else "bad") if v is not None else None
    by = defaultdict(list)
    for a in accounts:
        by[a["owner"]].append(a)
    if part == "tx":
        blocks = [{"type": "tiles", "title": "", "tiles": [
            {"label": f"This {word} so far", "value": round(f["tx_this"]), "tone": "hero", "note": f"{T.label(ser[-1][0], per)} to date", "drill": D(atx="this", tp=per),
             "help": f"Sum of the CSM records’ This {W} Transactions: qualifying payments in the current calendar {word} so far. Click to list the accounts."},
            {"label": f"Last {word}", "value": round(f["tx_last"]), "note": T.label(ser[-2][0], per), "drill": D(atx="last", tp=per),
             "help": f"Sum of the CSM records’ Last {W} Transactions: qualifying payments in the whole previous calendar {word}. Click to list the accounts."},
            {"label": f"Accounts transacting last {word}", "value": sum(1 for a in accounts if (a[per]["last_tx"] or 0) > 0), "drill": D(atx="last", tp=per),
             "note": f"{sum(1 for a in accounts if (a[per]['this_tx'] or 0) > 0):,} this {word} so far", "help": f"Accounts with at least one transaction last {word}. Click to list them."}]},
            {"type": "lines", "title": f"Transactions, {word} over {word}", "labels": labels[_chart_from(ser, 1):],
             "series": [{"name": "Transactions", "tone": "slate", "values": [v or 0 for _, v, _ in ser[_chart_from(ser, 1):]]}],
             "help": "Starts at the first period with transactions on record; earlier periods have no history yet."}]
        rows_ = []
        for o, as_ in by.items():
            tl = sum(a[per]["last_tx"] or 0 for a in as_)
            rows_.append({"label": _owner_name(meta, o), "n": len(as_), "this": round(sum(a[per]["this_tx"] or 0 for a in as_)), "last": round(tl), "acc": sum(1 for a in as_ if (a[per]["last_tx"] or 0) > 0),
                          "drill": D(atx="all", tp=per, owner=o)})
        rows_.sort(key=lambda r: -r["last"])
        blocks.append({"type": "table", "title": f"Transactions by CSM ({word})", "compact": True,
                       "help_cols": {"CSM": "The CSM record’s owner.", "Accounts": "CSM accounts.", f"This {word} so far": f"Qualifying payments this {word} to date.",
                                     f"Last {word}": f"Qualifying payments in the whole last {word}.", f"Transacting last {word}": f"Accounts with at least one transaction last {word}."},
                       "columns": [["label", "CSM"], ["n", "Accounts", "n", {}], ["this", f"This {word} so far", "n", {"atx": "this"}], ["last", f"Last {word}", "n", {"atx": "last"}],
                                   ["acc", f"Transacting last {word}", "n", {"atx": "last"}]], "rows": rows_})
        return blocks
    blocks = [{"type": "tiles", "title": "", "tiles": [
        {"label": f"Auth rate this {word} so far", "value": f["au_this"], "fmt": "pct", "tone": "hero", "note": "Average across accounts with a rate",
         "help": f"Average of the CSM records’ This {W} Auth rate (the share of payment attempts not rejected), across accounts that have one."},
        {"label": f"Auth rate last {word}", "value": f["au_last"], "fmt": "pct", "note": f"{T.label(ser[-2][0], per)} · {f['n_auth']:,} accounts with a rate", "drill": D(atx="auth", tp=per),
         "help": f"Average of the CSM records’ Last {W} Auth rate, across accounts that have one. Click to list them, lowest first."},
        {"label": f"Under 50% last {word}", "value": f["bands"].get("low", 0), "tone": "bad" if f["bands"].get("low") else "ok", "drill": D(atx="band", band="low", tp=per),
         "note": "Accounts", "help": f"Accounts whose auth rate last {word} was under 50%. Click to list them, lowest first."}]},
        {"type": "lines", "max": 100, "title": f"Average auth rate, {word} over {word} (%)", "labels": labels[_chart_from(ser, 2):],
         "series": [{"name": "Auth rate (%)", "tone": "ok", "values": [v or 0 for _, _, v in ser[_chart_from(ser, 2):]]}],
         "help": "Starts at the first period with an auth rate on record; earlier periods have no history yet."}]
    rows_ = []
    for o, as_ in by.items():
        al = _avg(a[per]["last_auth"] for a in as_)
        rows_.append({"label": _owner_name(meta, o), "n": sum(1 for a in as_ if a[per]["last_auth"] is not None), "this": _avg(a[per]["this_auth"] for a in as_),
                      "last": al, "low": sum(1 for a in as_ if _auth_band(a[per]["last_auth"]) == "low"),
                      "drill": D(atx="auth", tp=per, owner=o)})
    rows_.sort(key=lambda r: (r["last"] is None, r["last"] or 0))
    if rows_:  # the team’s averages, to compare each CSM with
        rows_.append({"label": "All CSMs", "n": f["n_auth"], "this": f["au_this"], "last": f["au_last"],
                      "low": f["bands"].get("low", 0), "_total": True, "drill": None})
    blocks.append({"type": "table", "title": f"Auth rate by CSM ({word})", "compact": True,
                   "help_cols": {"CSM": "The CSM record’s owner.", "Accounts with a rate": f"Accounts with a Last {W} Auth rate. Click to list them, lowest first.",
                                 f"This {word} so far": f"Average auth rate this {word} to date.", f"Last {word}": f"Average auth rate last {word}.",
                                 "Under 50%": f"Accounts under 50% last {word}. Click to list them."},
                   "columns": [["label", "CSM"], ["n", "Accounts with a rate", "n", {}], ["this", f"This {word} so far", "pct"], ["last", f"Last {word}", "pct"],
                               ["low", "Under 50%", "n", {"atx": "band", "band": "low"}]], "rows": rows_})
    return blocks


TXD = {"ftx": ("first_tx", "First transaction", "ftpre"), "ltx": ("last_tx", "Last transaction", "ltpre")}


def _ftx_data(raw, args, today, cfg, accounts, kind="ftx"):
    """Accounts by First (or Last) Transaction Date: the picked period, the same stretch of the one before, and a chart over time."""
    field, word, pk = TXD[kind]
    csm = raw.get("csm") or {}
    opts = [[k, l] for k, l in date_options(word) if k != "any"]
    pre = args.get(pk) if args.get(pk) in {o[0] for o in opts} else "this_month"
    rng = period(args, pk, pre, today, cfg) or date_range("this_month", today, cfg["week_starts_on"])
    prng = _prev_range(pre, rng, today)
    rows = [{"a": a, "ftx": (csm.get(a["csm"]) or {}).get(field)} for a in accounts]
    rows = [r for r in rows if r["ftx"]]
    cur = [r for r in rows if in_range(r["ftx"][:10], rng)]
    prev = [r for r in rows if in_range(r["ftx"][:10], prng)]
    sunday = cfg["week_starts_on"] == "sunday"
    wk = lambda d: d - timedelta(days=(d.weekday() + 1) % 7 if sunday else d.weekday())
    last = min(rng[1] - timedelta(days=1), today)  # never chart days still to come
    # chart: days for a day or week, weeks for a month, months for a year or a custom range
    if pre in ("today", "yesterday", "this_week", "last_week"):
        unit, starts = "day", [last - timedelta(days=i) for i in range(13, -1, -1)]
    elif pre in ("this_month", "last_month"):
        unit, starts = "week", [wk(last) - timedelta(weeks=i) for i in range(11, -1, -1)]
    else:
        m, ms = last.replace(day=1), []
        for _ in range(12):
            ms.append(m)
            m = (m - timedelta(days=1)).replace(day=1)
        unit, starts = "month", list(reversed(ms))

    def bucket(x):
        x = date.fromisoformat(x[:10])
        return x if unit == "day" else wk(x) if unit == "week" else x.replace(day=1)
    cnt = Counter(bucket(r["ftx"]) for r in rows)
    fmt = {"day": lambda x: x.strftime("%d %b"), "week": lambda x: "Wk " + x.strftime("%d %b"), "month": lambda x: x.strftime("%b %Y")}[unit]
    return {"pre": pre, "rng": rng, "cur": cur, "prev": prev, "labels": [fmt(x) for x in starts], "values": [cnt[x] for x in starts], "unit": unit,
            "plabel": SQ_PREV.get(pre, "the previous period"), "filters": [date_filter(pk, f"{word} date", opts, pre, args)], "word": word}


def _ftx_group(raw, args, today, cfg, accounts, kind="ftx"):
    meta = raw["meta"]
    d = _ftx_data(raw, args, today, cfg, accounts, kind)
    w = d["word"].lower()
    cur, prev = d["cur"], d["prev"]
    a, b = len(cur), len(prev)
    ch = _chg(a, b)
    F = lambda **kw: D(atx="ftx", ftx="1", txk=kind, **kw)
    tiles = [{"label": f"Accounts with their {w}", "value": a, "tone": "hero", "drill": F(w="cur"),
              "note": _label(d["pre"], ""), "help": f"CSM accounts whose {d['word'].replace('transaction', 'Transaction')} Date falls in the picked period."},
             {"label": f"Compared with {d['plabel']}", "value": b, "drill": F(w="prev"), "note": f"Accounts with their {w}",
              "help": "The same stretch of the previous period (so far, for a period in progress)."},
             {"label": "Change", "value": ch, "fmt": "pct", "note": f"{a:,} vs {b:,}", "help": "(this period − the previous one) ÷ the previous one."}]
    if ch is not None:
        tiles[2]["tone"] = "ok" if ch >= 0 else "bad"
    owners = defaultdict(lambda: [0, 0])
    for r in cur:
        owners[r["a"]["owner"]][0] += 1
    for r in prev:
        owners[r["a"]["owner"]][1] += 1
    rows = sorted(({"label": _owner_name(meta, o), "cur": x[0], "prev": x[1], "chg": _chg(x[0], x[1]), "drill": F(owner=o or "__none__")}
                   for o, x in owners.items()), key=lambda r: (-r["cur"], -r["prev"]))
    if rows:
        rows.append({"label": "Total", "_total": True, "cur": a, "prev": b, "chg": ch})
    return {"type": "group", "id": kind, "title": f"{d['word']}s",
            "summary": f"{a:,} accounts made their {w} {_label(d['pre'], '')}, against {b:,} {d['plabel']}.",
            "filters": d["filters"], "blocks": [
                {"type": "tiles", "tiles": tiles},
                {"type": "lines", "title": f"Accounts with their {w}, by {d['unit']}", "labels": d["labels"],
                 "series": [{"name": "Accounts", "tone": "slate", "values": d["values"]}], "help": f"Counted on each account’s {d['word'].replace('transaction', 'Transaction')} Date."},
                {"type": "table", "title": "By CSM", "rows": rows,
                 "columns": [["label", "CSM"], ["cur", "This period", "n", {"w": "cur"}], ["prev", f"Compared with {d['plabel']}", "n", {"w": "prev"}], ["chg", "Change", "pct"]],
                 "help": f"Accounts with their {w}, by CSM (record owner)."}]}


def _csm_atx_blocks(raw, args, today, cfg, accounts):
    """The Auth & Transactions report: transactions (overview, then a block per period), then auth rate (the same)."""
    import tpv as T
    meta = raw["meta"]
    info = raw.get("tpv") or {}
    blocks = []
    if info.get("error"):
        blocks.append({"type": "message", "tone": "error", "text": f"The CSM records couldn’t be read from HubSpot: {info['error']}"})
    if not info.get("records"):
        return blocks + [{"type": "message", "text": "No data yet. It’s read from the CSM records at the next pull."}], 0
    if accounts and not any(a[p]["this_tx"] is not None or a[p]["last_tx"] is not None or a[p]["last_auth"] is not None for a in accounts for p in T.PERIODS):
        blocks.append({"type": "message", "tone": "error", "text": "The CSM records’ Transactions and Auth rate fields are empty in HubSpot, so everything here shows 0. "
                       "They fill in once the payment-system sync writes them; this report updates at the next pull after that."})
    facts = {per: _atx_facts(raw, accounts, per, today, cfg) for per, _ in TPV_PERIODS}
    tone = lambda v: ("ok" if v >= 0 else "bad") if v is not None else None

    def period_groups(part, prefix, noun):
        out = []
        for per, adj in TPV_PERIODS:
            local, lf = _tpv_local(raw, args, accounts, per, prefix=prefix)
            lfacts = _atx_facts(raw, local, per, today, cfg) if len(local) != len(accounts) else facts[per]
            inner = _atx_period_blocks(raw, meta, local, per, lfacts, part)
            _mark_drills(inner, loc="1", pf=prefix)
            word = TPV_WORD[per]
            if part == "tx":
                summ = f"{round(lfacts['tx_last']):,} transactions last {word} across {len(local):,} accounts"
            else:
                summ = (f"Average auth rate {lfacts['au_last']}% last {word} across {lfacts['n_auth']:,} accounts with a rate" if lfacts["au_last"] is not None else f"No auth rate last {word}") + \
                       f", {lfacts['bands'].get('low', 0):,} under 50%"
            out.append({"type": "group", "title": f"{adj} {noun}", "filters": lf, "blocks": inner,
                        "summary": summ + ". Filter by CSM, stage or tier to narrow this block."})
        return out

    blocks.append(_ftx_group(raw, args, today, cfg, accounts, "ftx"))
    blocks.append(_ftx_group(raw, args, today, cfg, accounts, "ltx"))
    # ---- Transactions
    blocks.append({"type": "tiles", "title": "Transactions overview", "tiles": [
        {"label": f"{adj} change", "value": _chg(facts[per]["tx_this"], facts[per]["tx_last"]), "fmt": "pct",
         "tone": tone(_chg(facts[per]["tx_this"], facts[per]["tx_last"])),
         "note": f"This {TPV_WORD[per]} so far {round(facts[per]['tx_this']):,} vs last {round(facts[per]['tx_last']):,} transactions",
         "help": f"Worked out like HubSpot’s TPV % change (HubSpot has no transactions % change field): (this {TPV_WORD[per]}’s transactions so far − last {TPV_WORD[per]}’s) ÷ last {TPV_WORD[per]}’s. Early in a {TPV_WORD[per]} it reads low because the {TPV_WORD[per]} isn’t finished."} for per, adj in TPV_PERIODS] + [
        {"label": "All-time transactions", "value": round(sum(a.get("all_tx") or 0 for a in accounts)), "tone": "hero", "note": f"{len(accounts):,} accounts",
         "help": "Sum of the CSM records’ All Time Transactions."}]})
    blocks.append({"type": "table", "title": "Transactions: every period at a glance", "compact": True, "no_total": True,
                   "help_cols": {"Period": "Weekly, monthly, quarterly or yearly.", "Current": "The period in progress.", "This period so far": "Qualifying payments in the period in progress.",
                                 "Last period": "Qualifying payments in the whole previous period."},
                   "columns": [["label", "Period"], ["cur", "Current"], ["this", "This period so far", "n", {"atx": "this"}], ["last", "Last period", "n", {}]],
                   "rows": [{"label": adj, "cur": T.label(facts[per]["ser"][-1][0], per), "this": round(facts[per]["tx_this"]), "last": round(facts[per]["tx_last"]), "drill": D(atx="last", tp=per)} for per, adj in TPV_PERIODS]})
    blocks += period_groups("tx", "t_", "transactions")
    # ---- Auth rate
    blocks.append({"type": "tiles", "title": "Auth rate overview", "tiles": [
        {"label": f"{adj} auth rate", "value": facts[per]["au_last"], "fmt": "pct", "drill": D(atx="auth", tp=per),
         "note": f"Last {TPV_WORD[per]} · {facts[per]['n_auth']:,} accounts with a rate",
         "help": f"Average Last {TPV_WORD[per].capitalize()} Auth rate across accounts that have one. Click to list them, lowest first."} for per, adj in TPV_PERIODS] + [
        {"label": "Under 50% last month", "value": facts["month"]["bands"].get("low", 0), "tone": "bad" if facts["month"]["bands"].get("low") else "ok",
         "drill": D(atx="band", band="low", tp="month"), "note": "Accounts", "help": "Accounts whose Last Month Auth rate was under 50%. Click to list them."}]})
    blocks.append({"type": "table", "title": "Auth rate: every period at a glance", "compact": True, "no_total": True,
                   "help_cols": {"Period": "Weekly, monthly, quarterly or yearly.", "Current": "The period in progress.", "This period so far": "Average auth rate in the period in progress.",
                                 "Last period": "Average auth rate in the previous period.", "Accounts with a rate": "Accounts with an auth rate last period. Click to list them, lowest first."},
                   "columns": [["label", "Period"], ["cur", "Current"], ["this", "This period so far", "pct"], ["last", "Last period", "pct"],
                               ["n", "Accounts with a rate", "n", {}]],
                   "rows": [{"label": adj, "cur": T.label(facts[per]["ser"][-1][0], per), "this": facts[per]["au_this"], "last": facts[per]["au_last"], "n": facts[per]["n_auth"], "drill": D(atx="auth", tp=per)} for per, adj in TPV_PERIODS]})
    blocks += period_groups("auth", "a_", "auth rate")
    blocks.append({"type": "table", "title": "Accounts by auth rate, last period", "compact": True, "no_total": True,
                   "help_cols": {"Auth rate": "The account’s auth rate in the last complete period: the share of payment attempts not rejected.",
                                 **{adj: f"Accounts, by Last {TPV_WORD[per].capitalize()} Auth rate. Click to list them." for per, adj in TPV_PERIODS}},
                   "columns": [["label", "Auth rate"]] + [[per, adj, "n", {"tp": per}] for per, adj in TPV_PERIODS],
                   "rows": [{"label": lbl, **{per: facts[per]["bands"].get(k, 0) for per, _ in TPV_PERIODS}, "drill": D(atx="band", band=k)} for k, lbl, _ in AUTH_BANDS]})
    return blocks, facts["month"]["tx_last"]


def csm_atx_drill(raw, args, spec, page, cfg):
    """The accounts behind an Auth & Transactions number, with their figures for that period."""
    import tpv as T
    today = datetime.now(ZoneInfo(cfg["timezone"])).date()
    accounts, _, _ = _tpv_accounts(raw, args, today, cfg)
    per = spec.get("tp") if spec.get("tp") in dict(TPV_PERIODS) else "month"
    if spec.get("ftx") == "1":  # First transactions: accounts whose First Transaction Date is in the period (or the one compared with)
        fd = _ftx_data(raw, args, today, cfg, accounts, spec.get("txk") if spec.get("txk") in TXD else "ftx")
        rs = list(fd["prev"] if spec.get("w") == "prev" else fd["cur"])
        if "owner" in spec:
            rs = [r for r in rs if (r["a"]["owner"] or "__none__") == spec["owner"]]
        rs.sort(key=lambda r: r["ftx"], reverse=True)
        meta = raw["meta"]
        portal = meta.get("portal") or str(cfg.get("portal_id") or "")
        type_id = meta.get("csm_type") or cfg.get("csm_type_id")
        items = [{"id": r["a"]["csm"], "name": r["a"]["name"] or f"Account {r['a']['csm']}",
                  "url": f"https://app.hubspot.com/contacts/{portal}/record/{type_id}/{r['a']['csm']}" if portal and type_id else None,
                  "ftx": r["ftx"][:10], "owner": _owner_name(meta, r["a"]["owner"]), "cid": r["a"]["client_id"] or "—", "stage": r["a"]["stage"] or "—",
                  "all_tx": r["a"].get("all_tx")} for r in rs]
        start = max(0, page) * PAGE
        return {"total": len(items), "page": page, "pages": (len(items) + PAGE - 1) // PAGE, "items": items[start:start + PAGE], "named": True,
                "note": "Newest first.", "sorted": True,
                "columns": [["ftx", fd["word"]], ["owner", "CSM"], ["cid", "Client ID"], ["stage", "CSM stage"], ["all_tx", "All-time transactions", "n"]]}
    if spec.get("loc"):  # a number inside a period block: that block’s own CSM, stage and tier filters apply
        accounts, _ = _tpv_local(raw, args, accounts, per, prefix=spec.get("pf") if spec.get("pf") in ("t_", "a_") else "a_")
    meta = raw["meta"]
    info = raw.get("tpv") or {}
    stx = (info.get("series_tx") or {}).get(per) or {}
    sau = (info.get("series_auth") or {}).get(per) or {}
    cur = T.period_start(today, per, cfg["week_starts_on"])
    bkey = T.previous_start(T.previous_start(cur, per), per).isoformat()
    if "owner" in spec:
        accounts = [a for a in accounts if (a["owner"] or "__none__") == spec["owner"]]
    what = spec.get("atx")
    order = lambda a: -(a[per]["last_tx"] or 0)
    note = "Sorted by last " + TPV_WORD[per] + "’s transactions, most first."
    if what == "this":
        accounts = [a for a in accounts if (a[per]["this_tx"] or 0) > 0]
    elif what == "last":
        accounts = [a for a in accounts if (a[per]["last_tx"] or 0) > 0]
    elif what == "auth":
        accounts = [a for a in accounts if a[per]["last_auth"] is not None]
        order, note = (lambda a: a[per]["last_auth"]), "Sorted by last " + TPV_WORD[per] + "’s auth rate, lowest first."
    elif what == "band":
        accounts = [a for a in accounts if _auth_band(a[per]["last_auth"]) == spec.get("band")]
        order, note = (lambda a: (a[per]["last_auth"] if a[per]["last_auth"] is not None else 999)), "Sorted by last " + TPV_WORD[per] + "’s auth rate, lowest first."
    accounts.sort(key=order)
    portal = meta.get("portal") or str(cfg.get("portal_id") or "")
    type_id = meta.get("csm_type") or cfg.get("csm_type_id")
    w = TPV_WORD[per]
    items_all = []
    for a in accounts:
        items_all.append({"id": a["csm"], "name": a["name"] or f"Account {a['csm']}", "url": f"https://app.hubspot.com/contacts/{portal}/record/{type_id}/{a['csm']}" if portal and type_id else None,
                          "owner": _owner_name(meta, a["owner"]), "cid": a["client_id"] or "—", "crn": a["crn"] or "—", "stage": a["stage"] or "—",
                          "tx_this": a[per]["this_tx"], "tx_last": a[per]["last_tx"], "au_this": a[per]["this_auth"], "au_last": a[per]["last_auth"], "all_tx": a.get("all_tx")})
    start = max(0, page) * PAGE
    return {"total": len(items_all), "page": page, "pages": (len(items_all) + PAGE - 1) // PAGE, "items": items_all[start:start + PAGE], "named": True,
            "note": note, "sorted": True,
            "columns": [["owner", "CSM"], ["cid", "Client ID"], ["crn", "CRN"], ["stage", "CSM stage"], ["tx_this", f"Transactions this {w} so far", "n"],
                        ["tx_last", f"Transactions last {w}", "n"], ["au_this", f"Auth rate this {w} so far", "pct"], ["au_last", f"Auth rate last {w}", "pct"],
                        ["all_tx", "All-time transactions", "n"]]}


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
                  best("l2deal", "Best lead → deal", "{v} of {n} leads became deals", "pct", min_leads=min_n)]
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


def _not_marketing_seqs(raw):
    """Sequences that aren’t email marketing: CSM sequences (“CSM - …”), anything named “cadence”, and the activation cadences’ sequences."""
    import cadence
    meta = raw["meta"]
    names = meta.get("seq_names") or {}
    out = {sid for sid, n in names.items() if (n or "").strip().lower().startswith("csm") or "cadence" in (n or "").lower() or "candence" in (n or "").lower()}
    try:
        for ids in cadence.effective_sequences(cadence.load_settings(), names).values():
            out |= {str(i) for i in ids}
    except Exception:  # the cadence setup is optional
        pass
    return out


def _marketing_emails(raw):
    """The sequence emails that are email marketing: not CSM or cadence sequences, and not sent from the main domain (darbpay.com)."""
    skip = _not_marketing_seqs(raw)
    return {k: v for k, v in (raw.get("seq_emails") or {}).items()
            if v[1] not in skip and not (len(v) > 10 and v[10] == MAIN_DOMAIN)}


def filter_email(raw, args, today, cfg):
    """Sequence emails matching the Email filters (activity date, sequence, sender). Returns (emails, filters)."""
    meta = raw["meta"]
    allm = _marketing_emails(raw)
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
    dom_opts = [_opt("", "All sending domains")] + [_opt(d, d) for d, _ in doms.most_common() if d != MAIN_DOMAIN]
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


def _email_tpv_links(raw, enr):
    """Email-marketing contacts that became CSM accounts: [(sequence, contact, CSM record id, record, TPV record, first email day)].
    An account counts when its contact got the sequence’s first email on or before the account’s first transaction (or it hasn’t transacted yet)."""
    acc_of = defaultdict(set)
    for rid, cids in (raw.get("csm_contacts") or {}).items():
        for c in cids or []:
            acc_of[c].add(rid)
    csm, tpvr = raw.get("csm") or {}, ((raw.get("tpv") or {}).get("records") or {})
    out, seen = [], set()
    for (sid, _), e in enr.items():
        c = e["contact"]
        for rid in acc_of.get(c or "", ()):
            r = csm.get(rid)
            if not r or (sid, rid) in seen:
                continue
            if r.get("first_tx") and e["first"] > r["first_tx"]:
                continue  # already transacting before the email: not from email marketing
            seen.add((sid, rid))
            out.append((sid, c, rid, r, tpvr.get(rid) or {}, e["first"]))
    return out


def _deal_days_by_contact(raw):
    out = defaultdict(list)
    for did, cids in (raw.get("deal_contacts") or {}).items():
        d = (raw.get("bdm") or {}).get(did)
        if d and d.get("created"):
            for c in cids:
                out[c].append(d["created"])
    return out


def _enr_deal(e, deals):
    """A deal was created on the contact on or after the enrollment’s first email."""
    return bool(e["contact"]) and any(day >= e["first"] for day in deals.get(e["contact"], ()))


def _email_dataset_block(raw, enr):
    """Open, click, reply and deal rates by the contact’s Data Set type."""
    ds = raw.get("dataset") or {}
    if not ds:
        return [{"type": "message", "text": "Data Set type is read on the next pull (Pull changes now)."}] if raw.get("dataset_v") is None else []
    deals = _deal_days_by_contact(raw)
    g = defaultdict(list)
    for e in enr.values():
        g[ds.get(e["contact"] or "", "No Data Set type")].append(e)

    def row(label, es, drill=True):
        n = len(es)
        o, c, r = sum(e["opened"] for e in es), sum(e["clicked"] for e in es), sum(e["replied"] for e in es)
        d = sum(_enr_deal(e, deals) for e in es)
        out = {"label": label, "n": n, "opened": o, "open_rate": _pct2(o, n), "clicked": c, "click_rate": _pct2(c, n),
               "replied": r, "reply_rate": _pct2(r, n), "deals": d, "deal_rate": _pct2(d, n)}
        if drill:
            out["drill"] = D(em="enrolled", dst=label)
        return out
    rows = sorted((row(k, v) for k, v in g.items()), key=lambda x: (x["label"] == "No Data Set type", -x["n"]))
    rows.append({**row("Total", list(enr.values()), False), "_total": True})
    best = max((r for r in rows if not r.get("_total") and r["n"] >= 50 and r["label"] != "No Data Set type"), key=lambda r: r["reply_rate"] or 0, default=None)
    return [{"type": "table", "title": "Performance by Data Set type", "compact": True, "rows": rows,
             "headline": (f"Best reply rate: {best['label']} ({best['reply_rate']}% of {best['n']:,} enrollments)." if best else ""),
             "help": "Each enrollment (a person in a sequence) by the contact’s Data Set type. Rates are out of enrollments.",
             "help_cols": {"Deals": "Enrollments where a deal was created on the contact on or after the first sequence email.",
                           "Opened": "Opened at least one email.", "Clicked": "Clicked a link at least once.", "Replied": "Replied at least once."},
             "columns": [["label", "Data Set type"], ["n", "Enrollments", "n", {}], ["opened", "Opened", "n", {"em": "opened"}], ["open_rate", "Open rate", "pct"],
                         ["clicked", "Clicked", "n", {"em": "clicked"}], ["click_rate", "Click rate", "pct"], ["replied", "Replied", "n", {"em": "replied"}],
                         ["reply_rate", "Reply rate", "pct"], ["deals", "Deals", "n", {"em": "deal"}], ["deal_rate", "Deal rate", "pct"]]}]


def _email_bd_owner(raw):
    """{contact: BD (owner of the contact’s newest BD-pipeline deal)}."""
    meta = raw["meta"]
    bd_pipe = next((p for p, l in (meta.get("pipelines") or {}).items() if (l or "").strip().lower() in ("bd", "bd pipeline")), "906548633")
    best = {}
    for did, cids in (raw.get("deal_contacts") or {}).items():
        d = (raw.get("bdm") or {}).get(did)
        if not d or not d.get("owner"):
            continue
        key = (d.get("pipe_id") == bd_pipe, d.get("created") or "")
        for c in cids:
            if c not in best or key > best[c][0]:
                best[c] = (key, d["owner"])
    return {c: o for c, (_, o) in best.items()}


def _email_tx_range(args, today, cfg):
    opts = date_options("First transaction", all_value="", all_label="Any first transaction date")
    pre = args.get("emtx", "") if args.get("emtx", "") in {o[0] for o in opts} else ""
    return opts, pre, (period(args, "emtx", pre, today, cfg) if pre else None)


def _em_co_rows(raw, args, today, cfg, active_only=True):
    """Email marketing companies (company Lead source Email marketing / Hub Marketing) whose First Transaction Date is in the picked range."""
    trng = _email_tx_range(args, today, cfg)[2]
    out = []
    for cid, c in (raw.get("em_co") or {}).items():
        if active_only and not (c.get("ftx") and (trng is None or in_range(c["ftx"], trng))):
            continue
        out.append((cid, c))
    return out


KYB_STATUS_ORDER = ["ACTIVE", "PENDING", "REJECTED", "SUSPENDED", "OFFBOARDED", "Unassigned"]


def _em_kyb_rows(raw, args, today, cfg):
    """Email marketing companies by their own filters: Account created (kyd) and KYB status (kys, multi)."""
    opts = date_options("Account created", all_value="", all_label="Any account created date")
    pre = args.get("kyd", "") if args.get("kyd", "") in {o[0] for o in opts} else ""
    rng = period(args, "kyd", pre, today, cfg) if pre else None
    st = picked(args, "kys")
    allc = raw.get("em_co") or {}
    stat = lambda c: c.get("status") or "Unassigned"
    rows = [(cid, c) for cid, c in allc.items() if c.get("acct") and in_range(c["acct"], rng) and (not st or stat(c) in st)]
    seen = sorted({stat(c) for c in allc.values()}, key=lambda x: (KYB_STATUS_ORDER.index(x) if x in KYB_STATUS_ORDER else 99, x))
    filters = [date_filter("kyd", "Account created", opts, pre, args),
               {"key": "kys", "label": "KYB status", "options": [_opt("", "Every KYB status")] + [_opt(x, x.capitalize() if x.isupper() else x) for x in seen], "value": st, "multi": True}]
    return rows, filters, pre, stat


def _email_kyb_group(raw, args, today, cfg):
    """KYB active: email marketing companies by Account created and KYB status (company records only)."""
    meta = raw["meta"]
    if raw.get("em_co_v") != 2:
        return [{"type": "message", "text": "KYB status and Account created are read on the next pull (Pull changes now)."}]
    rows, filters, pre, stat = _em_kyb_rows(raw, args, today, cfg)
    K = lambda **kw: D(em="kyb", tpv="1", **kw)
    c = Counter(stat(x) for _, x in rows)
    when = _label(pre, "") if pre else "at any time"
    csm = raw.get("csm") or {}
    tiles = [{"label": "Accounts created", "value": len(rows), "tone": "hero", "drill": K(), "note": f"Account created {when}",
              "help": "Companies with Lead source Email marketing or Hub Marketing whose Account created date is in the picked range."}]
    for s_ in KYB_STATUS_ORDER:
        if c[s_] or s_ in ("ACTIVE", "PENDING", "REJECTED"):
            tiles.append({"label": s_.capitalize() if s_.isupper() else s_, "value": c[s_], "drill": K(st=s_),
                          "tone": "ok" if s_ == "ACTIVE" else "bad" if s_ in ("REJECTED", "SUSPENDED") else None,
                          "note": f"{_pct2(c[s_], len(rows)) or 0:g}% of accounts" if rows else ""})
    tiles.append({"label": "Transacting", "value": sum(1 for _, x in rows if x.get("ftx")), "drill": K(tx="1"), "note": "have a First Transaction Date"})
    crow = [{"label": x.get("name") or f"Company {cid}", "acct": x.get("acct"), "status": stat(x), "kyb": x.get("kyb") or "—", "first_tx": x.get("ftx") or "—",
             "all": round(x.get("all") or 0), "tier": x.get("tier") or "—",
             "csm": _owner_name(meta, (csm.get(x.get("csm") or "") or {}).get("owner")) if csm.get(x.get("csm") or "") else "—",
             "bd": _owner_name(meta, x.get("owner")) if x.get("owner") else "—", "drill": K(cid=cid)} for cid, x in rows]
    crow.sort(key=lambda r: (r["acct"] or ""), reverse=True)
    if crow:
        crow.append({"label": f"Total ({len(crow):,} companies)", "_total": True, "all": sum(r["all"] for r in crow), "acct": "", "status": "", "kyb": "", "first_tx": "",
                     "tier": "", "csm": "", "bd": "", "drill": K()})
    srows = []
    for s_ in sorted(c, key=lambda x: (KYB_STATUS_ORDER.index(x) if x in KYB_STATUS_ORDER else 99, x)):
        xs = [x for _, x in rows if stat(x) == s_]
        srows.append({"label": s_, "n": len(xs), "tx": sum(1 for x in xs if x.get("ftx")), "all": round(sum(x.get("all") or 0 for x in xs)), "drill": K(st=s_)})
    return [{"type": "group", "id": "emkyb", "title": "KYB active", "fold": "Show more", "filters": filters,
             "summary": f"{len(rows):,} email marketing companies created an account {when}; {c['ACTIVE']:,} are KYB active.",
             "blocks": [
        {"type": "tiles", "tiles": tiles},
        {"type": "table", "title": "By KYB status", "compact": True, "rows": srows,
         "help_cols": {"Transacting": "Companies with a First Transaction Date."},
         "columns": [["label", "KYB status"], ["n", "Companies", "n", {}], ["tx", "Transacting", "n", {"tx": "1"}], ["all", "All-time TPV", "sar", {}]]},
        {"type": "table", "title": "Companies", "rows": crow,
         "headline": f"{len(rows):,} companies, newest account first." if rows else "No companies match.",
         "help": "One row per company (company record). KYB status is the company’s KYB Status (Client Status). CSM: owner of the company’s CSM record. BD: the company owner.",
         "columns": [["label", "Company"], ["acct", "Account created"], ["status", "KYB status"], ["kyb", "KYB approved"], ["first_tx", "First transaction"],
                     ["all", "All-time TPV", "sar", {}], ["tier", "Client tier"], ["csm", "CSM"], ["bd", "BD"]]}]}]


def _email_tpv_blocks(raw, enr, args, today, cfg):
    """TPV of the companies that came from email marketing, from the company records only. Own filter: First transaction date."""
    meta = raw["meta"]
    if raw.get("em_co_v") is None:
        return [{"type": "message", "text": "Email marketing companies are read on the next pull (Pull changes now)."}]
    opts, pre, trng = _email_tx_range(args, today, cfg)
    allc = raw.get("em_co") or {}
    act = _em_co_rows(raw, args, today, cfg)
    T = lambda **kw: D(em="tpv", tpv="1", **kw)  # tpv: amounts open the companies too
    sm = lambda k, xs: round(sum((c.get(k) or 0) for _, c in xs))
    csm_owner = lambda c: _owner_name(meta, ((raw.get("csm") or {}).get(c.get("csm") or "") or {}).get("owner")) if c.get("csm") and (raw.get("csm") or {}).get(c["csm"]) else "—"
    crow = [{"label": c.get("name") or f"Company {cid}", "wk": round(c.get("wk") or 0), "wk_tx": round(c.get("wk_tx") or 0),
             "lwk": round(c.get("lwk") or 0), "lwk_tx": round(c.get("lwk_tx") or 0), "first_tx": c.get("ftx"), "tier": c.get("tier") or "—",
             "csm": csm_owner(c), "bd": _owner_name(meta, c.get("owner")) if c.get("owner") else "—", "drill": T(cid=cid)} for cid, c in act]
    crow.sort(key=lambda x: (-(x["wk"] + x["lwk"]), x["label"]))
    if crow:
        crow.append({"label": f"Total ({len(crow):,} companies)", "_total": True, **{k: sum(x[k] for x in crow) for k in ("wk", "wk_tx", "lwk", "lwk_tx")},
                     "first_tx": "", "tier": "", "csm": "", "bd": "", "drill": T()})
    src = defaultdict(list)
    for cid, c in act:
        src[c.get("src") or "—"].append((cid, c))
    srows = [{"label": k, "n": sum(1 for c in allc.values() if (c.get("src") or "—") == k), "active": len(v), "all": sm("all", v), "mon": sm("mon", v),
              "d30": sm("d30", v), "tx": sm("all_tx", v), "drill": T(src=k)} for k, v in sorted(src.items(), key=lambda kv: -len(kv[1]))]
    when = _label(pre, "") if pre else "at any time"
    return [{"type": "group", "id": "emtpv", "title": "TPV from email marketing companies", "fold": "Show more",
             "summary": f"{len(act):,} companies with Lead source Email marketing or Hub Marketing had their first transaction {when}, with SAR {sm('all', act):,} all-time TPV.",
             "filters": [date_filter("emtx", "First transaction date", opts, pre, args)],
             "blocks": [
        {"type": "tiles", "tiles": [
            {"label": "Email marketing companies", "value": len(allc), "note": f"{sum(1 for c in allc.values() if c.get('ftx')):,} have transacted",
             "help": "Companies whose Lead source (on the company) is Email marketing or Hub Marketing."},
            {"label": "Active (first transaction)", "value": len(act), "tone": "ok", "drill": T(), "note": f"First transaction {when}",
             "help": "Of those, the companies whose First Transaction Date (on the company) is in the picked range."},
            {"label": "All-time TPV", "value": sm("all", act), "fmt": "sar", "tone": "hero", "drill": T(), "note": f"{sm('all_tx', act):,} transactions",
             "help": "All Time TPV of those companies (company record)."},
            {"label": "TPV this month", "value": sm("mon", act), "fmt": "sar", "drill": T(), "note": f"{sm('mon_tx', act):,} transactions", "help": "This Month TPV (company record)."},
            {"label": "TPV last 30 days", "value": sm("d30", act), "fmt": "sar", "drill": T(), "help": "Last 30 Days TPV (company record)."}]},
        {"type": "table", "title": "Companies", "rows": crow,
         "headline": f"{len(act):,} active companies from email marketing." if act else "No companies match.",
         "help": "One row per company. Weeks run Sunday to Saturday. CSM: owner of the company’s CSM record. BD: the company owner.",
         "columns": [["label", "Company"], ["wk", "TPV this week", "sar", {}], ["wk_tx", "Transactions this week", "n", {}], ["lwk", "TPV last week", "sar", {}],
                     ["lwk_tx", "Transactions last week", "n", {}], ["first_tx", "First transaction"], ["tier", "Client tier"], ["csm", "CSM"], ["bd", "BD"]]},
        {"type": "table", "title": "By lead source", "compact": True, "rows": srows,
         "help_cols": {"Companies": "Companies with this Lead source (any first transaction date).", "Active": "First Transaction Date in the picked range."},
         "columns": [["label", "Lead source"], ["n", "Companies", "n"], ["active", "Active", "n", {}], ["all", "All-time TPV", "sar", {}],
                     ["mon", "TPV this month", "sar", {}], ["d30", "TPV last 30 days", "sar", {}], ["tx", "Transactions", "n", {}]]}]}]


def _pct2(part, whole):
    return round(100 * part / whole, 2) if whole else None


def _seq_stats(items, emails_sent):
    n = len(items)
    c = lambda k: sum(1 for e in items if e[k])
    _pct = _pct2  # HubSpot shows sequence rates to two decimals
    return {"enrolled": n, "sent": emails_sent, "replies": c("replied"), "reply_rate": _pct(c("replied"), n), "noresp": c("noresp"), "noresp_rate": _pct(c("noresp"), n),
            "opens": c("opened"), "open_rate": _pct(c("opened"), n), "clicks": c("clicked"), "click_rate": _pct(c("clicked"), n),
            "bounced": c("bounced"), "bounce_rate": _pct(c("bounced"), n), "unsubs": c("unsub"), "unsub_rate": _pct(c("unsub"), n)}


EM_SCOPES = {"sr": ("Sent date", None, None), "ds": ("Sent date", "Data Set type", "All Data Set types"),
             "dm": ("Sent date", "Sending domain", "All sending domains"), "us": ("Sent date", "User", "All users"),
             "tp": ("Sent date", "Template", "All templates")}


def _em_scope(raw, args, today, cfg, pk):
    """The marketing emails one Email report counts, by its own filters: Sent date ({pk}d) and, where it has one, a multi-select ({pk}f)."""
    allm = _marketing_emails(raw)
    opts = date_options("Sent", all_value="", all_label="All sent dates")
    pre = args.get(f"{pk}d", "") if args.get(f"{pk}d", "") in {o[0] for o in opts} else ""
    rng = period(args, f"{pk}d", pre, today, cfg) if pre else None
    _, flabel, fall = EM_SCOPES.get(pk, EM_SCOPES["sr"])
    want = picked(args, f"{pk}f") if flabel else []
    meta = raw["meta"]
    ds = raw.get("dataset") or {}
    if pk == "ds":
        key = lambda v: ds.get(v[6] or "", "No Data Set type")
        fopts = sorted({ds.get(v[6] or "", "No Data Set type") for v in allm.values()})
        fopts = [_opt(x, x) for x in fopts]
    elif pk == "dm":
        key = lambda v: (v[10] if len(v) > 10 and v[10] else "Unknown domain")
        fopts = [_opt(d, d) for d, _ in Counter(key(v) for v in allm.values()).most_common()]
    elif pk == "us":
        key = lambda v: v[7] or "__none__"
        fopts = sorted((_opt(o, _owner_name(meta, None if o == "__none__" else o)) for o in {key(v) for v in allm.values()}), key=lambda o: o[1])
    elif pk == "tp":
        key = lambda v: (v[9] if len(v) > 9 and v[9] else "")
        fopts = sorted((_opt(t, _tpl_name(raw, t)) for t in {key(v) for v in allm.values()} if t), key=lambda o: o[1].lower())
    else:
        key, fopts = None, []
    emails = [(k, v) for k, v in allm.items() if in_range(v[0], rng) and (not want or key(v) in want)]
    filters = [date_filter(f"{pk}d", "Sent date", opts, pre, args)]
    if flabel:
        filters.append({"key": f"{pk}f", "label": flabel, "options": [_opt("", fall)] + fopts, "value": want, "multi": True})
    return emails, filters, pre


def _with_pk(obj, pk):
    """Tags every list link inside a report with the report’s own filter set, so the list counts what the report counts."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "drill" and isinstance(v, dict):
                v["pk"] = pk
            else:
                _with_pk(v, pk)
    elif isinstance(obj, list):
        for x in obj:
            _with_pk(x, pk)
    return obj


def _em_group(gid, title, summary, filters, tl, blocks):
    return {"type": "group", "id": gid, "title": title, "summary": summary, "filters": filters, "fold": "Show more",
            "blocks": ([{"type": "tiles", "tiles": tl}] if tl else []) + [b for b in blocks if b]}


def _em_empty(gid, title, filters):
    return {"type": "group", "id": gid, "title": title, "summary": "No marketing emails match these filters.", "filters": filters, "blocks": []}


def _email_blocks(raw, args, today, cfg):
    """The Email sequences tab: every report has its own filters (no filter bar for the whole tab)."""
    meta = raw["meta"]
    out = []
    if meta.get("email_error"):
        out.append({"type": "message", "tone": "error", "text": f"Sequence emails couldn’t be read from HubSpot: {meta['email_error']} "
                    "Add the missing scope to the HubSpot private app (see the README), then rebuild from the admin panel."})
    # 1. Sequence results
    emails, f, _ = _em_scope(raw, args, today, cfg, "sr")
    if emails:
        enr = _enrollments(raw, emails)
        sent_by_seq = Counter(v[1] for _, v in emails if v[2] == "SENT")
        t = _seq_stats(list(enr.values()), sum(sent_by_seq.values()))
        of = lambda k: f"{t[k]:g}% of enrollments" if t[k] is not None else ""
        tl = [{"label": "Total enrollments", "value": t["enrolled"], "note": f"{len({e['contact'] or w for (_, w), e in enr.items()}):,} different people · {t['sent']:,} emails sent",
               "tone": "hero", "drill": D(em="enrolled"), "help": "People put into the sequences; someone in two sequences counts twice."},
              {"label": "Replied", "value": t["replies"], "note": of("reply_rate"), "tone": "ok", "drill": D(em="replied")},
              {"label": "No response", "value": t["noresp"], "note": of("noresp_rate"), "tone": "warn", "drill": D(em="noresp"),
               "help": "No reply, no bounce and no unsubscribe (opening or clicking still counts as no response)."},
              {"label": "Opened", "value": t["opens"], "note": of("open_rate"), "drill": D(em="opened"), "help": "Enrollments that opened at least one email."},
              {"label": "Clicked", "value": t["clicks"], "note": of("click_rate"), "drill": D(em="clicked"), "help": "Enrollments that clicked a link at least once."},
              {"label": "Bounced", "value": t["bounced"], "note": of("bounce_rate"), "tone": "bad", "drill": D(em="bounced"), "help": "Enrollments with at least one bounced email."},
              {"label": "Unsubscribed", "value": t["unsubs"], "note": of("unsub_rate"), "tone": "warn", "drill": D(em="unsub"), "help": "Enrollments whose contact opted out of email."}]
        by_seq = defaultdict(list)
        for (sid, _), e in enr.items():
            by_seq[sid].append(e)
        rows = [{"label": _seq_name(meta, sid), **_seq_stats(items, sent_by_seq[sid]), "drill": D(emseq_row=sid)} for sid, items in sorted(by_seq.items(), key=lambda kv: -len(kv[1]))]
        rows.append({"label": "All sequences", **t, "drill": D(), "_total": True})
        cols1 = [["label", "Sequence"], ["enrolled", "Total enrollments", "n", {"em": "enrolled"}], ["sent", "Emails sent", "n"],
                 ["reply_rate", "Reply rate", "pct"], ["replies", "Replies", "n", {"em": "replied"}],
                 ["noresp_rate", "No response", "pct"], ["noresp", "No response (contacts)", "n", {"em": "noresp"}]]
        cols2 = [["label", "Sequence"], ["open_rate", "Open rate", "pct"], ["opens", "Opens", "n", {"em": "opened"}], ["click_rate", "Click rate", "pct"],
                 ["clicks", "Clicks", "n", {"em": "clicked"}], ["bounce_rate", "Bounce rate", "pct"], ["bounced", "Bounced", "n", {"em": "bounced"}],
                 ["unsub_rate", "Unsubscribe rate", "pct"], ["unsubs", "Unsubscribes", "n", {"em": "unsub"}]]
        out.append(_with_pk(_em_group("emseq", "Sequence results",
                   f"{t['enrolled']:,} enrollments: {t['replies']:,} replied, {t['opens']:,} opened, {t['clicks']:,} clicked, {t['bounced']:,} bounced.", f, tl,
                   [{"type": "table", "title": "Insights by sequence", "compact": True, "columns": cols1, "rows": rows},
                    {"type": "table", "title": "Email engagement by sequence", "compact": True, "columns": cols2, "rows": rows}]), "sr"))
    else:
        out.append(_em_empty("emseq", "Sequence results", f))
    # 2. Data Set type
    emails, f, _ = _em_scope(raw, args, today, cfg, "ds")
    enr = _enrollments(raw, emails) if emails else {}
    dsb = _email_dataset_block(raw, enr) if emails else []
    if dsb and dsb[0]["type"] == "table":
        drows = [r for r in dsb[0]["rows"] if not r.get("_total")]
        typed = [r for r in drows if r["label"] != "No Data Set type"]
        best = max((r for r in typed if r["n"] >= 50), key=lambda r: r["reply_rate"] or 0, default=None)
        bdeal = max((r for r in typed if r["n"] >= 50), key=lambda r: r["deal_rate"] or 0, default=None)
        n_typed = sum(r["n"] for r in typed)
        out.append(_with_pk(_em_group("emds", "Performance by Data Set type",
                   f"{n_typed:,} of {len(enr):,} enrollments have a Data Set type, across {len(typed):,} types.", f,
                   [{"label": "Enrollments with a Data Set type", "value": n_typed, "tone": "hero", "note": f"{len(typed):,} types"},
                    {"label": "Best reply rate", "value": best["reply_rate"] if best else None, "fmt": "pct", "tone": "ok",
                     "note": f"{best['label']} ({best['replied']:,} replied)" if best else "", "drill": best["drill"] | {"em": "replied"} if best else None},
                    {"label": "Best deal rate", "value": bdeal["deal_rate"] if bdeal else None, "fmt": "pct",
                     "note": f"{bdeal['label']} ({bdeal['deals']:,} deals)" if bdeal else "", "drill": bdeal["drill"] | {"em": "deal"} if bdeal else None},
                    {"label": "Deals", "value": sum(r["deals"] for r in drows), "drill": D(em="deal"), "note": "enrollments followed by a deal"}],
                   dsb), "ds"))
    elif dsb:
        out += dsb
    else:
        out.append(_em_empty("emds", "Performance by Data Set type", f))
    # 3. TPV and 4. Email performance (their own filters)
    out += _email_kyb_group(raw, args, today, cfg)
    out += _email_tpv_blocks(raw, None, args, today, cfg)
    out.append(_email_perf_group(raw, args, today, cfg))
    # 5. Sending domains
    emails, f, _ = _em_scope(raw, args, today, cfg, "dm")
    dom = _domain_blocks(raw, [v for _, v in emails]) if emails else []
    if dom:
        drows = dom[-1]["rows"]
        att, dl, bo = sum(r["sending"] for r in drows), sum(r["delivered"] for r in drows), sum(r["bounced"] for r in drows)
        worst = max(drows, key=lambda r: r["bounce_rate"] or 0)
        out.append(_em_group("emdom", "Sending domains", f"{len(drows):,} sending domains sent {att:,} emails; {_pct2(dl, att) or 0}% delivered.", f,
                   [{"label": "Sending domains", "value": len(drows), "tone": "hero"}, {"label": "Emails attempted", "value": att},
                    {"label": "Delivery rate", "value": _pct2(dl, att), "fmt": "pct", "tone": "ok", "note": f"{dl:,} delivered"},
                    {"label": "Bounce rate", "value": _pct2(bo, att), "fmt": "pct", "tone": "bad", "note": f"Highest: {worst['label']} ({worst['bounce_rate']}%)"}], dom))
    else:
        out.append(_em_empty("emdom", "Sending domains", f))
    # 6. Users
    emails, f, _ = _em_scope(raw, args, today, cfg, "us")
    usr = _user_blocks(raw, [v for _, v in emails]) if emails else []
    if usr:
        urows = usr[0]["rows"]
        tot = next(r for r in urows if r.get("_total"))
        top = next((r for r in urows if not r.get("_total")), None)
        out.append(_em_group("emusr", "Performance by user", f"{len(urows) - 1:,} users sent {tot['sending']:,} emails to {tot['unique']:,} contacts.", f,
                   [{"label": "Users sending", "value": len(urows) - 1, "tone": "hero", "note": f"Most: {top['label']}" if top else ""},
                    {"label": "Unique contacts", "value": tot["unique"]}, {"label": "Open rate", "value": tot["open_rate"], "fmt": "pct"},
                    {"label": "Reply rate", "value": tot["reply_rate"], "fmt": "pct", "tone": "ok"},
                    {"label": "Unsubscribe rate", "value": tot["unsub_rate"], "fmt": "pct", "tone": "warn"}], usr))
    else:
        out.append(_em_empty("emusr", "Performance by user", f))
    # 7. Templates
    emails, f, _ = _em_scope(raw, args, today, cfg, "tp")
    if emails:
        allv = [v for _, v in emails]
        step_agg = _agg(allv, lambda v: (v[1], v[9] if len(v) > 9 else ""), optout=lambda c: raw.get("mkt", {}).get(c, {}).get("optout11"))
        tpl_rows = _template_rows(raw, emails, step_agg)
        tsum = _template_summary(raw, emails, step_agg)
        trows = (tsum[-1]["rows"] if tsum else [])
        big = [r for r in trows if r["sent"] >= 50] or trows
        bo_ = max(big, key=lambda r: r["open_rate"] or 0, default=None)
        br_ = max(big, key=lambda r: r["reply_rate"] or 0, default=None)
        nseq = len({v[1] for v in allv})
        out.append(_em_group("emtpl", "Templates", f"{len(trows):,} templates used across {nseq:,} sequences.", f,
                   [{"label": "Templates used", "value": len(trows), "tone": "hero"},
                    {"label": "Best open rate", "value": bo_["open_rate"] if bo_ else None, "fmt": "pct", "note": bo_["label"][:60] if bo_ else ""},
                    {"label": "Best reply rate", "value": br_["reply_rate"] if br_ else None, "fmt": "pct", "tone": "ok", "note": br_["label"][:60] if br_ else ""}],
                   tsum + [
            {"type": "table", "title": "By template (each sequence step)", "compact": True, "help_cols": {"Open rate": "Sent emails opened at least once ÷ sent emails (per email, not per person).",
                           "Click rate": "Sent emails clicked at least once ÷ sent emails (per email).",
                           "Reply rate": "Sent emails that got a reply ÷ sent emails (per email).",
                           "Bounce rate": "Bounced emails ÷ emails attempted (per email)."}, "columns": [
                ["label", "Sequence"], ["step", "Step", "n"], ["template", "Template (subject)"], ["sent", "Emails sent", "n"],
                ["open_rate", "Open rate", "pct"], ["click_rate", "Click rate", "pct"], ["reply_rate", "Reply rate", "pct"], ["bounce_rate", "Bounce rate", "pct"],
                ["dropoff", "Drop-off from previous step", "pct"]], "rows": tpl_rows}]))
    else:
        out.append(_em_empty("emtpl", "Templates", f))
    return out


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


EP_VIEWS = [("", "Auto (by the date picked)"), ("day", "Day by day"), ("week", "Week over week"), ("month", "Month over month")]


def _email_perf_group(raw, args, today, cfg):
    """Email performance: the daily-performance tiles with the emails per day / week / month, with its own filters
    (sent date, template, view). Auto view: a week or less shows each day, up to ~2 months shows weeks, longer shows months."""
    allm = _marketing_emails(raw)
    opts = date_options("Sent", all_value="", all_label="All time")
    pre = args.get("epdate", "this_month") if args.get("epdate", "this_month") in {o[0] for o in opts} else "this_month"
    rng = period(args, "epdate", pre, today, cfg) if pre else None
    tpls = Counter(v[9] for v in allm.values() if len(v) > 9 and v[9])
    tpl = picked(args, "eptpl")
    view = args.get("epby") if args.get("epby") in dict(EP_VIEWS) else ""
    vals = [v for v in allm.values() if in_range(v[0], rng) and (not tpl or (len(v) > 9 and v[9] in tpl))]
    filters = [date_filter("epdate", "Sent date", opts, pre, args),
               {"key": "eptpl", "label": "Template", "options": [_opt("", "All templates")] + sorted((_opt(t, _tpl_name(raw, t)) for t in tpls), key=lambda o: o[1].lower()),
                "value": tpl, "multi": True},
               {"key": "epby", "label": "View", "options": [list(x) for x in EP_VIEWS], "value": view}]
    if vals:
        first, last = (rng[0], min(rng[1] - timedelta(days=1), today)) if rng else (date.fromisoformat(min(v[0] for v in vals)), today)
    else:
        first = last = today
    span = (last - first).days + 1
    gran = view or ("day" if span <= 7 else "week" if span <= 62 else "month")
    def bucket(day):
        d0 = date.fromisoformat(day) if isinstance(day, str) else day
        if gran == "day":
            return d0.isoformat()
        if gran == "week":
            return (d0 - timedelta(days=(d0.weekday() + 1) % 7)).isoformat()  # weeks start Sunday
        return d0.isoformat()[:7]
    first_step = {}
    for v in vals:  # the template that went out first in each sequence is its step 1
        t = v[9] if len(v) > 9 else ""
        if v[1] not in first_step or (v[0], t) < first_step[v[1]]:
            first_step[v[1]] = (v[0], t)
    step1 = {sid: t for sid, (_, t) in first_step.items()}
    groups = _agg(vals, lambda v: bucket(v[0]), step1=step1)
    keys, d = set(), first  # every period in the range, even with no emails
    while d <= last and len(keys) < 800:
        keys.add(bucket(d))
        d += timedelta(days=1)
    empty = {"att": 0, "sent": 0, "bounced": 0, "failed": 0, "opened": 0, "clicked": 0, "replied": 0, "new": 0,
             "who": set(), "open_who": set(), "reply_who": set(), "unsub": set(), "days": set()}
    total = _merge(groups.values()) if groups else empty
    name = {"day": "Day", "week": "Week", "month": "Month"}[gran]

    def lab(k):
        if gran == "day":
            return f"{date.fromisoformat(k).strftime('%a')} {k}"
        if gran == "week":
            return f"Week of {k}"
        return date.fromisoformat(k + "-01").strftime("%b %Y")

    def row(label, a):
        n = a["sent"]
        return {"label": label, "sent": n, "new": a["new"], "reached": len(a["who"]), "opened": a["opened"], "open_rate": _pct2(a["opened"], n),
                "clicked": a["clicked"], "click_rate": _pct2(a["clicked"], n), "replied": a["replied"], "reply_rate": _pct2(a["replied"], n),
                "bounced": a["bounced"], "bounce_rate": _pct2(a["bounced"], a["att"]), "drill": None}
    rows = [row(lab(k), groups.get(k, empty)) for k in sorted(keys | set(groups), reverse=True)]
    tot = row("Total", total)
    per_day = Counter(v[0] for v in vals if v[2] == "SENT")
    active = len(per_day)
    avg = round(tot["sent"] / active) if active else 0
    busiest_day, busiest_n = max(per_day.items(), key=lambda kv: kv[1]) if per_day else ("—", 0)
    k = lambda x: round(1000 * x / tot["sent"], 1) if tot["sent"] else None
    tiles = [{"label": "Emails sent", "value": tot["sent"], "tone": "hero", "note": f"{avg:,} a day on average over {active:,} sending days"},
             {"label": "Busiest day", "value": busiest_n, "note": f"Emails sent on {busiest_day}"},
             {"label": "Replies per 1,000 emails", "value": k(tot["replied"]), "note": f"{tot['replied']:,} emails replied to", "tone": "ok"},
             {"label": "Opens per 1,000 emails", "value": k(tot["opened"]), "note": f"{tot['opened']:,} emails opened"},
             {"label": "Clicks per 1,000 emails", "value": k(tot["clicked"]), "note": f"{tot['clicked']:,} emails clicked"},
             {"label": "Bounces per 1,000 emails", "value": round(1000 * tot["bounced"] / max(1, tot["sent"] + tot["bounced"]), 1), "note": f"{tot['bounced']:,} bounced", "tone": "bad"}]
    chart = [{"label": r["label"].replace("Week of ", "wk "), "parts": [r["sent"], r["bounced"]], "total": r["sent"] + r["bounced"], "drill": None} for r in reversed(rows)][-60:]
    rows.append({**tot, "_total": True})
    return {"type": "group", "id": "emperf", "title": "Email performance", "filters": filters, "fold": "Show more",
            "summary": f"{tot['sent']:,} emails sent {_label(pre, '') if pre else 'in all'}: {tot['opened']:,} opened, {tot['clicked']:,} clicked, {tot['replied']:,} replied, {tot['bounced']:,} bounced. "
                       f"Shown {name.lower()} by {name.lower()}.",
            "blocks": [
        {"type": "tiles", "tiles": tiles},
        {"type": "stack", "title": f"Emails per {name.lower()}", "legend": [("SENT", "Sent", "ok"), ("BOUNCED", "Bounced", "bad")], "rows": chart},
        {"type": "table", "title": f"Performance {name.lower()} by {name.lower()} (rates per email)", "compact": True,
         "help_cols": {"Open rate": "Sent emails opened at least once ÷ sent emails (per email, not per person).",
                       "Click rate": "Sent emails clicked at least once ÷ sent emails (per email).",
                       "Reply rate": "Sent emails that got a reply ÷ sent emails (per email).",
                       "Bounce rate": "Bounced emails ÷ emails attempted (per email).", "Opened": "Sent emails opened at least once.",
                       "Clicked": "Sent emails clicked at least once.", "Replied": "Sent emails that got a reply.", "Bounced": "Emails that bounced.",
                       name: "Riyadh time; weeks run Sunday to Saturday."},
         "columns": [["label", name], ["sent", "Emails sent", "n"], ["new", "New enrollments (step 1)", "n"], ["reached", "People reached", "n"],
                     ["opened", "Opened", "n"], ["open_rate", "Open rate", "pct"], ["clicked", "Clicked", "n"], ["click_rate", "Click rate", "pct"],
                     ["replied", "Replied", "n"], ["reply_rate", "Reply rate", "pct"], ["bounced", "Bounced", "n"], ["bounce_rate", "Bounce rate", "pct"]], "rows": rows}]}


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
        rows.append({"label": d,
                     "sending": a["att"], "delivered": a["sent"], "delivery_rate": _pct2(a["sent"], a["att"]), "bounced": a["bounced"],
                     "bounce_rate": _pct2(a["bounced"], a["att"]), "failed": a["failed"], "unique": uniq, "open_rate": _pct2(len(a["open_who"]), uniq),
                     "reply_rate": _pct2(len(a["reply_who"]), uniq), "unsub_rate": _pct2(len(a["unsub"]), uniq), "drill": None})
    return [
        {"type": "stack", "title": "Sending by domain", "legend": [("d", "Delivered", "ok"), ("b", "Bounced", "bad"), ("f", "Failed", "warn")],
         "rows": [{"label": r["label"], "parts": [r["delivered"], r["bounced"], r["failed"]], "total": r["sending"], "drill": None} for r in rows]},
        {"type": "bars", "title": "Bounce rate by domain", "fmt": "pct", "tone": "bad",
         "rows": [{"label": r["label"], "value": r["bounce_rate"] or 0, "drill": None} for r in sorted(rows, key=lambda r: -(r["bounce_rate"] or 0))]},
        {"type": "table", "title": "By sending domain", "compact": True,
         "help_cols": {"Open rate": "Distinct contacts who opened an email from this domain ÷ unique contacts it emailed.",
                       "Reply rate": "Distinct contacts who replied ÷ unique contacts the domain emailed.",
                       "Unsubscribe rate": "Contacts now opted out of one-to-one email ÷ unique contacts the domain emailed.",
                       "Unique contacts": "Distinct recipients the domain emailed."}, "columns": [
            ["label", "Sending domain"], ["sending", "Sending", "n"], ["delivered", "Delivered", "n"], ["delivery_rate", "Delivery rate", "pct"],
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
            ["unsubs", "Unsubscribes", "nbar"], ["unsub_rate", "Unsubscribe rate", "pct"]],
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
    emails, _, _ = _em_scope(raw, args, today, cfg, spec.get("pk") or "sr")
    if spec.get("emseq_row"):
        emails = [(k, v) for k, v in emails if v[1] == spec["emseq_row"]]
    meta, mkt = raw["meta"], raw.get("mkt", {})
    enr = _enrollments(raw, emails)
    em = spec.get("em", "enrolled")
    if em in ("tpv", "kyb"):  # the email marketing companies (company records) behind a TPV or KYB number
        if em == "kyb":
            rows, _, _, stat = _em_kyb_rows(raw, args, today, cfg)
            if spec.get("st"):
                rows = [x for x in rows if stat(x[1]) == spec["st"]]
            if spec.get("tx") == "1":
                rows = [x for x in rows if x[1].get("ftx")]
        else:
            rows = _em_co_rows(raw, args, today, cfg)
        if spec.get("cid"):
            rows = [x for x in rows if x[0] == spec["cid"]]
        if spec.get("src"):
            rows = [x for x in rows if (x[1].get("src") or "—") == spec["src"]]
        rows.sort(key=lambda x: (-((x[1].get("wk") or 0) + (x[1].get("lwk") or 0)), -(x[1].get("all") or 0)))
        portal = meta.get("portal") or str(cfg.get("portal_id") or "")
        csm = raw.get("csm") or {}
        sar = lambda x: f"SAR {round(x or 0):,}"
        items = [{"id": cid, "name": c.get("name") or f"Company {cid}", "url": f"https://app.hubspot.com/contacts/{portal}/record/0-2/{cid}" if portal else None,
                  "wk": sar(c.get("wk")), "wk_tx": f"{round(c.get('wk_tx') or 0):,}", "lwk": sar(c.get("lwk")), "lwk_tx": f"{round(c.get('lwk_tx') or 0):,}",
                  "all": sar(c.get("all")), "mon": sar(c.get("mon")), "first_tx": c.get("ftx") or "—", "tier": c.get("tier") or "—",
                  "csm": _owner_name(meta, (csm.get(c.get("csm") or "") or {}).get("owner")) if csm.get(c.get("csm") or "") else "—",
                  "bd": _owner_name(meta, c.get("owner")) if c.get("owner") else "—", "src": c.get("src") or "—",
                  "acct": c.get("acct") or "—", "status": c.get("status") or "Unassigned", "kyb": c.get("kyb") or "—"} for cid, c in rows]
        start = max(0, page) * PAGE
        return {"total": len(items), "page": page, "pages": (len(items) + PAGE - 1) // PAGE, "items": items[start:start + PAGE], "sorted": True,
                "named": True, "co": True, "note": "One row per company, highest weekly TPV first.",
                "columns": [["wk", "TPV this week"], ["wk_tx", "Transactions this week"], ["lwk", "TPV last week"], ["lwk_tx", "Transactions last week"],
                            ["all", "All-time TPV"], ["mon", "TPV this month"], ["first_tx", "First transaction"], ["tier", "Client tier"], ["csm", "CSM"], ["bd", "BD"],
                            ["src", "Lead source"]] + ([["acct", "Account created"], ["status", "KYB status"], ["kyb", "KYB approved"]] if em == "kyb" else [])}
    if spec.get("dst"):  # one Data Set type
        dsm = raw.get("dataset") or {}
        enr = {k: e for k, e in enr.items() if dsm.get(e["contact"] or "", "No Data Set type") == spec["dst"]}
    key = {"enrolled": None, "replied": "replied", "noresp": "noresp", "opened": "opened", "clicked": "clicked", "bounced": "bounced", "unsub": "unsub"}.get(em)
    if em == "deal":
        dd = _deal_days_by_contact(raw)
        chosen = [((sid, who), e) for (sid, who), e in enr.items() if _enr_deal(e, dd)]
    else:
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
            sections["inbound"] = _mkt_tab("inbound", "Inbound marketing", raw, rows, crng, cfg, False, args)  # spend removed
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
        em_rows, _, _ = _em_scope(raw, args, today, cfg, "sr")
        filters = []  # every Email report has its own filters
        sections["email"] = {"id": "email", "title": "Email sequences", "blocks": _email_blocks(raw, args, today, cfg)}
        summary = [("n", len(_enrollments(raw, em_rows))), ("t", " email marketing enrollments and "), ("n", sum(1 for _, v in em_rows if v[2] == "SENT")),
                   ("t", " sent emails. Each report below has its own filters.")]
    mk = raw["meta"].get("mkt_kind", {})
    return {
        "filters": filters,
        "summary": summary,
        "sections": [sections[t] for t, _ in MKT_TABS],
        "active": tab,
        "notes": ["Leads are all contacts from these lead sources, whoever owns them, created (and, if picked, assigned) in the dates above.",
                  "Inbound sources: " + ", ".join(sorted(s for s, k in mk.items() if k == "inbound")) + ". Outbound sources: " + ", ".join(sorted(s for s, k in mk.items() if k == "outbound")) + ".",
                  "Deals and won deals are BD deals with that lead source, created in the dates above."],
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
    if signed and not any(r.get("hs_id") for r in signed):  # the sheet lost (or renamed) its HubSpot ID column
        import signup_data as _sd
        cols = info.get("columns") or []
        has = [c for c in cols if re.sub(r"[^a-z]", "", c) in _sd.HS_ID_COLUMNS]
        hs_blocks.append({"type": "message", "tone": "error", "text":
                          ("The sheet’s HubSpot Record ID column is empty for every signup in these dates, so nothing can be checked or compared. Fill it in the sheet (the sync writes it)."
                           if has else "The sheet has no HubSpot Record ID column any more, so nothing can be checked or compared. Put the column back (named “HubSpot Record ID”) "
                           "and click Pull changes now. Columns the sheet has now: " + ", ".join(cols[:40]) + ("…" if len(cols) > 40 else ""))})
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
HSH_TABS = [("contacts", "Contacts"), ("companies", "Companies"), ("deals", "Deals"), ("csm", "CSM"), ("audit", "Admin audit")]
_HSH_CACHE = {}


def _hsh_eval(raw):
    """The synced contacts against the client data sheet (used by Signups & activation → Sheet vs HubSpot)."""
    import hs_health
    info = raw.get("hsh") or {}
    key = ("sync", info.get("read_at"), (raw.get("signups") or {}).get("read_at"))
    if _HSH_CACHE.get("sync_key") != key:
        _HSH_CACHE["sync_key"] = key
        _HSH_CACHE["sync"] = hs_health.evaluate({"contacts": info.get("contacts") or {}}, (raw.get("signups") or {}).get("rows"))
    return _HSH_CACHE["sync"]


def _hsh_all(raw):
    import hs_health
    info = raw.get("hsh") or {}
    key = info.get("read_at")
    if _HSH_CACHE.get("all_key") != key:
        _HSH_CACHE["all_key"] = key
        meta = raw.get("meta") or {}
        _HSH_CACHE["all"] = hs_health.evaluate_all(info, owners=meta.get("owners") or {}, owner_teams=meta.get("owner_teams"), csm_teams=meta.get("csm_teams"))
    return _HSH_CACHE["all"]


def _capital_band(v):
    if v is None:
        return "No CR capital"
    return ("Under 100K" if v < 100_000 else "100K–1M" if v < 1_000_000 else "1M–5M" if v < 5_000_000 else
            "5M–15M" if v < 15_000_000 else "15M and above")


CAPITAL_BANDS = ["15M and above", "5M–15M", "1M–5M", "100K–1M", "Under 100K", "No CR capital"]


def _spend_label(v):
    return {"UNDER_100K": "Under 100K", "BETWEEN_100K_200K": "100K–200K", "OVER_200K": "Over 200K"}.get(str(v or "").strip().upper(), "Not given" if not v else str(v).replace("_", " ").title())


def _num(v):
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _prof_table(title, ids, key_of, order, label, metrics, drill, helps, noun="Records"):
    """A profile table: one row per group, with sums and averages, an overall row, and lists behind every group."""
    g = defaultdict(list)
    for r in ids:
        g[key_of(r)].append(r)
    keys = [k for k in order if k in g] + sorted(k for k in g if k not in order)

    def row(lbl, sub, dr):
        out = {"label": lbl, "n": len(sub), "drill": dr}
        for key, _, _, get, agg in metrics:
            vals = [v for v in (get(r) for r in sub) if v is not None]
            out[key] = (round(sum(vals) / len(vals), 1 if agg == "avg1" else 0) if vals else None) if agg in ("avg", "avg1") else (sum(vals) if vals else 0)
        return out
    rows_ = [row(k, g[k], {**drill, "grp": label, "v": k}) for k in keys]
    rows_.append({**row("All", ids, None), "_total": True})
    return {"type": "table", "title": title, "compact": True,
            "help_cols": {label: helps.get(label, f"The record’s {label.lower()}."), noun: f"{noun} in this group. Click to list them.", **{m[1]: helps.get(m[1], "") for m in metrics}},
            "columns": [["label", label], ["n", noun, "n", {}]] + [[m[0], m[1], m[2]] for m in metrics], "rows": rows_}


def _hsh_filters(raw, args, tab, today, cfg):
    """The filters of one HubSpot health report, and the record IDs that pass them."""
    import hs_health
    info = raw.get("hsh") or {}
    meta = raw.get("meta") or {"owners": {}}
    stages = meta.get("stages") or {}
    pipes = meta.get("pipelines") or {}
    recs = {"contacts": info.get("all_contacts") or {}, "companies": info.get("all_companies") or {},
            "deals": info.get("all_deals") or {}, "csm": info.get("csms") or {}}.get(tab) or {}
    created = (lambda r: r.get("c")) if tab == "contacts" else (lambda r: r.get("created"))
    owner = (lambda r: r.get("o")) if tab == "contacts" else (lambda r: r.get("owner"))
    opts = date_options("Created", all_value="", all_label="All create dates")
    when = args.get("hdate") if args.get("hdate") in {o[0] for o in opts} else ""
    rng = period(args, "hdate", when, today, cfg)
    fields = {"contacts": [("hlc", "Lifecycle stage", lambda r: r.get("lc"), None), ("hls", "Lead status", lambda r: r.get("ls"), None),
                           ("hst", "Client status", lambda r: r.get("st"), None), ("hsrc", "Lead source", lambda r: r.get("src"), None)],
              "companies": [("hfs", "Funnel stage", lambda r: r.get("funnel_stage"), None), ("htier", "Client tier", lambda r: r.get("tier"), None)],
              "deals": [("hpipe", "Pipeline", lambda r: r.get("pipeline"), lambda v: pipes.get(v, v)),
                        ("hstage", "Stage", lambda r: r.get("stage"), lambda v: f"{(stages.get(v) or {}).get('label', v)} ({(stages.get(v) or {}).get('pipeline', '')})")],
              "csm": [("hcs", "CSM stage", lambda r: r.get("stage"), lambda v: hs_health.CSM_STAGES.get(v, v)), ("htier", "Company tier", lambda r: r.get("ctier"), None),
                      ("hkyb", "KYB status", lambda r: r.get("kyb"), None)]}.get(tab, [])
    oc = Counter(owner(r) or "__none__" for r in recs.values())
    filters = [date_filter("hdate", "Created", opts, when, args),
               {"key": "hown", "label": "Owner", "multi": True, "value": picked(args, "hown"),
                "options": [_opt("", "All owners")] + [_opt(k, "No owner" if k == "__none__" else _owner_name(meta, k)) for k, _ in oc.most_common(120)]}]
    for key, label, get, namer in fields:
        c = Counter(get(r) or "__none__" for r in recs.values())
        filters.append({"key": key, "label": label, "multi": True, "value": picked(args, key),
                        "options": [_opt("", f"All: {label.lower()}")] + [_opt(k, "Blank" if k == "__none__" else (namer(k) if namer else k)) for k, _ in c.most_common(80)]})
    sel = [(f["key"], f["value"]) for f in filters[1:] if f["value"]]
    getters = {"hown": owner, **{k: g for k, _, g, _ in fields}}
    ids = [rid for rid, r in recs.items() if (not rng or (created(r) and in_range(created(r), rng)))
           and all(_match(getters[k](r), v) for k, v in sel)]
    return info, meta, recs, ids, filters, when


def _check_blocks(tab, ids, recs, fails_of, checks, meta, owner_of, noun, one, extra_owner_cols=None):
    cap = lambda t: t[:1].upper() + t[1:]  # keeps “CSM” in capitals
    n = len(ids)
    cnt = Counter(k for r in ids for k in fails_of(r))
    healthy = sum(1 for r in ids if not fails_of(r))
    lab = {k: l for k, l, _ in checks}
    main = [k for k, _, _ in checks][:6]
    if "lost_but_active" in lab and "lost_but_active" not in main:
        main = main[:5] + ["lost_but_active"]
    blocks = [{"type": "tiles", "title": f"{cap(noun)} in HubSpot", "tiles": [
        {"label": cap(noun), "value": n, "note": f"{healthy:,} pass every check", "tone": "hero", "drill": D(t=tab, chk="")}] + [
        {"label": lab[k], "value": cnt.get(k, 0), "note": f"{_pct2(cnt.get(k, 0), n) or 0}% of {noun}", "tone": "bad" if cnt.get(k) else "ok", "drill": D(t=tab, chk=k)} for k in main]},
        {"type": "table", "title": f"{cap(one)} checks", "compact": True, "no_total": True,
         "help_cols": {"Check": f"A rule every {one} should meet.", "Records": "Records that break the rule. Click to list them.", "What it means": "Why it matters and what to do."},
         "columns": [["label", "Check"], ["n", "Records", "n", {}], ["why", "What it means"]],
         "rows": [{"label": l, "n": cnt.get(k, 0), "why": w, "drill": D(t=tab, chk=k)} for k, l, w in checks]}]
    by_owner = defaultdict(Counter)
    for r in ids:
        o = owner_of(r) or None
        by_owner[o]["n"] += 1
        for k in fails_of(r):
            by_owner[o][k] += 1
    cols = extra_owner_cols or [k for k, _, _ in checks if k != "no_owner"][:6]
    blocks.append({"type": "table", "title": f"Checks by {one} owner", "compact": True,
                   "help_cols": {"Owner": "The record owner.", "Records": f"{cap(noun)} this person owns.", **{l: w for _, l, w in checks}},
                   "columns": [["label", "Owner"], ["n", "Records", "n", {}]] + [[k, lab[k], "n", {"chk": k}] for k in cols],
                   "rows": [{"label": _owner_name(meta, o), "n": v["n"], **{k: v.get(k, 0) for k in cols}, "drill": D(t=tab, owner=o or "__none__")}
                            for o, v in sorted(by_owner.items(), key=lambda kv: -kv[1]["n"])]})
    return blocks, n, healthy


def _stage_rule_table(tab, ids, ev, obj):
    import hs_health
    by_exp = defaultdict(Counter)
    for r in ids:
        e = ev[r]["expected"]
        if not e:
            continue
        by_exp[e["key"]]["n"] += 1
        by_exp[e["key"]]["wrong"] += 1 if ({"stage_mismatch", "too_early"} & ev[r]["fails"]) else 0
        by_exp[e["key"]]["_e"] = 0
        _HSH_CACHE.setdefault("exp_text", {})[(obj, e["key"])] = hs_health.expected_text(obj, e)
    order = ["lost", "rejected", "suspended", "pending", "active", "wallet", "card", "kyb", "account", "lead"]
    labels = {"lost": "KYB status not ACTIVE", "rejected": "Rejected", "suspended": "Suspended", "pending": "KYB pending", "active": "First transaction made", "wallet": "Wallet topped up",
              "card": "Card ordered", "kyb": "KYB approved", "account": "Account created", "lead": "Before an account"}
    return {"type": "table", "title": "Stage rules: what the client has done, and the stage it should be in", "compact": True,
            "help_cols": {"Client’s situation": "From the linked contact, checked in this order: rejected, suspended, KYB pending, first transaction, wallet topped up, card ordered, KYB approved, account created.",
                          "Should be in": "The stage the record should be in for that situation." + (" Only BD-pipeline deals are checked." if obj == "deals" else " As the CSM workflows set it, from the CSM record’s own fields."),
                          "Records": "Records whose contact is in that situation.", "In the wrong stage": "Records not in the expected stage. Click to list them."},
            "columns": [["label", "Client’s situation"], ["should", "Should be in"], ["n", "Records", "n"], ["wrong", "In the wrong stage", "n", {}]],
            "rows": [{"label": labels[k], "should": ("Active/Healthy, Churn Risk (3+ Days), Churn Risk (14+ Days) or Churned (30+ Days), by days since the last transaction"
                                                    if obj == "csms" and k == "active" else _HSH_CACHE["exp_text"].get((obj, k), "—")),
                      "n": by_exp[k]["n"], "wrong": by_exp[k]["wrong"], "drill": D(t=tab, exp=k)}
                     for k in order if k in by_exp]}


def _hsh_contacts_tab(raw, info, meta, recs, ids):
    import hs_health
    ev = _hsh_all(raw)
    fails = lambda r: ev["contacts"].get(r, set())
    if not info.get("csm_available"):
        checks = [c for c in hs_health.CONTACT_CHECKS if c[0] not in ("no_csm", "csm_pending", "many_csm")]
    else:
        checks = hs_health.CONTACT_CHECKS
    blocks, n, healthy = _check_blocks("contacts", ids, recs, fails, checks, meta, lambda r: recs[r].get("o"), "contacts", "contact",
                                       ["no_company", "no_deal", "no_csm", "owner_mismatch", "name_mismatch", "many_deals"] if info.get("csm_available") else None)
    lc = Counter((recs[r].get("lc") or "Blank") for r in ids if "no_owner" in fails(r))
    blocks.append({"type": "bars", "title": "Contacts without an owner, by lifecycle stage",
                   "rows": [{"label": k, "value": v, "drill": D(t="contacts", chk="no_owner", lcs=k)} for k, v in lc.most_common(12)]})
    # profile
    companies = info.get("all_companies") or {}
    comp = lambda r: companies.get(recs[r].get("co") or "", {})
    cap = lambda r: _num(recs[r].get("cap")) if _num(recs[r].get("cap")) is not None else comp(r).get("capital")
    acts = lambda r: recs[r].get("na") or 0
    nd = lambda r: max(recs[r].get("nd") or 0, len(ev["c2d"].get(r, [])))
    helps = {"Client tier": "The client tier of the contact’s company.", "Average CR capital": "Average CR capital (the contact’s, or its company’s).",
             "Deals": "Deals linked to these contacts.", "Companies": "Contacts linked to a company (primary company).", "CSM records": "CSM records linked to these contacts.",
             "Activities": "Calls, chats, emails, meetings, SMS and WhatsApp logged on these contacts (Number of times contacted).",
             "Activities per contact": "Activities ÷ contacts.", "Never contacted": "Contacts with no activity logged.", "Monthly spend": "Expected Monthly Spend, the band given at onboarding."}
    metrics = [("cap", "Average CR capital", "sar", cap, "avg"), ("deals", "Deals", "n", nd, "sum"), ("comps", "Companies", "n", lambda r: 1 if recs[r].get("co") else 0, "sum"),
               ("csm", "CSM records", "n", lambda r: len(ev["c2m"].get(r, [])), "sum"), ("acts", "Activities", "n", acts, "sum"),
               ("acts_avg", "Activities per contact", "n", acts, "avg1"), ("never", "Never contacted", "n", lambda r: 0 if acts(r) else 1, "sum")]
    tiers = sorted({comp(r).get("tier") for r in ids if comp(r).get("tier")})
    never = sum(1 for r in ids if not acts(r))
    blocks.append({"type": "tiles", "title": "Contact profile", "tiles": [
        {"label": "Deals", "value": sum(nd(r) for r in ids), "note": "Linked to these contacts"},
        {"label": "With a company", "value": sum(1 for r in ids if recs[r].get("co")), "note": f"{_pct2(sum(1 for r in ids if recs[r].get('co')), n) or 0}% of contacts"},
        {"label": "CSM records", "value": sum(len(ev["c2m"].get(r, [])) for r in ids), "note": "Linked to these contacts"},
        {"label": "Activities", "value": sum(acts(r) for r in ids), "note": f"{(sum(acts(r) for r in ids) / n if n else 0):.1f} per contact"},
        {"label": "Never contacted", "value": never, "note": f"{_pct2(never, n) or 0}% of contacts", "tone": "bad" if never else "ok", "drill": D(t="contacts", act="0")}]})
    blocks.append(_prof_table("By client tier", ids, lambda r: comp(r).get("tier") or "No tier", tiers + ["No tier"], "Client tier", metrics, D(t="contacts"), helps, "Contacts"))
    blocks.append(_prof_table("By CR capital", ids, lambda r: _capital_band(cap(r)), CAPITAL_BANDS, "CR capital band", metrics, D(t="contacts"), helps, "Contacts"))
    blocks.append(_prof_table("By monthly spend", ids, lambda r: _spend_label(recs[r].get("sp")), ["Over 200K", "100K–200K", "Under 100K", "Not given"], "Monthly spend", metrics, D(t="contacts"), helps, "Contacts"))
    return blocks, [("n", n), ("t", " contacts; "), ("n", n - healthy), ("t", " fail at least one check.")]


def _hsh_companies_tab(raw, info, meta, recs, ids):
    import hs_health
    ev = _hsh_all(raw)["companies"]
    blocks, n, healthy = _check_blocks("companies", ids, recs, lambda r: ev[r]["fails"], hs_health.OBJECT_CHECKS["companies"], meta,
                                       lambda r: recs[r].get("owner"), "companies", "company")
    buckets = Counter()
    for r in ids:
        k = recs[r].get("n_contacts") or 0
        buckets["3 or more" if k >= 3 else str(k)] += 1
    names = {"0": "No contact", "1": "One contact", "2": "Two contacts", "3 or more": "Three or more"}
    blocks.append({"type": "table", "title": "Contacts per company", "compact": True,
                   "help_cols": {"Contacts linked": "How many contacts are linked to the company (Number of Associated Contacts).", "Companies": "Companies with that many contacts. Click to list them.", "Share": "Companies ÷ all companies here."},
                   "columns": [["label", "Contacts linked"], ["n", "Companies", "n", {}], ["share", "Share", "pct"]],
                   "rows": [{"label": names[k], "n": buckets.get(k, 0), "share": _pct2(buckets.get(k, 0), n), "drill": D(t="companies", nc=k)} for k in ("1", "0", "2", "3 or more")]})
    tot = lambda key, sub: sum(recs[r].get(key) or 0 for r in sub)
    helps = {"Client tier": "The company’s Client Tier.", "CR capital band": "The company’s CR Capital (SAR), in bands.", "Average CR capital": "Average CR Capital (SAR) of the companies that have one.",
             "Deals": "Number of Associated Deals.", "Contacts": "Number of Associated Contacts.", "Activities": "Calls, chats, emails, meetings, SMS and WhatsApp logged (Number of times contacted).",
             "Activities per company": "Activities ÷ companies.", "Never contacted": "Companies with no activity logged."}
    metrics = [("cap", "Average CR capital", "sar", lambda r: recs[r].get("capital"), "avg"), ("deals", "Deals", "n", lambda r: recs[r].get("n_deals") or 0, "sum"),
               ("contacts", "Contacts", "n", lambda r: recs[r].get("n_contacts") or 0, "sum"), ("acts", "Activities", "n", lambda r: recs[r].get("n_activities") or 0, "sum"),
               ("acts_avg", "Activities per company", "n", lambda r: recs[r].get("n_activities") or 0, "avg1"), ("never", "Never contacted", "n", lambda r: 0 if recs[r].get("n_activities") else 1, "sum")]
    never = sum(1 for r in ids if not recs[r].get("n_activities"))
    caps = sorted(recs[r]["capital"] for r in ids if recs[r].get("capital") is not None)
    blocks.append({"type": "tiles", "title": "Company profile", "tiles": [
        {"label": "Deals", "value": tot("n_deals", ids), "note": f"{(tot('n_deals', ids) / n if n else 0):.1f} per company"},
        {"label": "Contacts", "value": tot("n_contacts", ids), "note": f"{(tot('n_contacts', ids) / n if n else 0):.1f} per company"},
        {"label": "Activities", "value": tot("n_activities", ids), "note": f"{(tot('n_activities', ids) / n if n else 0):.1f} per company"},
        {"label": "Never contacted", "value": never, "note": f"{_pct2(never, n) or 0}% of companies", "tone": "bad" if never else "ok", "drill": D(t="companies", act="0")},
        {"label": "Median CR capital", "value": round(caps[len(caps) // 2]) if caps else None, "fmt": "sar", "note": f"{len(caps):,} companies have a CR capital"}]})
    tiers = sorted({recs[r].get("tier") for r in ids if recs[r].get("tier")})
    blocks.append(_prof_table("By client tier", ids, lambda r: recs[r].get("tier") or "No tier", tiers + ["No tier"], "Client tier", metrics, D(t="companies"), helps, "Companies"))
    blocks.append(_prof_table("By CR capital", ids, lambda r: _capital_band(recs[r].get("capital")), CAPITAL_BANDS, "CR capital band", metrics, D(t="companies"), helps, "Companies"))
    return blocks, [("n", n), ("t", " companies; "), ("n", n - healthy), ("t", " fail at least one check.")]


def _hsh_deals_tab(raw, info, meta, recs, ids):
    import hs_health
    ev = _hsh_all(raw)["deals"]
    blocks, n, healthy = _check_blocks("deals", ids, recs, lambda r: ev[r]["fails"], hs_health.OBJECT_CHECKS["deals"], meta,
                                       lambda r: recs[r].get("owner"), "deals", "deal")
    blocks.insert(2, _stage_rule_table("deals", [r for r in ids if recs[r].get("pipeline") == hs_health.BD_PIPELINE], ev, "deals"))
    stages, pipes = meta.get("stages") or {}, meta.get("pipelines") or {}
    by = Counter((recs[r].get("pipeline"), recs[r].get("stage")) for r in ids)
    rows_ = sorted(by.items(), key=lambda kv: (pipes.get(kv[0][0], "~"), (stages.get(kv[0][1]) or {}).get("order", 99)))
    blocks.append({"type": "table", "title": "Deals by pipeline and stage", "compact": True,
                   "help_cols": {"Pipeline": "The deal’s pipeline.", "Stage": "The deal’s stage.", "Deals": "Deals in that stage. Click to list them."},
                   "columns": [["pipe", "Pipeline"], ["label", "Stage"], ["n", "Deals", "n", {}]],
                   "rows": [{"pipe": pipes.get(p, p or "—"), "label": (stages.get(st) or {}).get("label", st or "—"), "n": c, "drill": D(t="deals", pipe=p or "", stg=st or "")} for (p, st), c in rows_]})
    return blocks, [("n", n), ("t", " deals; "), ("n", n - healthy), ("t", " fail at least one check.")]


def _hsh_csm_tab(raw, info, meta, recs, ids):
    import hs_health
    if not recs:
        return [{"type": "message", "text": "No CSM records were read from HubSpot. The private app needs read access to the CSM object."}], [("n", 0), ("t", " CSM records.")]
    ev = _hsh_all(raw)["csms"]
    blocks, n, healthy = _check_blocks("csm", ids, recs, lambda r: ev[r]["fails"], hs_health.OBJECT_CHECKS["csms"], meta,
                                       lambda r: recs[r].get("owner"), "CSM records", "CSM record")
    blocks.insert(2, _stage_rule_table("csm", ids, ev, "csms"))
    # Customer Lost records whose client data points to another stage
    lost = [r for r in ids if "lost_but_active" in ev[r]["fails"]]
    if lost:
        by = Counter()
        for r in lost:
            e = ev[r]["expected"] or {}
            by[e.get("key") or "other"] += 1
        names = {"active": "Active/Healthy or a churn stage (has transacted)", "wallet": "Wallet Funded", "card": "First Card Ordered", "kyb": "KYB Approved"}
        order = ["active", "wallet", "card", "kyb"]
        blocks.insert(3, {"type": "table", "title": f"Customer Lost, but the client’s data says otherwise ({len(lost):,})", "compact": True,
                          "help_cols": {"The client’s data says": "The stage the CSM workflows would set from the record’s own fields (the client is ACTIVE).",
                                        "Records": "CSM records in Customer Lost with that data. Click to list them."},
                          "columns": [["label", "The client’s data says"], ["n", "Records", "n", {}]],
                          "rows": [{"label": names.get(k, k), "n": by[k], "drill": D(t="csm", chk="lost_but_active", lexp=k)} for k in order + sorted(set(by) - set(order)) if by.get(k)]})
    x = lambda r: recs[r]
    g = lambda key: (lambda r: x(r).get(key) or 0)
    has_acts = any("n_activities" in x(r) for r in ids)
    helps = {"Company tier": "The CSM record’s Company Tier (KA or SMB).", "CSM stage": "The CSM record’s stage.", "KYB status": "KYB Status (Client status) on the CSM record.",
             "Average CR capital": "Average CR Capital (SAR).", "Monthly TPV": "Total Monthly TPV.", "Deals": "Deals linked.", "Companies": "Companies linked.",
             "Contacts": "Contacts linked.", "Activities": "Calls, emails, meetings, notes and tasks linked."}
    metrics = [("cap", "Average CR capital", "sar", lambda r: x(r).get("capital"), "avg"), ("tpv", "Monthly TPV", "sar", lambda r: x(r).get("tpv"), "sum"),
               ("deals", "Deals", "n", g("n_deals"), "sum"), ("comps", "Companies", "n", g("n_companies"), "sum"), ("cons", "Contacts", "n", g("n_contacts"), "sum")]
    if has_acts:
        metrics.append(("acts", "Activities", "n", g("n_activities"), "sum"))
    # duplicates: the same client ID, CRN or name on several CSM records
    import hs_health as _hh
    keep_ids = set(ids)
    groups = [g for g in _hh.csm_duplicates(recs) if keep_ids & set(g[3])]
    dup_pos = 3 + (1 if any(str(b.get("title", "")).startswith("Customer Lost, but") for b in blocks) else 0)  # after the Customer Lost breakdown
    blocks.insert(dup_pos, {"type": "table", "title": f"Duplicate CSM records ({len(groups):,} groups)", "compact": True, "no_total": True,
                      "help_cols": {"Same": "What the records share.", "Value": "The shared client ID, CRN or name.", "Records": "CSM records that share it. Click to list them and decide which one to keep."},
                      "columns": [["kind", "Same"], ["label", "Value"], ["n", "Records", "n", {}]],
                      "rows": [{"kind": k, "label": shown, "n": len(rs), "drill": D(t="csm", dupk=k, dupv=key)} for k, key, shown, rs in groups[:300]]}
                  if groups else {"type": "message", "text": "No duplicate CSM records: every client ID, CRN and name appears on one CSM record only."})
    tiles = [{"label": "Monthly TPV", "value": round(sum(x(r).get("tpv") or 0 for r in ids)), "fmt": "sar", "note": f"{sum(1 for r in ids if x(r).get('tpv')):,} records with TPV"},
             {"label": "Deals", "value": sum(x(r).get("n_deals") or 0 for r in ids)}, {"label": "Companies", "value": sum(x(r).get("n_companies") or 0 for r in ids)},
             {"label": "Contacts", "value": sum(x(r).get("n_contacts") or 0 for r in ids)}]
    if has_acts:
        none = sum(1 for r in ids if not x(r).get("n_activities"))
        tiles += [{"label": "Activities", "value": sum(x(r).get("n_activities") or 0 for r in ids)},
                  {"label": "No activity", "value": none, "note": f"{_pct2(none, n) or 0}% of records", "tone": "bad" if none else "ok", "drill": D(t="csm", act="0")}]
    blocks.append({"type": "tiles", "title": "CSM profile", "tiles": tiles})
    stage_order = [hs_health.CSM_STAGES[k] for k in hs_health.CSM_STAGES] + ["No stage"]
    blocks.append(_prof_table("By CSM stage", ids, lambda r: hs_health.CSM_STAGES.get(x(r).get("stage"), x(r).get("stage") or "No stage"), stage_order, "CSM stage", metrics, D(t="csm"), helps))
    tiers = sorted({x(r).get("ctier") for r in ids if x(r).get("ctier")})
    blocks.append(_prof_table("By company tier", ids, lambda r: x(r).get("ctier") or "No tier", tiers + ["No tier"], "Company tier", metrics, D(t="csm"), helps))
    blocks.append(_prof_table("By KYB status", ids, lambda r: x(r).get("kyb") or "Blank", ["ACTIVE", "PENDING", "SUSPENDED", "REJECTED", "OFFBOARDED", "Blank"], "KYB status", metrics, D(t="csm"), helps))
    return blocks, [("n", n), ("t", " CSM records; "), ("n", n - healthy), ("t", " fail at least one check.")]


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
    blocks = [b for sec in out.get("sections") or [] for b in sec.get("blocks") or []]
    _mark_drills(blocks, adm="1")
    return blocks


def compute_hsh(raw, args, today, cfg):
    """Builds only the HubSpot health report being viewed; each report has its own filters."""
    tab = args.get("_tab") if args.get("_tab") in dict(HSH_TABS) else "contacts"
    sections = {t: {"id": t, "title": title, "blocks": [], "lazy": True} for t, title in HSH_TABS}
    info = raw.get("hsh") or {}
    filters, summary = [], []
    if tab == "audit":
        sections["audit"] = {"id": "audit", "title": "Admin audit", "blocks": _hsh_audit_blocks(raw, args, today, cfg)}
        summary = [("t", "HubSpot users, permissions, security and properties.")]
    elif not info.get("all_contacts") and not info.get("all_companies"):
        msg = [{"type": "message", "tone": "error", "text": f"HubSpot couldn’t be read: {info['error']}"}] if info.get("error") else []
        sections[tab] = {"id": tab, "title": dict(HSH_TABS)[tab], "blocks": msg + [{"type": "message", "text": "No data yet. HubSpot is read at the next pull."}]}
        summary = [("n", 0), ("t", " records.")]
    else:
        info, meta, recs, ids, filters, when = _hsh_filters(raw, args, tab, today, cfg)
        build = {"contacts": _hsh_contacts_tab, "companies": _hsh_companies_tab, "deals": _hsh_deals_tab, "csm": _hsh_csm_tab}[tab]
        try:  # a tab that fails shows what went wrong instead of breaking the page
            blocks, summary = build(raw, info, meta, recs, ids)
            json.dumps(blocks, default=lambda o: sorted(o) if isinstance(o, (set, frozenset)) else str(o))
        except Exception as e:
            import traceback
            tb = traceback.extract_tb(e.__traceback__)[-1]
            logging.getLogger("darb.hsh").exception("HubSpot health %s tab failed", tab)
            blocks = [{"type": "message", "tone": "error", "text": f"This tab couldn’t be built: {type(e).__name__}: {e} ({tb.name}, line {tb.lineno}). Send this message to fix it."}]
            summary = [("t", "This tab couldn’t be built.")]
        if info.get("error"):
            blocks.insert(0, {"type": "message", "tone": "error", "text": f"The last read from HubSpot failed, so this may be out of date: {info['error']}"})
        sections[tab] = {"id": tab, "title": dict(HSH_TABS)[tab], "blocks": blocks}
    return {"filters": filters, "summary": summary, "sections": [sections[t] for t, _ in HSH_TABS], "active": tab,
            "notes": ["Everything here comes from HubSpot: every contact created since the dashboards’ start, every company, every deal in every pipeline, and every CSM record. Each report has its own filters.",
                      "Companies, deals and CSM records are checked against the contact linked to them. A deal is expected once the contact has an account; a CSM record once KYB is approved or the client is ACTIVE, and never while PENDING.",
                      "The comparison with the client data sheet is on Signups & activation → Sheet vs HubSpot. Admin audit is shown to admins only."]}



HSH_LIST_PROPS = {"contacts": {"hown": "hubspot_owner_id", "hlc": "lifecyclestage", "hls": "hs_lead_status", "hst": "client_status", "hsrc": "lead_source"},
                  "companies": {"hown": "hubspot_owner_id", "hfs": "funnel_stage", "htier": "client_tier"},
                  "deals": {"hown": "hubspot_owner_id", "hpipe": "pipeline", "hstage": "dealstage"},
                  "csm": {"hown": "hubspot_owner_id", "hcs": "csm_stage", "htier": "company_tier", "hkyb": "client_status"}}


def hsh_list_plan(raw, args, spec, cfg, ids):
    """What the HubSpot list behind a number should be: (object type ID, title, filters or None for a static list)."""
    import hs_health, hs_lists as hl
    meta = raw.get("meta") or {}
    tab = spec.get("t") if spec.get("t") in ("contacts", "companies", "deals", "csm") else args.get("_tab") or "contacts"
    type_id = {"contacts": "0-1", "companies": "0-2", "deals": "0-3", "csm": meta.get("csm_type") or cfg.get("csm_type_id")}[tab]
    noun = {"contacts": "Contacts", "companies": "Companies", "deals": "Deals", "csm": "CSM records"}[tab]
    checks = {k: l for k, l, _ in (hs_health.CONTACT_CHECKS if tab == "contacts" else hs_health.OBJECT_CHECKS[{"csm": "csms"}.get(tab, tab)])}
    stages, pipes = meta.get("stages") or {}, meta.get("pipelines") or {}
    what = []
    filters = []
    static = False
    if tab == "contacts":
        filters.append(hl.created_after("createdate", cfg["history_start"], cfg["timezone"]))
    chk = spec.get("chk")
    if chk:
        what.append(checks.get(chk, chk))
        simple = {"no_owner": "hubspot_owner_id", **({"no_company": "associatedcompanyid"} if tab == "contacts" else {})}
        if chk in simple:
            filters.append(hl.unknown(simple[chk]))
        else:
            static = True
    if spec.get("owner"):
        o = spec["owner"]
        what.append(f"owner {_owner_name(meta, None if o == '__none__' else o)}")
        filters.append(hl.unknown("hubspot_owner_id") if o == "__none__" else hl.any_of("hubspot_owner_id", [o]))
    if spec.get("grp"):
        grp, v = spec["grp"], spec.get("v")
        what.append(f"{grp.lower()} {v}")
        if tab == "companies" and grp == "Client tier":
            filters.append(hl.unknown("client_tier") if v == "No tier" else hl.any_of("client_tier", [v]))
        elif tab == "csm" and grp == "Company tier":
            filters.append(hl.unknown("company_tier") if v == "No tier" else hl.any_of("company_tier", [v]))
        elif tab == "csm" and grp == "CSM stage":
            back = {lbl: key for key, lbl in hs_health.CSM_STAGES.items()}
            filters.append(hl.unknown("csm_stage") if v == "No stage" else hl.any_of("csm_stage", [back.get(v, v)]))
        elif tab == "csm" and grp == "KYB status":
            filters.append(hl.unknown("client_status") if v == "Blank" else hl.any_of("client_status", [v]))
        else:
            static = True
    if "stg" in spec:
        p, st = spec.get("pipe") or "", spec.get("stg") or ""
        what.append(f"{pipes.get(p, p)} – {(stages.get(st) or {}).get('label', st)}")
        filters += [hl.any_of("pipeline", [p]), hl.any_of("dealstage", [st])] if p and st else []
        static = static or not (p and st)
    if spec.get("lcs"):
        v = spec["lcs"]
        what.append(f"lifecycle {v}")
        filters.append(hl.unknown("lifecyclestage") if v == "Blank" else hl.any_of("lifecyclestage", [v]))
    if spec.get("exp") or spec.get("act") or spec.get("nc"):
        what.append({"act": "never contacted", "nc": f"{spec.get('nc')} contacts", "exp": "in the wrong stage"}[next(k for k in ("exp", "act", "nc") if spec.get(k))])
        static = True
    # the report’s own filters
    if args.get("hdate"):
        what.append(_label(args.get("hdate"), "").replace("created ", "created "))
        static = True
    for key, prop in HSH_LIST_PROPS[tab].items():
        vals = picked(args, key)
        if not vals:
            continue
        if "__none__" in vals:
            static = True
            continue
        filters.append(hl.any_of(prop, vals))
        names = [(_owner_name(meta, v) if key == "hown" else pipes.get(v, v) if key == "hpipe" else (stages.get(v) or {}).get("label", v) if key == "hstage" else v) for v in vals]
        what.append(", ".join(names[:3]) + (f" +{len(names) - 3}" if len(names) > 3 else ""))
    title = f"{noun} – " + (" – ".join(what) if what else "all")
    return type_id, title, (None if static else filters)

SPEND_LABEL = {"UNDER_100K": "Under SAR 100K", "BETWEEN_100K_200K": "SAR 100K–200K", "OVER_200K": "Over SAR 200K"}


def hsh_drill(raw, args, spec, page, cfg):
    import hs_health
    if spec.get("adm"):
        return {**adm_drill(raw, args, {k: v for k, v in spec.items() if k != "adm"}, page, cfg), "_adm": True}
    today = datetime.now(ZoneInfo(cfg["timezone"])).date()
    tab = spec.get("t") if spec.get("t") in ("contacts", "companies", "deals", "csm") else args.get("_tab") or "contacts"
    info, meta, recs, ids, _, _ = _hsh_filters(raw, args, tab, today, cfg)
    ev = _hsh_all(raw)
    obj = {"contacts": "contacts", "companies": "companies", "deals": "deals", "csm": "csms"}[tab]
    fails = (lambda r: ev["contacts"].get(r, set())) if tab == "contacts" else (lambda r: ev[obj][r]["fails"])
    owner = (lambda r: recs[r].get("o")) if tab == "contacts" else (lambda r: recs[r].get("owner"))
    if spec.get("owner"):
        ids = [r for r in ids if (owner(r) or "__none__") == spec["owner"]]
    if spec.get("chk"):
        ids = [r for r in ids if spec["chk"] in fails(r)]
    if spec.get("exp"):
        ids = [r for r in ids if ev[obj][r]["expected"] and ev[obj][r]["expected"]["key"] == spec["exp"] and ({"stage_mismatch", "too_early"} & ev[obj][r]["fails"])]
    if spec.get("lcs"):
        ids = [r for r in ids if (recs[r].get("lc") or "Blank") == spec["lcs"]]
    companies = info.get("all_companies") or {}
    deals = info.get("all_deals") or {}
    csms = info.get("csms") or {}
    stages = meta.get("stages") or {}
    if tab == "contacts":
        comp = lambda r: companies.get(recs[r].get("co") or "", {})
        cap = lambda r: _num(recs[r].get("cap")) if _num(recs[r].get("cap")) is not None else comp(r).get("capital")
        grp, v = spec.get("grp"), spec.get("v")
        if grp == "Client tier":
            ids = [r for r in ids if (comp(r).get("tier") or "No tier") == v]
        elif grp == "CR capital band":
            ids = [r for r in ids if _capital_band(cap(r)) == v]
        elif grp == "Monthly spend":
            ids = [r for r in ids if _spend_label(recs[r].get("sp")) == v]
        if spec.get("act") == "0":
            ids = [r for r in ids if not recs[r].get("na")]
        ids.sort(key=lambda r: recs[r].get("c") or "", reverse=True)

        def deal_stage(r):
            st = [(stages.get(deals[d].get("stage")) or {}).get("label", "—") for d in ev["c2d"].get(r, []) if d in deals]
            return " · ".join(st) or ("No deal" if not recs[r].get("nd") else "—")

        def csm_stage(r):
            st = [hs_health.CSM_STAGES.get(csms[m].get("stage"), csms[m].get("stage") or "No stage") for m in ev["c2m"].get(r, []) if m in csms]
            return " · ".join(st) or "No CSM record"
        items_all = [{"id": r, "created": recs[r].get("c"), "owner": _owner_name(meta, recs[r].get("o")), "lc": recs[r].get("lc") or "—",
                      "kind": recs[r].get("st") or "—", "src": recs[r].get("src") or "—", "deal": deal_stage(r), "csm": csm_stage(r),
                      "tier": comp(r).get("tier") or "—", "capital": cap(r), "acts": recs[r].get("na") or 0, "spend": _spend_label(recs[r].get("sp"))} for r in ids]
        start = max(0, page) * PAGE
        return {"total": len(items_all), "page": page, "pages": (len(items_all) + PAGE - 1) // PAGE, "items": items_all[start:start + PAGE],
                "columns": [["created", "Created"], ["owner", "Owner"], ["lc", "Lifecycle stage"], ["kind", "Client status"], ["src", "Lead source"], ["deal", "Deal stage"],
                            ["csm", "CSM stage"], ["tier", "Client tier"], ["capital", "CR capital", "sar"], ["acts", "Activities", "n"], ["spend", "Monthly spend"]]}
    # companies, deals, CSM records
    grp, v = spec.get("grp"), spec.get("v")
    if grp == "Client tier":
        ids = [r for r in ids if (recs[r].get("tier") or "No tier") == v]
    elif grp == "CR capital band":
        ids = [r for r in ids if _capital_band(recs[r].get("capital")) == v]
    elif grp == "CSM stage":
        ids = [r for r in ids if hs_health.CSM_STAGES.get(recs[r].get("stage"), recs[r].get("stage") or "No stage") == v]
    elif grp == "KYB status":
        ids = [r for r in ids if (recs[r].get("kyb") or "Blank") == v]
    elif grp == "Company tier":
        ids = [r for r in ids if (recs[r].get("ctier") or "No tier") == v]
    if spec.get("lexp"):
        ids = [r for r in ids if (ev[obj][r]["expected"] or {}).get("key") == spec["lexp"]]
    if spec.get("dupk"):
        group = next((g for g in hs_health.csm_duplicates(recs) if g[0] == spec["dupk"] and g[1] == spec.get("dupv")), None)
        ids = [r for r in ids if group and r in group[3]]
    if spec.get("act") == "0":
        ids = [r for r in ids if not recs[r].get("n_activities")]
    if spec.get("nc"):
        ids = [r for r in ids if ("3 or more" if (recs[r].get("n_contacts") or 0) >= 3 else str(recs[r].get("n_contacts") or 0)) == spec["nc"]]
    if "stg" in spec:
        ids = [r for r in ids if (recs[r].get("pipeline") or "") == spec.get("pipe", "") and (recs[r].get("stage") or "") == spec["stg"]]
    portal = meta.get("portal") or str(cfg.get("portal_id") or "")
    type_id = {"companies": "0-2", "deals": "0-3", "csms": meta.get("csm_type") or cfg.get("csm_type_id")}[obj]
    url = lambda r: f"https://app.hubspot.com/contacts/{portal}/record/{type_id}/{r}" if portal and type_id else None
    exp_text = lambda r: hs_health.expected_text(obj, ev[obj][r]["expected"]) if ev[obj][r]["expected"] else "—"
    if tab == "companies":
        ids.sort(key=lambda r: recs[r].get("capital") or 0, reverse=True)
        items_all = [{"id": r, "name": recs[r].get("name") or f"Company {r}", "url": url(r), "created": recs[r].get("created"), "owner": _owner_name(meta, recs[r].get("owner")),
                      "fs": recs[r].get("funnel_stage") or "—", "tier": recs[r].get("tier") or "—", "capital": recs[r].get("capital"), "deals": recs[r].get("n_deals") or 0,
                      "contacts": recs[r].get("n_contacts") or 0, "acts": recs[r].get("n_activities") or 0, "last": recs[r].get("last_activity") or "—",
                      "cid": recs[r].get("client_id") or "—", "crn": recs[r].get("crn") or "—",
                      "spend": SPEND_LABEL.get(str(recs[r].get("spend") or "").upper(), recs[r].get("spend") or "—"),
                      "rule": hs_health.tier_rule(recs[r]) or "—"} for r in ids]
        cols = [["created", "Created"], ["owner", "Owner"], ["fs", "Funnel stage"], ["tier", "Client tier"], ["rule", "Tier by rule"], ["capital", "CR capital", "sar"],
                ["spend", "Expected monthly spend"], ["deals", "Deals", "n"],
                ["contacts", "Contacts", "n"], ["acts", "Activities", "n"], ["last", "Last activity"], ["cid", "Client ID"], ["crn", "CRN"]]
        note = "Sorted by CR capital, largest first."
    elif tab == "deals":
        ids.sort(key=lambda r: recs[r].get("created") or "", reverse=True)
        items_all = [{"id": r, "name": recs[r].get("name") or f"Deal {r}", "url": url(r), "created": recs[r].get("created"), "owner": _owner_name(meta, recs[r].get("owner")),
                      "pipe": (meta.get("pipelines") or {}).get(recs[r].get("pipeline"), recs[r].get("pipeline") or "—"),
                      "stage": (stages.get(recs[r].get("stage")) or {}).get("label", recs[r].get("stage") or "—"), "should": exp_text(r),
                      "cid": recs[r].get("client_id") or "—", "crn": recs[r].get("crn") or "—", "co": len(recs[r].get("companies") or []), "ct": len(recs[r].get("contacts") or [])} for r in ids]
        cols = [["created", "Created"], ["owner", "Owner"], ["pipe", "Pipeline"], ["stage", "Stage"], ["should", "Should be in"], ["cid", "Client ID"], ["crn", "CRN"],
                ["co", "Companies", "n"], ["ct", "Contacts", "n"]]
        note = ""
    else:
        ids.sort(key=lambda r: recs[r].get("tpv") or 0, reverse=True)
        items_all = [{"id": r, "name": recs[r].get("name") or f"CSM record {r}", "url": url(r), "created": recs[r].get("created"), "owner": _owner_name(meta, recs[r].get("owner")),
                      "cid": recs[r].get("client_id") or "—", "stage": hs_health.CSM_STAGES.get(recs[r].get("stage"), recs[r].get("stage") or "—"), "should": exp_text(r),
                      "kyb": recs[r].get("kyb") or "—", "tier": recs[r].get("ctier") or "—", "crn": recs[r].get("crn") or "—", "capital": recs[r].get("capital"), "tpv": recs[r].get("tpv"),
                      "spend": _spend_label(recs[r].get("spend_band")), "deals": recs[r].get("n_deals", "—"), "comps": recs[r].get("n_companies", "—"),
                      "cons": recs[r].get("n_contacts", "—"), "acts": recs[r].get("n_activities", "—")} for r in ids]
        cols = [["owner", "Owner"], ["cid", "Client ID"], ["crn", "CRN"], ["stage", "Stage"], ["should", "Should be in"], ["kyb", "KYB status"], ["tier", "Company tier"], ["capital", "CR capital", "sar"],
                ["tpv", "Monthly TPV", "sar"], ["spend", "Expected spend"], ["deals", "Deals", "n"], ["comps", "Companies", "n"], ["cons", "Contacts", "n"], ["acts", "Activities", "n"]]
        note = "Sorted by Monthly TPV, largest first."
    start = max(0, page) * PAGE
    out = {"total": len(items_all), "page": page, "pages": (len(items_all) + PAGE - 1) // PAGE, "items": items_all[start:start + PAGE], "named": True, "columns": cols}
    if note:
        out.update(note=note, sorted=True)
    return out


# ---------------------------------------------------------------- shared
def _label(preset, verb):
    if preset == "custom":
        return "in the chosen date range"
    return dict(PRESETS).get(preset, "at any time")


def _bars(counter):
    return [{"label": k, "value": v} for k, v in counter.most_common()]


COMPUTE = {"ai": lambda *a: compute_ai(*a), "sdr": compute_sdr, "bdm": compute_bdm, "csm": compute_csm, "mkt": compute_mkt, "cad": compute_cad, "adm": compute_adm, "sgn": compute_sgn, "hsh": compute_hsh}
FILTER = {"sdr": filter_sdr, "bdm": filter_bdm, "csm": filter_csm, "mkt": filter_mkt}
DRILL_FIELDS = {
    "sdr": {"owner", "group", "tier", "source", "status"},
    "bdm": {"owner", "outcome", "tier", "source", "stage_id", "contact_owner", "pipeline"},
    "csm": {"owner", "group", "tier", "stage", "churn", "activated", "active_client", "cap_tier", "ftx_month", "requests"},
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
            item.update(status=r["status"] or "No status", source=r["source"] or "No source", tier=r["tier"] or "No tier",
                        stage=dict((k, l) for k, l, _ in SDR_STAGES).get(r.get("group"), "—"),
                        acts=", ".join({"c": "Call", "e": "Email", "n": "Note", "w": "WhatsApp", "s": "SMS", "m": "Meeting"}.get(x, x) for x in r.get("acts") or []) or "None")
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
        "Untouched": "No call, one-to-one email, note, WhatsApp, SMS or meeting by the SDR team yet, and not in any stage below.",
        "In progress": "At least one call, one-to-one email, note, WhatsApp, SMS or meeting by the SDR team, but not Demo booked, Follow up or Disqualified.",
        "Demo booked": "An SDR demo meeting (same names as the Meetings report) booked on or before the day the lead’s first deal was created, or with no deal yet.",
        "Follow up": "Lead Status Follow Up, or a deal in Demo Scheduled or No Show.",
        "Disqualified": "Lead Status NQL, Not Interested, Demo Lost, Close Lost, Incomplete Contact Details, Third Call Done, No Answer, Unresponsive, Exhausted, Wrong Number or ANB Rejected.",
        "Avg response time": "From the moment the lead was assigned to the SDR team’s first call, one-to-one email, note, WhatsApp, SMS or demo meeting on it, averaged over leads that have one.",
        "Avg response": "From the moment the lead was assigned to the SDR team’s first call, one-to-one email, note, WhatsApp, SMS or demo meeting on it, averaged over leads that have one.",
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

    def walk(blocks):
        for b in blocks:
            if b["type"] == "group":
                yield from walk(b.get("blocks") or [])
            else:
                yield b
    for sec in out["sections"]:
        for b in walk(sec["blocks"]):
            if isinstance(b.get("help"), str):  # a block's own description becomes its visible "about" line
                b.setdefault("about", b.pop("help"))
            words = {**base, **(b.get("help_cols") or {})}  # a table can explain a heading its own way
            if b["type"] == "tiles":
                for t in b["tiles"]:
                    t.setdefault("help", words.get(t["label"]))
            elif b["type"] == "table":
                b["help"] = {c[0]: words.get(c[1]) for c in b["columns"] if words.get(c[1])}


def _hfmt(v, kind=None):
    if v is None:
        return "—"
    if kind == "sar" or kind == "sbar":
        return f"SAR {round(v):,}"
    if kind == "pct" or kind == "pbar":
        return f"{v}%"
    return f"{round(v):,}" if isinstance(v, (int, float)) else str(v)


def _lc(w):
    """Lower-case a heading for a sentence, keeping acronyms (SDR, CSM, TPV) as they are."""
    return " ".join(x if x.isupper() or (len(x) > 1 and x[:2].isupper()) else x.lower() for x in str(w).split())


def _plural(n, noun):
    w = _lc(re.sub(r"\s*\(.*?\)", "", str(noun))) or "row"
    if n != 1 and not w.endswith("s"):
        w = w[:-1] + "ies" if w.endswith("y") and not w.endswith(("ay", "ey", "oy")) else w + "s"
    return f"{n:,} {w}"


def _headline(b):
    """One plain sentence with the block's main finding, shown in bold under its title."""
    t = b.get("type")
    if t == "table":
        rows = [r for r in b.get("rows") or [] if not r.get("_total")]
        if not rows:
            return "Nothing matches these filters."
        lab = b["columns"][0][0]
        cols = [c for c in b["columns"][1:] if len(c) > 2 and c[2] in ("n", "sar", "nbar", "sbar")]
        if not cols:
            cols = [c for c in b["columns"][1:] if len(c) > 2 and c[2] in ("pct", "pbar")]
            if not cols:
                return f"{len(rows):,} rows."
        key, name, kind = cols[0][0], cols[0][1], cols[0][2]
        vals = [r for r in rows if isinstance(r.get(key), (int, float))]
        if not vals:
            return f"{len(rows):,} rows; no {name.lower()} yet."
        top = max(vals, key=lambda r: r[key])
        if kind in ("pct", "pbar"):
            return f"Highest {_lc(name)}: {top.get(lab)} ({_hfmt(top[key], kind)}), across {_plural(len(rows), b['columns'][0][1])}."
        tot = next((r.get(key) for r in b.get("rows") or [] if r.get("_total")), None)
        if tot is None:
            tot = sum(r[key] for r in vals)
        if len(rows) == 1:
            return f"{rows[0].get(lab)}: {_hfmt(rows[0].get(key), kind)} {_lc(name)}."
        share = f", {round(100 * top[key] / tot)}% of the total" if isinstance(tot, (int, float)) and tot > 0 and top[key] >= 0 else ""
        return f"{_hfmt(tot, kind)} {re.sub(r'^total ', '', _lc(name))} in total across {_plural(len(rows), b['columns'][0][1])}. Highest: {top.get(lab)} ({_hfmt(top[key], kind)}{share})."
    if t == "lines":
        labels, series = b.get("labels") or [], b.get("series") or []
        if not labels or not series:
            return "Nothing matches these filters."
        sr = series[0]
        v = sr.get("values") or []
        rate = b.get("max") == 100
        kind = "pct" if rate else ("sar" if "SAR" in b.get("title", "") or "TPV" in b.get("title", "") else None)
        out = []
        if not rate and len(v) > 1:
            unit = "months" if all(re.match(r"^[A-Z][a-z]{2} \d{4}$", str(x)) for x in labels) else "periods"
            out.append(f"{_hfmt(sum(x or 0 for x in v), kind)} {_lc(sr.get('name', ''))} over the {len(v):,} {unit} shown.")
        if len(v) > 1:
            out.append(f"{labels[-1]}: {_hfmt(v[-1], kind)}, against {_hfmt(v[-2], kind)} in {labels[-2]}.")
        elif v:
            out.append(f"{labels[-1]}: {_hfmt(v[-1], kind)}.")
        if len(v) > 2:
            i = max(range(len(v)), key=lambda i: v[i] or 0)
            out.append(f"Highest: {labels[i]} ({_hfmt(v[i], kind)}).")
        return " ".join(out)
    if t in ("bars", "stack"):
        rows = b.get("rows") or []
        key = "value" if t == "bars" else "total"
        if not rows:
            return "Nothing matches these filters."
        kind = b.get("fmt")
        top = max(rows, key=lambda r: r.get(key) or 0)
        tot = sum(r.get(key) or 0 for r in rows)
        if kind == "pct":
            return f"Highest: {top['label']} ({_hfmt(top[key], kind)})."
        return f"{_hfmt(tot, kind)} in total across {len(rows):,}. Largest: {top['label']} ({_hfmt(top[key], kind)}{f', {round(100 * top[key] / tot)}%' if tot else ''})."
    if t == "pie":
        sl = b.get("slices") or []
        if not b.get("total") or not sl:
            return "Nothing matches these filters."
        top = max(sl, key=lambda x: x["value"])
        return f"{b['total']:,} in total. Largest: {top['label']} ({top['value']:,}, {top.get('pct')}%)."
    return None


def _about(b):
    t = b.get("type")
    if t == "table":
        return f"One row per {_lc(b['columns'][0][1]) if b.get('columns') else 'row'}; click any underlined number to see the records behind it."
    if t == "lines":
        return "Each point is one period; hover a point to see its value."
    if t == "stack":
        return "Click a coloured segment or a total to see the records behind it."
    if t in ("bars", "pie"):
        return "Click a number to see the records behind it."
    return None


def _add_headlines(out):
    def walk(blocks):
        for b in blocks:
            if b["type"] == "group":
                yield from walk(b.get("blocks") or [])
            else:
                yield b
    for sec in out["sections"]:
        for b in walk(sec.get("blocks") or []):
            if b["type"] in ("table", "lines", "bars", "stack", "pie"):
                try:
                    b.setdefault("headline", _headline(b))
                except Exception:  # a headline is a nicety; never break the page for it
                    pass
                b.setdefault("about", _about(b))


def _fold_reports(out):
    """Every report gets a Show more button: a card's tiles stay in view, its tables and charts open on click."""
    for sec in out["sections"]:
        for b in sec.get("blocks") or []:
            if b["type"] == "group":
                if not b.get("fold") and any(x["type"] != "tiles" for x in b.get("blocks") or []):
                    b["fold"] = "Show more"
            elif b["type"] in ("table", "lines", "bars", "stack", "pie") and not b.get("fold"):
                b["fold"] = f"Show more: {b.get('title') or 'details'}"
                b["fold_key"] = f"{sec['id']}:{b.get('title')}"


def compute(dash, raw, args, cfg):
    _TEAMS.update({k: str(v) for k, v in (cfg.get("teams") or {}).items()})
    today = datetime.now(ZoneInfo(cfg["timezone"])).date()
    out = COMPUTE[dash](raw, args, today, cfg)
    if dash == "csm":
        _fold_reports(out)
    _add_help(dash, out)
    _add_headlines(out)
    out["summary"] = [{"kind": k, "text": v} for k, v in out["summary"]]
    if out.get("summary_by_tab"):
        out["summary_by_tab"] = {t: [{"kind": k, "text": v} for k, v in parts] for t, parts in out["summary_by_tab"].items()}
    out["title"] = DASHBOARDS[dash]["title"]
    out["amounts"] = cfg["include_amounts"]
    return out


# ---------------------------------------------------------------- CSM: MCC adoption
MCC_GROUPS = [("marketing_advertising", "Marketing & Advertising"), ("software_digital_services", "Software & Digital Services"),
              ("travel_lodging", "Travel & Lodging"), ("fuel", "Fuel"), ("government_services", "Government Services"),
              ("office_business_supplies", "Office & Business Supplies"), ("insurance_professional_services", "Insurance & Professional Services")]
MCC_LABEL = dict(MCC_GROUPS)
MCC_STATUS = [("Successful", "st_ok", "ok"), ("Negotiation in Progress", "st_neg", None), ("Blocked by Client", "st_bc", "bad"),
              ("Blocked by Darb", "st_bd", "bad"), ("No Adoption Potential", "st_np", None)]
MCC_OPEN = {"Negotiation in Progress", "Blocked by Client", "Blocked by Darb"}


def _mcc_pairs(raw, args, today, pk, groups=None):
    """(CSM record id, record, MCC group, [status, blocker, comment, potential TPV, follow-up day]) for the records that pass the
    report’s own filters (pk…: CSM, client tier, status, and on the overview the MCC group). A group with nothing filled in has status None."""
    own, tier, st = picked(args, f"{pk}own"), picked(args, f"{pk}tier"), picked(args, f"{pk}st")
    gs = [g for g in (groups or [g for g, _ in MCC_GROUPS]) if not picked(args, f"{pk}grp") or g in picked(args, f"{pk}grp")]
    out = []
    for rid, r in (raw.get("csm") or {}).items():
        if not _match(r.get("owner"), own) or not _match(r.get("tier"), tier):
            continue
        m = r.get("mcc") or {}
        for g in gs:
            v = m.get(g) or [None, None, None, None, None]
            if st and not _match(v[0], st):
                continue
            out.append((rid, r, g, v))
    return out


def _mcc_filters(raw, args, pk, with_group=False):
    meta = raw["meta"]
    recs = (raw.get("csm") or {}).values()
    owners = sorted({r.get("owner") for r in recs}, key=lambda o: _owner_name(meta, o))
    f = [{"key": f"{pk}own", "label": "CSM", "options": [_opt("", "Every CSM")] + [_opt(o or "__none__", _owner_name(meta, o)) for o in owners],
          "value": picked(args, f"{pk}own"), "multi": True},
         {"key": f"{pk}tier", "label": "Client tier", "options": [_opt("", "All tiers"), _opt("KA", "KA"), _opt("SMB", "SMB"), _opt("__none__", "No tier")],
          "value": picked(args, f"{pk}tier"), "multi": True},
         {"key": f"{pk}st", "label": "Adoption status", "options": [_opt("", "Every status")] + [_opt(s, s) for s, _, _ in MCC_STATUS] + [_opt("__none__", "Not filled in")],
          "value": picked(args, f"{pk}st"), "multi": True}]
    if with_group:
        f.insert(0, {"key": f"{pk}grp", "label": "MCC group", "options": [_opt("", "Every MCC group")] + [_opt(g, l) for g, l in MCC_GROUPS],
                     "value": picked(args, f"{pk}grp"), "multi": True})
    return f


def _mcc_stats(pairs, today):
    t = today.isoformat()
    wk = (today + timedelta(days=7)).isoformat()
    c = Counter(v[0] for _, _, _, v in pairs)
    filled = [p for p in pairs if p[3][0]]
    return {"n": len(filled), "none": c[None], "all": len(pairs), **{k: c[s] for s, k, _ in MCC_STATUS},
            "tpv": round(sum(v[3] or 0 for _, _, _, v in pairs)), "tpv_open": round(sum(v[3] or 0 for _, _, _, v in pairs if v[0] in MCC_OPEN)),
            "tpv_ok": round(sum(v[3] or 0 for _, _, _, v in pairs if v[0] == "Successful")),
            "over": sum(1 for _, _, _, v in pairs if v[4] and v[4] < t and v[0] in MCC_OPEN),
            "soon": sum(1 for _, _, _, v in pairs if v[4] and t <= v[4] <= wk),
            "rate": round(100 * c["Successful"] / len(filled), 1) if filled else None}


def _mcc_status_cols(F, extra=None):
    return ([["n", "Status filled in", "n", {"any": "1"}]] + [[k, s, "n", {"st": s}] for s, k, _ in MCC_STATUS]
            + [["rate", "Success rate", "pct"], ["tpv_open", "Potential TPV (open)", "sar", {"open": "1"}], ["tpv_ok", "Potential TPV (successful)", "sar", {"st": "Successful"}],
               ["over", "Follow-ups overdue", "n", {"fu": "over"}]] + (extra or []))


MCC_HELP_COLS = {"Status filled in": "Accounts with an adoption status set for this MCC group.",
                 "Success rate": "Successful ÷ status filled in.",
                 "Potential TPV (open)": "Sum of Potential monthly TPV (SAR) where the status is Negotiation in Progress, Blocked by Client or Blocked by Darb.",
                 "Potential TPV (successful)": "Sum of Potential monthly TPV (SAR) where the status is Successful.",
                 "Follow-ups overdue": "Open (negotiation or blocked) with a Next follow-up date before today."}


def _mcc_tiles(s, F):
    tiles = [{"label": "Status filled in", "value": s["n"], "tone": "hero", "drill": F(any="1"),
              "note": f"{s['none']:,} not filled in yet", "help": "Accounts (CSM records) with an adoption status set."}]
    for st, k, tone in MCC_STATUS:
        tiles.append({"label": st, "value": s[k], "drill": F(st=st), **({"tone": tone} if tone and s[k] else {}),
                      "note": f"{round(100 * s[k] / s['n'])}% of filled in" if s["n"] else ""})
    tiles += [{"label": "Potential monthly TPV (open)", "value": s["tpv_open"], "fmt": "sar", "drill": F(open="1"),
               "help": "Potential monthly TPV (SAR) of the accounts still in negotiation or blocked.", "note": f"SAR {s['tpv_ok']:,} on successful ones"},
              {"label": "Follow-ups overdue", "value": s["over"], "drill": F(fu="over"), **({"tone": "bad"} if s["over"] else {}),
               "note": f"{s['soon']:,} due in the next 7 days", "help": "Open (negotiation or blocked) with a Next follow-up date before today."}]
    return tiles


def _mcc_blockers(pairs, F, by_group=False):
    """Primary adoption blocker counts (open and no-potential accounts too: any filled-in blocker)."""
    rows = []
    if by_group:
        per = defaultdict(Counter)
        for _, _, g, v in pairs:
            if v[1]:
                per[v[1]][g] += 1
        for b, c in sorted(per.items(), key=lambda kv: -sum(kv[1].values())):
            rows.append({"label": b, **{f"g{i}": c[g] for i, (g, _) in enumerate(MCC_GROUPS)}, "total": sum(c.values()), "drill": F(bl=b)})
        if rows:
            tot = Counter()
            for c in per.values():
                tot.update(c)
            rows.append({"label": "Total", "_total": True, **{f"g{i}": tot[g] for i, (g, _) in enumerate(MCC_GROUPS)}, "total": sum(tot.values())})
        cols = [["label", "Primary blocker"]] + [[f"g{i}", l, "n", {"g": g}] for i, (g, l) in enumerate(MCC_GROUPS)] + [["total", "Total", "n", {}]]
        return {"type": "table", "title": "Primary adoption blocker by MCC group", "rows": rows, "columns": cols, "compact": True,
                "headline": f"Top blocker: {rows[0]['label']} ({rows[0]['total']:,} accounts)." if rows else "",
                "help": "Accounts with a Primary adoption blocker set, by blocker and MCC group."}
    c = Counter(v[1] for _, _, _, v in pairs if v[1])
    return {"type": "bars", "title": "Primary adoption blockers", "headline": f"Top blocker: {c.most_common(1)[0][0]} ({c.most_common(1)[0][1]:,} accounts)." if c else "", "rows": [{"label": k, "value": n, "drill": F(bl=k)} for k, n in c.most_common()],
            "help": "Accounts with a Primary adoption blocker set for this MCC group."}


def _mcc_by_csm(raw, pairs, F):
    meta = raw["meta"]
    per = defaultdict(list)
    for p in pairs:
        per[p[1].get("owner")].append(p)
    rows = []
    for o, ps in per.items():
        rows.append({"label": _owner_name(meta, o), **_mcc_stats(ps, _MCC_TODAY[0]), "drill": F(own=o or "__none__")})
    rows = sorted((r for r in rows if r["n"]), key=lambda r: -r["n"])
    if rows:
        rows.append({"label": "Total", "_total": True, **_mcc_stats(pairs, _MCC_TODAY[0])})
    best = max((r for r in rows if not r.get("_total")), key=lambda r: r["st_ok"], default=None)
    return {"type": "table", "title": "By CSM", "rows": rows, "columns": [["label", "CSM"]] + _mcc_status_cols(F),
            "headline": f"{best['label']} has the most successful adoptions ({best['st_ok']:,} of {best['n']:,} filled in)." if best else "", "help": "By CSM (record owner); only CSMs with a status filled in.",
            "help_cols": MCC_HELP_COLS}


_MCC_TODAY = [date.today()]


def _csm_mcc_section(raw, args, today, cfg):
    """The MCC Adoption tab: an overview, then one report per MCC group, each with its own filters."""
    _MCC_TODAY[0] = today
    blocks = []
    if not any("mcc" in r for r in (raw.get("csm") or {}).values()):
        blocks.append({"type": "message", "tone": "warn", "text": "The MCC adoption fields are read on the next pull (Pull changes now). Until then this tab is empty."})
    # overview
    pairs = _mcc_pairs(raw, args, today, "mco")
    F = lambda **kw: D(mcc="1", pk="mco", **kw)
    s = _mcc_stats(pairs, today)
    grow = []
    for i, (g, l) in enumerate(MCC_GROUPS):
        ps = [p for p in pairs if p[2] == g]
        if ps:
            grow.append({"label": l, **_mcc_stats(ps, today), "drill": F(g=g)})
    if grow:
        grow.append({"label": "Total", "_total": True, **s})
    blocks.append({"type": "group", "id": "mccov", "title": "MCC adoption: all groups",
                   "summary": f"{len({p[0] for p in pairs if p[3][0]}):,} accounts have at least one MCC status ({s['n']:,} statuses in all): {s['st_ok']:,} successful, {s['st_neg']:,} in negotiation, "
                              f"{s['st_bc'] + s['st_bd']:,} blocked. SAR {s['tpv_open']:,} potential monthly TPV still open.",
                   "filters": _mcc_filters(raw, args, "mco", with_group=True), "fold": "Show table", "blocks": [
                       {"type": "tiles", "tiles": _mcc_tiles(s, F)},
                       {"type": "table", "title": "Adoption status by MCC group", "rows": grow,
                        "headline": (lambda best: f"{best['label']} has the most successful adoptions ({best['st_ok']:,} of {best['n']:,} filled in)." if best else "")(
                            max((r for r in grow if not r.get("_total")), key=lambda r: r["st_ok"], default=None)), "columns": [["label", "MCC group"]] + _mcc_status_cols(F),
                        "help": "Each account counts once per MCC group it has a status for.", "help_cols": MCC_HELP_COLS},
                       _mcc_blockers(pairs, F, by_group=True),
                       _mcc_by_csm(raw, pairs, F)]})
    # one report per MCC group
    for i, (g, l) in enumerate(MCC_GROUPS):
        pk = f"mc{i}"
        ps = _mcc_pairs(raw, args, today, pk, [g])
        G = (lambda pk_, g_: (lambda **kw: D(mcc="1", pk=pk_, g=g_, **kw)))(pk, g)
        st = _mcc_stats(ps, today)
        blocks.append({"type": "group", "id": f"mcc-{g}", "title": l,
                       "summary": f"{st['n']:,} accounts with a status: {st['st_ok']:,} successful, {st['st_neg']:,} in negotiation, {st['st_bc'] + st['st_bd']:,} blocked"
                                  + (f" ({st['over']:,} follow-ups overdue)." if st["over"] else "."),
                       "filters": _mcc_filters(raw, args, pk), "fold": "Show table", "blocks": [
                           {"type": "tiles", "tiles": _mcc_tiles(st, G)},
                           _mcc_by_csm(raw, ps, G),
                           _mcc_blockers(ps, G)]})
    return {"id": "mcc", "title": "MCC Adoption", "blocks": blocks}


def csm_mcc_drill(raw, args, spec, page, cfg):
    """The CSM records behind an MCC adoption number: one row per account and MCC group."""
    today = datetime.now(ZoneInfo(cfg["timezone"])).date()
    meta = raw["meta"]
    pk = spec.get("pk") or "mco"
    g = spec.get("g")
    groups = [g] if g in MCC_LABEL else ([MCC_GROUPS[int(pk[2:])][0]] if pk[2:].isdigit() and int(pk[2:]) < len(MCC_GROUPS) else None)
    ps = _mcc_pairs(raw, args, today, pk, groups)
    t, wk = today.isoformat(), (today + timedelta(days=7)).isoformat()
    if "own" in spec:
        ps = [p for p in ps if (p[1].get("owner") or "__none__") == spec["own"]]
    if spec.get("st"):
        ps = [p for p in ps if p[3][0] == spec["st"]]
    elif spec.get("any") == "1":
        ps = [p for p in ps if p[3][0]]
    if spec.get("open") == "1":
        ps = [p for p in ps if p[3][0] in MCC_OPEN]
    if spec.get("bl"):
        ps = [p for p in ps if p[3][1] == spec["bl"]]
    if spec.get("fu") == "over":
        ps = [p for p in ps if p[3][4] and p[3][4] < t and p[3][0] in MCC_OPEN]
    elif spec.get("fu") == "soon":
        ps = [p for p in ps if p[3][4] and t <= p[3][4] <= wk]
    if not spec.get("st") and not spec.get("any") and not spec.get("bl") and not spec.get("open") and not spec.get("fu"):
        ps = [p for p in ps if p[3][0]]
    ps.sort(key=lambda p: (p[3][4] or "9999", -(p[3][3] or 0)))
    items = [{"id": rid, "owner": _owner_name(meta, r.get("owner")), "grp": MCC_LABEL[gg], "st": v[0] or "—", "bl": v[1] or "—",
              "tpv": round(v[3]) if v[3] is not None else None, "fu": v[4] or "—", "cm": v[2] or "—", "tier": r.get("tier") or "—"} for rid, r, gg, v in ps]
    start = max(0, page) * PAGE
    return {"total": len(items), "page": page, "pages": (len(items) + PAGE - 1) // PAGE, "items": items[start:start + PAGE], "sorted": True,
            "note": "One row per account and MCC group; nearest follow-up first.",
            "columns": [["owner", "CSM"], ["tier", "Tier"], ["grp", "MCC group"], ["st", "Status"], ["bl", "Primary blocker"], ["tpv", "Potential monthly TPV", "sar"],
                        ["fu", "Next follow-up"], ["cm", "Comment"]]}


# ---------------------------------------------------------------- CSM: Card policy (the Cards object)
CARD_ON = {"enabled", "yes", "true", "on", "allowed", "active", "1"}
CARD_OFF = {"disabled", "no", "false", "off", "blocked", "not allowed", "0"}
CARD_SETTINGS = [("atm", "ATM withdrawals"), ("foreign", "Foreign transactions"), ("online", "Online transactions"), ("pos", "Point of sale transactions")]


def _card_state(v):
    s = str(v or "").strip().lower()
    if not s or s in ("not set", "none", "unknown"):
        return "Not set"
    if s in CARD_ON:
        return "Enabled"
    if s in CARD_OFF:
        return "Disabled"
    return str(v)


def _card_frozen(c):
    s = str(c.get("frozen") or "").strip().lower()
    return bool(s) and not s.startswith("not") and s not in CARD_OFF


def _card_active(c):
    return "active" in str(c.get("status") or "").lower() and not _card_frozen(c)


def _card_rows(raw, args, pk="cp"):
    """The cards that pass the Card policy filters, each with its account: [(card id, card, CSM record id or None, account dict)]."""
    recs = ((raw.get("tpv") or {}).get("records") or {})
    by_client = {}
    for rid, t in recs.items():
        if t.get("client_id"):
            by_client[str(t["client_id"])] = rid
    csm = raw.get("csm") or {}
    own, tier, st, typ, form, cli = (picked(args, f"{pk}{k}") for k in ("own", "tier", "st", "typ", "form", "cli"))
    out = []
    for cid, c in (raw.get("cards") or {}).items():
        cl = c.get("client")
        cl = str(int(cl)) if isinstance(cl, float) else (str(cl) if cl else None)
        rid = by_client.get(cl) if cl else None
        r = csm.get(rid) or {}
        acc = {"rid": rid, "client": cl, "name": (recs.get(rid) or {}).get("name") or (f"Client {cl}" if cl else "No client"),
               "owner": r.get("owner"), "tier": r.get("tier")}
        if not _match(acc["owner"], own) or not _match(acc["tier"], tier):
            continue
        if cli and (cl or "__none__") not in cli:
            continue
        if st and (c.get("status") or "No status") not in st:
            continue
        if typ and (c.get("type") or "No type") not in typ:
            continue
        if form and (c.get("form") or "No form factor") not in form:
            continue
        out.append((cid, c, rid, acc))
    return out


def _csm_cards_section(raw, args, today, cfg):
    meta = raw["meta"]
    allc = raw.get("cards") or {}
    if not allc:
        msg = meta.get("cards_error")
        return {"id": "cards", "title": "Card policy", "blocks": [{"type": "message", "tone": "warn" if msg else None,
                "text": f"The Cards object couldn’t be read: {msg}. Give the HubSpot app read access to the Cards object." if msg
                else "Cards are read on the next pull (Pull changes now)."}]}
    rows = _card_rows(raw, args)
    K = lambda **kw: D(cards="1", **kw)
    csm = raw.get("csm") or {}
    owners = sorted({r.get("owner") for r in csm.values()}, key=lambda o: _owner_name(meta, o))
    vals = lambda k, none: sorted({c.get(k) or none for c in allc.values()})
    recs = ((raw.get("tpv") or {}).get("records") or {})
    cname = {str(t["client_id"]): t.get("name") for t in recs.values() if t.get("client_id")}
    cids = sorted({(str(int(c["client"])) if isinstance(c.get("client"), float) else str(c["client"])) for c in allc.values() if c.get("client")},
                  key=lambda x: (len(x), x))
    filters = [{"key": "cpcli", "label": "Client ID", "options": [_opt("", "Every client ID")] + [_opt(x, f"{x} · {cname[x]}" if cname.get(x) else x) for x in cids],
                "value": picked(args, "cpcli"), "multi": True},
               {"key": "cpown", "label": "CSM", "options": [_opt("", "Every CSM")] + [_opt(o or "__none__", _owner_name(meta, o)) for o in owners], "value": picked(args, "cpown"), "multi": True},
               {"key": "cptier", "label": "Client tier", "options": [_opt("", "All tiers"), _opt("KA", "KA"), _opt("SMB", "SMB"), _opt("__none__", "No tier")], "value": picked(args, "cptier"), "multi": True},
               {"key": "cpst", "label": "Card status", "options": [_opt("", "Every status")] + [_opt(v, v) for v in vals("status", "No status")], "value": picked(args, "cpst"), "multi": True},
               {"key": "cptyp", "label": "Card type", "options": [_opt("", "Every card type")] + [_opt(v, v) for v in vals("type", "No type")], "value": picked(args, "cptyp"), "multi": True},
               {"key": "cpform", "label": "Form factor", "options": [_opt("", "Every form factor")] + [_opt(v, v) for v in vals("form", "No form factor")], "value": picked(args, "cpform"), "multi": True}]
    n = len(rows)
    act = sum(1 for _, c, _, _ in rows if _card_active(c))
    froz = sum(1 for _, c, _, _ in rows if _card_frozen(c))
    on = {k: sum(1 for _, c, _, _ in rows if _card_state(c.get(k)) == "Enabled") for k, _ in CARD_SETTINGS}
    ptx = sum(1 for _, c, _, _ in rows if c.get("ptx"))
    near = sum(1 for _, c, _, _ in rows if (c.get("used_pct") or 0) >= 80)
    pc = lambda x: f"{round(100 * x / n)}% of cards" if n else ""
    accounts = {a["rid"] or a["client"] for _, _, _, a in rows}
    tiles = [{"label": "Cards", "value": n, "tone": "hero", "drill": K(), "note": f"{len(accounts):,} accounts"},
             {"label": "Active", "value": act, "tone": "ok", "drill": K(f="active"), "note": pc(act)},
             {"label": "Frozen", "value": froz, "tone": "bad" if froz else None, "drill": K(f="frozen"), "note": pc(froz)},
             {"label": "ATM withdrawals on", "value": on["atm"], "drill": K(set="atm", val="Enabled"), "note": pc(on["atm"])},
             {"label": "Foreign transactions on", "value": on["foreign"], "drill": K(set="foreign", val="Enabled"), "note": pc(on["foreign"])},
             {"label": "Per-transaction limit set", "value": ptx, "drill": K(f="ptx"), "note": pc(ptx)},
             {"label": "Limit used 80%+", "value": near, "tone": "warn" if near else None, "drill": K(f="near"), "note": "close to the spending limit"}]
    # settings table
    srows = []
    for k, lab in CARD_SETTINGS:
        cnt = Counter(_card_state(c.get(k)) for _, c, _, _ in rows)
        srows.append({"label": lab, "en": cnt["Enabled"], "dis": cnt["Disabled"], "ns": cnt["Not set"],
                      "oth": sum(v for kk, v in cnt.items() if kk not in ("Enabled", "Disabled", "Not set")), "drill": K(set=k)})
    scols = [["label", "Setting"], ["en", "Enabled", "n", {"val": "Enabled"}], ["dis", "Disabled", "n", {"val": "Disabled"}],
             ["ns", "Not set", "n", {"val": "Not set"}], ["oth", "Other", "n", {"val": "__other__"}]]
    # by account
    per = defaultdict(list)
    for x in rows:
        per[x[3]["rid"] or ("c" + str(x[3]["client"]))].append(x)
    arows = []
    for key, xs in per.items():
        a = xs[0][3]
        cs = [c for _, c, _, _ in xs]
        used = [c["used_pct"] for c in cs if c.get("used_pct") is not None]
        arows.append({"label": a["name"], "csm": _owner_name(meta, a["owner"]) if a["owner"] else "—", "tier": a["tier"] or "—", "n": len(cs),
                      "act": sum(_card_active(c) for c in cs), "froz": sum(_card_frozen(c) for c in cs),
                      "atm": sum(_card_state(c.get("atm")) == "Enabled" for c in cs), "foreign": sum(_card_state(c.get("foreign")) == "Enabled" for c in cs),
                      "near": sum((c.get("used_pct") or 0) >= 80 for c in cs), "used": round(sum(used) / len(used), 1) if used else None,
                      "drill": K(acc=key)})
    arows.sort(key=lambda r: -r["n"])
    if arows:
        arows.append({"label": "Total", "_total": True, "csm": "", "tier": "", **{k: sum(r[k] for r in arows) for k in ("n", "act", "froz", "atm", "foreign", "near")}, "used": None})
    acols = [["label", "Account"], ["csm", "CSM"], ["tier", "Tier"], ["n", "Cards", "n", {}], ["act", "Active", "n", {"f": "active"}], ["froz", "Frozen", "n", {"f": "frozen"}],
             ["atm", "ATM on", "n", {"set": "atm", "val": "Enabled"}], ["foreign", "Foreign on", "n", {"set": "foreign", "val": "Enabled"}],
             ["near", "Limit used 80%+", "n", {"f": "near"}], ["used", "Average limit used", "pct"]]
    trows = [{"label": k, "value": v, "drill": K(typ=k)} for k, v in Counter(c.get("type") or "No type" for _, c, _, _ in rows).most_common()]
    prow = [{"label": k, "value": v, "drill": K(per=k)} for k, v in Counter(c.get("period") or "Not set" for _, c, _, _ in rows).most_common()]
    top = max(arows[:-1] if arows else [], key=lambda r: r["n"], default=None)
    group = {"type": "group", "id": "cardpol", "title": "Card policy", "filters": filters, "fold": "Show more",
             "summary": f"{n:,} cards on {len(accounts):,} accounts: {act:,} active, {froz:,} frozen; ATM on for {on['atm']:,}, foreign transactions on for {on['foreign']:,}.",
             "blocks": [{"type": "tiles", "tiles": tiles + ([{"label": "Most cards", "value": top["label"], "note": f"{top['n']:,} cards", "drill": top["drill"]}] if top else [])},
                        {"type": "table", "title": "Card settings", "rows": srows, "columns": scols, "no_total": True,
                         "help": "How many cards have each setting enabled, disabled or not set."},
                        {"type": "bars", "title": "Card type", "rows": trows}, {"type": "bars", "title": "Limit period", "rows": prow},
                        {"type": "table", "title": "By account", "rows": arows, "columns": acols,
                         "help": "Each account (CSM record, matched to the card by Client ID) with its cards’ policy."}]}
    return {"id": "cards", "title": "Card policy", "blocks": [group]}


def csm_cards_drill(raw, args, spec, page, cfg):
    """The cards behind a Card policy number, with every policy setting."""
    meta = raw["meta"]
    rows = _card_rows(raw, args)
    f = spec.get("f")
    if f == "active":
        rows = [x for x in rows if _card_active(x[1])]
    elif f == "frozen":
        rows = [x for x in rows if _card_frozen(x[1])]
    elif f == "ptx":
        rows = [x for x in rows if x[1].get("ptx")]
    elif f == "near":
        rows = [x for x in rows if (x[1].get("used_pct") or 0) >= 80]
    if spec.get("set"):
        k, v = spec["set"], spec.get("val")
        if v == "__other__":
            rows = [x for x in rows if _card_state(x[1].get(k)) not in ("Enabled", "Disabled", "Not set")]
        elif v:
            rows = [x for x in rows if _card_state(x[1].get(k)) == v]
    if spec.get("acc"):
        rows = [x for x in rows if (x[3]["rid"] or ("c" + str(x[3]["client"]))) == spec["acc"]]
    if spec.get("typ"):
        rows = [x for x in rows if (x[1].get("type") or "No type") == spec["typ"]]
    if spec.get("per"):
        rows = [x for x in rows if (x[1].get("period") or "Not set") == spec["per"]]
    portal = meta.get("portal") or str(cfg.get("portal_id") or "")
    obj = str(cfg.get("cards_object") or "2-75283519")
    sar = lambda v: f"{v:,.2f}" if isinstance(v, (int, float)) else "—"
    items = []
    for cid, c, rid, a in sorted(rows, key=lambda x: -(x[1].get("used_pct") or 0)):
        items.append({"id": cid, "name": f"•••• {c.get('last4') or '?'} · {c.get('holder') or c.get('label') or 'Card'}",
                      "url": f"https://app.hubspot.com/contacts/{portal}/record/{obj}/{cid}" if portal else None,
                      "acct": a["name"], "client": a["client"] or "—", "csm": _owner_name(meta, a["owner"]) if a["owner"] else "—",
                      "cname": c.get("name") or "—", "type": c.get("type") or "—", "form": c.get("form") or "—", "status": c.get("status") or "—",
                      "frozen": c.get("frozen") or "—", "limit": sar(c.get("limit")), "period": c.get("period") or "—",
                      "used": sar(c.get("used")), "used_pct": f"{c['used_pct']:g}%" if c.get("used_pct") is not None else "—",
                      "ptx": sar(c.get("ptx")) if c.get("ptx") else "Disabled", "atm": _card_state(c.get("atm")), "foreign": _card_state(c.get("foreign")),
                      "online": _card_state(c.get("online")), "pos": _card_state(c.get("pos")), "cats": c.get("cats") or "—", "wallet": c.get("wallet") or "—"})
    start = max(0, page) * PAGE
    return {"total": len(items), "page": page, "pages": (len(items) + PAGE - 1) // PAGE, "items": items[start:start + PAGE], "sorted": True,
            "named": True, "note": "One row per card, highest limit used first.",
            "columns": [["acct", "Account"], ["client", "Client ID"], ["csm", "CSM"], ["cname", "Card name"], ["type", "Card type"], ["form", "Form factor"],
                        ["status", "Status"], ["frozen", "Frozen"], ["limit", "Spending limit (SAR)"], ["period", "Limit period"], ["used", "Limit used (SAR)"],
                        ["used_pct", "Limit used %"], ["ptx", "Per-transaction limit"], ["atm", "ATM"], ["foreign", "Foreign"], ["online", "Online"],
                        ["pos", "Point of sale"], ["cats", "Allowed categories"], ["wallet", "Wallet"]]}


# ---------------------------------------------------------------- SDR: tasks assigned to SDRs
TASK_OPEN = {"NOT_STARTED", "IN_PROGRESS", "WAITING", None}
TASK_STATUS = {"NOT_STARTED": "Not started", "IN_PROGRESS": "In progress", "WAITING": "Waiting", "COMPLETED": "Completed", "DEFERRED": "Deferred"}
TASK_TYPE = {"CALL": "Call", "EMAIL": "Email", "TODO": "To-do", "LINKED_IN": "LinkedIn", "LINKEDIN": "LinkedIn"}


def _sdr_tasks(raw, args, today, cfg, prev=False, pk="tk"):
    """SDR tasks by the report's own filters: Task created (tkpre), SDR (tksdr), task type (tktyp), status (tkst)."""
    sdrs = _sdr_owner_ids(raw["meta"], cfg) | {r.get("owner") for r in (raw.get("sdr") or {}).values() if r.get("owner")}
    opts = [[k, l] for k, l in date_options("Created") if k != "any"]
    pre = args.get(pk + "pre") if args.get(pk + "pre") in {o[0] for o in opts} else "today"
    rng = period(args, pk + "pre", pre, today, cfg)
    if prev:
        rng = _prev_range(pre, rng, today) if rng and pre != "custom" else False
    who, typ, st, cs = picked(args, pk + "sdr"), picked(args, pk + "typ"), picked(args, pk + "st"), picked(args, pk + "src")
    want = set(who) if who else sdrs
    out = []
    for tid, v in (raw.get("sdr_tasks") or {}).items():
        if rng is False or v[4] not in want or not in_range(v[0], rng):
            continue
        if typ and TASK_TYPE.get(v[3], v[3] or "No type") not in typ:
            continue
        if st and TASK_STATUS.get(v[2], v[2] or "No status") not in st:
            continue
        if cs and _task_src(v) not in cs:
            continue
        out.append((tid, v))
    return out, pre, opts, sdrs


TASK_MATCH = {"CALL": {"c"}, "EMAIL": {"e"}}  # a call task counts only calls, an email task only emails; other tasks any activity


def _task_match(v):
    return TASK_MATCH.get(v[3]) or {"c", "e", "n", "w", "s", "m"}


def _task_src(v):
    """The task's creation source: a workflow or integration by name, or Created manually."""
    return v[9] if len(v) > 9 and v[9] else "Unknown (read on the next pull)"


def _task_acts(raw, cfg, rows):
    """Activity by each task's SDR on the task's contact, from the day the task was created:
    per task {type: count}, and per (SDR, contact) {type: count} counted once from that pair's earliest task."""
    A = _sdr_all_acts(raw, cfg)[0]
    first = {}
    for _, v in rows:
        if v[6] and v[4]:
            k = (v[4], v[6])
            first[k] = min(first.get(k, v[0]), v[0])
    by = defaultdict(list)
    for t, day, o, c in A:
        if (o, c) in first:
            by[(o, c)].append((t, day))
    per_task = {}
    for tid, v in rows:
        ok = _task_match(v)
        cnt = Counter(t for t, day in by.get((v[4], v[6]), []) if day >= v[0] and t in ok)
        per_task[tid] = cnt
    per_pair = {k: Counter(t for t, day in by.get(k, []) if day >= f) for k, f in first.items()}
    return per_task, per_pair


def _task_response(raw, rows):
    """Per task: ms from the task being created to the SDR's first activity on its lead after that (None: no activity yet)."""
    want = {(v[4], v[6]) for _, v in rows if v[4] and v[6] and len(v) > 8 and v[8]}
    times = defaultdict(list)
    for a in (raw.get("sdr_acts") or {}).values():
        if a[4]:
            for c in a[3]:
                if (a[1], c) in want:
                    times[(a[1], c)].append((a[4], a[0]))
    out = {}
    for tid, v in rows:
        if len(v) > 8 and v[8]:
            ok = _task_match(v)
            after = [t for t, ty in times.get((v[4], v[6]), []) if t >= v[8] and ty in ok]
            out[tid] = (min(after) - v[8]) if after else None
    return out


def _sdr_tasks_chart(raw, args, today, cfg, sdrs, pk="tk"):
    """Tasks assigned per day, one line per SDR (and the total), over the picked dates; a single day shows the 7 days up to it.
    Over 62 days it goes week by week (Sunday to Saturday)."""
    meta = raw["meta"]
    pre = args.get(pk + "pre") or "today"
    rng = period(args, pk + "pre", pre, today, cfg)
    end = min(rng[1], today + timedelta(days=1)) if rng else today + timedelta(days=1)
    start = rng[0] if rng else end - timedelta(days=30)
    if (end - start).days < 3:
        start = end - timedelta(days=7)
    who, typ, st, cs = picked(args, pk + "sdr"), picked(args, pk + "typ"), picked(args, pk + "st"), picked(args, pk + "src")
    want = set(who) if who else sdrs
    weekly = (end - start).days > 62
    key = (lambda d0: (d0 - timedelta(days=(d0.weekday() + 1) % 7))) if weekly else (lambda d0: d0)
    buckets = []
    d0 = start
    while d0 < end:
        k = key(d0)
        if not buckets or buckets[-1] != k:
            buckets.append(k)
        d0 += timedelta(days=1)
    per = defaultdict(Counter)
    s0, e0 = start.isoformat(), end.isoformat()
    for v in (raw.get("sdr_tasks") or {}).values():
        if v[4] not in want or not (s0 <= v[0] < e0):
            continue
        if typ and TASK_TYPE.get(v[3], v[3] or "No type") not in typ:
            continue
        if st and TASK_STATUS.get(v[2], v[2] or "No status") not in st:
            continue
        if cs and _task_src(v) not in cs:
            continue
        per[v[4]][key(date.fromisoformat(v[0]))] += 1
    top = sorted(per, key=lambda o: -sum(per[o].values()))
    series = [{"name": _owner_name(meta, o), "tone": f"p{i % 10 + 1}", "values": [per[o][b] for b in buckets], "drill": {"own": o}} for i, o in enumerate(top)]
    nxt = (lambda b: b + timedelta(days=7)) if weekly else (lambda b: b + timedelta(days=1))
    drills = [D(tk="1", pk=pk, d0=max(b, start).isoformat(), d1=min(nxt(b), end).isoformat()) for b in buckets]
    fmt_ = (lambda b: "w/c " + b.strftime("%d %b")) if weekly else (lambda b: b.strftime("%a %d %b") if len(buckets) <= 8 else b.strftime("%d %b"))
    if not series:
        return {"type": "message", "keep": True, "text": "No tasks assigned to SDRs on these dates."}
    tot = [sum(per[o][b] for o in per) for b in buckets]
    hi = max(range(len(buckets)), key=lambda i: tot[i])
    head = f"{sum(tot):,} tasks over {len(buckets)} {'weeks' if weekly else 'days'}; busiest {'week' if weekly else 'day'}: {fmt_(buckets[hi])} ({tot[hi]:,}). Most: {_owner_name(meta, top[0])} ({sum(per[top[0]].values()):,})."
    return {"type": "columns", "headline": head, "title": f"Tasks assigned, {'week' if weekly else 'day'} by {'week' if weekly else 'day'} by SDR", "labels": [fmt_(b) for b in buckets],
            "series": series, "drills": drills, "x_title": "Task created " + ("week" if weekly else "day"), "y_title": "(Count) tasks", "keep": True, "help": "Tasks created on each day, split by the SDR they’re assigned to, with the total on top (a single day shows the 7 days up to it). Click a column part to see its tasks."}


def _sdr_tasks_group(raw, args, today, cfg, pk="tk", part="main"):
    meta = raw["meta"]
    if raw.get("sdr_tasks_v") is None:
        return {"type": "group", "id": "sdrtasks", "title": "Tasks assigned to SDRs", "summary": "SDR tasks are read on the next pull (Pull changes now).", "blocks": []}
    rows, pre, opts, sdrs = _sdr_tasks(raw, args, today, cfg, pk=pk)
    prows = _sdr_tasks(raw, args, today, cfg, prev=True, pk=pk)[0]
    t0 = today.isoformat()
    T = lambda **kw: D(tk="1", pk=pk, **kw)
    leads = raw.get("sdr") or {}

    def st(xs):
        done = sum(1 for _, v in xs if v[2] == "COMPLETED")
        opn = sum(1 for _, v in xs if v[2] in TASK_OPEN)
        return {"n": len(xs), "done": done, "open": opn, "over": sum(1 for _, v in xs if v[2] in TASK_OPEN and v[1] and v[1] < t0),
                "dtoday": sum(1 for _, v in xs if v[2] in TASK_OPEN and v[1] == t0), "def": sum(1 for _, v in xs if v[2] == "DEFERRED"),
                "rate": round(100 * done / len(xs), 1) if xs else None,
                **{k: sum(1 for _, v in xs if v[3] == k) for k in ("CALL", "EMAIL", "TODO")}}
    acts, pairs = _task_acts(raw, cfg, rows)
    pacts = _task_acts(raw, cfg, prows)[0]
    TY = [t for t, _ in ACT_TYPES]

    resp, presp = _task_response(raw, rows), _task_response(raw, prows)

    def ast(xs, ta, rp=None):
        """Activity on the leads behind these tasks (each SDR + lead counted once), the activity ratio and the response time."""
        rp = resp if rp is None else rp
        ps_ = {(v[4], v[6]) for _, v in xs if v[6] and v[4]}
        withact = sum(1 for tid, _ in xs if ta.get(tid))
        rs = [rp[tid] for tid, _ in xs if rp.get(tid) is not None]
        tot = Counter()
        for k in ps_:
            tot.update(pairs.get(k) or {})
        o = {"a_" + t: tot.get(t, 0) for t in TY}
        o.update(leads=len(ps_), acts=sum(tot.values()), worked=sum(1 for k in ps_ if pairs.get(k)),
                 notw=sum(1 for k in ps_ if not pairs.get(k)), called=sum(1 for k in ps_ if (pairs.get(k) or {}).get("c")),
                 openact=sum(1 for tid, v in xs if v[2] in TASK_OPEN and ta.get(tid)),
                 opennone=sum(1 for tid, v in xs if v[2] in TASK_OPEN and not ta.get(tid)),
                 withact=withact, aratio=round(100 * withact / len(xs), 1) if xs else None,
                 resp=round(sum(rs) / len(rs) / 3_600_000, 1) if rs else None, resp_n=len(rs))
        return o
    s, ps = st(rows), st(prows)
    s.update(ast(rows, acts))
    ps.update({k: sum(1 for tid, v in prows if v[2] in TASK_OPEN and (pacts.get(tid) if k == "openact" else not pacts.get(tid)))
               for k in ("openact", "opennone")})
    pw = sum(1 for tid, _ in prows if pacts.get(tid))
    prs = [presp[tid] for tid, _ in prows if presp.get(tid) is not None]
    ps.update(aratio=round(100 * pw / len(prows), 1) if prows else None, resp=round(sum(prs) / len(prs) / 3_600_000, 1) if prs else None)
    pl = SQ_PREV.get(pre, "the previous period")
    vs = lambda k: _vs_note(s[k], ps[k], pl, pre != "custom")
    tiles = [{"label": "Tasks assigned", "value": s["n"], "tone": "hero", "drill": T(), "note": vs("n"), "help": "Tasks owned by an SDR, created in the picked period."},
             {"label": "Completed", "value": s["done"], "tone": "ok", "drill": T(f="done"), "note": vs("done")},
             {"label": "Still open", "value": s["open"], "drill": T(f="open"), "note": vs("open"), "help": "Not started, in progress or waiting."},
             {"label": "Overdue", "value": s["over"], "tone": "bad" if s["over"] else None, "drill": T(f="over"), "note": "open, due date passed"},
             {"label": "Due today", "value": s["dtoday"], "drill": T(f="dtoday"), "note": "open, due today"},
             {"label": "Completion rate", "value": s["rate"], "fmt": "pct", "note": f"vs {ps['rate']}% {pl}" if ps["rate"] is not None and pre != "custom" else ""},
             {"label": "Activity completion ratio", "value": s["aratio"], "fmt": "pct", "drill": T(f="act"),
              "note": f"{s['withact']:,} of {s['n']:,} tasks worked" + (f" · {ps['aratio']}% {pl}" if ps["aratio"] is not None and pre != "custom" else ""),
              "help": "Tasks where the SDR logged activity on the lead after the task was created ÷ tasks assigned (whether or not the task was marked complete)."},
             {"label": "Avg response after task", "value": f"{s['resp']} h" if s["resp"] is not None else "—", "drill": T(f="act"),
              "note": (f"{s['resp_n']:,} tasks" + (f" · {ps['resp']} h {pl}" if ps["resp"] is not None and pre != "custom" else "")) if s["resp"] is not None else "no activity after a task yet",
              "help": "From the moment the task was assigned (created) to the task’s SDR’s first call, one-to-one email, note, WhatsApp or SMS on the task’s lead after that, averaged over tasks that have one. Not from when the lead was assigned."},
             {"label": "Open, but lead worked", "value": s["openact"], "tone": "bad" if s["openact"] else None, "drill": T(f="openact"), "note": vs("openact"),
              "help": "Open tasks where the SDR has logged activity on the lead since the task was created: likely done but not marked complete."},
             {"label": "Open, no activity", "value": s["opennone"], "drill": T(f="opennone"), "note": vs("opennone"),
              "help": "Open tasks with no SDR activity on the lead since the task was created."},
             {"label": "Activity on task leads", "value": s["acts"], "drill": T(f="act"), "note": f"{s['worked']:,} of {s['leads']:,} leads worked",
              "help": "Calls, emails, notes, WhatsApp, SMS and demo meetings by the task’s SDR on the task’s lead, since the task was created."}]
    top = Counter(v[4] for _, v in rows).most_common(1)
    tops = Counter(_task_src(v) for _, v in rows).most_common(1)
    if tops:
        _tn = tops[0][0].split(": ", 1)[-1]
        tiles.insert(1, {"label": "Top creation source", "value": _tn if len(_tn) <= 26 else _tn[:24].rstrip() + "…", "drill": T(cs=tops[0][0]),
                         "note": f"{tops[0][1]:,} tasks · {tops[0][0].split(':')[0]}" + (f" · {tops[0][0].split(': ', 1)[-1]}" if len(_tn) > 26 else ""),
                         "help": "Where most of these tasks came from: the workflow or integration that created them, or Created manually."})
    if top:
        tiles.insert(1, {"label": "Most tasks", "value": _owner_name(meta, top[0][0]), "drill": T(own=top[0][0]), "note": f"{top[0][1]:,} tasks"})
    per = defaultdict(list)
    for x in rows:
        per[x[1][4]].append(x)
    srows = sorted(({"label": _owner_name(meta, o), **st(xs), **ast(xs, acts), "drill": T(own=o or "__none__")} for o, xs in per.items()), key=lambda r: -r["n"])
    if srows:
        srows.append({"label": "Total", "_total": True, **s, "drill": T()})
    cols = lambda first: [["label", first], ["n", "Assigned", "n", {}], ["done", "Completed", "n", {"f": "done"}], ["open", "Open", "n", {"f": "open"}],
                          ["over", "Overdue", "n", {"f": "over"}], ["def", "Deferred", "n", {"f": "def"}], ["rate", "Completion rate", "pct"],
                          ["CALL", "Call tasks", "n", {"typ": "CALL"}], ["EMAIL", "Email tasks", "n", {"typ": "EMAIL"}], ["TODO", "To-do tasks", "n", {"typ": "TODO"}]]
    acols = lambda first: [["label", first], ["leads", "Task leads", "n", {}]] + [["a_" + t, l, "n", {"act": t}] for t, l in ACT_TYPES] + \
        [["aratio", "Activity completion ratio", "pct"], ["resp", "Avg response after task (h)", "n"], ["acts", "Total activity", "n", {"f": "act"}], ["worked", "Leads worked", "n", {"f": "act"}], ["notw", "Leads not worked", "n", {"f": "noact"}],
         ["called", "Leads called", "n", {"act": "c"}], ["openact", "Open tasks, lead worked", "n", {"f": "openact"}], ["opennone", "Open tasks, no activity", "n", {"f": "opennone"}]]
    ahelp = {"Activity completion ratio": "Tasks with SDR activity on the lead after the task was created ÷ tasks assigned.",
             "Avg response after task (h)": "Hours from the task being assigned (created) to the task’s SDR’s first activity on its lead after that, averaged over tasks that have one. Not from when the lead was assigned.","Open tasks, lead worked": "Still open although the SDR worked the lead after the task was created: likely not marked complete.",
             "Leads not worked": "Leads with a task but no activity by the SDR since the task was created."}
    bycs = defaultdict(list)
    for x in rows:
        bycs[_task_src(x[1])].append(x)
    csrows = sorted(({"label": k, **st(xs), **ast(xs, acts), "drill": T(cs=k)} for k, xs in bycs.items()), key=lambda r: -r["n"])
    if csrows:
        csrows.append({"label": "Total", "_total": True, **s, "drill": T()})
    bysrc = defaultdict(list)
    for x in rows:
        bysrc[(leads.get(x[1][6] or "") or {}).get("source") or "No source / not an SDR lead"].append(x)
    lrows = sorted(({"label": k, **st(xs), **ast(xs, acts), "drill": T(src=k)} for k, xs in bysrc.items()), key=lambda r: -r["n"])
    if lrows:
        lrows.append({"label": "Total", "_total": True, **s, "drill": T()})
    filters = [date_filter(pk + "pre", "Task created", opts, pre, args),
               {"key": pk + "sdr", "label": "SDR", "options": [_opt("", "All SDRs")] + sorted((_opt(o, _owner_name(meta, o)) for o in sdrs if o), key=lambda x: x[1]),
                "value": picked(args, pk + "sdr"), "multi": True},
               {"key": pk + "typ", "label": "Task type", "options": [_opt("", "Every task type")] + [_opt(l, l) for l in ("Call", "Email", "To-do", "LinkedIn")],
                "value": picked(args, pk + "typ"), "multi": True},
               {"key": pk + "src", "label": "Creation source", "options": [_opt("", "Every creation source")] + [_opt(k, k) for k in sorted({_task_src(v) for v in (raw.get("sdr_tasks") or {}).values()})],
                "value": picked(args, pk + "src"), "multi": True},
               {"key": pk + "st", "label": "Status", "options": [_opt("", "Every status")] + [_opt(l, l) for l in TASK_STATUS.values()], "value": picked(args, pk + "st"), "multi": True}]
    tables = {
        "sdr": {"type": "table", "title": "By SDR", "rows": srows, "columns": cols("SDR") + [["aratio", "Activity completion ratio", "pct"], ["resp", "Avg response after task (h)", "n"]],
                "help_cols": {"Overdue": "Open, with a due date before today.", "Completion rate": "Completed ÷ assigned.", **ahelp}},
        "csrc": {"type": "table", "title": "By creation source", "rows": csrows, "columns": cols("Creation source") + [["aratio", "Activity completion ratio", "pct"], ["resp", "Avg response after task (h)", "n"]],
                 "help": "Where each task came from: Workflow (with its name), Integration (such as replit-call-coach), Created manually in HubSpot, or a follow-up or repeat task."},
        "lsrc": {"type": "table", "title": "By lead source", "rows": lrows, "columns": cols("Lead source") + [["aratio", "Activity completion ratio", "pct"], ["resp", "Avg response after task (h)", "n"]],
                 "help": "The lead source of the task’s contact (SDR leads only)."},
        "asdr": {"type": "table", "title": "Activity on task leads, by SDR", "rows": srows, "columns": acols("SDR"),
                 "help": "Only the leads that have a task in the period. Activity by the task’s SDR on that lead since the task was created (each SDR + lead once).", "help_cols": ahelp},
        "alsrc": {"type": "table", "title": "Activity on task leads, by lead source", "rows": lrows, "columns": acols("Lead source"),
                  "help": "Only the leads that have a task in the period, by the lead’s source.", "help_cols": ahelp}}
    # by SDR: tasks per type, the unattended ones (no matching activity after the task was created), activity and response time
    def prow(label, xs, extra):
        rs = [resp[tid] for tid, _ in xs if resp.get(tid) is not None]
        o = {"label": label, "n": len(xs), "nacts": sum(sum((acts.get(tid) or {}).values()) for tid, _ in xs),
             "resp": round(sum(rs) / len(rs) / 3_600_000, 1) if rs else None, "drill": T(**extra)}
        for k in ("CALL", "EMAIL", "TODO"):
            ks = [(tid, v) for tid, v in xs if v[3] == k]
            o["t_" + k], o["u_" + k] = len(ks), sum(1 for tid, _ in ks if not acts.get(tid))
        o["u_all"] = sum(1 for tid, _ in xs if not acts.get(tid))
        return o
    psd = defaultdict(list)
    for x in rows:
        psd[x[1][4]].append(x)
    tsrows = sorted((prow(_owner_name(meta, o), xs, {"own": o or "__none__"}) for o, xs in psd.items()), key=lambda r: -r["n"])
    if tsrows:
        tsrows.append({**prow("Total", rows, {}), "_total": True})
    tsrows_cols = [["label", "SDR"], ["n", "Total tasks assigned", "n", {}],
                   ["t_CALL", "Call tasks", "n", {"typ": "CALL"}], ["t_EMAIL", "Email tasks", "n", {"typ": "EMAIL"}], ["t_TODO", "To-do tasks", "n", {"typ": "TODO"}],
                   ["u_CALL", "Unattended calls", "n", {"typ": "CALL", "f": "noact"}], ["u_EMAIL", "Unattended emails", "n", {"typ": "EMAIL", "f": "noact"}],
                   ["u_TODO", "Unattended to-dos", "n", {"typ": "TODO", "f": "noact"}], ["u_all", "Total unattended", "n", {"f": "noact"}],
                   ["nacts", "Activity after task", "n", {"f": "act"}], ["resp", "Response time", "hours"]]
    tw = tsrows[-1] if tsrows else {}
    tshead = (f"{tw['n']:,} tasks; {tw['u_all']:,} unattended (no matching activity after the task was created): "
              f"{tw['u_CALL']:,} calls, {tw['u_EMAIL']:,} emails, {tw['u_TODO']:,} to-dos.") if tsrows else "No tasks match these filters."
    tstable = {"type": "table", "title": "Task type by SDR", "headline": tshead, "rows": tsrows, "columns": tsrows_cols, "no_total": True,
               "help": "One row per SDR. Unattended: a call task with no call after it was created, an email task with no email, a to-do with no activity.",
               "help_cols": {"Unattended calls": "Call tasks with no call by the SDR on the lead from the day the task was created.",
                             "Unattended emails": "Email tasks with no one-to-one email by the SDR on the lead from the day the task was created.",
                             "Unattended to-dos": "To-do tasks with no activity by the SDR on the lead from the day the task was created.",
                             "Total unattended": "Every task with no matching activity after it was created (other task types count any activity).",
                             "Activity after task": "Every matching activity by the task’s SDR on its lead from the day the task was created: calls for call tasks, one-to-one emails for email tasks, any activity for to-dos.",
                             "Response time": "From the task being created to the SDR’s first matching activity on its lead, averaged over tasks that have one."}}
    tl_ = {t["label"]: t for t in tiles}
    pick_t = lambda *names: [tl_[n] for n in names if n in tl_]
    def top_of(rs, label, unit="tasks"):
        r = [x for x in rs if not x.get("_total")]
        return [{"label": label, "value": r[0]["label"], "drill": r[0]["drill"], "note": f"{r[0]['n']:,} {unit}"}] if r else []
    lead_top = sorted([x for x in lrows if not x.get("_total")], key=lambda x: -x["n"])
    parts = {
        "main": ("Tasks assigned to SDRs", tiles, [_sdr_tasks_chart(raw, args, today, cfg, sdrs, pk)], "Show table"),
        "sdr": ("Tasks by SDR", pick_t("Tasks assigned", "Most tasks", "Completion rate", "Activity completion ratio", "Avg response after task"), [tables["sdr"]], "Show table"),
        "csrc": ("Tasks by creation source", pick_t("Tasks assigned", "Top creation source", "Completion rate", "Activity completion ratio", "Avg response after task"), [tables["csrc"]], "Show table"),
        "lsrc": ("Tasks by lead source", pick_t("Tasks assigned") + top_of(lead_top, "Top lead source") + pick_t("Completion rate", "Activity completion ratio", "Avg response after task"), [tables["lsrc"]], "Show table"),
        "asdr": ("Activity on task leads, by SDR", pick_t("Activity on task leads", "Activity completion ratio", "Open, but lead worked", "Open, no activity", "Avg response after task"), [tables["asdr"]], "Show table"),
        "alsrc": ("Activity on task leads, by lead source", pick_t("Activity on task leads", "Activity completion ratio", "Open, but lead worked", "Open, no activity", "Avg response after task"), [tables["alsrc"]], "Show table"),
    }
    title, ptiles, pblocks, fold = parts[part]
    g = {"type": "group", "id": "sdrtasks" if part == "main" else f"sdrtasks-{part}", "title": title, "filters": filters,
         "summary": f"{s['n']:,} tasks assigned to SDRs {_label(pre, '')}: {s['done']:,} completed, {s['open']:,} open, {s['over']:,} overdue.",
         "blocks": [{"type": "tiles", "tiles": ptiles}] + pblocks + [tstable]}
    if fold:
        g["fold"] = fold
    return g


def sdr_tasks_drill(raw, args, spec, page, cfg):
    tz = ZoneInfo(cfg["timezone"])
    today = datetime.now(tz).date()
    t0 = today.isoformat()
    meta = raw["meta"]
    pk = spec.get("pk") or "tk"
    rows = _sdr_tasks(raw, args, today, cfg, pk=pk)[0]
    if spec.get("d0"):  # a column of the chart: its own days (the chart can reach before a single picked day)
        a2 = dict(args)
        a2.update({pk + "pre": "custom", pk + "pre_from": spec["d0"], pk + "pre_to": (date.fromisoformat(spec["d1"]) - timedelta(days=1)).isoformat()})
        rows = _sdr_tasks(raw, a2, today, cfg, pk=pk)[0]
    leads = raw.get("sdr") or {}
    f = spec.get("f")
    keep = {"done": lambda v: v[2] == "COMPLETED", "open": lambda v: v[2] in TASK_OPEN, "def": lambda v: v[2] == "DEFERRED",
            "over": lambda v: v[2] in TASK_OPEN and bool(v[1]) and v[1] < t0, "dtoday": lambda v: v[2] in TASK_OPEN and v[1] == t0}.get(f)
    if f in ("act", "noact", "openact", "opennone") or spec.get("act"):
        ta = _task_acts(raw, cfg, rows)[0]
        if f == "act":
            rows = [x for x in rows if ta.get(x[0])]
        elif f == "noact":
            rows = [x for x in rows if not ta.get(x[0])]
        elif f == "openact":
            rows = [x for x in rows if x[1][2] in TASK_OPEN and ta.get(x[0])]
        elif f == "opennone":
            rows = [x for x in rows if x[1][2] in TASK_OPEN and not ta.get(x[0])]
        if spec.get("act"):
            rows = [x for x in rows if (ta.get(x[0]) or {}).get(spec["act"])]
    else:
        ta = None
    if keep:
        rows = [x for x in rows if keep(x[1])]
    if spec.get("own"):
        rows = [x for x in rows if (x[1][4] or "__none__") == spec["own"]]
    if spec.get("cs"):
        rows = [x for x in rows if _task_src(x[1]) == spec["cs"]]
    if spec.get("typ"):
        rows = [x for x in rows if x[1][3] == spec["typ"]]
    if spec.get("src"):
        rows = [x for x in rows if ((leads.get(x[1][6] or "") or {}).get("source") or "No source / not an SDR lead") == spec["src"]]
    rows.sort(key=lambda x: (x[1][1] or "9999", x[0]))
    ta = ta if ta is not None else _task_acts(raw, cfg, rows)[0]
    tl = dict(ACT_TYPES)
    rp = _task_response(raw, rows)
    items = [{"csrc": _task_src(v), "resp": f"{rp[tid] / 3_600_000:.1f} h" if rp.get(tid) is not None else "—","acts": ", ".join(f"{n} {tl[t].lower()}" for t, n in sorted((ta.get(tid) or {}).items())) or "None","id": v[6] or tid, "task": tid, "created": v[0], "due": v[1] or "—", "status": TASK_STATUS.get(v[2], v[2] or "—"), "type": TASK_TYPE.get(v[3], v[3] or "—"),
              "priority": (v[7] or "—").capitalize(), "owner": _owner_name(meta, v[4]), "completed": v[5] or "—",
              "source": (leads.get(v[6] or "") or {}).get("source") or "—", "_contact": bool(v[6]),
              "kind": "contact" if v[6] else "task"} for tid, v in rows]
    start = max(0, page) * PAGE
    return {"total": len(items), "page": page, "pages": (len(items) + PAGE - 1) // PAGE, "items": items[start:start + PAGE], "sorted": True,
            "note": "One row per task, nearest due date first; the name is the task’s contact.",
            "columns": [["created", "Created"], ["due", "Due"], ["status", "Status"], ["type", "Type"], ["priority", "Priority"], ["owner", "SDR"],
                        ["completed", "Completed"], ["acts", "SDR activity since task"], ["resp", "Response after task"], ["csrc", "Created by"], ["source", "Lead source"]]}


# ---------------------------------------------------------------- AI calling (SAWT leads)
def _sawt_ctx(raw):
    """Per SAWT lead: SDR follow-up after the SAWT call, demo meeting booked, deal."""
    leads = raw.get("sawt") or {}
    ids = set(leads)
    follow = defaultdict(list)
    for a in (raw.get("sdr_acts") or {}).values():
        if a[4]:
            for c in a[3]:
                if c in ids:
                    follow[c].append(a[4])
    demo = defaultdict(list)
    for m in (raw.get("meetings") or {}).values():
        for c in m[3] or []:
            if c in ids:
                demo[c].append(m[0])
    deal = defaultdict(list)
    for did, cs in (raw.get("deal_contacts") or {}).items():
        for c in cs or []:
            if c in ids:
                deal[c].append(did)
    out = {}
    for cid, v in leads.items():
        t0 = v.get("first_ms") or v.get("last_ms")
        out[cid] = {"follow": bool(t0 and any(x >= t0 for x in follow.get(cid, []))),
                    "demo": any(d >= (v.get("created") or "") for d in demo.get(cid, [])), "deal": bool(deal.get(cid))}
    return out


def _sawt_called(v):
    return bool(v.get("call") or v.get("first_ms") or v.get("outcome") or v.get("tries"))


AI_OUTCOME_NONE = "No outcome yet"


def _sawt_rows(raw, args, today, cfg, pk, prev=False):
    opts = [o for o in date_options("Created") if o[0] != "any"] + [_opt("any", "Created: all time")]
    pre = args.get(f"{pk}pre") if args.get(f"{pk}pre") in {o[0] for o in opts} else "this_month"
    rng = period(args, f"{pk}pre", pre, today, cfg)
    if prev:
        rng = _prev_range(pre, rng, today) if rng and pre not in ("custom", "any") else False
    own, oc, cs = picked(args, f"{pk}own"), picked(args, f"{pk}oc"), picked(args, f"{pk}cs")
    out = []
    for cid, v in (raw.get("sawt") or {}).items():
        if rng is False or not in_range(v.get("created"), rng):
            continue
        if own and (v.get("owner") or "__none__") not in own:
            continue
        if oc and (v.get("outcome") or AI_OUTCOME_NONE) not in oc:
            continue
        if cs and _sawt_callstate(v) not in cs:
            continue
        out.append((cid, v))
    return out, pre, opts


def _sawt_callstate(v):
    if not _sawt_called(v):
        return "Not called"
    return "Answered" if v.get("call") == "COMPLETED" else "No answer" if v.get("call") == "NO_ANSWER" else "Called"


def _sawt_stats(xs, ctx):
    n = len(xs)
    called = [x for x in xs if _sawt_called(x[1])]
    return {"n": n, "called": len(called), "ans": sum(1 for _, v in xs if v.get("call") == "COMPLETED"),
            "noans": sum(1 for _, v in xs if v.get("call") == "NO_ANSWER"), "notcalled": n - len(called),
            "cb": sum(1 for _, v in xs if (v.get("outcome") or "").lower().startswith("callback")),
            "ni": sum(1 for _, v in xs if (v.get("outcome") or "").lower().startswith("not interested")),
            "follow": sum(1 for c, _ in xs if ctx[c]["follow"]), "demo": sum(1 for c, _ in xs if ctx[c]["demo"]),
            "deal": sum(1 for c, _ in xs if ctx[c]["deal"]), "kyb": sum(1 for _, v in xs if v.get("kyb")),
            "pcalled": _pct(len(called), n), "pans": _pct(sum(1 for _, v in xs if v.get("call") == "COMPLETED"), len(called))}


def _sawt_filters(raw, args, pk, pre, opts, meta):
    leads = raw.get("sawt") or {}
    own = Counter(v.get("owner") or "__none__" for v in leads.values())
    oc = Counter(v.get("outcome") or AI_OUTCOME_NONE for v in leads.values())
    return [date_filter(f"{pk}pre", "Created", opts, pre, args),
            {"key": f"{pk}own", "label": "Owner", "multi": True, "value": picked(args, f"{pk}own"),
             "options": [_opt("", "All owners")] + [_opt(k, "No owner" if k == "__none__" else _owner_name(meta, k)) for k, _ in own.most_common()]},
            {"key": f"{pk}oc", "label": "Call outcome", "multi": True, "value": picked(args, f"{pk}oc"),
             "options": [_opt("", "Every call outcome")] + [_opt(k, k) for k, _ in oc.most_common()]},
            {"key": f"{pk}cs", "label": "Call status", "multi": True, "value": picked(args, f"{pk}cs"),
             "options": [_opt("", "Every call status")] + [_opt(k, k) for k in ("Answered", "No answer", "Called", "Not called")]}]


def compute_ai(raw, args, today, cfg):
    meta = raw["meta"]
    if not raw.get("sawt"):
        msg = "SAWT leads are read at the next pull (Pull changes now)." if "sawt" not in raw else "No contacts with Lead source SAWT - AI."
        return {"filters": [], "summary": [("t", msg)], "sections": [{"id": "overview", "title": "AI calling", "blocks": [{"type": "message", "text": msg}]}]}
    ctx = _sawt_ctx(raw)
    groups = []
    for pk, title, part in (("ai", "SAWT AI calling", "main"), ("ao", "By call outcome", "outcome"), ("aw", "By owner", "owner"), ("at", "By call attempts", "tries")):
        rows, pre, opts = _sawt_rows(raw, args, today, cfg, pk)
        prows = _sawt_rows(raw, args, today, cfg, pk, prev=True)[0]
        s, ps = _sawt_stats(rows, ctx), _sawt_stats(prows, ctx)
        pl = SQ_PREV.get(pre, "the previous period")
        vs = lambda k: _vs_note(s[k], ps[k], pl, pre not in ("custom", "any"))
        A = lambda **kw: D(ai="1", pk=pk, **kw)
        tiles = [{"label": "SAWT leads", "value": s["n"], "tone": "hero", "drill": A(), "note": vs("n"), "help": "Contacts whose Lead source is SAWT - AI, created in the picked dates."},
                 {"label": "Called by SAWT", "value": s["called"], "drill": A(f="called"), "note": f"{s['pcalled'] or 0}% of leads"},
                 {"label": "Answered", "value": s["ans"], "tone": "ok", "drill": A(f="ans"), "note": f"{s['pans'] or 0}% of called", "help": "Last call status Completed."},
                 {"label": "No answer", "value": s["noans"], "drill": A(f="noans"), "note": vs("noans")},
                 {"label": "Not called yet", "value": s["notcalled"], "tone": "bad" if s["notcalled"] else None, "drill": A(f="notcalled")},
                 {"label": "Callback requested", "value": s["cb"], "drill": A(f="cb"), "note": vs("cb"), "help": "SAWT last call outcome Callback requested."},
                 {"label": "Not interested", "value": s["ni"], "drill": A(f="ni")},
                 {"label": "SDR follow-up after the call", "value": s["follow"], "drill": A(f="follow"), "note": f"of {s['called']:,} called",
                  "help": "Leads with a call, email, note, WhatsApp or SMS by the SDR team after SAWT first called them."},
                 {"label": "Demo booked", "value": s["demo"], "tone": "ok", "drill": A(f="demo"), "note": f"{_pct(s['demo'], s['n']) or 0}% of leads",
                  "help": "Leads with a meeting booked on or after the day they were created."},
                 {"label": "Deal", "value": s["deal"], "drill": A(f="deal")},
                 {"label": "KYB approved", "value": s["kyb"], "drill": A(f="kyb")}]
        g = {"type": "group", "id": f"ai-{part}", "title": title, "filters": _sawt_filters(raw, args, pk, pre, opts, meta),
             "summary": f"{s['n']:,} SAWT leads {_label(pre, 'created') if pre != 'any' else 'in all'}; {s['called']:,} called, {s['ans']:,} answered, {s['cb']:,} asked for a callback, {s['demo']:,} booked a demo."}
        cols = [["n", "Leads", "n", {}], ["called", "Called", "n", {"f": "called"}], ["ans", "Answered", "n", {"f": "ans"}], ["noans", "No answer", "n", {"f": "noans"}],
                ["notcalled", "Not called", "n", {"f": "notcalled"}], ["cb", "Callback requested", "n", {"f": "cb"}], ["ni", "Not interested", "n", {"f": "ni"}],
                ["follow", "SDR follow-up", "n", {"f": "follow"}], ["demo", "Demo booked", "n", {"f": "demo"}], ["deal", "Deal", "n", {"f": "deal"}], ["kyb", "KYB approved", "n", {"f": "kyb"}]]
        if part == "main":
            g["blocks"] = [{"type": "tiles", "tiles": tiles}, _sawt_chart(rows, pre, today, args, cfg, pk)]
        else:
            if part == "outcome":
                key, first = (lambda v: v.get("outcome") or AI_OUTCOME_NONE), "SAWT last call outcome"
                mk = lambda k: A(oc=k)
            elif part == "owner":
                key, first = (lambda v: v.get("owner") or "__none__"), "Owner"
                mk = lambda k: A(own=k)
            else:
                key, first = (lambda v: "0" if not v.get("tries") else "1" if v["tries"] == 1 else "2" if v["tries"] == 2 else "3+"), "Call attempts"
                mk = lambda k: A(tries=k)
            by = defaultdict(list)
            for x in rows:
                by[key(x[1])].append(x)
            trs = [{"label": (_owner_name(meta, k) if k != "__none__" else "No owner") if part == "owner" else (f"{k} attempts" if part == "tries" else k),
                    **_sawt_stats(xs, ctx), "drill": mk(k)} for k, xs in (sorted(by.items()) if part == "tries" else sorted(by.items(), key=lambda kv: -len(kv[1])))]
            if trs:
                trs.append({"label": "Total", "_total": True, **s, "drill": A()})
            sel = {"outcome": ["SAWT leads", "Answered", "Callback requested", "SDR follow-up after the call", "Demo booked", "Deal"],
                   "owner": ["SAWT leads", "Called by SAWT", "Not called yet", "SDR follow-up after the call", "Demo booked"],
                   "tries": ["SAWT leads", "Called by SAWT", "Answered", "No answer"]}[part]
            tl = {t["label"]: t for t in tiles}
            g["fold"] = "Show table"
            g["blocks"] = [{"type": "tiles", "tiles": [tl[x] for x in sel]},
                           {"type": "table", "title": title, "rows": trs, "columns": [["label", first]] + cols}]
        groups.append(g)
    main = groups[0]
    return {"filters": [], "summary": [("t", main["summary"])], "sections": [{"id": "overview", "title": "AI calling", "blocks": groups}],
            "notes": ["Leads: contacts whose Lead source is SAWT - AI. Called: SAWT logged a call (last call status, call attempts or a call outcome).",
                      "Answered / No answer: Last Call status. Callback requested / Not interested: SAWT last call outcome.",
                      "SDR follow-up: any SDR-team activity after SAWT first called the lead. Demo booked: a meeting on the lead booked on or after the day it was created."]}


def _sawt_chart(rows, pre, today, args, cfg, pk):
    days = sorted({v.get("created") for _, v in rows if v.get("created")})
    if not days:
        return {"type": "message", "keep": True, "text": "No SAWT leads on these dates."}
    a, b = date.fromisoformat(days[0]), date.fromisoformat(days[-1])
    weekly = (b - a).days > 62
    key = (lambda d0: d0 - timedelta(days=(d0.weekday() + 1) % 7)) if weekly else (lambda d0: d0)
    buckets = []
    d0 = a
    while d0 <= b:
        if not buckets or buckets[-1] != key(d0):
            buckets.append(key(d0))
        d0 += timedelta(days=1)
    c = defaultdict(Counter)
    for _, v in rows:
        if v.get("created"):
            c[_sawt_callstate(v)][key(date.fromisoformat(v["created"]))] += 1
    series = [{"name": n, "tone": t, "values": [c[n][x] for x in buckets], "drill": {"cs": n}} for n, t in
              (("Answered", "p2"), ("No answer", "p3"), ("Called", "p5"), ("Not called", "p7")) if c[n]]
    nxt = (lambda x: x + timedelta(days=7)) if weekly else (lambda x: x + timedelta(days=1))
    fmt_ = (lambda x: "w/c " + x.strftime("%d %b")) if weekly else (lambda x: x.strftime("%a %d %b") if len(buckets) <= 8 else x.strftime("%d %b"))
    return {"type": "columns", "keep": True, "title": f"SAWT leads, {'week' if weekly else 'day'} by {'week' if weekly else 'day'}", "labels": [fmt_(x) for x in buckets],
            "series": series, "drills": [D(ai="1", pk=pk, d0=x.isoformat(), d1=nxt(x).isoformat()) for x in buckets],
            "x_title": "Lead created " + ("week" if weekly else "day"), "y_title": "(Count) leads",
            "headline": f"{len(rows):,} SAWT leads; split by the SAWT call status.",
            "help": "SAWT leads created on each day, split by their last call status. Click a column part to see its leads."}


def ai_drill(raw, args, spec, page, cfg):
    tz = ZoneInfo(cfg["timezone"])
    today = datetime.now(tz).date()
    pk = spec.get("pk") or "ai"
    rows = _sawt_rows(raw, args, today, cfg, pk)[0]
    if spec.get("d0"):
        a2 = {**args, f"{pk}pre": "custom", f"{pk}pre_from": spec["d0"], f"{pk}pre_to": (date.fromisoformat(spec["d1"]) - timedelta(days=1)).isoformat()}
        rows = _sawt_rows(raw, a2, today, cfg, pk)[0]
    ctx = _sawt_ctx(raw)
    f = spec.get("f")
    keep = {"called": lambda c, v: _sawt_called(v), "ans": lambda c, v: v.get("call") == "COMPLETED", "noans": lambda c, v: v.get("call") == "NO_ANSWER",
            "notcalled": lambda c, v: not _sawt_called(v), "cb": lambda c, v: (v.get("outcome") or "").lower().startswith("callback"),
            "ni": lambda c, v: (v.get("outcome") or "").lower().startswith("not interested"), "follow": lambda c, v: ctx[c]["follow"],
            "demo": lambda c, v: ctx[c]["demo"], "deal": lambda c, v: ctx[c]["deal"], "kyb": lambda c, v: bool(v.get("kyb"))}.get(f)
    if keep:
        rows = [x for x in rows if keep(*x)]
    if spec.get("oc"):
        rows = [x for x in rows if (x[1].get("outcome") or AI_OUTCOME_NONE) == spec["oc"]]
    if spec.get("own"):
        rows = [x for x in rows if (x[1].get("owner") or "__none__") == spec["own"]]
    if spec.get("cs"):
        rows = [x for x in rows if _sawt_callstate(x[1]) == spec["cs"]]
    if spec.get("tries"):
        t = spec["tries"]
        rows = [x for x in rows if ("0" if not x[1].get("tries") else "1" if x[1]["tries"] == 1 else "2" if x[1]["tries"] == 2 else "3+") == t]
    rows.sort(key=lambda x: (x[1].get("created") or "", x[0]), reverse=True)
    meta = raw["meta"]
    ms = lambda m: datetime.fromtimestamp(m / 1000, tz).strftime("%Y-%m-%d %H:%M") if m else "—"
    items = [{"id": c, "created": v.get("created") or "—", "owner": _owner_name(meta, v.get("owner")), "call": _sawt_callstate(v),
              "outcome": v.get("outcome") or "—", "tries": v.get("tries") or 0, "first": ms(v.get("first_ms")), "last": ms(v.get("last_ms")),
              "follow": "Yes" if ctx[c]["follow"] else "No", "demo": "Yes" if ctx[c]["demo"] else "No", "deal": "Yes" if ctx[c]["deal"] else "No",
              "kyb": v.get("kyb") or "—", "status": v.get("status") or "—"} for c, v in rows]
    start = max(0, page) * PAGE
    return {"total": len(items), "page": page, "pages": (len(items) + PAGE - 1) // PAGE, "items": items[start:start + PAGE], "sorted": True,
            "columns": [["created", "Created"], ["owner", "Owner"], ["call", "Call status"], ["outcome", "SAWT outcome"], ["tries", "Attempts"],
                        ["first", "First called"], ["last", "Last called"], ["follow", "SDR follow-up"], ["demo", "Demo booked"], ["deal", "Deal"],
                        ["kyb", "KYB approved"], ["status", "Lead status"]]}


# ---------------------------------------------------------------- BDM: Demo QA
QA_AREAS = [("opening_and_agenda", "Opening and agenda"), ("discovery", "Discovery"), ("talk_ratio", "Talk ratio"), ("fit_to_the_customer", "Fit to the customer"),
            ("product_demo", "Product demo"), ("pricing", "Pricing"), ("question_handling", "Question handling"), ("next_step", "Next step")]
QA_MARKS = [("ok", "✅ Done", "ok"), ("part", "⚠️ Partly", "warn"), ("miss", "❌ Missed", "bad")]


# Meeting QA for each team: its own filter keys per report, its meetings for coverage, and its words
QA_TEAMS = {"bdm": {"pks": ("qa", "qp", "ql", "qc"), "mtg": "bd_mtg", "id": "qa", "title": "Demo QA", "what": "BD demos", "team_word": "BD", "unit": "demos"},
            "csm": {"pks": ("ma", "mp", "ml", "mc"), "mtg": "csm_mtg", "id": "mqa", "title": "Meeting QA", "what": "CSM meetings", "team_word": "CSM", "unit": "meetings"}}
QA_PK_TEAM = {pk: t for t, c in QA_TEAMS.items() for pk in c["pks"]}


def _qa_team_of(v, cfg):
    tid = v.get("team")
    if not tid:
        return "bdm"  # read before the team was kept: the bot scored BD demos only
    return next((k for k in ("bdm", "csm") if str(cfg["teams"].get(k) or "") == tid), None)


def _qa_mark(text):
    t = (text or "").lstrip()
    return "ok" if t.startswith("✅") else "miss" if t.startswith("❌") else "part" if t.startswith("⚠") else None


def _qa_rows(raw, args, today, cfg, pk, prev=False):
    opts = date_options("Demo" if QA_PK_TEAM.get(pk, "bdm") == "bdm" else "Meeting")
    pre = args.get(f"{pk}pre") if args.get(f"{pk}pre") in {o[0] for o in opts} else "this_month"
    rng = period(args, f"{pk}pre", pre, today, cfg)
    if prev:
        rng = _prev_range(pre, rng, today) if rng and pre not in ("custom", "any") else False
    pr, fl = picked(args, f"{pk}pr"), picked(args, f"{pk}fl")
    team = QA_PK_TEAM.get(pk, "bdm")
    out = [(mid, v) for mid, v in (raw.get("demo_qa") or {}).items()
           if v.get("score") is not None and _qa_team_of(v, cfg) == team and rng is not False and in_range(v.get("day"), rng)
           and (not pr or (v.get("presenter") or "Unknown") in pr) and (not fl or ("Yes" if v.get("flag") else "No") in fl)]
    return out, pre, opts, rng


def _qa_filters(raw, args, pk, pre, opts, cfg=None):
    team = QA_PK_TEAM.get(pk, "bdm")
    qa = {k: v for k, v in (raw.get("demo_qa") or {}).items() if cfg is None or _qa_team_of(v, cfg) == team}
    pc = Counter(v.get("presenter") or "Unknown" for v in qa.values())
    return [date_filter(f"{pk}pre", "Demo date" if team == "bdm" else "Meeting date", opts, pre, args),
            {"key": f"{pk}pr", "label": "Presenter", "multi": True, "value": picked(args, f"{pk}pr"), "options": [_opt("", "All presenters")] + [_opt(k, k) for k, _ in pc.most_common()]},
            {"key": f"{pk}fl", "label": "Compliance flag", "multi": True, "value": picked(args, f"{pk}fl"), "options": [_opt("", "Compliance flag: any"), _opt("Yes", "For Compliance to check"), _opt("No", "No flag")]}]


def _qa_stats(xs):
    sc = [v["score"] for _, v in xs]
    return {"n": len(xs), "avg": round(sum(sc) / len(sc), 1) if sc else None, "flag": sum(1 for _, v in xs if v.get("flag")),
            "dated": sum(1 for _, v in xs if _qa_mark(v["areas"].get("next_step")) == "ok"),
            "nofu": sum(1 for _, v in xs if _qa_mark(v["areas"].get("next_step")) == "miss")}


def _demo_qa_section(raw, args, today, cfg, team="bdm"):
    meta = raw["meta"]
    T_ = QA_TEAMS[team]
    if "demo_qa" not in raw or T_["mtg"] not in raw:
        return {"id": T_["id"], "title": T_["title"], "blocks": [{"type": "message", "text": f"{T_['title']} is read at the next pull (Pull changes now)."}]}, [("t", f"{T_['title']} is read at the next pull.")]
    groups, summary = [], None
    U = T_["unit"]
    for pk, title, part in zip(T_["pks"], (T_["title"], "Results by presenter", f"{U.capitalize()} to look at first", f"{U[:-1].capitalize()} coverage"), ("main", "presenter", "look", "cover")):
        rows, pre, opts, rng = _qa_rows(raw, args, today, cfg, pk)
        prows = _qa_rows(raw, args, today, cfg, pk, prev=True)[0]
        s, ps = _qa_stats(rows), _qa_stats(prows)
        pl = SQ_PREV.get(pre, "the previous period")
        Q = lambda **kw: D(qa="1", pk=pk, **kw)
        mt = [v for v in (raw.get(T_["mtg"]) or {}).values() if in_range(v[0], rng) and v[0] <= today.isoformat() and v[3] != "CANCELED"] if rng is not False else []
        no_tr = sum(1 for v in mt if not v[2])
        top = sorted(((p, [v["score"] for _, v in rows if (v.get("presenter") or "Unknown") == p]) for p in {(v.get("presenter") or "Unknown") for _, v in rows}),
                     key=lambda kv: (-(sum(kv[1]) / len(kv[1])) if len(kv[1]) >= 5 else 99, -len(kv[1])))
        tiles = [{"label": f"{U.capitalize()} scored", "value": s["n"], "tone": "hero", "drill": Q(), "note": f"of {len(mt):,} {T_['team_word']} meetings; {no_tr:,} have no transcript",
                  "help": f"{T_['what']} the QA bot scored from their transcripts, by meeting date." + ("" if team == "bdm" or s["n"] else " None scored yet: the bot scores CSM meetings once it’s switched on for them.")},
                 {"label": "Average score", "value": s["avg"], "note": "out of 10" + (f" · {ps['avg']} {pl}" if ps["avg"] is not None and pre not in ("custom", "any") else "")},
                 {"label": "Dated next meeting", "value": s["dated"], "tone": "bad" if s["n"] and s["dated"] < s["n"] / 2 else "ok", "drill": Q(nx="ok"),
                  "note": f"{_pct(s['dated'], s['n']) or 0}% of {U}", "help": "Next step marked ✅: the meeting ended with a dated follow-up."},
                 {"label": "No agreed follow-up", "value": s["nofu"], "tone": "bad" if s["nofu"] else None, "drill": Q(nx="miss"), "note": f"{_pct(s['nofu'], s['n']) or 0}% of {U}",
                  "help": "Next step marked ❌: the client left with no agreed follow-up."},
                 {"label": "For Compliance to check", "value": s["flag"], "tone": "bad" if s["flag"] else None, "drill": Q(fl="Yes"), "note": f"{_pct(s['flag'], s['n']) or 0}% of {U}"}]
        if top and len(top[0][1]) >= 5:
            tiles.insert(2, {"label": "Top presenter", "value": top[0][0], "drill": Q(pr=top[0][0]),
                             "note": f"{round(sum(top[0][1]) / len(top[0][1]), 1)} avg · {len(top[0][1])} {U}", "help": f"Highest average score among presenters with at least 5 {U}."})
        g = {"type": "group", "id": f"{T_['id']}-{part}", "title": title, "filters": _qa_filters(raw, args, pk, pre, opts, cfg),
             "summary": f"{s['n']:,} {T_['what']} scored {_label(pre, '')}; average {s['avg'] if s['avg'] is not None else '—'} out of 10; {s['dated']:,} ended with a dated follow-up; {s['flag']:,} for Compliance to check."}
        if part == "main":
            summary = [("t", g["summary"])]
            stack_rows = []
            for a, lab in QA_AREAS:
                c = Counter(_qa_mark(v["areas"].get(a)) for _, v in rows)
                parts = [c["ok"], c["part"], c["miss"]]
                stack_rows.append({"label": lab, "parts": parts, "total": sum(parts), "drill": Q(area=a)})
            g["fold"] = "Show more"
            g["blocks"] = [{"type": "tiles", "tiles": tiles},
                           {"type": "stack", "title": "Where the points are won and lost", "legend": [list(x) for x in QA_MARKS], "part_key": "mark", "rows": stack_rows,
                            "headline": f"Areas by how many {U} got them done, partly, or missed." if rows else f"No scored {U} match these filters.",
                            "help": f"Each {U[:-1]} is marked on eight areas: ✅ done, ⚠️ partly, ❌ missed. Click a part to see those {U}."}]
        elif part == "presenter":
            by = defaultdict(list)
            for x in rows:
                by[x[1].get("presenter") or "Unknown"].append(x)
            trs = sorted(({"label": p, **_qa_stats(xs), "drill": Q(pr=p)} for p, xs in by.items()), key=lambda r: -r["n"])
            if trs:
                trs.append({"label": "Total", "_total": True, **s, "drill": Q()})
            g["fold"] = "Show table"
            g["blocks"] = [{"type": "tiles", "tiles": [t for t in tiles if t["label"] in (f"{U.capitalize()} scored", "Average score", "Top presenter", "For Compliance to check")]},
                           {"type": "table", "title": "Results by presenter", "rows": trs, "no_total": True,
                            "columns": [["label", "Presenter"], ["n", "Demos scored", "n", {}], ["avg", "Average score", "n"], ["dated", "Dated next meeting", "n", {"nx": "ok"}],
                                        ["nofu", "No agreed follow-up", "n", {"nx": "miss"}], ["flag", "For Compliance to check", "n", {"fl": "Yes"}]],
                            "help": "Scores are credited to the person who presented, who isn’t always the HubSpot owner. Fewer than 5 demos is too few to judge."}]
        elif part == "look":
            order = sorted(rows, key=lambda x: (not x[1].get("flag"), x[1]["score"]))
            trs = [{"label": v.get("title") or f"Meeting {mid}", "co": v.get("co_name") or "No company linked", "pres": v.get("presenter") or "—", "day": v.get("day") or "—", "score": v["score"],
                    "why": (v.get("flag_text") or "").lstrip("🚩 ").split(". ")[0][:160] if v.get("flag") else (v.get("coach") or "—")[:160], "drill": Q(mid=mid)} for mid, v in order[:25]]
            g["fold"] = "Show table"
            g["blocks"] = [{"type": "tiles", "tiles": [t for t in tiles if t["label"] in (f"{U.capitalize()} scored", "Average score", "For Compliance to check", "No agreed follow-up")]},
                           {"type": "table", "title": f"{U.capitalize()} to look at first", "rows": trs, "no_total": True,
                            "headline": f"{s['flag']:,} {U} for Compliance to check; the {min(25, len(rows))} to look at first are listed." if rows else "No scored demos match these filters.",
                            "columns": [["label", "Meeting"], ["co", "Company"], ["pres", "Presenter"], ["day", "Date"], ["score", "Score", "n", {}], ["why", "Why"]],
                            "help": "Compliance flags first, then the lowest scores (top 25). Why: the compliance note, or the coaching point. Click the score to open the meeting."}]
        else:
            team = defaultdict(lambda: [0, 0])
            for v in mt:
                team[v[1]][0] += 1
                team[v[1]][1] += 1 if v[2] else 0
            scored = Counter(v.get("owner") for _, v in rows)
            trs = sorted(({"label": _owner_name(meta, o), "n": c[0], "tr": c[1], "sc": scored.get(o, 0), "notr": c[0] - c[1], "ptr": _pct(c[1], c[0])} for o, c in team.items()),
                         key=lambda r: (r["tr"] / r["n"] if r["n"] else 1, -r["n"]))  # fewest transcripts first
            if trs:
                trs.append({"label": "Total", "_total": True, "n": len(mt), "tr": len(mt) - no_tr, "sc": s["n"], "notr": no_tr, "ptr": _pct(len(mt) - no_tr, len(mt))})
            g["fold"] = "Show table"
            g["blocks"] = [{"type": "tiles", "tiles": [{"label": f"Booked {T_['team_word']} meetings", "value": len(mt), "tone": "hero", "note": f"owned by the {T_['team_word']} team, by meeting date, cancelled left out"},
                                                       {"label": "With a transcript", "value": len(mt) - no_tr, "note": f"{_pct(len(mt) - no_tr, len(mt)) or 0}%"},
                                                       {"label": "Scored", "value": s["n"], "drill": Q()},
                                                       {"label": "No transcript", "value": no_tr, "tone": "bad" if no_tr else None, "note": "can’t be checked"}]},
                           {"type": "table", "title": f"Coverage by {T_['team_word']}", "rows": trs, "no_total": True,
                            "headline": f"{no_tr:,} of {len(mt):,} booked {T_['team_word']} meetings have no transcript." if mt else f"No {T_['team_word']} meetings on these dates.",
                            "columns": [["label", "Meeting owner"], ["n", "Booked", "n"], ["tr", "With transcript", "n"], ["ptr", "With transcript %", "pct"], ["notr", "No transcript", "n"], ["sc", "Scored", "n"]],
                            "help": f"Meetings owned by the {T_['team_word']} team in the picked dates (cancelled ones left out), fewest transcripts first, and how many have a transcript the bot can score. Some without one may be no-shows."}]
        groups.append(g)
    return {"id": T_["id"], "title": T_["title"], "blocks": groups}, summary


def bdm_qa_drill(raw, args, spec, page, cfg):
    tz = ZoneInfo(cfg["timezone"])
    today = datetime.now(tz).date()
    pk = spec.get("pk") or "qa"
    rows = _qa_rows(raw, args, today, cfg, pk)[0]
    if spec.get("mid"):
        rows = [x for x in rows if x[0] == spec["mid"]]
    if spec.get("pr"):
        rows = [x for x in rows if (x[1].get("presenter") or "Unknown") == spec["pr"]]
    if spec.get("fl"):
        rows = [x for x in rows if ("Yes" if x[1].get("flag") else "No") == spec["fl"]]
    if spec.get("nx"):
        rows = [x for x in rows if _qa_mark(x[1]["areas"].get("next_step")) == spec["nx"]]
    if spec.get("area") and spec.get("mark"):
        rows = [x for x in rows if _qa_mark(x[1]["areas"].get(spec["area"])) == spec["mark"]]
    rows.sort(key=lambda x: (x[1].get("day") or "", x[0]), reverse=True)
    portal = raw["meta"].get("portal") or str(cfg.get("portal_id") or "")
    area = spec.get("area") or "next_step"
    items = [{"id": mid, "name": v.get("title") or f"Meeting {mid}", "company": v.get("co_name") or "No company linked",
              # a meeting has no page of its own: open its company (or contact) with the meeting picked on the timeline
              "url": (f"https://app.hubspot.com/contacts/{portal}/record/0-2/{v['co']}?engagement={mid}" if v.get("co") else
                      f"https://app.hubspot.com/contacts/{portal}/record/0-1/{v['ct']}?engagement={mid}" if v.get("ct") else None) if portal else None,
              "day": v.get("day") or "—", "pres": v.get("presenter") or "—", "owner": _owner_name(raw["meta"], v.get("owner")), "score": v["score"],
              "flag": "Yes" if v.get("flag") else "No", "area": (v["areas"].get(area) or "—")[:200], "coach": (v.get("coach") or "—")[:200],
              "flag_text": (v.get("flag_text") or "—")[:240] if v.get("flag") else "—"} for mid, v in rows]
    start = max(0, page) * PAGE
    return {"total": len(items), "page": page, "pages": (len(items) + PAGE - 1) // PAGE, "items": items[start:start + PAGE], "sorted": True, "named": True,
            "note": "Click a meeting to open its company in HubSpot, with the meeting on the timeline.",
            "columns": [["company", "Company"], ["day", "Demo date"], ["pres", "Presenter"], ["owner", "Meeting owner"], ["score", "Score", "n"], ["flag", "For Compliance"],
                        ["area", dict(QA_AREAS).get(area, "Next step")], ["coach", "Coaching point"], ["flag_text", "Compliance note"]]}
