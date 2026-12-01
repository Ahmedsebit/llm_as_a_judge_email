"""Local web app: python -m email_judge web  ->  http://127.0.0.1:8765

Standard library only. Runs on this computer; uploads stay in a temporary folder that is deleted after each
judgment. Listens on 127.0.0.1 by default so other computers cannot reach it.
"""
from __future__ import annotations
import json, secrets, shutil, tempfile, threading, time, uuid, webbrowser
from email.parser import BytesParser
from email.policy import default as email_policy
from html import escape
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from .llm import make_llm
from .runner import load_grounding, judge_one, friendly_error
from .report import to_html

MAX_UPLOAD = 300 * 1024 * 1024
JOBS: dict[str, dict] = {}

PAGE = """<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Email judge</title>
<style>
:root{--ink:#1b1b1f;--muted:#5f6368;--line:#e3e3e8;--brand:#0f6cbd;--bg:#f7f8fa}
*{box-sizing:border-box}body{margin:0;font-family:"Segoe UI",system-ui,Arial,sans-serif;color:var(--ink);background:var(--bg)}
header{background:#fff;border-bottom:1px solid var(--line);padding:1rem 2rem}h1{margin:0;font-size:1.3rem}
header p{margin:.2rem 0 0;color:var(--muted);font-size:.9rem}
main{display:grid;grid-template-columns:minmax(320px,420px) 1fr;gap:1.5rem;padding:1.5rem 2rem}
@media(max-width:900px){main{grid-template-columns:1fr}}
.card{background:#fff;border:1px solid var(--line);border-radius:10px;padding:1.2rem}
label{display:block;font-weight:600;margin:1rem 0 .35rem}label:first-child{margin-top:0}
.hint{font-weight:400;color:var(--muted);font-size:.85rem}
textarea{width:100%;min-height:180px;font:inherit;padding:.6rem;border:1px solid var(--line);border-radius:6px}
input[type=file]{width:100%}input[type=text]{width:100%;padding:.45rem;border:1px solid var(--line);border-radius:6px;font:inherit}
.row{display:flex;gap:1rem;align-items:center;flex-wrap:wrap}.row label{margin:0;font-weight:400}
button{margin-top:1.2rem;width:100%;background:var(--brand);color:#fff;border:0;border-radius:6px;padding:.7rem;font-size:1rem;cursor:pointer}
button:disabled{opacity:.6;cursor:wait}
#status{margin-top:.8rem;color:var(--muted);min-height:1.2rem}
#result{min-height:60vh;padding:0;overflow:hidden}#result iframe{width:100%;height:80vh;border:0}
.empty{padding:2rem;color:var(--muted)}.verdict{padding:1rem 1.2rem;border-bottom:1px solid var(--line);display:flex;gap:1rem;align-items:center;flex-wrap:wrap}
.pill{border-radius:999px;padding:.25rem .8rem;font-weight:700;color:#fff}.ship{background:#107c10}.revise{background:#c19c00}.block{background:#c50f1f}
.verdict a{margin-left:auto;color:var(--brand)}.err{color:#c50f1f;padding:1.2rem}
</style>
<header><h1>Email judge</h1><p>Checks an email against your documents, mailbox, chats and meetings. Runs on this computer. Model: __MODEL__ · Judges: __JUDGES__</p></header>
<main>
<form class="card" id="f">
  <label>Email to judge <span class="hint">upload .eml / .msg / .txt / .json, or paste below</span></label>
  <input type="file" name="email_file" accept=".eml,.msg,.txt,.json,.md">
  <textarea name="email_text" placeholder="Subject: ...&#10;From: ...&#10;To: ...&#10;&#10;Body of the email"></textarea>
  <label>Grounding <span class="hint">one .zip with documents/, emails/, messages/, meetings/ (or loose files)</span></label>
  <input type="file" name="grounding" multiple>
  __DEFAULT_GROUNDING__
  <label>Options</label>
  <div class="row">
    <label><input type="checkbox" name="use_skills" __SKILLS_CHECKED__ __SKILLS_DISABLED__> Use my judge skills</label>
    <label><input type="checkbox" name="regenerate"> Suggest a rewrite</label>
  </div>
  <label>Author email <span class="hint">optional</span></label><input type="text" name="author" value="__AUTHOR__">
  <input type="hidden" name="csrf" value="__CSRF__">
  <button id="go">Judge email</button>
  <div id="status"></div>
</form>
<section class="card" id="result"><div class="empty">The report appears here.</div></section>
</main>
<script>
const f=document.getElementById('f'),st=document.getElementById('status'),res=document.getElementById('result'),go=document.getElementById('go');
f.addEventListener('submit',async e=>{e.preventDefault();go.disabled=true;st.textContent='Uploading…';
 try{const r=await fetch('/judge',{method:'POST',body:new FormData(f)});const j=await r.json();
  if(!r.ok)throw new Error(j.error||r.statusText);poll(j.job,Date.now());}catch(err){fail(err.message)}});
function fail(m){go.disabled=false;st.textContent='';res.innerHTML='<div class="err"></div>';res.firstChild.textContent=m}
async function poll(id,t0){const r=await fetch('/job/'+id);const j=await r.json();
 if(j.state==='running'){st.textContent='Judging… '+Math.round((Date.now()-t0)/1000)+'s';return setTimeout(()=>poll(id,t0),1500)}
 go.disabled=false;st.textContent='';if(j.state==='error')return fail(j.error);
 res.innerHTML='<div class="verdict"><span class="pill '+j.verdict+'">'+j.verdict.toUpperCase()+'</span><span></span>'+
  '<a href="/job/'+id+'/json" download="judgment.json">Download JSON</a> <a href="/job/'+id+'/report" target="_blank">Open report</a></div>'+
  '<iframe src="/job/'+id+'/report" sandbox></iframe>';res.querySelector('.verdict span:nth-child(2)').textContent=j.summary;}
</script></html>"""

