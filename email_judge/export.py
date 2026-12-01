"""Export grounding data (emails, chats, meeting transcripts) into the folder layout email_judge reads.

    <out>/emails/mailbox.json            [{"subject","from","to","cc","date","body"}, ...]
    <out>/messages/<chat-name>.json      [{"from","time","text"}, ...]   one chat per file, oldest first
    <out>/meetings/meetings.json         {"meetings": [{"title","start","attendees","transcript"}, ...]}

Sources: Microsoft Graph (Microsoft 365 work account), an .mbox file (e.g. Gmail Google Takeout),
IMAP (e.g. Gmail with an app password) and folders of .eml/.msg files (Outlook drag-and-drop).
Running a second export into the same folder merges with what is already there.

PRIVACY: an export contains work data (mail, chats, meeting transcripts). Keep it on a managed
device, share it only with people allowed to see the originals, delete it when no longer needed and
follow your organisation's data-handling policy. This module writes nothing except inside the output
folder (and the .zip only when you ask for one); it stores no tokens or passwords.

Usage:  python -m email_judge.export graph --since 2026-09-01 --out grounding --zip
"""
from __future__ import annotations

import argparse
import email
import imaplib
import json
import mailbox
import os
import re
import sys
import time
import zipfile
from datetime import date, datetime, timedelta, timezone
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote, urlencode

from .loaders import _emails_in_file, _strip_html

GRAPH = "https://graph.microsoft.com/v1.0"
GRAPH_SCOPES = ["Mail.Read", "Chat.Read", "Calendars.Read", "OnlineMeetings.Read",
                "OnlineMeetingTranscript.Read.All"]
_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


# ---------------------------------------------------------------- dates
def _parse_dt(v) -> datetime | None:
    """ISO 8601 (incl. 'Z' and 7-digit Graph fractions) or RFC 2822 -> aware UTC datetime, else None."""
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.replace(tzinfo=timezone.utc) if v.tzinfo is None else v.astimezone(timezone.utc)
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day, tzinfo=timezone.utc)
    s = str(v).strip()
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?)?\s*(Z|[+-]\d{2}:?\d{2})?$", s)
    if m:
        y, mo, d, hh, mi, ss, tz = m.groups()
        dt = datetime(int(y), int(mo), int(d), int(hh or 0), int(mi or 0), int(ss or 0))
        if tz and tz != "Z":
            sign = 1 if tz[0] == "+" else -1
            tz = tz[1:].replace(":", "")
            dt -= sign * timedelta(hours=int(tz[:2]), minutes=int(tz[2:]))
        return dt.replace(tzinfo=timezone.utc)
    try:
        dt = parsedate_to_datetime(s)
    except (TypeError, ValueError, IndexError):
        return None
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _iso(v) -> str:
    dt = _parse_dt(v)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else str(v or "")


def _bounds(since, until):
    """since: start of that day (inclusive). until: a YYYY-MM-DD/date includes that whole day; a datetime is exclusive."""
    lo = _parse_dt(since)
    hi = _parse_dt(until)
    if hi is not None and (isinstance(until, date) and not isinstance(until, datetime)
                           or isinstance(until, str) and len(until.strip()) == 10):
        hi += timedelta(days=1)
    if lo and hi and lo >= hi:
        raise ValueError("--since must be before --until")
    return lo, hi


def _in_range(v, lo, hi) -> bool:
    dt = _parse_dt(v)
    if dt is None:
        return lo is None and hi is None
    return (lo is None or dt >= lo) and (hi is None or dt < hi)


def _z(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- writing / merging
def _text(html_or_text: str, content_type: str = "") -> str:
    s = html_or_text or ""
    if content_type.lower() == "html" or re.search(r"</?(p|div|br|span|html|body|at|attachment)\b", s, re.I):
        s = _strip_html(s)
    s = s.replace("\r\n", "\n").replace("\xa0", " ")
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r" *\n *", "\n", s)
    return re.sub(r"\n{3,}", "\n\n", s).strip()


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        raise RuntimeError(f"{path} exists but is not valid JSON; move it away or pick another --out folder.")


