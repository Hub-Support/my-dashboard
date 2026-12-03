"""Admin audit: users and permissions, logins, security activity, audit log, API usage, custom properties and lists.

Each part is read separately, so a missing HubSpot scope only blanks that part (its error is shown on the dashboard).
Scopes: settings.users.read and settings.users.teams.read (users, permission sets, teams), account-info.security.read
(logins, security activity, audit log, API usage; Enterprise), crm.lists.read (lists), and the crm.schemas.*.read
scopes for the objects whose properties are listed.
"""
from datetime import datetime, timezone

from hubspot_client import HubSpotError

PROPERTY_OBJECTS = ["contacts", "companies", "deals", "tickets"]
DAY = 86_400_000


def _ms(v):
    if v is None:
        return 0
    if isinstance(v, (int, float)):
        return int(v)
    try:
        return int(datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return 0


def _pages(hs, path, params=None, key="results", limit=100, cap=20000):
    """Walks a cursor-paged GET endpoint."""
    out, after = [], None
    while True:
        p = dict(params or {}, limit=limit)
        if after:
            p["after"] = after
        j = hs.call("GET", path, params=p)
        out.extend(j.get(key, []))
        after = (j.get("paging") or {}).get("next", {}).get("after")
        if not after or len(out) >= cap:
            return out


def pull_admin(hs, data, now_ms, progress=None):
    """Fills data["adm"]. Logins, security and audit events keep 90 days; API usage keeps one row per day."""
    old = data.get("adm") or {}
    adm = {"errors": {}, "api": dict(old.get("api") or {})}
    since = now_ms - 90 * DAY

    def part(name, fn):
        if progress:
            progress(f"Reading admin data: {name}")
        try:
            fn()
        except HubSpotError as e:
            adm["errors"][name] = str(e)
            adm.setdefault(name, old.get(name, [] if name not in ("roles", "teams") else {}))

    def users():
        adm["users"] = [{"id": str(u.get("id")), "email": u.get("email"), "name": " ".join(x for x in (u.get("firstName"), u.get("lastName")) if x) or u.get("email"),
                         "roles": [str(r) for r in (u.get("roleIds") or ([u["roleId"]] if u.get("roleId") else []))],
                         "team": str(u.get("primaryTeamId") or "") or None, "teams2": [str(t) for t in u.get("secondaryTeamIds") or []],
                         "super": bool(u.get("superAdmin"))} for u in _pages(hs, "/settings/v3/users")]

    def roles():
        adm["roles"] = {str(r["id"]): r.get("name") for r in hs.call("GET", "/settings/v3/users/roles").get("results", [])}

    def teams():
        adm["teams"] = {str(t["id"]): {"name": t.get("name"), "users": [str(x) for x in t.get("userIds") or []],
                                       "users2": [str(x) for x in t.get("secondaryUserIds") or []]}
                        for t in hs.call("GET", "/settings/v3/users/teams").get("results", [])}

    def logins():
        adm["logins"] = [[_ms(x.get("loginAt")), str(x.get("userId") or ""), x.get("email"), bool(x.get("loginSucceeded")), x.get("countryCode") or ""]
                         for x in _pages(hs, "/account-info/v3/activity/login") if _ms(x.get("loginAt")) >= since]

    def security():
        adm["security"] = [[_ms(x.get("createdAt")), x.get("type") or "Other", str(x.get("userId") or ""), (x.get("actingUser") or "")]
                           for x in _pages(hs, "/account-info/v3/activity/security", {"fromTimestamp": since}) if _ms(x.get("createdAt")) >= since]

    def audit():
        rows = _pages(hs, "/account-info/v3/activity/audit-logs", {"occurredAfter": datetime.fromtimestamp((now_ms - 2 * DAY) / 1000, timezone.utc).isoformat()}, cap=5000)
        adm["audit"] = [[_ms(x.get("occurredAt")), x.get("category") or "", x.get("subCategory") or "", x.get("action") or "",
                         (x.get("actingUser") or {}).get("userEmail") or "", str((x.get("actingUser") or {}).get("userId") or "")] for x in rows]

    def api():
        for x in hs.call("GET", "/account-info/v3/api-usage/daily/private-apps").get("results", []):
            if x.get("name") == "api-calls-daily":
                day = datetime.fromtimestamp(_ms(x.get("collectedAt")) / 1000 or now_ms / 1000, timezone.utc).strftime("%Y-%m-%d")
                adm["api"][day] = {"used": int(x.get("currentUsage") or 0), "limit": int(x.get("usageLimit") or 0)}
        for d in sorted(adm["api"])[:-120]:  # keep about four months
            adm["api"].pop(d, None)

    def props():
        rows = []
        for obj in PROPERTY_OBJECTS:
            try:
                res = hs.call("GET", f"/crm/v3/properties/{obj}").get("results", [])
            except HubSpotError as e:
                adm["errors"][f"properties ({obj})"] = str(e)
                continue
            for p in res:
                if p.get("hubspotDefined"):
                    continue
                rows.append({"name": p.get("name"), "label": p.get("label"), "object": obj, "sensitivity": p.get("dataSensitivity") or "non_sensitive",
                             "created": _ms(p.get("createdAt")), "updated": _ms(p.get("updatedAt")),
                             "created_by": str(p.get("createdUserId") or ""), "updated_by": str(p.get("updatedUserId") or "")})
        adm["props"] = rows

    def lists():
        out, offset = [], 0
        while True:
            j = hs.call("POST", "/crm/v3/lists/search", body={"count": 500, "offset": offset, "additionalProperties": ["hs_list_size"]})
            for x in j.get("lists", []):
                out.append({"id": str(x.get("listId")), "name": x.get("name"), "type": x.get("processingType") or "",
                            "object": x.get("objectTypeId") or "", "updated": _ms(x.get("updatedAt")), "created": _ms(x.get("createdAt")),
                            "updated_by": str(x.get("updatedById") or ""),
                            "size": int(float((x.get("additionalProperties") or {}).get("hs_list_size") or 0))})
            if not j.get("hasMore") or not j.get("lists"):
                break
            offset = j.get("offset", offset + 500)
        adm["lists"] = out

    for name, fn in [("users", users), ("roles", roles), ("teams", teams), ("logins", logins), ("security", security),
                     ("audit", audit), ("api", api), ("props", props), ("lists", lists)]:
        part(name, fn)
    adm["read_at"] = now_ms
    data["adm"] = adm
