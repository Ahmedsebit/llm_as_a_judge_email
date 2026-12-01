"""Run: python -m pytest -q tests/test_export.py   (or python tests/test_export.py)"""
import imaplib, json, os, shutil, sys
from pathlib import Path
from urllib.parse import unquote
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from email_judge import export as ex
from email_judge.loaders import split_bundle, load_sources

WORK = Path(__file__).resolve().parent / "_export_work"     # scratch space inside the project, removed afterwards


def _dir(name):
    d = WORK / name
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    return d


def teardown_module(module=None):
    shutil.rmtree(WORK, ignore_errors=True)


def _sources(path, workdir=None):
    b = split_bundle(str(path), workdir=str(workdir) if workdir else None)
    return load_sources(b["documents"], b["emails"], b["messages"], b["meetings"])


# ---------------------------------------------------------------- fake Microsoft Graph
VTT = (b"WEBVTT\n\n0a1b/12-0\n00:00:01.000 --> 00:00:05.000\n<v Ahmed>We are targeting 15 January.</v>\n\n"
       b"0a1b/13-0\n00:00:20.000 --> 00:00:24.000\n<v Brian Otieno>Yes, I will share the integration checklist by Friday.</v>\n")


def _msg(i, subj, when, body, ctype="text"):
    return {"id": i, "subject": subj, "receivedDateTime": when, "body": {"contentType": ctype, "content": body},
            "from": {"emailAddress": {"name": "Grace Wanjiru", "address": "grace@clientco.com"}},
            "toRecipients": [{"emailAddress": {"name": "Ahmed", "address": "ahmed@us.com"}}], "ccRecipients": []}


