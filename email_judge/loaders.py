"""Load the email under review and every kind of grounding source into plain text."""
from __future__ import annotations
import email, json, os, re
from dataclasses import dataclass, field
from email import policy
from html import unescape
from pathlib import Path

@dataclass
class Source:
    source_id: str          # e.g. DOC1, MSG2, MTG1, EML1
    kind: str               # document | email | message | meeting
    title: str
    text: str
    meta: dict = field(default_factory=dict)

@dataclass
class EmailUnderReview:
    subject: str
    sender: str
    to: str
    cc: str
    body: str

AUDIO_EXT = {".mp3", ".wav", ".m4a", ".mp4", ".webm", ".ogg"}

def _strip_html(s: str) -> str:
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s)
    s = re.sub(r"(?s)<br\s*/?>|</p>|</div>", "\n", s)
    return unescape(re.sub(r"<[^>]+>", " ", s))

def _parse_eml(path: Path) -> EmailUnderReview:
    msg = email.message_from_bytes(path.read_bytes(), policy=policy.default)
    part = msg.get_body(preferencelist=("plain", "html"))
    body = part.get_content() if part else ""
    if part is not None and part.get_content_type() == "text/html":
        body = _strip_html(body)
    return EmailUnderReview(str(msg.get("subject", "")), str(msg.get("from", "")),
                            str(msg.get("to", "")), str(msg.get("cc", "")), body.strip())

def load_email(path: str) -> EmailUnderReview:
    """Accepts .eml, .json ({subject, from, to, cc, body}) or plain text with optional
    'Subject:/From:/To:/Cc:' header lines followed by a blank line."""
    p = Path(path)
    if p.suffix.lower() == ".eml":
        return _parse_eml(p)
    raw = p.read_text(encoding="utf-8", errors="replace")
    if p.suffix.lower() == ".json":
        d = json.loads(raw)
        return EmailUnderReview(d.get("subject", ""), d.get("from", ""), d.get("to", ""),
                                d.get("cc", ""), d.get("body", ""))
    hdr, body = {}, raw
    m = re.match(r"((?:[A-Za-z-]+:.*\n)+)\n", raw)
    if m:
        for line in m.group(1).splitlines():
            k, _, v = line.partition(":")
            hdr[k.strip().lower()] = v.strip()
        body = raw[m.end():]
    return EmailUnderReview(hdr.get("subject", ""), hdr.get("from", ""), hdr.get("to", ""),
                            hdr.get("cc", ""), body.strip())

def _read_document(p: Path) -> str:
    ext = p.suffix.lower()
    if ext == ".pdf":
        from pypdf import PdfReader  # pip install pypdf
        return "\n".join((pg.extract_text() or "") for pg in PdfReader(str(p)).pages)
    if ext == ".docx":
        import docx  # pip install python-docx
        d = docx.Document(str(p))
        parts = [para.text for para in d.paragraphs]
        for t in d.tables:
            for row in t.rows:
                parts.append(" | ".join(c.text for c in row.cells))
        return "\n".join(parts)
    if ext == ".pptx":
        from pptx import Presentation  # pip install python-pptx
        out = []
        for i, s in enumerate(Presentation(str(p)).slides, 1):
            out.append(f"[Slide {i}]")
            out += [sh.text_frame.text for sh in s.shapes if sh.has_text_frame]
        return "\n".join(out)
    if ext in {".html", ".htm"}:
        return _strip_html(p.read_text(encoding="utf-8", errors="replace"))
    return p.read_text(encoding="utf-8", errors="replace")

def _read_messages(p: Path) -> str:
    """Chat exports: JSON list of {from, time, text} (Teams/Slack-like) or plain text."""
    if p.suffix.lower() == ".json":
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data = data.get("messages", [])
        return "\n".join(f"[{m.get('time','')}] {m.get('from','?')}: {m.get('text','')}" for m in data)
    return p.read_text(encoding="utf-8", errors="replace")

