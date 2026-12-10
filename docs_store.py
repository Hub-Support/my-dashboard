"""Supporting documents shown beside the Definitions page (for example the TPV definition PDF).

Files live in <data dir>/docs, so they survive redeploys on Railway's volume; docs/index.json lists them:
[{"id", "section", "title", "file", "ext", "size", "by", "at"}]; section is the definition card it belongs to. Admins upload and delete; everyone signed in can open them."""
import json
import re
import secrets
import threading
from datetime import datetime, timezone

from settings import DATA

DIR = DATA / "docs"
INDEX = DIR / "index.json"
ALLOWED = {"pdf": "application/pdf", "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
           "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
           "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
           "csv": "text/csv", "txt": "text/plain", "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg"}
MAX_BYTES = 20 * 1024 * 1024
_lock = threading.Lock()


def _read():
    try:
        return json.loads(INDEX.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def _write(items):
    DIR.mkdir(parents=True, exist_ok=True)
    tmp = INDEX.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(INDEX)


def all_docs():
    out = sorted(_read(), key=lambda d: d.get("at") or "", reverse=True)
    for d in out:
        n = d.get("size") or 0
        d["size_label"] = f"{n / 1048576:.1f} MB" if n >= 1048576 else f"{max(1, round(n / 1024))} KB"
    return out


def get(doc_id):
    return next((d for d in _read() if d["id"] == doc_id), None)


def by_section():
    out = {}
    for d in all_docs():
        out.setdefault(d.get("section") or "", []).append(d)
    return out


def add(title, filename, data, by, section=""):
    """Save an upload. Returns (doc, error)."""
    ext = (filename.rsplit(".", 1)[-1] if "." in filename else "").lower()
    if ext not in ALLOWED:
        return None, "Only PDF, Word, Excel, PowerPoint, CSV, text and image files can be added."
    if not data:
        return None, "The file is empty."
    if len(data) > MAX_BYTES:
        return None, "The file is larger than 20 MB."
    if ext == "pdf" and not data.startswith(b"%PDF"):
        return None, "That file isn’t a real PDF."
    title = re.sub(r"\s+", " ", title or "").strip()[:120] or re.sub(r"[_-]+", " ", filename.rsplit(".", 1)[0]).strip()[:120] or "Document"
    doc_id = secrets.token_urlsafe(9)
    with _lock:
        DIR.mkdir(parents=True, exist_ok=True)
        (DIR / f"{doc_id}.{ext}").write_bytes(data)
        items = _read()
        doc = {"id": doc_id, "section": re.sub(r"[^a-z0-9-]", "", (section or "").lower())[:60], "title": title, "file": re.sub(r"[^\w .-]", "", filename)[:150] or f"document.{ext}", "ext": ext, "size": len(data),
               "by": by, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        items.append(doc)
        _write(items)
    return doc, None


def delete(doc_id):
    with _lock:
        items = _read()
        doc = next((d for d in items if d["id"] == doc_id), None)
        if not doc:
            return None
        try:
            (DIR / f"{doc['id']}.{doc['ext']}").unlink()
        except OSError:
            pass
        _write([d for d in items if d["id"] != doc_id])
    return doc


def path(doc):
    return DIR / f"{doc['id']}.{doc['ext']}"