class FakeGraph:
    def __init__(self):
        self.calls, self.throttled = [], False

    def __call__(self, method, url, headers):
        self.calls.append((url, headers))
        assert method == "GET" and headers["Authorization"] == "Bearer T"
        u = unquote(url)
        ok = lambda d: (200, {}, json.dumps(d).encode())
        if "/mailFolders/inbox/messages" in u:
            assert headers.get("Prefer") == 'outlook.body-content-type="text"'
            if "page=2" not in u:
                assert "receivedDateTime ge 2026-11-01T00:00:00Z and receivedDateTime lt 2026-12-01T00:00:00Z" in u
                return ok({"value": [_msg("m1", "Pricing", "2026-11-20T09:00:00Z", "Price stays the same next year."),
                                     _msg("m2", "Old", "2026-10-01T09:00:00Z", "outside the window")],
                           "@odata.nextLink": "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages?page=2"})
            if not self.throttled:
                self.throttled = True
                return 429, {"Retry-After": "7"}, b""
            return ok({"value": [_msg("m3", "Launch", "2026-11-21T10:00:00Z",
                                      "<html><body><p>Launch is a <b>target</b>,</p><div>not confirmed.</div></body></html>",
                                      "html")]})
        if "/mailFolders/sentitems/messages" in u:
            return ok({"value": [_msg("m1", "Pricing", "2026-11-20T09:00:00Z", "Price stays the same next year.")]})
        if u.startswith("https://graph.microsoft.com/v1.0/me/chats"):
            return ok({"value": [
                {"id": "19:a", "topic": "Project Phoenix"},
                {"id": "19:b", "topic": None, "members": [{"displayName": "Secret Person"}]},
                {"id": "19:c", "topic": None, "members": [{"displayName": "Kevin"}, {"displayName": "Ahmed"}]}]})
        if "/chats/19:b/messages" in u:
            return 403, {}, json.dumps({"error": {"message": "Forbidden"}}).encode()
        if "/chats/19:a/messages" in u:
            return ok({"value": [
                {"messageType": "message", "createdDateTime": "2026-11-22T08:00:00.1234567Z",
                 "from": {"user": {"displayName": "Ahmed"}}, "body": {"contentType": "html",
                 "content": "<p>Phoenix go-live <at id=\"0\">Kevin</at> is <b>15 January</b></p>"}},
                {"messageType": "systemEventMessage", "createdDateTime": "2026-11-21T08:00:00Z", "body": {"content": "x"}},
                {"messageType": "message", "deletedDateTime": "2026-11-21T09:00:00Z", "createdDateTime": "2026-11-21T07:00:00Z",
                 "from": {"user": {"displayName": "Ahmed"}}, "body": {"content": "deleted text"}},
                {"messageType": "message", "createdDateTime": "2026-11-20T08:00:00Z",
                 "from": {"user": {"displayName": "Kevin"}}, "body": {"contentType": "text", "content": "First message"}},
                {"messageType": "message", "createdDateTime": "2026-10-02T08:00:00Z",
                 "from": {"user": {"displayName": "Kevin"}}, "body": {"content": "too old"}}]})
        if "/chats/19:c/messages" in u:
            return ok({"value": [{"messageType": "message", "createdDateTime": "2026-11-23T08:00:00Z",
                                  "from": {"user": {"displayName": "Kevin"}}, "body": {"content": "Van booked."}}]})
        if "/me/calendarView" in u:
            assert "startDateTime=2026-11-01T00:00:00Z" in u
            return ok({"value": [
                {"subject": "Pilot review", "start": {"dateTime": "2026-11-24T13:00:00.0000000"},
                 "end": {"dateTime": "2026-11-24T14:00:00.0000000"}, "isOnlineMeeting": True,
                 "onlineMeeting": {"joinUrl": "https://teams.microsoft.com/l/meetup-join/abc"},
                 "attendees": [{"emailAddress": {"name": "Grace Wanjiru", "address": "grace@clientco.com"}}]},
                {"subject": "Lunch", "start": {"dateTime": "2026-11-25T12:00:00.0000000"}, "attendees": []}]})
        if "/me/onlineMeetings?$filter=" in u:
            assert "JoinWebUrl eq 'https://teams.microsoft.com/l/meetup-join/abc'" in u
            return ok({"value": [{"id": "MTG-1"}]})
        if u.endswith("/me/onlineMeetings/MTG-1/transcripts"):
            return ok({"value": [{"id": "T1", "createdDateTime": "2026-11-24T14:00:00Z"}]})
        if "/transcripts/T1/content" in u and "$format=text/vtt" in u:
            return 200, {"Content-Type": "text/vtt"}, VTT
        return 404, {}, b"{}"


def test_graph_export_and_reload():
    out = _dir("graph")
    fake, slept = FakeGraph(), []
    c = ex.export_graph(out, token="T", since="2026-11-01", until="2026-11-30", http=fake, sleep=slept.append)
    assert slept == [7.0]                                            # honoured Retry-After
    assert c["emails"] == 2 and c["chats"] == 2 and c["chat_messages"] == 3
    assert c["meetings"] == 1 and c["transcripts"] == 1
    assert len(c["warnings"]) == 1 and "Secret Person" in c["warnings"][0] and "403" in c["warnings"][0]
    mails = json.loads((out / "emails/mailbox.json").read_text(encoding="utf-8"))
    assert [m["subject"] for m in mails] == ["Pricing", "Launch"]   # deduped across folders, date-sorted, window applied
    assert "<" not in mails[1]["body"] and "target" in mails[1]["body"] and mails[1]["date"] == "2026-11-21T10:00:00Z"
    assert mails[0]["from"] == "Grace Wanjiru <grace@clientco.com>"
    chat = json.loads((out / "messages/Project_Phoenix.json").read_text(encoding="utf-8"))
    assert [m["text"] for m in chat] == ["First message", "Phoenix go-live Kevin is 15 January"]   # oldest first
    assert (out / "messages/Kevin_Ahmed.json").exists()
    mt = json.loads((out / "meetings/meetings.json").read_text(encoding="utf-8"))["meetings"]
    assert mt[0]["start"] == "2026-11-24T13:00:00Z" and mt[0]["attendees"] == ["Grace Wanjiru"]
    assert mt[0]["transcript"][1] == {"speaker": "Brian Otieno", "start": "00:00:20",
                                      "text": "Yes, I will share the integration checklist by Friday."}
    src = _sources(out)
    kinds = {s.kind for s in src}
    assert kinds == {"email", "message", "meeting"}
    assert any(s.kind == "email" and "not confirmed" in s.text for s in src)
    assert any(s.kind == "message" and "Ahmed: Phoenix go-live" in s.text for s in src)
    assert any(s.kind == "meeting" and "Brian Otieno: Yes, I will share" in s.text for s in src)


