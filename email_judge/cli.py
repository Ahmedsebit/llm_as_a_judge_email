"""Command line.

  python -m email_judge draft.eml grounding.zip          judge one email (settings from email-judge.json)
  python -m email_judge init                             create email-judge.json and .env to fill in
  python -m email_judge check                            test the model, skills folder and grounding
  python -m email_judge batch drafts/ grounding.zip --labels labels.csv     judge many, score against labels
  python -m email_judge web                              open the web app on http://127.0.0.1:8765
  python -m email_judge export graph --since 2026-09-01 --zip            build grounding from your data
"""
from __future__ import annotations
import argparse, json, sys
from pathlib import Path
from .settings import load_settings, write_templates, SettingsError, DEFAULTS
from .runner import load_grounding, judge_one, friendly_error, check_setup
from .llm import make_llm
from .report import to_markdown, to_html

EXIT = {"ship": 0, "revise": 1, "block": 3}

def _common(ap):
    ap.add_argument("--config", help="Settings file (default: ./email-judge.json, then ~/.email-judge.json)")
    ap.add_argument("--provider", choices=["auto", "azure", "openai", "ollama", "offline"])
    ap.add_argument("--model")
    ap.add_argument("--skills", help="Folder of judge skills, e.g. your all_skills folder")
    ap.add_argument("--no-skills", action="store_true", help="Use the built-in judge even if settings name a skills folder")
    ap.add_argument("--author")
    ap.add_argument("--votes", type=int)
    ap.add_argument("--top-k", type=int, dest="top_k")
    ap.add_argument("--no-embeddings", action="store_true")
    ap.add_argument("--regenerate", action="store_true", default=None)
    ap.add_argument("--mailbox-authority", nargs="*", dest="mailbox_authority", metavar="SKILL",
                    help="Judges that may use earlier mailbox emails as evidence: factual (default), all, none, or names")
    ap.add_argument("--only", nargs="*"); ap.add_argument("--include", nargs="*"); ap.add_argument("--exclude", nargs="*")
    ap.add_argument("--transcribe", action="store_true", default=None, help="Transcribe audio/video meeting files")

def _settings(a) -> dict:
    s = load_settings(a.config)
    for k in DEFAULTS:
        v = getattr(a, k, None)
        if v is not None and k not in ("embeddings",):
            s[k] = v
    if getattr(a, "no_embeddings", False):
        s["embeddings"] = False
    if getattr(a, "no_skills", False):
        s["skills"] = None
    return s

def _write(result, out: Path):
    out.parent.mkdir(parents=True, exist_ok=True)
    out.with_suffix(".json").write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    out.with_suffix(".md").write_text(to_markdown(result), encoding="utf-8")
    out.with_suffix(".html").write_text(to_html(result), encoding="utf-8")
    if result.get("regenerated_draft"):
        out.with_name(out.name + "_regenerated.json").write_text(
            json.dumps(result["regenerated_draft"], indent=2, ensure_ascii=False), encoding="utf-8")

def cmd_judge(argv):
    ap = argparse.ArgumentParser(prog="email_judge", description="Judge an email against its grounding data.",
                                 epilog="Other commands: init, check, batch, web, export. Run e.g. 'email_judge batch -h'.")
    ap.add_argument("email_pos", nargs="?", metavar="EMAIL", help="Email to judge (.eml, .msg, .json or .txt)")
    ap.add_argument("grounding_pos", nargs="?", metavar="GROUNDING", help="Grounding .zip or folder")
    ap.add_argument("--email", help=argparse.SUPPRESS)
    ap.add_argument("--grounding", help="Grounding .zip or folder (documents/, emails/, messages/, meetings/)")
    ap.add_argument("--documents", nargs="*", default=[]); ap.add_argument("--emails", nargs="*", default=[])
    ap.add_argument("--messages", nargs="*", default=[]); ap.add_argument("--meetings", nargs="*", default=[])
    ap.add_argument("--out", help="Output path prefix (default: judgment)")
    _common(ap)
    a = ap.parse_args(argv)
    email = a.email_pos or a.email
    if not email:
        ap.error("give the email to judge, e.g.  python -m email_judge draft.eml grounding.zip")
    a.grounding = a.grounding_pos or a.grounding
    if not Path(email).exists():
        raise FileNotFoundError(2, "not found", email)
    s = _settings(a)
    llm = make_llm(s["provider"], s.get("model"))
    sources = load_grounding(s.get("grounding"), a.documents, a.emails, a.messages, a.meetings,
                             transcriber=(llm.transcribe if (s.get("transcribe") and llm) else None))
    if not sources:
        print("Warning: no grounding data supplied; every claim will be 'not_found'.", file=sys.stderr)
    result = judge_one(email, sources, llm, s)
    out = Path(s.get("out") or "judgment"); _write(result, out)
    if result["grounding_stats"]["draft_copies_ignored"]:
        print(f"Note: ignored {result['grounding_stats']['draft_copies_ignored']} copy of the email being judged found in the mailbox.")
    if result["mode"] != "llm" and not result["mode"].startswith("skills"):
        print("Warning: offline heuristic mode. Use a model for real judgments.", file=sys.stderr)
    if result.get("meta_judge"):
        mj = result["meta_judge"]
        print(f"Meta-judge: {mj['final_disposition']}  core readiness {mj['core_readiness_score']}  "
              f"drivers: {', '.join(mj['dominant_regen_drivers']) or '-'}")
    print(f"Verdict: {result['verdict'].upper()}  grounded claims: {result['grounded_claim_rate']:.0%}  "
          f"issues: {len(result['issues'])}  -> {out}.json/.md/.html")
    return EXIT[result["verdict"]]