def _read_transcript(p: Path) -> str:
    raw = p.read_text(encoding="utf-8", errors="replace")
    if p.suffix.lower() in {".vtt", ".srt"}:
        lines = []
        for line in raw.splitlines():
            line = line.strip()
            if not line or line == "WEBVTT" or line.isdigit() or "-->" in line:
                continue
            # WebVTT speaker tags: <v Name>text</v>
            line = re.sub(r"<v\s+([^>]+)>", r"\1: ", line)
            lines.append(re.sub(r"</?[^>]+>", "", line))
        return "\n".join(lines)
    return raw

# ---------- mailboxes: many emails per file ----------
def _get(d: dict, *keys, default=""):
    """First present key; supports dotted paths such as 'from.emailAddress.address' (Microsoft Graph)."""
    for k in keys:
        cur = d
        for part in k.split("."):
            cur = cur.get(part) if isinstance(cur, dict) else None
            if cur is None:
                break
        if cur not in (None, "", []):
            return cur
    return default

def _addr_list(v) -> str:
    if isinstance(v, list):
        return ", ".join(_get(x, "emailAddress.address", "address", "email", "name") if isinstance(x, dict) else str(x) for x in v)
    if isinstance(v, dict):
        return _get(v, "emailAddress.address", "address", "email", "name")
    return str(v or "")

def _email_from_dict(d: dict) -> dict:
    body = _get(d, "body.content", "body", "text", "content", "bodyPreview", "uniqueBody.content")
    if isinstance(body, dict):
        body = body.get("content", "")
    if "<" in str(body) and re.search(r"</(p|div|br|html|body)>", str(body), re.I):
        body = _strip_html(body)
    return {"subject": str(_get(d, "subject", "title")), "from": _addr_list(_get(d, "from", "sender", "author")),
            "to": _addr_list(_get(d, "to", "toRecipients", "recipients")), "cc": _addr_list(_get(d, "cc", "ccRecipients")),
            "date": str(_get(d, "date", "receivedDateTime", "sentDateTime", "time", "timestamp")), "body": str(body).strip()}

def _emails_in_file(p: Path) -> list[dict]:
    ext = p.suffix.lower()
    if ext == ".mbox":                                  # Gmail Takeout, Thunderbird, Apple Mail
        import mailbox
        out = []
        for m in mailbox.mbox(str(p)):
            msg = email.message_from_bytes(m.as_bytes(), policy=policy.default)
            part = msg.get_body(preferencelist=("plain", "html"))
            try:
                body = part.get_content() if part else ""
            except Exception:
                body = ""
            if part is not None and part.get_content_type() == "text/html":
                body = _strip_html(body)
            out.append({"subject": str(msg.get("subject", "")), "from": str(msg.get("from", "")), "to": str(msg.get("to", "")),
                        "cc": str(msg.get("cc", "")), "date": str(msg.get("date", "")), "body": body.strip()})
        return out
    if ext == ".msg":                                   # Outlook single message
        import extract_msg  # pip install extract-msg
        m = extract_msg.Message(str(p))
        return [{"subject": m.subject or "", "from": m.sender or "", "to": m.to or "", "cc": m.cc or "",
                 "date": str(m.date or ""), "body": (m.body or "").strip()}]
    if ext in {".json", ".jsonl"}:                      # JSON array, {"value": [...]} (Graph), {"emails": [...]}, or JSON lines
        raw = p.read_text(encoding="utf-8")
        data = [json.loads(l) for l in raw.splitlines() if l.strip()] if ext == ".jsonl" else json.loads(raw)
        if isinstance(data, dict):
            data = data.get("value") or data.get("emails") or data.get("messages") or [data]
        return [_email_from_dict(d) for d in data if isinstance(d, dict)]
    e = load_email(str(p))                              # .eml / .txt
    return [{"subject": e.subject, "from": e.sender, "to": e.to, "cc": e.cc, "date": "", "body": e.body}]