def test_graph_missing_token_is_clear():
    saved = {k: os.environ.pop(k, None) for k in ("GRAPH_TOKEN", "EMAIL_JUDGE_CLIENT_ID")}
    try:
        try:
            ex.export_graph(_dir("notoken"), http=FakeGraph())
            assert False, "expected RuntimeError"
        except RuntimeError as e:
            assert "GRAPH_TOKEN" in str(e) and "EMAIL_JUDGE_CLIENT_ID" in str(e)
        assert ex.main(["graph", "--out", str(WORK / "notoken")]) == 2
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v


def test_graph_401_stops_with_message():
    try:
        ex.export_graph(_dir("g401"), token="T", http=lambda m, u, h: (401, {}, b""), sleep=lambda s: None)
        assert False
    except RuntimeError as e:
        assert "401" in str(e) and "expired" in str(e)


MBOX = """From a@x Thu Nov 20 09:00:00 2026
From: =?utf-8?b?R3LDomNlIFfDoW5qaXJ1?= <grace@clientco.com>
To: ahmed@us.com
Subject: =?utf-8?q?Pr=C3=A9cio_update?=
Date: Thu, 20 Nov 2026 09:00:00 +0300
MIME-Version: 1.0
Content-Type: multipart/alternative; boundary="BB"

--BB
Content-Type: text/plain; charset=utf-8
Content-Transfer-Encoding: quoted-printable

The clinic price stays at =E2=82=AC40 next year.
--BB
Content-Type: text/html; charset=utf-8

<p>HTML version should not be used</p>
--BB--

From b@x Mon Oct 06 09:00:00 2026
From: spam@else.com
To: ahmed@us.com
Subject: Old newsletter
Date: Mon, 06 Oct 2026 09:00:00 +0000

old body

From c@x Fri Nov 21 09:00:00 2026
From: kevin@us.com
To: grace@clientco.com
Subject: HTML only
Date: Fri, 21 Nov 2026 09:00:00 +0000
Content-Type: text/html; charset=utf-8

<html><body><p>Checklist <b>attached</b></p></body></html>
"""


def test_mbox_export():
    d = _dir("mbox")
    (d / "takeout.mbox").write_text(MBOX, encoding="utf-8")
    out = d / "out"
    c = ex.export_mbox(d / "takeout.mbox", out, since="2026-11-01", only_addresses=["clientco.com"])
    assert c["emails"] == 2 and c["skipped"] == 1
    mails = json.loads((out / "emails/mailbox.json").read_text(encoding="utf-8"))
    assert mails[0]["subject"] == "Précio update" and mails[0]["from"] == "Grâce Wánjiru <grace@clientco.com>"
    assert mails[0]["date"] == "2026-11-20T06:00:00Z" and "€40" in mails[0]["body"] and "HTML" not in mails[0]["body"]
    assert mails[1]["body"] == "Checklist attached"
    assert ex.main(["mbox", str(d / "missing.mbox"), "--out", str(out)]) == 2