def cmd_init(argv):
    ap = argparse.ArgumentParser(prog="email_judge init"); ap.add_argument("folder", nargs="?", default=".")
    made = write_templates(ap.parse_args(argv).folder)
    print("Created: " + ", ".join(made) if made else "email-judge.json and .env already exist; nothing changed.")
    print("Next: fill in .env (model key) and email-judge.json (skills folder, author), then run: python -m email_judge check")
    return 0

def cmd_check(argv):
    ap = argparse.ArgumentParser(prog="email_judge check"); _common(ap)
    rows = check_setup(_settings(ap.parse_args(argv)))
    w = max(len(r[0]) for r in rows)
    for item, ok, detail in rows:
        print(f"{'OK  ' if ok else 'FIX '} {item.ljust(w)}  {detail}")
    return 0 if all(ok for item, ok, _ in rows if item in ("Judge model", "Judge skills")) else 2

def cmd_batch(argv):
    from .batch import run_batch
    ap = argparse.ArgumentParser(prog="email_judge batch", description="Judge many emails and score against your labels.")
    ap.add_argument("drafts", help="Folder of drafts, or of case folders each holding a draft and its own grounding")
    ap.add_argument("grounding_pos", nargs="?", metavar="GROUNDING", help="Shared grounding .zip or folder")
    ap.add_argument("--grounding"); ap.add_argument("--labels", help="CSV: email,label[,<JudgeName>...]")
    ap.add_argument("--out", default="batch_results"); ap.add_argument("--parallel", type=int, default=2)
    ap.add_argument("--resume", action="store_true", help="Skip emails already judged in --out")
    _common(ap)
    a = ap.parse_args(argv); a.grounding = a.grounding_pos or a.grounding
    s = _settings(a)
    summary = run_batch(a.drafts, s, labels=a.labels, out_dir=a.out, parallel=a.parallel, resume=a.resume,
                        progress=lambda m: print(m, flush=True))
    print(summary["text"])
    return 0 if not summary["errors"] else 1

def cmd_web(argv):
    from .web import serve
    ap = argparse.ArgumentParser(prog="email_judge web"); ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1", help="Keep 127.0.0.1 so only this computer can reach it")
    ap.add_argument("--no-browser", action="store_true"); _common(ap)
    a = ap.parse_args(argv)
    return serve(_settings(a), a.host, a.port, open_browser=not a.no_browser)

def cmd_export(argv):
    from .export import main as export_main
    return export_main(argv)

COMMANDS = {"init": cmd_init, "check": cmd_check, "batch": cmd_batch, "web": cmd_web, "export": cmd_export}

def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    debug = "--debug" in argv
    argv = [x for x in argv if x != "--debug"]
    fn = COMMANDS.get(argv[0]) if argv else None
    try:
        return fn(argv[1:]) if fn else cmd_judge(argv)
    except SettingsError as e:
        print(f"Settings problem: {e}", file=sys.stderr); return 2
    except KeyboardInterrupt:
        print("Stopped.", file=sys.stderr); return 130
    except Exception as e:                      # one plain-English line, no traceback
        print(f"Error: {friendly_error(e)}", file=sys.stderr)
        if debug:
            raise
        return 2

if __name__ == "__main__":
    sys.exit(main())