def _email_key(e: dict) -> tuple:
    norm = lambda s: re.sub(r"\s+", " ", str(s or "")).strip().lower()
    return norm(e.get("subject")), _iso(e.get("date")), norm(e.get("from"))


def _merge_emails(out_dir, emails: list) -> tuple:
    """Merge into <out>/emails/mailbox.json, dedupe by subject+date+from, sort by date. Returns (added, total)."""
    path = Path(out_dir) / "emails" / "mailbox.json"
    existing = _read_json(path, [])
    if isinstance(existing, dict):
        existing = existing.get("emails") or existing.get("value") or []
    seen, merged, added = set(), [], 0
    for i, e in enumerate(list(existing) + list(emails)):
        rec = {k: str(e.get(k) or "") for k in ("subject", "from", "to", "cc", "date", "body")}
        rec["date"] = _iso(rec["date"])
        key = _email_key(rec)
        if key in seen:
            continue
        seen.add(key)
        merged.append(rec)
        added += i >= len(existing)
    merged.sort(key=lambda r: (_parse_dt(r["date"]) or datetime.min.replace(tzinfo=timezone.utc)))
    _write_json(path, merged)
    return added, len(merged)


def _safe_name(name: str, used: set) -> str:
    base = re.sub(r"[^\w.\- ]+", "_", name, flags=re.UNICODE).strip(" ._") or "chat"
    base = re.sub(r"[\s_]+", "_", base)[:80].strip("_") or "chat"
    cand, n = base, 2
    while cand.lower() in used:
        cand, n = f"{base}_{n}", n + 1
    used.add(cand.lower())
    return cand


def _merge_chat(path: Path, msgs: list) -> int:
    existing = _read_json(path, [])
    if isinstance(existing, dict):
        existing = existing.get("messages", [])
    seen, out = set(), []
    for m in list(existing) + list(msgs):
        rec = {"from": str(m.get("from") or ""), "time": _iso(m.get("time")), "text": str(m.get("text") or "")}
        key = (rec["from"], rec["time"], rec["text"])
        if key not in seen:
            seen.add(key)
            out.append(rec)
    out.sort(key=lambda r: (_parse_dt(r["time"]) or datetime.min.replace(tzinfo=timezone.utc)))
    _write_json(path, out)
    return len(out)


def _merge_meetings(out_dir, meetings: list) -> int:
    path = Path(out_dir) / "meetings" / "meetings.json"
    existing = _read_json(path, {"meetings": []})
    if isinstance(existing, list):
        existing = {"meetings": existing}
    by_key = {}
    for m in list(existing.get("meetings", [])) + list(meetings):
        by_key[(str(m.get("title", "")), _iso(m.get("start")))] = m   # newer export wins
    out = sorted(by_key.values(), key=lambda m: (_parse_dt(m.get("start")) or datetime.min.replace(tzinfo=timezone.utc)))
    _write_json(path, {"meetings": out})
    return len(out)


# ---------------------------------------------------------------- MIME messages (mbox / IMAP / .eml)
def _hdr(msg, name: str) -> str:
    v = msg.get(name)
    if v is None:
        return ""
    try:
        s = str(make_header(decode_header(str(v))))
    except Exception:
        s = str(v)
    return re.sub(r"\s+", " ", s).strip()


def _decode_part(part) -> str:
    payload = part.get_payload(decode=True)
    if payload is None:
        p = part.get_payload()
        return p if isinstance(p, str) else ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def _body_of(msg) -> str:
    plain = html = None
    for part in msg.walk():
        if part.is_multipart() or "attachment" in str(part.get("Content-Disposition", "")).lower():
            continue
        ct = part.get_content_type()
        if ct == "text/plain" and plain is None:
            plain = _decode_part(part)
        elif ct == "text/html" and html is None:
            html = _decode_part(part)
    if plain is not None and plain.strip():
        return _text(plain, "text")
    return _text(html or "", "html")


def _mime_to_dict(msg) -> dict:
    return {"subject": _hdr(msg, "Subject"), "from": _hdr(msg, "From"), "to": _hdr(msg, "To"),
            "cc": _hdr(msg, "Cc"), "date": _iso(_hdr(msg, "Date")), "body": _body_of(msg)}


