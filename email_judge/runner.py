"""One function that runs a judgment from settings; shared by the command line, batch mode and the web app."""
from __future__ import annotations
import json, re
from pathlib import Path
from .loaders import load_email, load_sources, split_bundle
from .llm import make_llm, LLMError
from .judge import judge_email, judge_email_with_skills, Config

EMPTY = {"documents": [], "emails": [], "messages": [], "meetings": []}

def load_grounding(grounding=None, documents=(), emails=(), messages=(), meetings=(), transcriber=None):
    b = split_bundle(grounding) if grounding else EMPTY
    return load_sources(list(documents) + b["documents"], list(emails) + b["emails"],
                        list(messages) + b["messages"], list(meetings) + b["meetings"], transcriber=transcriber)

def config_from(s: dict) -> Config:
    return Config(top_k=int(s.get("top_k") or 5), votes=int(s.get("votes") or 1),
                  use_embeddings=bool(s.get("embeddings", True)),
                  mailbox_authority=tuple(s.get("mailbox_authority") or ("none",)))

def judge_one(email_path, sources, llm, s: dict) -> dict:
    em = load_email(str(email_path))
    cfg = config_from(s)
    if s.get("skills"):
        return judge_email_with_skills(em, sources, llm, s["skills"], s.get("include"), s.get("exclude"), s.get("only"),
                                       bool(s.get("regenerate")), cfg, author=s.get("author") or "")
    return judge_email(em, sources, llm, cfg)

# ---------- plain-English errors ----------
def friendly_error(e: BaseException) -> str:
    msg = str(e)
    m = re.search(r"HTTP (\d{3})", msg)
    code = int(m.group(1)) if m else None
    if code == 401:
        return "The model rejected the key (401). Check AZURE_OPENAI_API_KEY / OPENAI_API_KEY in your .env file."
    if code == 403:
        return "The model refused access (403). Your key is valid but has no access to this resource or deployment."
    if code == 404:
        return ("The model or deployment was not found (404). Check AZURE_OPENAI_DEPLOYMENT (it is the deployment "
                "name you chose in Azure, not the model name) and AZURE_OPENAI_ENDPOINT.")
    if code == 429:
        return "The model is rate-limiting requests (429). Wait a minute, or lower 'votes' / judge fewer emails at once."
    if code and code >= 500:
        return f"The model service had an error ({code}). Try again shortly."
    if "did not return JSON" in msg:
        return "The model's answer was not valid JSON. Try a stronger model (for example gpt-4o) or run again."
    if "No judge model found" in msg:
        return ("No model is set up. Run `python -m email_judge init`, fill in the .env file it creates, "
                "then `python -m email_judge check`.")
    if isinstance(e, FileNotFoundError):
        return f"File or folder not found: {getattr(e, 'filename', None) or msg}"
    if "BadZipFile" in type(e).__name__ or "not a zip file" in msg.lower():
        return "The grounding file is not a valid .zip. Re-create it, or point to the folder instead."
    if isinstance(e, (UnicodeDecodeError,)):
        return "A file could not be read as text. Save it as UTF-8, or as .eml/.docx/.pdf."
    if isinstance(e, json.JSONDecodeError):
        return f"A JSON file is not valid JSON (line {e.lineno}): {e.msg}."
    if "urlopen error" in msg or "Connection refused" in msg or "timed out" in msg:
        return "Could not reach the model endpoint. Check your network/VPN and AZURE_OPENAI_ENDPOINT or OLLAMA_HOST."
    return msg

# ---------- setup check ----------
def check_setup(s: dict) -> list[tuple[str, bool, str]]:
    """Returns (item, ok, detail) rows. Makes at most two tiny model calls."""
    rows = []
    rows.append(("Settings file", True, ", ".join(s.get("_loaded_from") or []) or "none found (using defaults)"))
    llm = None
    try:
        llm = make_llm(s.get("provider") or "auto", s.get("model"))
        if llm is None:
            rows.append(("Judge model", False, "offline mode: heuristic smoke test only, not a real judgment"))
        else:
            llm.json('Reply with JSON {"ok": true}.', "ping")
            rows.append(("Judge model", True, f"{llm.name} / {getattr(llm, 'model', '')} answered"))
    except Exception as e:
        rows.append(("Judge model", False, friendly_error(e)))
    if llm is not None:
        try:
            llm.embed(["probe"]); rows.append(("Embeddings", True, "meaning-based search on"))
        except Exception as e:
            rows.append(("Embeddings", False, "keyword search only (optional): " + friendly_error(e)))
    if s.get("skills"):
        from .skills import load_skills, select_skills
        try:
            sk = load_skills(s["skills"]); chosen = select_skills(sk, s.get("include"), s.get("exclude"), s.get("only"))
            rows.append(("Judge skills", bool(chosen), f"{len(sk)} found in {s['skills']}, {len(chosen)} will run"))
        except Exception as e:
            rows.append(("Judge skills", False, friendly_error(e)))
    else:
        rows.append(("Judge skills", True, "not set: the built-in judge is used"))
    if s.get("grounding"):
        p = Path(s["grounding"])
        rows.append(("Default grounding", p.exists(), str(p) if p.exists() else f"not found: {p}"))
    return rows
