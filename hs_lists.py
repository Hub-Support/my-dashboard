"""HubSpot lists behind HubSpot health numbers (needs the crm.lists.write scope).

* A check HubSpot’s own filters can express (no owner, a stage, a tier…) becomes an ACTIVE list: HubSpot keeps it current.
* Anything else (comparisons between records, or a filter HubSpot refuses) becomes a STATIC list holding exactly the
  records behind the number, refreshed each time the button is clicked.

Only lists whose names start with "Dashboard: " are ever created or changed. Records themselves are never touched.
"""
import re
from urllib.parse import quote

from hubspot_client import HubSpotError

PREFIX = "Dashboard: "


def _branch(filters):
    return {"filterBranchType": "OR", "filters": [],
            "filterBranches": [{"filterBranchType": "AND", "filters": filters, "filterBranches": []}]}


def unknown(prop):
    return {"filterType": "PROPERTY", "property": prop, "operation": {"operationType": "ALL_PROPERTY", "operator": "IS_UNKNOWN"}}


def any_of(prop, values):
    return {"filterType": "PROPERTY", "property": prop, "operation": {"operationType": "ENUMERATION", "operator": "IS_ANY_OF", "values": list(values)}}


def created_after(prop, day, tz):
    y, m, d = (int(x) for x in day.split("-"))
    return {"filterType": "PROPERTY", "property": prop, "operation": {
        "operationType": "TIME_POINT", "operator": "IS_AFTER", "endpointBehavior": "INCLUSIVE", "propertyParser": "VALUE",
        "timePoint": {"timeType": "DATE", "timezoneSource": "CUSTOM", "zoneId": tz, "year": y, "month": m, "day": d}}}


def _find(hs, type_id, name):
    try:
        j = hs.call("GET", f"/crm/v3/lists/object-type-id/{type_id}/name/{quote(name, safe='')}")
    except HubSpotError as e:
        if "404" in str(e):
            return None
        raise
    return (j.get("list") or j) or None


def _url(portal, lst):
    lid = lst.get("listId") or lst.get("id")
    return f"https://app.hubspot.com/contacts/{portal}/objectLists/{lid}/filters"


def open_list(hs, portal, type_id, title, filters, ids):
    """Creates or refreshes the list and returns (url, kind, size). filters=None means a static list of ids."""
    name = (PREFIX + re.sub(r"\s+", " ", title)).strip()[:250]
    existing = _find(hs, type_id, name)
    if filters is not None:
        branch = _branch(filters)
        try:
            if existing and existing.get("processingType") == "DYNAMIC":
                hs.call("PUT", f"/crm/v3/lists/{existing['listId']}/update-list-filters", body={"filterBranch": branch})
                return _url(portal, existing), "active", None
            if not existing:
                j = hs.call("POST", "/crm/v3/lists", body={"name": name, "objectTypeId": type_id, "processingType": "DYNAMIC", "filterBranch": branch})
                return _url(portal, j.get("list") or j), "active", None
        except HubSpotError as e:
            if "403" in str(e):
                raise
            # HubSpot refused the filter (a property type it doesn’t accept that way): use a static list instead
            name = name + " (static)"
            existing = _find(hs, type_id, name)
    # static list of exactly these records
    if existing and existing.get("processingType") == "DYNAMIC":
        name = name + " (static)"
        existing = _find(hs, type_id, name)
    if existing:
        lid = existing["listId"]
        hs.call("DELETE", f"/crm/v3/lists/{lid}/memberships")
        lst = existing
    else:
        lst = hs.call("POST", "/crm/v3/lists", body={"name": name, "objectTypeId": type_id, "processingType": "MANUAL"})
        lst = lst.get("list") or lst
        lid = lst["listId"]
    ids = [str(i) for i in ids]
    for k in range(0, len(ids), 5000):
        hs.call("PUT", f"/crm/v3/lists/{lid}/memberships/add", body=ids[k:k + 5000])
    return _url(portal, lst), "static", len(ids)