def _wanted(e: dict, lo, hi, only) -> bool:
    if (lo or hi) and not _in_range(e["date"], lo, hi):
        return False
    if only:
        hay = " ".join((e["from"], e["to"], e["cc"])).lower()
        return any(a.lower() in hay for a in only)
    return True


# ---------------------------------------------------------------- 2. mbox
def export_mbox(mbox_path, out_dir, since=None, until=None, max_emails=None, only_addresses=None) -> dict:
    """.mbox (Gmail Google Takeout, Thunderbird, Apple Mail) -> <out>/emails/mailbox.json."""
    p = Path(mbox_path)
    if not p.is_file():
        raise FileNotFoundError(f"File not found: {mbox_path}")
    lo, hi = _bounds(since, until)
    emails, warnings, skipped = [], [], 0
    box = mailbox.mbox(str(p), create=False)
    try:
        for i, m in enumerate(box):
            try:
                e = _mime_to_dict(email.message_from_bytes(m.as_bytes()))
            except Exception as ex:   # one broken message must not stop the export
                warnings.append(f"message {i + 1}: could not parse ({ex})")
                continue
            if not _wanted(e, lo, hi, only_addresses):
                skipped += 1
                continue
            emails.append(e)
            if max_emails and len(emails) >= max_emails:
                break
    finally:
        box.close()
    added, total = _merge_emails(out_dir, emails)
    return {"emails": added, "emails_total": total, "skipped": skipped, "warnings": warnings}


# ---------------------------------------------------------------- 3. IMAP
def _imap_quote(name: str) -> str:
    if name.startswith('"') or re.fullmatch(r"[\w./-]+", name):
        return name
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _imap_date(dt: datetime) -> str:
    return f"{dt.day:02d}-{_MONTHS[dt.month - 1]}-{dt.year}"


def export_imap(host, user, password, out_dir, mailboxes=("INBOX",), since=None, max_emails=2000, port=993,
                imap_factory=None, until=None) -> dict:
    """Read-only IMAP export (e.g. Gmail: host imap.gmail.com, app password, mailboxes INBOX and "[Gmail]/Sent Mail")."""
    lo, hi = _bounds(since, until)
    factory = imap_factory or (lambda h, p: imaplib.IMAP4_SSL(h, p))
    try:
        conn = factory(host, port)
    except OSError as ex:
        raise RuntimeError(f"Could not connect to IMAP server {host}:{port} ({ex}).")
    emails, warnings = [], []
    try:
        try:
            conn.login(user, password)
        except imaplib.IMAP4.error:
            raise RuntimeError(f"IMAP sign-in failed for {user} on {host}: check the user name and app password "
                               "(Gmail needs 2-step verification and an app password).")
        for mb in mailboxes:
            typ, _ = conn.select(_imap_quote(mb), readonly=True)
            if typ != "OK":
                warnings.append(f"mailbox {mb!r} not found or not readable; skipped")
                continue
            crit = []
            if lo:
                crit += ["SINCE", _imap_date(lo)]
            if hi:
                crit += ["BEFORE", _imap_date(hi + timedelta(days=1) if hi.time() != datetime.min.time() else hi)]
            typ, data = conn.search(None, *(crit or ["ALL"]))
            if typ != "OK":
                warnings.append(f"search failed in {mb!r}; skipped")
                continue
            ids = (data[0] or b"").split() if data else []
            for num in reversed(ids):                      # newest first so max_emails keeps the latest
                if max_emails and len(emails) >= max_emails:
                    break
                num = num.decode() if isinstance(num, bytes) else str(num)
                typ, resp = conn.fetch(num, "(BODY.PEEK[])")
                raw = next((x[1] for x in (resp or []) if isinstance(x, tuple) and len(x) > 1), None)
                if typ != "OK" or raw is None:
                    warnings.append(f"{mb}: message {num} could not be fetched")
                    continue
                try:
                    e = _mime_to_dict(email.message_from_bytes(raw))
                except Exception as ex:
                    warnings.append(f"{mb}: message {num} could not be parsed ({ex})")
                    continue
                if _wanted(e, lo, hi, None):
                    emails.append(e)
    finally:
        try:
            conn.logout()
        except Exception:
            pass
    added, total = _merge_emails(out_dir, emails)
    return {"emails": added, "emails_total": total, "warnings": warnings}