def _parse_multipart(ctype: str, body: bytes) -> tuple[dict, dict]:
    msg = BytesParser(policy=email_policy).parsebytes(b"Content-Type: " + ctype.encode() + b"\r\n\r\n" + body)
    fields, files = {}, {}
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if not name:
            continue
        fn = part.get_filename()
        data = part.get_payload(decode=True) or b""
        if fn:
            if data:
                files.setdefault(name, []).append((Path(fn).name, data))
        else:
            fields[name] = data.decode("utf-8", errors="replace")
    return fields, files

def _run_job(job_id, s, llm, email_path, grounding_paths, workdir):
    job = JOBS[job_id]
    try:
        sources = load_grounding(s.get("grounding")) if s.get("grounding") else []
        for g in grounding_paths:
            sources += load_grounding(str(g))
        result = judge_one(email_path, sources, llm, s)
        mj = result.get("meta_judge")
        job.update(state="done", result=result, verdict=result["verdict"],
                   summary=(f"{len(result['claims'])} claims, {result['grounded_claim_rate']:.0%} grounded, "
                            f"{len(result['issues'])} issues" + (f" · meta-judge {mj['final_disposition']}" if mj else "")))
    except Exception as e:
        job.update(state="error", error=friendly_error(e))
    finally:
        shutil.rmtree(workdir, ignore_errors=True)          # uploads are not kept

