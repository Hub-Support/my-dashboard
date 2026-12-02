"""Activation cadences: WhatsApp messages sent by workflows, grouped by template, plus each cadence’s settings.

HubSpot doesn’t store a WhatsApp template’s name on the sent message, only its text, and the text carries names
(“يا هلا MAJED …، بطاقة محل ماجد … جاهزة”). So workflow messages are grouped by the words they share: two messages
whose words overlap enough are the same template. Admins label each group once (template name and cadence) in
the admin panel; those labels and each cadence’s sequences are kept in cadence.json in the data folder.
"""
import hashlib
import json
import re
import threading

from settings import DATA

SETTINGS = DATA / "cadence.json"
WHATSAPP = "1007"
CADENCES = ["KYB Cadence", "Card Ordered cadence", "Funded, No transaction Cadence", "CRN - DOC - Cadence"]
REPLY_HOURS = 72
_lock = threading.Lock()

_WORD = re.compile(r"[\u0600-\u06FF]+|[a-zA-Z]+")


def words(text):
    """The words of a message, without digits, links or very short words; names stay in but rarely repeat across messages."""
    t = re.sub(r"https?://\S+", " ", text or "")
    return {w.lower() for w in _WORD.findall(t) if len(w) > 2}


def similarity(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


class Grouper:
    """Assigns each message to a template group. Groups keep a representative word set and a sample text."""

    def __init__(self, groups=None):
        self.groups = groups or {}  # id -> {"words": [...], "sample": str, "count": int}
        self._sets = {g: set(v["words"]) for g, v in self.groups.items()}

    def assign(self, text):
        w = words(text)
        best, score = None, 0.0
        for g, s in self._sets.items():
            sc = similarity(w, s)
            if sc > score:
                best, score = g, sc
        if best is not None and score >= 0.45:
            self.groups[best]["count"] = self.groups[best].get("count", 0) + 1
            return best
        gid = hashlib.sha1(" ".join(sorted(w)).encode()).hexdigest()[:10]
        sample = re.sub(r"\s+", " ", text or "").strip()[:220]
        self.groups[gid] = {"words": sorted(w), "sample": sample, "count": 1}
        self._sets[gid] = w
        return gid


def load_settings():
    try:
        with SETTINGS.open(encoding="utf-8") as f:
            s = json.load(f)
    except (OSError, ValueError):
        s = {}
    s.setdefault("templates", {})   # group id -> {"name": str, "cadence": str}
    s.setdefault("sequences", {})   # cadence -> [sequence ids]
    s.setdefault("cadences", CADENCES)
    return s


def save_settings(s):
    with _lock:
        tmp = SETTINGS.with_suffix(".tmp")
        tmp.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(SETTINGS)


def pull_whatsapp(hs, data, tz, local_day, since_iso, history_start, progress=None):
    """Reads WhatsApp threads changed since since_iso and records, per thread, the workflow messages
    (system-sent, outgoing) and the times the contact wrote back. data["wa_threads"][thread] =
    {"contact": id, "sent": [[day, ms, group], ...], "replies": [ms, ...]}; groups live in data["wa_groups"]."""
    grouper = Grouper(data.get("wa_groups"))
    threads = data.setdefault("wa_threads", {})
    after, seen = None, 0
    while True:
        params = {"limit": 500, "sort": "latestMessageTimestamp", "latestMessageTimestampAfter": since_iso}
        if after:
            params["after"] = after
        j = hs.call("GET", "/conversations/v3/conversations/threads", params=params)
        for t in j.get("results", []):
            if str(t.get("originalChannelId")) != WHATSAPP:
                continue
            tid = str(t["id"])
            sent, replies = [], []
            mafter = None
            while True:
                mp = {"limit": 500}
                if mafter:
                    mp["after"] = mafter
                m = hs.call("GET", f"/conversations/v3/conversations/threads/{tid}/messages", params=mp)
                for msg in m.get("results", []):
                    if msg.get("type") != "MESSAGE":
                        continue
                    ms = _ms(msg.get("createdAt"))
                    by = str(msg.get("createdBy") or "")
                    if msg.get("direction") == "OUTGOING" and by.startswith("S-"):
                        day = local_day(msg.get("createdAt"), tz)
                        if day and day >= history_start:
                            sent.append([day, ms, grouper.assign(msg.get("text") or "")])
                    elif msg.get("direction") == "INCOMING" and ms:
                        replies.append(ms)
                mafter = m.get("paging", {}).get("next", {}).get("after")
                if not mafter:
                    break
            if sent or tid in threads:
                threads[tid] = {"contact": str(t.get("associatedContactId") or "") or None, "sent": sent, "replies": sorted(replies)}
            seen += 1
            if progress and seen % 200 == 0:
                progress(seen)
        after = j.get("paging", {}).get("next", {}).get("after")
        if not after:
            break
    data["wa_groups"] = grouper.groups


def _ms(iso):
    from datetime import datetime
    if not iso:
        return 0
    try:
        return int(datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return 0