# ---------------------------------------------------------------- 4. .eml / .msg files
def export_files(paths, out_dir) -> dict:
    """Files or folders of .eml/.msg (Outlook drag-and-drop) -> <out>/emails/mailbox.json."""
    if isinstance(paths, (str, Path)):
        paths = [paths]
    files = []
    for path in paths:
        p = Path(path)
        if p.is_dir():
            files += sorted(x for x in p.rglob("*") if x.is_file() and x.suffix.lower() in {".eml", ".msg"})
        elif p.is_file():
            files.append(p)
        else:
            raise FileNotFoundError(f"File not found: {path}")
    out_res = Path(out_dir).resolve()
    emails, warnings = [], []
    for f in files:
        if out_res in f.resolve().parents:
            continue
        try:
            items = _emails_in_file(f)
        except ImportError:
            warnings.append(f"{f.name}: reading .msg needs 'pip install extract-msg'; skipped")
            continue
        except Exception as ex:
            warnings.append(f"{f.name}: could not be read ({ex})")
            continue
        for e in items:
            if not e.get("date") and f.suffix.lower() == ".eml":
                e["date"] = _hdr(email.message_from_bytes(f.read_bytes()), "Date")
            e["date"] = _iso(e.get("date"))
            emails.append(e)
    if not files:
        warnings.append("no .eml or .msg files found")
    added, total = _merge_emails(out_dir, emails)
    return {"emails": added, "emails_total": total, "files": len(files), "warnings": warnings}


# ---------------------------------------------------------------- 5. zip
def make_zip(out_dir, zip_path) -> dict:
    root = Path(out_dir)
    if not root.is_dir():
        raise FileNotFoundError(f"Folder not found: {out_dir}")
    zp = Path(zip_path)
    zp.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with zipfile.ZipFile(zp, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(root.rglob("*")):
            if f.is_file() and f.resolve() != zp.resolve() and not f.name.endswith(".part"):
                z.write(f, f.relative_to(root).as_posix())
                n += 1
    return {"files": n, "zip": str(zp)}


# ---------------------------------------------------------------- 1. Microsoft Graph
class GraphError(RuntimeError):
    def __init__(self, status: int, url: str, detail: str = ""):
        self.status = status
        super().__init__(f"Graph returned {status} for {url.split('?')[0]}{': ' + detail if detail else ''}")


def _urllib_http(method, url, headers):
    import urllib.error
    import urllib.request
    req = urllib.request.Request(url, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, dict(r.headers.items()), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers.items()) if e.headers else {}, e.read() or b""


class _Graph:
    def __init__(self, token, http=None, sleep=time.sleep, retries=3):
        self.token, self.http, self.sleep, self.retries = token, http or _urllib_http, sleep, retries

    def raw(self, url, extra_headers=None) -> bytes:
        if not url.startswith("http"):
            url = GRAPH + url
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}
        headers.update(extra_headers or {})
        for attempt in range(self.retries + 1):
            try:
                status, rh, body = self.http("GET", url, headers)
            except OSError as ex:
                if attempt == self.retries:
                    raise RuntimeError(f"Could not reach Microsoft Graph ({ex}). Check your network connection.")
                self.sleep(2 ** attempt)
                continue
            if 200 <= status < 300:
                return body or b""
            if (status == 429 or status >= 500) and attempt < self.retries:
                ra = {k.lower(): v for k, v in (rh or {}).items()}.get("retry-after")
                try:
                    wait = float(ra) if ra is not None else 2 ** attempt
                except ValueError:
                    wait = 2 ** attempt
                self.sleep(min(max(wait, 0), 120))
                continue
            if status == 401:
                raise RuntimeError("Microsoft Graph rejected the sign-in (401): the access token is invalid or expired. "
                                   "Get a new token or sign in again.")
            detail = ""
            try:
                detail = json.loads(body or b"{}").get("error", {}).get("message", "")
            except (ValueError, AttributeError):
                pass
            raise GraphError(status, url, detail)
        raise GraphError(429, url, "still throttled after retries")

    def get(self, url, extra_headers=None) -> dict:
        body = self.raw(url, extra_headers)
        return json.loads(body.decode("utf-8")) if body else {}

    def pages(self, url, extra_headers=None, limit=None):
        """Yield items across @odata.nextLink pages."""
        n = 0
        while url:
            data = self.get(url, extra_headers)
            for item in data.get("value", []):
                yield item
                n += 1
                if limit and n >= limit:
                    return
            url = data.get("@odata.nextLink")


