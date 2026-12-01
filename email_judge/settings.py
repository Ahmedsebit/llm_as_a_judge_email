"""Settings: one file instead of many command-line options.

Looked up in this order (later wins):
  1. built-in defaults
  2. ~/.email-judge.json            (your personal defaults)
  3. ./email-judge.json             (per project) or the file given with --config
  4. command-line options

Model keys and secrets go in a .env file next to the settings file (or in the current folder). Values already set
in the environment are never overwritten. Run `python -m email_judge init` to create both files.
"""
from __future__ import annotations
import json, os
from pathlib import Path

DEFAULTS = {
    "provider": "auto",            # auto | azure | openai | ollama | offline
    "model": None,
    "skills": None,                # folder of judge skills, e.g. your all_skills folder; empty = built-in judge
    "mailbox_authority": ["factual"],
    "author": "",
    "top_k": 5,
    "votes": 1,
    "embeddings": True,
    "regenerate": False,
    "include": None, "exclude": None, "only": None,
    "transcribe": False,
    "grounding": None,             # default grounding zip/folder used when none is given
    "out": "judgment",
}

TEMPLATE = {
    "provider": "auto",
    "model": None,
    "skills": "C:/Users/<you>/OneDrive - Microsoft/Documents/all_skills",
    "mailbox_authority": ["factual"],
    "author": "you@microsoft.com",
    "grounding": "grounding.zip",
    "votes": 1,
    "regenerate": False,
}

ENV_TEMPLATE = """# Model settings for email_judge. Fill in ONE provider. Keep this file private (it is in .gitignore).
AZURE_OPENAI_ENDPOINT=https://<resource>.openai.azure.com
AZURE_OPENAI_API_KEY=
AZURE_OPENAI_DEPLOYMENT=gpt-4o
AZURE_OPENAI_EMBEDDING_DEPLOYMENT=text-embedding-3-small
# OPENAI_API_KEY=
# OLLAMA_HOST=http://localhost:11434
"""

class SettingsError(RuntimeError):
    pass

def load_env(path: str | Path) -> int:
    """Read KEY=VALUE lines into os.environ without overwriting existing values. Returns how many were set."""
    p = Path(path)
    if not p.is_file():
        return 0
    n = 0
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip().removeprefix("export ").strip(), v.strip().strip('"').strip("'")
        if k and v and k not in os.environ:
            os.environ[k] = v; n += 1
    return n

def _read_json(p: Path) -> dict:
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise SettingsError(f"The settings file {p} is not valid JSON (line {e.lineno}): {e.msg}. "
                            "Check for a missing comma or quote, and use / or \\\\ in Windows paths.") from None
    if not isinstance(d, dict):
        raise SettingsError(f"The settings file {p} must contain one JSON object {{...}}.")
    unknown = sorted(set(d) - set(DEFAULTS))
    if unknown:
        raise SettingsError(f"Unknown setting(s) in {p}: {', '.join(unknown)}. Allowed: {', '.join(DEFAULTS)}.")
    base = p.parent
    for k in ("skills", "grounding"):                 # relative paths are relative to the settings file
        if d.get(k) and not Path(d[k]).expanduser().is_absolute():
            d[k] = str((base / d[k]).resolve())
    return d

def load_settings(config: str | None = None, cwd: str | Path = ".") -> dict:
    s = dict(DEFAULTS)
    sources = []
    home = Path.home() / ".email-judge.json"
    if home.is_file():
        s.update(_read_json(home)); sources.append(str(home))
    if config:
        p = Path(config).expanduser()
        if not p.is_file():
            raise SettingsError(f"Settings file not found: {p}")
    else:
        p = Path(cwd) / "email-judge.json"
    if p.is_file():
        s.update(_read_json(p)); sources.append(str(p))
    for env_dir in {p.parent if p.is_file() else Path(cwd), Path(cwd)}:
        load_env(env_dir / ".env")
    if not s.get("skills") and os.environ.get("EMAIL_JUDGE_SKILLS"):
        s["skills"] = os.environ["EMAIL_JUDGE_SKILLS"]
    s["_loaded_from"] = sources
    return s

def write_templates(folder: str | Path = ".") -> list[str]:
    folder = Path(folder); folder.mkdir(parents=True, exist_ok=True)
    made = []
    cfg, env = folder / "email-judge.json", folder / ".env"
    if not cfg.exists():
        cfg.write_text(json.dumps(TEMPLATE, indent=2) + "\n", encoding="utf-8"); made.append(str(cfg))
    if not env.exists():
        env.write_text(ENV_TEMPLATE, encoding="utf-8"); made.append(str(env))
    return made
