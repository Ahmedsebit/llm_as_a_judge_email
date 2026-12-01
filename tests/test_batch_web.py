"""Batch mode, settings, and the local web app. Run: python tests/test_batch_web.py"""
import json, re, sys, tempfile, threading, time, urllib.request, urllib.error, uuid
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_pipeline import SkillLLM, EX

SKILLS = str(Path(__file__).parent / "fixtures/skills")

class DraftAwareLLM(SkillLLM):
    """Correctness fails (hard gate 0) when the draft says 120 clinics; DecisionReadiness 1 when it says 'maybe'."""
    def json(self, system, user):
        draft = user.split("## Email thread dialogue")[0]
        self.scores = {}
        if "120 clinics" in draft:
            self.scores["Correctness"] = 0
        if "maybe" in draft.lower():
            self.scores["DecisionReadiness"] = 1
        return super().json(system, user)

def _drafts(tmp: Path):
    d = tmp / "drafts"; d.mkdir()
    base = (EX / "draft_email.txt").read_text(encoding="utf-8")
    (d / "wrong_number.txt").write_text(base, encoding="utf-8")                                    # -> block
    (d / "good.txt").write_text(base.replace("120 clinics", "80 clinics"), encoding="utf-8")       # -> ship
    (d / "vague.txt").write_text(base.replace("120 clinics", "80 clinics") + "\nMaybe we decide later.", encoding="utf-8")  # revise
    case = d / "case_own_grounding"; case.mkdir()
    (case / "draft.txt").write_text(base.replace("120 clinics", "80 clinics"), encoding="utf-8")
    (case / "grounding").mkdir(); (case / "grounding" / "note.md").write_text("Extra note: Grace approved the plan.", encoding="utf-8")
    (d / "labels.csv").write_text("email,label,Correctness\nwrong_number.txt,block,fail\ngood,ship,pass\n"
                                  "vague.txt,ship,pass\ncase_own_grounding,revise,\n", encoding="utf-8")
    return d

def _settings(**kw):
    s = {"provider": "offline", "skills": SKILLS, "mailbox_authority": ["factual"], "grounding": str(EX / "grounding.zip"),
         "top_k": 5, "votes": 1, "embeddings": True, "regenerate": False, "author": ""}
    s.update(kw); return s

def test_batch_metrics():
    from email_judge.batch import run_batch
    tmp = Path(tempfile.mkdtemp()); d = _drafts(tmp)
    r = run_batch(d, _settings(), labels=d / "labels.csv", out_dir=tmp / "out", parallel=2, llm=DraftAwareLLM({}))
    v = {row["email"]: row["verdict"] for row in r["rows"]}
    assert v == {"wrong_number.txt": "block", "good.txt": "ship", "vague.txt": "revise", "case_own_grounding": "ship"}, v
    m = r["metrics"]
    assert m["labelled"] == 4 and m["accuracy"] == 0.5
    # flag = revise/block. truth flags: wrong_number, case ; predicted flags: wrong_number, vague
    assert (m["flag"]["tp"], m["flag"]["fp"], m["flag"]["fn"]) == (1, 1, 1) and m["flag"]["precision"] == 0.5
    assert m["block"]["precision"] == 1.0 and m["block"]["recall"] == 1.0
    assert m["judges"]["Correctness"]["tp"] == 1 and m["judges"]["Correctness"]["fp"] == 0 and m["judges"]["Correctness"]["n"] == 3
    out = tmp / "out"
    assert (out / "summary.html").exists() and (out / "results.csv").read_text().count("\n") == 5
    assert (out / "emails" / "good.json").exists() and len(m["disagreements"]) == 2
    # resume: nothing is judged again
    calls = DraftAwareLLM({})
    r2 = run_batch(d, _settings(), labels=d / "labels.csv", out_dir=out, resume=True, llm=calls)
    assert [x["verdict"] for x in r2["rows"]] == [x["verdict"] for x in r["rows"]] and not calls.systems