def _qs(params: dict) -> str:
    return urlencode(params, quote_via=quote, safe="$,'():/")


def get_graph_token(token=None) -> str:
    """Token from the argument, env GRAPH_TOKEN, or an msal device-code sign-in (EMAIL_JUDGE_CLIENT_ID)."""
    if token:
        return token
    if os.environ.get("GRAPH_TOKEN"):
        return os.environ["GRAPH_TOKEN"]
    client_id = os.environ.get("EMAIL_JUDGE_CLIENT_ID")
    try:
        import msal  # optional
    except ImportError:
        msal = None
    if msal is None or not client_id:
        raise RuntimeError(
            "No Microsoft Graph access token. Either (1) pass a token, (2) set the environment variable GRAPH_TOKEN, "
            "or (3) pip install msal and set EMAIL_JUDGE_CLIENT_ID (an app registration your admin approved; optional "
            "EMAIL_JUDGE_TENANT) to sign in with a device code.")
    tenant = os.environ.get("EMAIL_JUDGE_TENANT", "organizations")
    app = msal.PublicClientApplication(client_id, authority=f"https://login.microsoftonline.com/{tenant}")
    scopes = [f"https://graph.microsoft.com/{s}" for s in GRAPH_SCOPES]
    flow = app.initiate_device_flow(scopes=scopes)
    if "user_code" not in flow:
        raise RuntimeError(f"Sign-in failed: {flow.get('error_description') or flow.get('error') or 'unknown error'}")
    print(flow["message"], file=sys.stderr, flush=True)
    result = app.acquire_token_by_device_flow(flow)
    if "access_token" not in result:
        raise RuntimeError(f"Sign-in failed: {result.get('error_description') or result.get('error') or 'unknown error'}")
    return result["access_token"]


def _person(r) -> str:
    ea = (r or {}).get("emailAddress") or {}
    name, addr = (ea.get("name") or "").strip(), (ea.get("address") or "").strip()
    if name and addr and name.lower() != addr.lower():
        return f"{name} <{addr}>"
    return name or addr


def _graph_mail(g, out_dir, lo, hi, max_emails, folders, warnings) -> tuple:
    sel = "subject,from,toRecipients,ccRecipients,receivedDateTime,sentDateTime,body"
    params = {"$select": sel, "$top": "50"}
    flt = []
    if lo:
        flt.append(f"receivedDateTime ge {_z(lo)}")
    if hi:
        flt.append(f"receivedDateTime lt {_z(hi)}")
    if flt:
        params["$filter"] = " and ".join(flt)
    hdrs = {"Prefer": 'outlook.body-content-type="text"'}
    seen, emails = set(), []
    for folder in folders:
        if max_emails and len(emails) >= max_emails:
            break
        url = f"/me/mailFolders/{quote(folder, safe='')}/messages?{_qs(params)}"
        try:
            for m in g.pages(url, hdrs):
                if m.get("id") in seen:
                    continue
                seen.add(m.get("id"))
                when = m.get("receivedDateTime") or m.get("sentDateTime")
                if (lo or hi) and not _in_range(when, lo, hi):
                    continue
                body = m.get("body") or {}
                emails.append({"subject": m.get("subject") or "", "from": _person(m.get("from")),
                               "to": ", ".join(_person(r) for r in m.get("toRecipients") or []),
                               "cc": ", ".join(_person(r) for r in m.get("ccRecipients") or []),
                               "date": _iso(when), "body": _text(body.get("content", ""), body.get("contentType", ""))})
                if max_emails and len(emails) >= max_emails:
                    break
        except GraphError as ex:
            warnings.append(f"mail folder {folder!r}: {ex}")
    return _merge_emails(out_dir, emails)