# ---------- meetings: a JSON file can hold many meetings with transcripts ----------
def _transcript_text(t) -> str:
    if isinstance(t, str):
        if t.lstrip().startswith("WEBVTT") or "-->" in t:
            return _read_transcript_text(t)
        return t
    if isinstance(t, dict):
        t = _get(t, "entries", "segments", "utterances", "turns", "lines", "items", default=t)
        if isinstance(t, dict):
            return _transcript_text(_get(t, "content", "text", "transcript"))
    if isinstance(t, list):
        lines = []
        for u in t:
            if isinstance(u, str):
                lines.append(u); continue
            who = _addr_list(_get(u, "speaker", "speakerName", "name", "from", "participant", "author"))
            when = _get(u, "start", "startTime", "offset", "timestamp", "time")
            text = _get(u, "text", "content", "utterance", "message")
            lines.append(f"{'[' + str(when) + '] ' if when else ''}{who + ': ' if who else ''}{text}")
        return "\n".join(lines)
    return ""

def _read_transcript_text(raw: str) -> str:
    lines = []
    for line in raw.splitlines():
        line = line.strip()
        if not line or line == "WEBVTT" or line.isdigit() or "-->" in line:
            continue
        line = re.sub(r"<v\s+([^>]+)>", r"\1: ", line)
        lines.append(re.sub(r"</?[^>]+>", "", line))
    return "\n".join(lines)

