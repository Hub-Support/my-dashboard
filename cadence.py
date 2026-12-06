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

# Known template texts (“kinds”), recognised by words they always contain; names and company names vary.
KIND_RULES = [
    {"kind": "crn_t4", "all": ["حبينا", "حفظنا", "تسجيل"]},                  # checked before crn_t1: t4 repeats T1’s wording
    {"kind": "crn_t1", "all": ["حفظنا", "تسجيل", "التحقق"]},
    {"kind": "crn_t5", "all": ["تسجيل", "نفاذ", "مستند"]},
    {"kind": "funded_t2", "all": ["الرصيد", "وصل", "جاهزة", "استخدام"]},
    {"kind": "card_reminder", "all": ["حبينا", "نذكرك", "شحن", "المحفظة"]},   # KYB-t4-updated = t1-card-ordered-not-funded (same text)
    {"kind": "card_t6", "all": ["نسه", "الرصيد"]},
    {"kind": "t12_card", "all": ["تذكير", "بطاقة", "جاهزة", "وقت"]},
    {"kind": "kyb10", "all": ["تذكير", "بطاقة", "جاهزة", "مصروف"]},
]
# What each kind is called in each cadence.
KIND_NAMES = {
    ("funded_t2", "KYB Cadence"): "Funded, No transaction T+2",
    ("funded_t2", "Funded, No transaction Cadence"): "Funded, No transaction T+2",
    ("card_reminder", "KYB Cadence"): "KYB-t4-updated",
    ("card_reminder", "Card Ordered cadence"): "t1-card-ordered-not-funded",
    ("card_t6", "KYB Cadence"): "Card Order T+6",
    ("card_t6", "Card Ordered cadence"): "Card Order T+6",
    ("t12_card", "Card Ordered cadence"): "t12-card-ordered-not-funded",
    ("kyb10", "KYB Cadence"): "kyb-10-updated",
    ("crn_t1", "CRN - DOC - Cadence"): "arabic_kyb_reminder T1",
    ("crn_t4", "CRN - DOC - Cadence"): "CRN - t4 updated",
    ("crn_t5", "CRN - DOC - Cadence"): "arabic_kyb_reminder T5 - 2nd reminder",
}
DAY = 86_400_000
# Sequences each cadence enrolls into, by name (matched without case or spaces). Ticks in the admin panel win.
SEQUENCE_NAMES = {
    "KYB Cadence": ["KYB Candence T+3", "KYB Candence T+7", "KYB Cadence T+3", "KYB Cadence T+7"],
    "CRN - DOC - Cadence": ["Cadence CRN more then 3 days", "CRN- Doc Cadence T+7", "CRN- Doc Cadence T+10"],
    "Card Ordered cadence": ["Card ordered T+3 Cadence", "Carded Not funded T+7", "Card ordered T+9 Cadence", "Carded Not Funded Reocurring after 13"],
}
# Automatic away messages from customers’ own WhatsApp Business accounts, which aren’t real replies.
AWAY_WORDS = ["شكرا لك على تواصلك", "شكراً لك على تواصلك", "شكرا لتواصلك", "شكراً لتواصلك", "نشكرك على تواصلك", "سيتم الرد", "سوف يتم الرد",
              "سنرد عليك", "أوقات العمل", "اوقات العمل", "ساعات العمل", "thank you for contacting", "thank you for reaching out",
              "we will reply", "will get back to you", "مرحباً بكم في", "مرحبا بكم في", "مرحبًا بك في", "أهلاً وسهلاً بك في", "حياك الله في"]


def is_away_message(text):
    t = (text or "").strip().lower()
    return len(t) > 60 and any(w.lower() in t for w in AWAY_WORDS)


def kind_of(sample_text):
    w = words(sample_text)
    for r in KIND_RULES:
        if all(any(k in x for x in w) for k in r["all"]):
            return r["kind"]
    return None