def _graph_chats(g, out_dir, lo, hi, max_chats, max_msgs, warnings) -> tuple:
    used = set()
    n_chats = n_msgs = 0
    try:
        chats = list(g.pages(f"/me/chats?{_qs({'$expand': 'members', '$top': '50'})}", limit=max_chats))
    except GraphError as ex:
        warnings.append(f"chats: {ex}")
        return 0, 0
    for c in chats:
        cid = c.get("id", "")
        members = [m.get("displayName") for m in c.get("members") or [] if m.get("displayName")]
        name = c.get("topic") or (", ".join(members[:4]) + (" +more" if len(members) > 4 else "")) or cid
        msgs = []
        try:
            url = f"/chats/{quote(cid, safe='')}/messages?{_qs({'$top': '50', '$orderby': 'createdDateTime desc'})}"
            for m in g.pages(url, limit=max_msgs):
                created = m.get("createdDateTime")
                if lo and _parse_dt(created) and _parse_dt(created) < lo:
                    break                                   # newest first: everything after is older
                if m.get("messageType", "message") != "message" or m.get("deletedDateTime"):
                    continue
                if hi and not _in_range(created, None, hi):
                    continue
                body = m.get("body") or {}
                text = _text(body.get("content", ""), body.get("contentType", ""))
                if not text:
                    continue
                who = ((m.get("from") or {}).get("user") or (m.get("from") or {}).get("application") or {})
                msgs.append({"from": who.get("displayName") or "?", "time": _iso(created), "text": text})
        except GraphError as ex:
            warnings.append(f"chat {name!r}: {ex}")
            continue
        if not msgs:
            continue
        _merge_chat(Path(out_dir) / "messages" / f"{_safe_name(name, used)}.json", msgs)
        n_chats += 1
        n_msgs += len(msgs)
    return n_chats, n_msgs


def parse_vtt(raw: str) -> list:
    """Teams WebVTT -> [{"speaker","start","text"}]. Handles '<v Name>text</v>', cue ids and multi-line cues."""
    out = []
    for block in re.split(r"\n\s*\n", raw.replace("\r\n", "\n")):
        lines = [l.strip() for l in block.split("\n") if l.strip()]
        t = next((k for k, l in enumerate(lines) if "-->" in l), None)
        if t is None:
            continue                                        # WEBVTT header, NOTE or STYLE block
        start = lines[t].split("-->")[0].strip().split(".")[0]
        speaker, texts = "", []
        for line in lines[t + 1:]:
            m = re.match(r"<v(?:\.[^\s>]*)?\s+([^>]+)>(.*)$", line)
            if m:
                speaker, line = m.group(1).strip(), m.group(2)
            line = re.sub(r"</?[^>]+>", "", line).strip()
            if line:
                texts.append(line)
        if texts:
            out.append({"speaker": speaker, "start": start, "text": " ".join(texts)})
    return out