def make_handler(s: dict, llm, csrf: str, port: int):
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    skills_ok = bool(s.get("skills"))

    class H(BaseHTTPRequestHandler):
        server_version = "email-judge"
        def log_message(self, *a):
            pass
        def _send(self, code, body, ctype="application/json", extra=None):
            b = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body)).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype + ("; charset=utf-8" if "json" in ctype or "html" in ctype else ""))
            self.send_header("Content-Length", str(len(b))); self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store"); self.send_header("Referrer-Policy", "no-referrer")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers(); self.wfile.write(b)
        def _host_ok(self):
            return self.headers.get("Host", "") in allowed_hosts or self.server.server_address[0] not in ("127.0.0.1", "localhost")

        def do_GET(self):
            if not self._host_ok():
                return self._send(403, {"error": "Unexpected host"})
            p = self.path.split("?")[0]
            if p == "/":
                g = s.get("grounding")
                page = (PAGE.replace("__CSRF__", csrf).replace("__AUTHOR__", escape(s.get("author") or ""))
                        .replace("__MODEL__", escape(f"{llm.name} {getattr(llm, 'model', '') or ''}" if llm else "offline (test only)"))
                        .replace("__JUDGES__", escape(f"skills from {Path(s['skills']).name}" if skills_ok else "built-in"))
                        .replace("__SKILLS_CHECKED__", "checked" if skills_ok else "")
                        .replace("__SKILLS_DISABLED__", "" if skills_ok else "disabled title='Set skills in email-judge.json'")
                        .replace("__DEFAULT_GROUNDING__", f"<p class='hint'>Also using default grounding: {escape(Path(g).name)}</p>" if g else ""))
                return self._send(200, page, "text/html", {"Content-Security-Policy":
                                  "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; frame-src 'self'"})
            parts = p.strip("/").split("/")
            if len(parts) >= 2 and parts[0] == "job" and parts[1] in JOBS:
                job = JOBS[parts[1]]
                if len(parts) == 2:
                    return self._send(200, {k: job.get(k) for k in ("state", "verdict", "summary", "error")})
                if job.get("state") != "done":
                    return self._send(409, {"error": "not finished"})
                if parts[2] == "report":
                    return self._send(200, to_html(job["result"]), "text/html",
                                      {"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'"})
                if parts[2] == "json":
                    return self._send(200, json.dumps(job["result"], indent=2, ensure_ascii=False), "application/json",
                                      {"Content-Disposition": "attachment; filename=judgment.json"})
            if p == "/health":
                return self._send(200, {"ok": True})
            self._send(404, {"error": "Not found"})

        def do_POST(self):
            if not self._host_ok() or (self.headers.get("Origin") and
                                       self.headers["Origin"].split("//")[-1] not in allowed_hosts):
                return self._send(403, {"error": "Requests are only accepted from this app's own page."})
            if self.path != "/judge":
                return self._send(404, {"error": "Not found"})
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > MAX_UPLOAD:
                return self._send(413, {"error": f"Upload is empty or larger than {MAX_UPLOAD // 2**20} MB."})
            ctype = self.headers.get("Content-Type", "")
            if not ctype.startswith("multipart/form-data"):
                return self._send(400, {"error": "Expected a form upload."})
            fields, files = _parse_multipart(ctype, self.rfile.read(n))
            if not secrets.compare_digest(fields.get("csrf", ""), csrf):
                return self._send(403, {"error": "This page has expired. Reload it and try again."})
            work = Path(tempfile.mkdtemp(prefix="email-judge-"))
            if files.get("email_file"):
                name, data = files["email_file"][0]
                email_path = work / ("email" + (Path(name).suffix.lower() or ".txt"))
                email_path.write_bytes(data)
            elif fields.get("email_text", "").strip():
                email_path = work / "email.txt"; email_path.write_text(fields["email_text"], encoding="utf-8")
            else:
                shutil.rmtree(work, ignore_errors=True)
                return self._send(400, {"error": "Add the email to judge: upload a file or paste the text."})
            gdir, zdir = work / "grounding", work / "zips"; gdir.mkdir(); zdir.mkdir()
            gpaths = []
            for i, (name, data) in enumerate(files.get("grounding", [])):
                if name.lower().endswith(".zip"):
                    gp = zdir / f"{i}_{name}"; gp.write_bytes(data); gpaths.append(gp)
                else:
                    (gdir / name).write_bytes(data)
            if any(gdir.iterdir()):
                gpaths.append(gdir)
            run_s = dict(s, author=fields.get("author") or s.get("author") or "",
                         regenerate=fields.get("regenerate") == "on",
                         skills=s.get("skills") if fields.get("use_skills") == "on" else None)
            job_id = uuid.uuid4().hex
            JOBS[job_id] = {"state": "running", "started": time.time()}
            threading.Thread(target=_run_job, args=(job_id, run_s, llm, email_path, gpaths, work), daemon=True).start()
            self._send(202, {"job": job_id})
    return H

def serve(s: dict, host="127.0.0.1", port=8765, open_browser=True, llm=None) -> int:
    llm = llm if llm is not None else make_llm(s.get("provider") or "auto", s.get("model"))
    httpd = ThreadingHTTPServer((host, port), make_handler(s, llm, secrets.token_urlsafe(24), port))
    url = f"http://{'127.0.0.1' if host in ('127.0.0.1', '0.0.0.0') else host}:{port}/"
    print(f"Email judge is running at {url}  (Ctrl+C to stop)")
    if host not in ("127.0.0.1", "localhost"):
        print("Warning: reachable from other computers on your network. Use only on a trusted network.")
    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0