def test_settings_file_and_errors():
    import os
    from email_judge.settings import load_settings, SettingsError, write_templates
    from email_judge.runner import friendly_error
    from email_judge.llm import LLMError
    tmp = Path(tempfile.mkdtemp())
    write_templates(tmp)
    cfg = json.loads((tmp / "email-judge.json").read_text()); cfg.update(skills="skills_here", grounding="g.zip", votes=3)
    (tmp / "email-judge.json").write_text(json.dumps(cfg))
    (tmp / ".env").write_text("EJ_TEST_VAR=from_env_file\nEXISTING_EJ=no\n")
    os.environ["EXISTING_EJ"] = "yes"
    s = load_settings(cwd=tmp)
    assert s["votes"] == 3 and s["skills"] == str((tmp / "skills_here").resolve())       # relative to the settings file
    assert os.environ["EJ_TEST_VAR"] == "from_env_file" and os.environ["EXISTING_EJ"] == "yes"   # never overwritten
    (tmp / "email-judge.json").write_text('{"provider": "azure",}')
    try:
        load_settings(cwd=tmp); assert False
    except SettingsError as e:
        assert "not valid JSON" in str(e)
    assert "deployment" in friendly_error(LLMError("HTTP 404: DeploymentNotFound")).lower()
    assert "key" in friendly_error(LLMError("HTTP 401: bad")).lower()
    assert "init" in friendly_error(LLMError("No judge model found. Set ..."))

def test_cli_commands():
    from email_judge.cli import main
    tmp = Path(tempfile.mkdtemp())
    assert main(["init", str(tmp)]) == 0 and (tmp / ".env").exists()
    out = tmp / "j"
    code = main([str(EX / "draft_email.txt"), str(EX / "grounding.zip"), "--provider", "offline", "--no-skills", "--out", str(out)])
    assert code == 3 and out.with_suffix(".html").exists()
    assert main(["nope.eml", "--provider", "offline"]) == 2
    assert main(["check", "--provider", "offline", "--skills", SKILLS]) == 2      # offline is reported as needing a model

def _post_form(url, fields, files, origin=None):
    b = uuid.uuid4().hex; parts = []
    for k, v in fields.items():
        parts.append(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    for k, (fn, data) in files.items():
        parts.append(f'--{b}\r\nContent-Disposition: form-data; name="{k}"; filename="{fn}"\r\n'
                     f'Content-Type: application/octet-stream\r\n\r\n'.encode() + data + b"\r\n")
    parts.append(f"--{b}--\r\n".encode())
    h = {"Content-Type": f"multipart/form-data; boundary={b}"}
    if origin:
        h["Origin"] = origin
    req = urllib.request.Request(url, data=b"".join(parts), headers=h)
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())

def test_web_app():
    from http.server import ThreadingHTTPServer
    from email_judge.web import make_handler
    s = _settings(grounding=None)
    llm = DraftAwareLLM({}); llm.name, llm.model = "test", "stub"
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(s, llm, "tok", 0))
    port = srv.server_address[1]
    srv.RequestHandlerClass = make_handler(s, llm, "tok", port)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    try:
        page = urllib.request.urlopen(base + "/").read().decode()
        assert "Judge email" in page and 'value="tok"' in page and "skills from skills" in page
        # wrong token and foreign origin are refused
        assert _post_form(base + "/judge", {"csrf": "bad", "email_text": "x"}, {})[0] == 403
        assert _post_form(base + "/judge", {"csrf": "tok", "email_text": "x"}, {}, origin="http://evil.example")[0] == 403
        assert _post_form(base + "/judge", {"csrf": "tok"}, {})[0] == 400
        code, j = _post_form(base + "/judge", {"csrf": "tok", "use_skills": "on"},
                             {"email_file": ("draft.txt", (EX / "draft_email.txt").read_bytes()),
                              "grounding": ("grounding.zip", (EX / "grounding.zip").read_bytes())}, origin=base)
        assert code == 202
        for _ in range(100):
            st = json.loads(urllib.request.urlopen(f"{base}/job/{j['job']}").read())
            if st["state"] != "running":
                break
            time.sleep(0.1)
        assert st["state"] == "done" and st["verdict"] == "block", st
        rep = urllib.request.urlopen(f"{base}/job/{j['job']}/report").read().decode()
        assert "REJECT" in rep or "block" in rep.lower()
        data = json.loads(urllib.request.urlopen(f"{base}/job/{j['job']}/json").read())
        assert data["verdict"] == "block" and any(x["kind"] == "meeting" for x in data["sources"])
    finally:
        srv.shutdown()

if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn(); print("PASS", name)