def _graph_meetings(g, out_dir, lo, hi, keep_without, warnings) -> tuple:
    now = datetime.now(timezone.utc)
    lo = lo or now - timedelta(days=90)
    hi = hi or now + timedelta(days=1)
    params = {"startDateTime": _z(lo), "endDateTime": _z(hi),
              "$select": "subject,start,end,attendees,onlineMeeting,isOnlineMeeting", "$top": "50"}
    try:
        events = list(g.pages(f"/me/calendarView?{_qs(params)}", {"Prefer": 'outlook.timezone="UTC"'}))
    except GraphError as ex:
        warnings.append(f"calendar: {ex}")
        return 0, 0
    join_count = {}
    for e in events:
        ju = ((e.get("onlineMeeting") or {}).get("joinUrl") or "")
        if ju:
            join_count[ju] = join_count.get(ju, 0) + 1
    cache = {}
    meetings, n_tr = [], 0
    for e in events:
        title = e.get("subject") or "(no title)"
        start = _iso((e.get("start") or {}).get("dateTime"))
        end = _parse_dt((e.get("end") or {}).get("dateTime"))
        attendees = [(a.get("emailAddress") or {}).get("name") or (a.get("emailAddress") or {}).get("address", "")
                     for a in e.get("attendees") or []]
        ju = (e.get("onlineMeeting") or {}).get("joinUrl") or ""
        transcript = []
        if ju:
            try:
                if ju not in cache:
                    flt = "JoinWebUrl eq '" + ju.replace("'", "''") + "'"
                    found = g.get(f"/me/onlineMeetings?$filter={quote(flt, safe='')}").get("value", [])
                    mid = found[0]["id"] if found else None
                    cache[ju] = (mid, list(g.pages(f"/me/onlineMeetings/{quote(mid, safe='')}/transcripts")) if mid else [])
                mid, trs = cache[ju]
                if join_count.get(ju, 0) > 1:               # recurring series: keep this occurrence's transcripts
                    s0 = _parse_dt(start)
                    trs = [t for t in trs if not t.get("createdDateTime") or not s0 or
                           s0 - timedelta(hours=1) <= _parse_dt(t["createdDateTime"]) <= (end or s0) + timedelta(hours=24)]
                for t in trs:
                    raw = g.raw(f"/me/onlineMeetings/{quote(mid, safe='')}/transcripts/{quote(t['id'], safe='')}"
                                f"/content?$format=text/vtt", {"Accept": "text/vtt"})
                    transcript += parse_vtt(raw.decode("utf-8", errors="replace"))
                    n_tr += 1
            except GraphError as ex:
                warnings.append(f"meeting {title!r} ({start[:10]}): transcript not available: {ex}")
        if transcript or keep_without:
            meetings.append({"title": title, "start": start, "attendees": attendees, "transcript": transcript})
    if meetings:
        _merge_meetings(out_dir, meetings)
    return len(meetings), n_tr


def export_graph(out_dir, token=None, since=None, until=None, max_emails=2000, folders=("inbox", "sentitems"),
                 include_chats=True, max_chats=50, max_chat_messages=500, include_meetings=True, http=None,
                 keep_without_transcript=False, sleep=time.sleep) -> dict:
    """Microsoft 365 (work account) mail, Teams chats and meeting transcripts via Microsoft Graph."""
    lo, hi = _bounds(since, until)
    g = _Graph(get_graph_token(token), http=http, sleep=sleep)
    warnings = []
    counts = {"emails": 0, "emails_total": 0, "chats": 0, "chat_messages": 0, "meetings": 0, "transcripts": 0}
    if max_emails != 0 and folders:
        counts["emails"], counts["emails_total"] = _graph_mail(g, out_dir, lo, hi, max_emails, folders, warnings)
    if include_chats:
        counts["chats"], counts["chat_messages"] = _graph_chats(g, out_dir, lo, hi, max_chats, max_chat_messages, warnings)
    if include_meetings:
        counts["meetings"], counts["transcripts"] = _graph_meetings(g, out_dir, lo, hi, keep_without_transcript, warnings)
    counts["warnings"] = warnings
    return counts


# ---------------------------------------------------------------- 7. CLI
def _day(s: str) -> str:
    try:
        datetime.strptime(s, "%Y-%m-%d")
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD, got {s!r}")
    return s


