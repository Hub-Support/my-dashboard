"""Small read-only HubSpot client. Every POST here is a search or a batch read; nothing writes to HubSpot.

Search calls are spaced 0.22 s apart and other calls 0.11 s, and 429 / 5xx answers are retried with backoff.
"""
import os
import threading
import time

import requests

API = os.environ.get("HUBSPOT_BASE", "https://api.hubapi.com")


class HubSpotError(RuntimeError):
    pass


class HubSpot:
    def __init__(self, token):
        self.s = requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        self._lock = threading.Lock()
        self._last = 0.0

    # ------------------------------------------------------------------ transport
    def _space(self, gap):
        with self._lock:
            wait = self._last + gap - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()

    def call(self, method, path, params=None, body=None):
        gap = 0.22 if path.endswith("/search") else 0.11
        for attempt in range(7):
            self._space(gap)
            try:
                r = self.s.request(method, API + path, params=params, json=body, timeout=60)
            except requests.RequestException as e:
                if attempt == 6:
                    raise HubSpotError(f"Could not reach HubSpot: {e}") from e
                time.sleep(min(2 ** attempt, 30))
                continue
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(int(r.headers.get("Retry-After", 0) or min(2 ** attempt, 30)))
                continue
            if r.status_code == 401:
                raise HubSpotError("HubSpot rejected the key (401). Check HUBSPOT_TOKEN.")
            if r.status_code == 403:
                raise HubSpotError(f"The key is missing a scope for {path} (403): {self._why(r)}")
            if not r.ok:
                raise HubSpotError(f"{method} {path} failed with {r.status_code}: {self._why(r)}")
            return r.json() if r.text else {}
        raise HubSpotError(f"{method} {path} kept failing after retries.")

    @staticmethod
    def _why(r):
        """HubSpot's own explanation of a refused call, without echoing anything we sent."""
        try:
            j = r.json()
        except ValueError:
            return "no details"
        msg = str(j.get("message") or j.get("category") or "no details")
        ctx = j.get("context") or {}
        need = ctx.get("requiredGranularScopes") or ctx.get("requiredScopes") or []
        if need:
            msg += " | needs: " + ", ".join(str(x) for x in need)[:200]
        errs = j.get("errors") or []
        if errs and isinstance(errs, list):
            msg += " | " + "; ".join(str(e.get("message", ""))[:160] for e in errs[:3])
        return msg[:500]

    # ------------------------------------------------------------------ lookups
    def owners(self):
        """{owner id: {"name", "teams": [team ids]}} including archived owners, so old records keep a name."""
        out = {}
        for archived in ("false", "true"):
            after = None
            while True:
                params = {"limit": 500, "archived": archived}
                if after:
                    params["after"] = after
                j = self.call("GET", "/crm/v3/owners/", params=params)
                for o in j.get("results", []):
                    if archived == "true" and str(o["id"]) in out:
                        continue
                    name = " ".join(x for x in (o.get("firstName"), o.get("lastName")) if x) or o.get("email", "").split("@")[0] or str(o["id"])
                    gone = archived == "true" or (not o.get("userId") and bool(o.get("userIdIncludingInactive")))  # removed or deactivated user
                    if gone:
                        name += " (D-A)"
                    out[str(o["id"])] = {"name": name, "teams": [str(t["id"]) for t in o.get("teams", [])],
                                         "user": str(o.get("userId") or o.get("userIdIncludingInactive") or ""), "inactive": gone,
                                         "email": (o.get("email") or "").strip().lower()}
                after = j.get("paging", {}).get("next", {}).get("after")
                if not after:
                    break
        return out

    def sequence_names(self, user_ids):
        """{sequence id: name}, read per HubSpot user (the sequences API lists a user’s sequences). Needs the
        automation.sequences.read scope; without it this returns {} and the dashboard shows sequence IDs."""
        out = {}
        for uid in sorted({u for u in user_ids if u}):
            after = None
            while True:
                params = {"userId": uid, "limit": 100}
                if after:
                    params["after"] = after
                try:
                    j = self.call("GET", "/automation/v4/sequences/", params=params)
                except HubSpotError:
                    return out
                for sq in j.get("results", []):
                    out[str(sq.get("id"))] = sq.get("name") or str(sq.get("id"))
                after = j.get("paging", {}).get("next", {}).get("after")
                if not after:
                    break
        return out

    def meeting_links(self):
        """Every active meeting link: {id: {slug, name, type}}. Needs the scheduler.meetings.meeting-link.read scope."""
        out, after = {}, None
        while True:
            data = self.call("GET", "/scheduler/v3/meetings/meeting-links", params={"limit": 100, **({"after": after} if after else {})})
            for l in data.get("results", []):
                out[str(l.get("id"))] = {"slug": l.get("slug") or "", "name": l.get("name") or "", "type": (l.get("type") or "").upper()}
            after = ((data.get("paging") or {}).get("next") or {}).get("after")
            if not after:
                return out

    def pipelines(self, obj):
        """{stage id: {"label", "pipeline", "order", "closed", "won"}} and {pipeline id: label}."""
        stages, pipes = {}, {}
        for p in self.call("GET", f"/crm/v3/pipelines/{obj}").get("results", []):
            pipes[p["id"]] = p["label"]
            for s in p.get("stages", []):
                md = s.get("metadata") or {}
                closed = str(md.get("isClosed", "")).lower() == "true"
                prob = md.get("probability")
                stages[s["id"]] = {"label": s["label"].strip(), "pipeline": p["label"], "order": s.get("displayOrder", 0),
                                   "closed": closed, "won": closed and str(prob) in ("1", "1.0")}
        return stages, pipes

    def property_options(self, obj, prop):
        """{stored value: label} for a picklist property, {} if the property has no options."""
        try:
            j = self.call("GET", f"/crm/v3/properties/{obj}/{prop}")
        except HubSpotError:
            return {}
        return {o["value"]: o.get("label") or o["value"] for o in j.get("options", [])}

    def portal_id(self):
        try:
            return str(self.call("GET", "/account-info/v3/details").get("portalId") or "")
        except HubSpotError:
            return ""

    def custom_schema(self, obj):
        """(objectTypeId, primary display property) of a custom object, or ("", "")."""
        try:
            j = self.call("GET", f"/crm/v3/schemas/{obj}")
        except HubSpotError:
            return "", ""
        return str(j.get("objectTypeId") or ""), str(j.get("primaryDisplayProperty") or "")

    # ------------------------------------------------------------------ records
    def search_each(self, obj, filters, props, date_prop, since_ms, handle, start_after=None):
        """Like search, but hands each page of up to 200 records to handle(page) instead of keeping them all.
        start_after resumes after that record ID (records come in ID order)."""
        last = start_after
        while True:
            f = filters + [{"propertyName": date_prop, "operator": "GTE", "value": str(since_ms)}]
            if last:
                f.append({"propertyName": "hs_object_id", "operator": "GT", "value": last})
            body = {"filterGroups": [{"filters": f}], "sorts": [{"propertyName": "hs_object_id", "direction": "ASCENDING"}],
                    "properties": props, "limit": 200}
            got = self.call("POST", f"/crm/v3/objects/{obj}/search", body=body).get("results", [])
            if got:
                handle(got)
            if len(got) < 200:
                return
            last = str(got[-1]["id"])

    def search(self, obj, filters, props, date_prop, since_ms):
        """Every record matching filters with date_prop >= since_ms.

        HubSpot's search refuses to page past 10,000 results in one query, so instead of paging we walk the
        records in record-ID order: each request asks for the next 200 with an ID above the last one seen.
        That has no size limit, however many records were created at once.
        """
        out, last = [], None
        while True:
            f = filters + [{"propertyName": date_prop, "operator": "GTE", "value": str(since_ms)}]
            if last:
                f.append({"propertyName": "hs_object_id", "operator": "GT", "value": last})
            body = {"filterGroups": [{"filters": f}], "sorts": [{"propertyName": "hs_object_id", "direction": "ASCENDING"}],
                    "properties": props, "limit": 200}
            got = self.call("POST", f"/crm/v3/objects/{obj}/search", body=body).get("results", [])
            out += got
            if len(got) < 200:
                return out
            last = str(got[-1]["id"])

    def search_page(self, obj, filters, props, sort_prop, limit, offset):
        """One page of matching records, newest first, plus the total. offset must stay under 10,000."""
        body = {"filterGroups": [{"filters": filters}], "properties": props, "limit": limit,
                "sorts": [{"propertyName": sort_prop, "direction": "DESCENDING"}]}
        if offset:
            body["after"] = str(offset)
        j = self.call("POST", f"/crm/v3/objects/{obj}/search", body=body)
        return j.get("results", []), int(j.get("total", 0))

    def count(self, obj, filters):
        """How many records match the filters (one search call, nothing downloaded)."""
        j = self.call("POST", f"/crm/v3/objects/{obj}/search",
                      body={"filterGroups": [{"filters": filters}], "properties": ["hs_object_id"], "limit": 1})
        return int(j.get("total", 0))

    def batch_read(self, obj, ids, props):
        ids, out = list(ids), []
        for i in range(0, len(ids), 100):
            j = self.call("POST", f"/crm/v3/objects/{obj}/batch/read",
                          body={"inputs": [{"id": x} for x in ids[i:i + 100]], "properties": props})
            out += j.get("results", [])
        return out

    def associations(self, from_obj, to_obj, ids):
        """{from id: [to ids]} through the v4 batch associations API."""
        ids, out = list(ids), {}
        for i in range(0, len(ids), 1000):
            j = self.call("POST", f"/crm/v4/associations/{from_obj}/{to_obj}/batch/read",
                          body={"inputs": [{"id": x} for x in ids[i:i + 1000]]})
            for r in j.get("results", []):
                out[str(r["from"]["id"])] = [str(t["toObjectId"]) for t in r.get("to", [])]
        return out