def attribute(sent, groups, admin):
    """(cadence, template name) for each workflow message on one contact’s thread, in the order given.
    Admin labels win. Texts shared by two cadences are decided by what the contact received around them,
    following the workflows’ steps:
      KYB:          T+1 Funded T+2 · T+4 KYB-t4 (= card reminder text) · T+5 Card Order T+6 · T+9 kyb-10
      Card Ordered: T+0 t1 (= card reminder text) · T+6 Card Order T+6 · T+12 t12"""
    order = sorted(range(len(sent)), key=lambda i: sent[i][1])
    kinds = {}
    out = [None] * len(sent)
    for i in order:
        gid = sent[i][2]
        lab = admin.get(gid)
        if lab and (lab.get("name") or lab.get("cadence")):
            out[i] = (lab.get("cadence") or "Not labelled yet", lab.get("name") or "Not labelled yet")
        else:
            kinds[i] = kind_of(groups.get(gid, {}).get("sample", ""))
    def near(i, kind_set, before, after):
        t = sent[i][1]
        return [j for j in order if j != i and kinds.get(j) in kind_set and t - before * DAY <= sent[j][1] <= t + after * DAY]
    cad = {}
    for i in order:  # unique kinds first
        k = kinds.get(i)
        if k == "kyb10":
            cad[i] = "KYB Cadence"
        elif k in ("crn_t1", "crn_t4", "crn_t5"):
            cad[i] = "CRN - DOC - Cadence"
        elif k == "t12_card":
            cad[i] = "Card Ordered cadence"
    for i in order:  # Funded T+2: KYB when KYB steps follow it, otherwise the Funded cadence
        if kinds.get(i) == "funded_t2":
            cad[i] = "KYB Cadence" if near(i, {"card_reminder", "kyb10"}, 0, 10) else "Funded, No transaction Cadence"
    for i in order:  # card reminder: KYB-t4 when Funded T+2 (KYB) came 1–6 days before, otherwise Card Ordered’s t1
        if kinds.get(i) == "card_reminder":
            prev = [j for j in near(i, {"funded_t2"}, 6, 0) if cad.get(j) == "KYB Cadence"]
            cad[i] = "KYB Cadence" if prev else "Card Ordered cadence"
    for i in order:  # Card Order T+6: same cadence as the card reminder just before it
        if kinds.get(i) == "card_t6":
            prev = sorted(near(i, {"card_reminder"}, 8, 0), key=lambda j: sent[j][1])
            cad[i] = cad.get(prev[-1], "Card Ordered cadence") if prev else "Card Ordered cadence"
    for i in order:
        if out[i] is None:
            k, c = kinds.get(i), cad.get(i)
            out[i] = (c, KIND_NAMES.get((k, c))) if c and KIND_NAMES.get((k, c)) else ("Not labelled yet", "Not labelled yet")
    return out


def effective_labels(settings, groups):
    """Admin labels, falling back to the known kinds (named generically, since some are shared) for the setup page."""
    out = {}
    for gid, g in groups.items():
        lab = settings.get("templates", {}).get(gid)
        if lab and (lab.get("name") or lab.get("cadence")):
            out[gid] = lab
        else:
            k = kind_of(g.get("sample", ""))
            names = sorted({n for (kk, c), n in KIND_NAMES.items() if kk == k})
            cads = sorted({c for (kk, c) in KIND_NAMES if kk == k})
            if k:
                out[gid] = {"name": " / ".join(names), "cadence": cads[0] if len(cads) == 1 else "", "auto": True, "shared": len(cads) > 1}
    return out