def _summary(out: str, counts: dict) -> str:
    parts = []
    if "emails" in counts:
        parts.append(f"{counts['emails']} new emails ({counts.get('emails_total', counts['emails'])} in mailbox.json)")
    if "chats" in counts:
        parts.append(f"{counts['chats']} chats ({counts['chat_messages']} messages)")
    if "meetings" in counts:
        parts.append(f"{counts['meetings']} meetings ({counts['transcripts']} transcripts)")
    lines = [f"Exported to {out}/: " + ", ".join(parts)]
    w = counts.get("warnings") or []
    if w:
        lines.append(f"{len(w)} warning(s):")
        lines += [f"  - {x}" for x in w[:10]]
        if len(w) > 10:
            lines.append(f"  ... and {len(w) - 10} more")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m email_judge.export",
                                 description="Export grounding data for email_judge. Exports contain work data: keep "
                                             "them on a managed device and follow your organisation's data policy.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p, until=True):
        p.add_argument("--out", default="grounding", help="output folder (default: grounding)")
        p.add_argument("--since", type=_day, help="YYYY-MM-DD, inclusive")
        if until:
            p.add_argument("--until", type=_day, help="YYYY-MM-DD, inclusive")
        p.add_argument("--zip", nargs="?", const="", default=None, metavar="PATH",
                       help="also write a .zip (default <out>.zip)")

    g = sub.add_parser("graph", help="Microsoft 365 mail, Teams chats and meeting transcripts (Microsoft Graph)")
    common(g)
    g.add_argument("--max-emails", type=int, default=2000)
    g.add_argument("--folder", action="append", help="mail folder (repeatable; default inbox and sentitems)")
    g.add_argument("--no-chats", action="store_true")
    g.add_argument("--max-chats", type=int, default=50)
    g.add_argument("--max-chat-messages", type=int, default=500)
    g.add_argument("--no-meetings", action="store_true")
    g.add_argument("--keep-meetings-without-transcript", action="store_true")

    m = sub.add_parser("mbox", help=".mbox file, e.g. Gmail Google Takeout")
    m.add_argument("mbox")
    common(m)
    m.add_argument("--max-emails", type=int)
    m.add_argument("--only", action="append", metavar="ADDRESS", help="keep emails involving this address (repeatable)")

    i = sub.add_parser("imap", help="IMAP mailbox, e.g. Gmail with an app password (read-only)")
    common(i)
    i.add_argument("--host", required=True, help="e.g. imap.gmail.com")
    i.add_argument("--port", type=int, default=993)
    i.add_argument("--user", required=True)
    i.add_argument("--password-env", default="IMAP_PASSWORD",
                   help="NAME of the environment variable holding the password (default IMAP_PASSWORD)")
    i.add_argument("--mailbox", action="append", help='repeatable; default INBOX. Gmail sent: "[Gmail]/Sent Mail"')
    i.add_argument("--max-emails", type=int, default=2000)

    f = sub.add_parser("files", help=".eml/.msg files or folders (Outlook drag-and-drop)")
    f.add_argument("paths", nargs="+")
    f.add_argument("--out", default="grounding")
    f.add_argument("--zip", nargs="?", const="", default=None, metavar="PATH")

    a = ap.parse_args(argv)
    try:
        if a.cmd == "graph":
            counts = export_graph(a.out, since=a.since, until=a.until, max_emails=a.max_emails,
                                  folders=tuple(a.folder or ("inbox", "sentitems")), include_chats=not a.no_chats,
                                  max_chats=a.max_chats, max_chat_messages=a.max_chat_messages,
                                  include_meetings=not a.no_meetings,
                                  keep_without_transcript=a.keep_meetings_without_transcript)
        elif a.cmd == "mbox":
            counts = export_mbox(a.mbox, a.out, since=a.since, until=a.until, max_emails=a.max_emails,
                                 only_addresses=a.only)
        elif a.cmd == "imap":
            pw = os.environ.get(a.password_env)
            if not pw:
                raise RuntimeError(f"Set the environment variable {a.password_env} to your IMAP (app) password.")
            counts = export_imap(a.host, a.user, pw, a.out, mailboxes=tuple(a.mailbox or ("INBOX",)),
                                 since=a.since, until=a.until, max_emails=a.max_emails, port=a.port)
        else:
            counts = export_files(a.paths, a.out)
        print(_summary(a.out, counts))
        if a.zip is not None:
            z = make_zip(a.out, a.zip or str(Path(a.out)) + ".zip")
            print(f"Wrote {z['zip']} ({z['files']} files)")
    except FileNotFoundError as ex:
        print(f"error: {ex.args[0] if ex.args else ex}", file=sys.stderr)
        return 2
    except (RuntimeError, ValueError, OSError, imaplib.IMAP4.error) as ex:
        print(f"error: {ex}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