class FakeIMAP:
    def __init__(self, host, port):
        self.selected = []

    def login(self, user, pw):
        if pw != "app-pw":
            raise imaplib.IMAP4.error("AUTHENTICATIONFAILED")

    def select(self, name, readonly=False):
        assert readonly is True
        self.selected.append(name)
        return ("OK", [b"2"]) if name in ("INBOX", '"[Gmail]/Sent Mail"') else ("NO", [b"no such mailbox"])

    def search(self, charset, *crit):
        assert crit == ("SINCE", "01-Nov-2026")
        return "OK", [b"1 2"]

    def fetch(self, num, parts):
        assert "PEEK" in parts
        raw = (f"From: grace@clientco.com\r\nTo: ahmed@us.com\r\nSubject: IMAP {num} {self.selected[-1]}\r\n"
               f"Date: Sat, 2{num} Nov 2026 10:00:00 +0000\r\n\r\nBody {num}\r\n").encode()
        return "OK", [(f"{num} (BODY[] {{{len(raw)}}}".encode(), raw), b")"]

    def logout(self):
        pass


def test_imap_export():
    out = _dir("imap")
    c = ex.export_imap("imap.gmail.com", "me@gmail.com", "app-pw", out, mailboxes=("INBOX", "[Gmail]/Sent Mail", "Nope"),
                       since="2026-11-01", imap_factory=FakeIMAP)
    assert c["emails"] == 4 and len(c["warnings"]) == 1 and "Nope" in c["warnings"][0]
    mails = json.loads((out / "emails/mailbox.json").read_text(encoding="utf-8"))
    assert mails[0]["body"] == "Body 1" and mails[0]["date"] == "2026-11-21T10:00:00Z"
    try:
        ex.export_imap("imap.gmail.com", "me@gmail.com", "wrong", out, imap_factory=FakeIMAP)
        assert False
    except RuntimeError as e:
        assert "sign-in failed" in str(e)


EML = """From: Ahmed <ahmed@us.com>
To: grace@clientco.com
Subject: Security review
Date: Mon, 24 Nov 2026 15:00:00 +0000
Content-Type: text/plain; charset=utf-8

The security review must finish before launch.
"""


def test_files_merge_and_zip_roundtrip():
    d = _dir("files")
    (d / "drop").mkdir()
    (d / "drop/one.eml").write_text(EML, encoding="utf-8")
    out = d / "grounding"
    (d / "takeout.mbox").write_text(MBOX, encoding="utf-8")
    ex.export_mbox(d / "takeout.mbox", out)
    c = ex.export_files([d / "drop"], out)
    assert c["emails"] == 1 and c["emails_total"] == 4
    again = ex.export_files([d / "drop"], out)                   # second export merges, no duplicates
    assert again["emails"] == 0 and again["emails_total"] == 4
    mails = json.loads((out / "emails/mailbox.json").read_text(encoding="utf-8"))
    assert [m["date"] for m in mails] == sorted(m["date"] for m in mails)
    assert mails[-1]["subject"] == "Security review" and mails[-1]["date"] == "2026-11-24T15:00:00Z"
    # chats + meetings from Graph into the same folder, then zip and reload
    ex.export_graph(out, token="T", since="2026-11-01", until="2026-11-30", http=FakeGraph(), sleep=lambda s: None)
    z = ex.make_zip(out, d / "grounding.zip")
    assert z["files"] == 4
    src = _sources(d / "grounding.zip", workdir=d / "unzipped")
    by = {}
    for s in src:
        by.setdefault(s.kind, []).append(s)
    assert len(by["email"]) == 6 and len(by["message"]) == 2 and len(by["meeting"]) == 1
    assert any("security review must finish" in s.text for s in by["email"])
    assert any("€40" in s.text for s in by["email"])
    assert "integration checklist by Friday" in by["meeting"][0].text
    assert ex.main(["files", str(d / "drop"), "--out", str(out), "--zip", str(d / "again.zip")]) == 0
    assert (d / "again.zip").exists()


if __name__ == "__main__":
    try:
        for name, fn in list(globals().items()):
            if name.startswith("test_"):
                fn(); print("PASS", name)
    finally:
        teardown_module()