def _meetings_in_json(p: Path) -> list[dict]:
    data = json.loads(p.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = data.get("meetings") or data.get("value") or data.get("items") or [data]
    out = []
    for m in data:
        if not isinstance(m, dict):
            continue
        tr = _get(m, "transcript", "transcripts", "transcript_content", "content", "entries", "segments", "utterances")
        if isinstance(tr, list) and tr and isinstance(tr[0], dict) and _get(tr[0], "entries", "segments", "content", default=None) \
                and not _get(tr[0], "speaker", "speakerName", default=None):
            tr = "\n".join(_transcript_text(x) for x in tr)        # several transcripts for one meeting
        text = _transcript_text(tr)
        title = str(_get(m, "title", "subject", "name", "meeting", default=p.stem))
        date = str(_get(m, "date", "start", "startDateTime", "start.dateTime", "startTime"))
        who = _addr_list(_get(m, "attendees", "participants", default=[]))
        header = f"Meeting: {title}\nDate: {date}\nAttendees: {who}\n\n"
        if text.strip():
            out.append({"title": title, "date": date, "text": header + text})
    return out

def load_sources(documents=(), emails=(), messages=(), meetings=(), transcriber=None) -> list[Source]:
    """Each argument is a list of file or folder paths. Folders are walked recursively.
    Mailbox files (.mbox, JSON arrays) and meeting JSON files expand into one source per email / meeting,
    so every citation points at a single email or meeting."""
    def expand(paths):
        for path in paths:
            p = Path(path)
            if p.is_dir():
                yield from sorted(x for x in p.rglob("*") if x.is_file() and not x.name.startswith("."))
            elif p.exists():
                yield p
            else:
                raise FileNotFoundError(path)

    out: list[Source] = []
    for i, p in enumerate(expand(documents), 1):
        out.append(Source(f"DOC{i}", "document", p.name, _read_document(p)))
    n = 0
    for p in expand(emails):
        for e in _emails_in_file(p):
            if not e["body"].strip():
                continue
            n += 1
            txt = f"Subject: {e['subject']}\nFrom: {e['from']}\nTo: {e['to']}\nCc: {e['cc']}\nDate: {e['date']}\n\n{e['body']}"
            out.append(Source(f"EML{n}", "email", e["subject"] or p.name, txt,
                              {"date": e["date"], "subject": e["subject"], "body": e["body"], "file": p.name}))
    for i, p in enumerate(expand(messages), 1):
        out.append(Source(f"MSG{i}", "message", p.name, _read_messages(p)))
    n = 0
    for p in expand(meetings):
        ext = p.suffix.lower()
        if ext in AUDIO_EXT:
            if transcriber is None:
                raise RuntimeError(f"{p.name} is audio/video; pass --transcribe (needs an LLM provider with speech-to-text) "
                                   "or supply the meeting transcript instead.")
            items = [{"title": p.name, "date": "", "text": transcriber(p)}]
        elif ext == ".json":
            items = _meetings_in_json(p)
        else:
            items = [{"title": p.name, "date": "", "text": _read_transcript(p)}]
        for m in items:
            n += 1
            out.append(Source(f"MTG{n}", "meeting", m["title"], m["text"], {"date": m["date"], "file": p.name}))
    return [s for s in out if s.text.strip()]

def drop_draft_copies(em: "EmailUnderReview", sources: list[Source]) -> tuple[list[Source], int]:
    """A whole-mailbox export may contain the email being judged (e.g. in Drafts or Sent).
    It must not count as evidence for itself."""
    norm = lambda x: re.sub(r"\W+", " ", x.lower()).strip()
    draft = norm(em.body)
    keep, dropped = [], 0
    for s in sources:
        other = norm(s.meta.get("body", "")) if s.kind == "email" else ""
        # an earlier save of the draft is a prefix of it; a later copy contains it
        if other and draft and ((len(other) >= 60 and other[:300] in draft) or draft[:300] in other):
            dropped += 1; continue
        keep.append(s)
    return keep, dropped

# ---------- one bundle (zip or folder) holding all grounding data ----------
FOLDER_KINDS = {
    "mailbox": "emails", "inbox": "emails", "archive": "emails", "sent": "emails",
    "documents": "documents", "docs": "documents", "files": "documents",
    "emails": "emails", "email": "emails", "mail": "emails", "thread": "emails",
    "messages": "messages", "chats": "messages", "chat": "messages", "teams": "messages", "slack": "messages", "whatsapp": "messages",
    "meetings": "meetings", "meeting": "meetings", "transcripts": "meetings", "recordings": "meetings",
}

def _guess_kind(p: Path) -> str:
    ext = p.suffix.lower()
    if ext in {".eml", ".mbox", ".msg"}:
        return "emails"
    if ext in {".vtt", ".srt"} or ext in AUDIO_EXT:
        return "meetings"
    if ext == ".json":
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            items = (d.get("meetings") or d.get("value") or d.get("emails") or d.get("messages") or [d]) if isinstance(d, dict) else d
            first = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else {}
            keys = {k.lower() for k in first}
            if keys & {"transcript", "transcripts", "attendees", "participants"}:
                return "meetings"
            if keys & {"subject", "body", "torecipients", "receiveddatetime"}:
                return "emails"
            return "messages"
        except Exception:
            return "documents"
    return "documents"

def split_bundle(path: str, workdir: str | None = None) -> dict[str, list[Path]]:
    """Accepts a .zip or a folder. Files under a top-level folder named documents/, emails/, messages/
    or meetings/ (or a synonym) go to that kind; any other file is classified by its extension."""
    import tempfile, zipfile
    root = Path(path)
    if root.is_file() and root.suffix.lower() == ".zip":
        dest = Path(workdir or tempfile.mkdtemp(prefix="email_judge_"))
        with zipfile.ZipFile(root) as z:
            for m in z.infolist():
                target = (dest / m.filename).resolve()
                if not str(target).startswith(str(dest.resolve())):   # block path traversal
                    raise RuntimeError(f"Unsafe path in zip: {m.filename}")
            z.extractall(dest)
        root = dest
        # a zip often wraps everything in one top folder
        inner = [x for x in root.iterdir() if not x.name.startswith((".", "__MACOSX"))]
        if len(inner) == 1 and inner[0].is_dir() and inner[0].name.lower() not in FOLDER_KINDS:
            root = inner[0]
    if not root.is_dir():
        raise FileNotFoundError(f"Bundle must be a .zip or a folder: {path}")
    out = {"documents": [], "emails": [], "messages": [], "meetings": []}
    for f in sorted(root.rglob("*")):
        if not f.is_file() or any(part.startswith((".", "__MACOSX")) for part in f.relative_to(root).parts):
            continue
        top = f.relative_to(root).parts[0].lower() if len(f.relative_to(root).parts) > 1 else ""
        out[FOLDER_KINDS.get(top) or _guess_kind(f)].append(f)
    return out