def effective_sequences(settings, seq_names):
    """Ticked sequences per cadence, falling back to the known names for cadences nobody ticked."""
    norm = lambda x: re.sub(r"\s+", "", (x or "").lower())
    by_name = {norm(n): sid for sid, n in (seq_names or {}).items()}
    out = {}
    for c in settings.get("cadences", CADENCES):
        ticked = settings.get("sequences", {}).get(c) or []
        if ticked:
            out[c] = list(ticked)
        else:
            out[c] = [by_name[norm(n)] for n in SEQUENCE_NAMES.get(c, []) if norm(n) in by_name]
    return out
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
        k = kind_of(text)  # never merge two different known templates, however alike they read
        best, score = None, 0.0
        for g, s in self._sets.items():
            if k != self.groups[g].get("kind", kind_of(self.groups[g].get("sample", ""))):
                continue
            sc = similarity(w, s)
            if sc > score:
                best, score = g, sc
        if best is not None and score >= 0.45:
            self.groups[best]["count"] = self.groups[best].get("count", 0) + 1
            return best
        gid = hashlib.sha1(" ".join(sorted(w)).encode()).hexdigest()[:10]
        sample = re.sub(r"\s+", " ", text or "").strip()[:220]
        gid = gid if gid not in self.groups else hashlib.sha1((gid + (k or "")).encode()).hexdigest()[:10]
        self.groups[gid] = {"words": sorted(w), "sample": sample, "count": 1, "kind": k}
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


def _whatsapp_inboxes(hs):
    """The inboxes that hold WhatsApp channel accounts, so only those threads are listed. [] if HubSpot won’t say."""
    try:
        j = hs.call("GET", "/conversations/v3/conversations/channel-accounts", params={"channelId": WHATSAPP, "limit": 100})
    except Exception:  # an older API or a missing scope: fall back to scanning every inbox
        return []
    return sorted({str(a.get("inboxId")) for a in j.get("results", []) if a.get("inboxId")})


def pull_whatsapp(hs, data, tz, local_day, since_iso, history_start, progress=None):
    """Reads WhatsApp threads changed since since_iso and records, per thread, the workflow messages
    (system-sent, outgoing) and the times the contact wrote back. data["wa_threads"][thread] =
    {"contact": id, "sent": [[day, ms, group, status], ...], "replies": [ms, ...]}; groups live in data["wa_groups"].
    Only the WhatsApp inboxes are listed when HubSpot names them; otherwise every inbox is scanned for WhatsApp threads."""
    grouper = Grouper(data.get("wa_groups"))
    threads = data.setdefault("wa_threads", {})
    found, checked = 0, 0
    inboxes = _whatsapp_inboxes(hs) or [None]
    for inbox in inboxes:
        after, seen_cursors = None, set()
        while True:
            params = {"limit": 500, "sort": "latestMessageTimestamp", "latestMessageTimestampAfter": since_iso}
            if inbox:
                params["inboxId"] = inbox
            if after:
                params["after"] = after
            j = hs.call("GET", "/conversations/v3/conversations/threads", params=params)
            for t in j.get("results", []):
                checked += 1
                if str(t.get("originalChannelId")) != WHATSAPP:
                    continue
                tid = str(t["id"])
                sent, replies, agent = [], [], []
                mafter, mseen = None, set()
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
                                st = str((msg.get("status") or {}).get("statusType") or "").upper() or None
                                sent.append([day, ms, grouper.assign(msg.get("text") or ""), st])
                        elif msg.get("direction") == "OUTGOING" and by.startswith("A-") and ms:  # sent by a person in the inbox
                            agent.append([ms, by[2:], local_day(msg.get("createdAt"), tz)])
                        elif msg.get("direction") == "INCOMING" and ms and not is_away_message(msg.get("text")):
                            replies.append(ms)
                    mafter = m.get("paging", {}).get("next", {}).get("after")
                    if not mafter or mafter in mseen:  # end, or HubSpot repeating a page
                        break
                    mseen.add(mafter)
                if sent or agent or tid in threads:
                    threads[tid] = {"contact": str(t.get("associatedContactId") or "") or None, "sent": sent, "replies": sorted(replies), "agent": agent}
                found += 1
                if progress and found % 100 == 0:
                    progress(f"{found:,} WhatsApp found, {checked:,} threads checked")
            if progress:
                progress(f"{found:,} WhatsApp found, {checked:,} threads checked")
            after = j.get("paging", {}).get("next", {}).get("after")
            if not after or after in seen_cursors:  # end, or HubSpot repeating a page
                break
            seen_cursors.add(after)
    data["wa_groups"] = grouper.groups


def _ms(iso):
    from datetime import datetime
    if not iso:
        return 0
    try:
        return int(datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return 0
