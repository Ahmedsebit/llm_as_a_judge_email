"""Run a folder of judge skills (one SKILL.md / SKILLS.md per sub-folder) against an email, then aggregate them
with the meta-judge orchestrator rules (ACCEPT / REGENERATE / REJECT).

Each skill's markdown is used, unchanged, as the judge's system prompt. The tool only supplies the inputs the
skills expect (draft, email thread dialogue, timeline signals, related enterprise files) and parses their JSON."""
from __future__ import annotations
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

@dataclass
class Skill:
    name: str
    description: str
    body: str
    path: str
    hard_gate: bool
    role: str            # draft_judge | needs_pipeline_metadata | not_a_draft_judge | orchestrator | regenerator | reporting

# How each skill in all_skills is used. Unknown skills that output a "judge" JSON default to draft_judge.
ROLES = {
    "meta-judge-orchestrator": "orchestrator",
    "email-drafter-regeneration": "regenerator",
    "email-evaluation-report-generator": "reporting",
    "html-summary": "reporting",
    # these evaluate a drafting PIPELINE's internal outputs (identity resolution, recipient selection)
    "author-identity-validation-judge": "needs_pipeline_metadata",
    "recipient-resolution-judge": "needs_pipeline_metadata",
    # these evaluate other agents/stages, not an email draft
    "collaborator-discovery-judge": "not_a_draft_judge",
    "email-drafting-guide-quality-judge": "not_a_draft_judge",
    "deterministic-prefilter-judge": "not_a_draft_judge",
    "pipeline-infrastructure-monitor": "not_a_draft_judge",
    "pipeline-results-logger": "not_a_draft_judge",
}

def _front_matter(text: str) -> tuple[dict, str]:
    text = text.lstrip("\ufeff\r\n ")
    m = re.match(r"^-{3,}\s*\n(.*?)\n-{3,}\s*\n", text, re.S)
    head, body = (m.group(1), text[m.end():]) if m else ("", text)
    meta = {}
    name = re.search(r"(?m)^#*\s*name:\s*(.+)$", head or text)
    if name:
        meta["name"] = name.group(1).strip().strip("\"'")
    d = re.search(r"(?ms)^description:\s*>?\s*\n?(.*?)(?=^\w[\w-]*:|\Z)", head or text)
    if d:
        meta["description"] = " ".join(d.group(1).split()).strip("\"'")
    return meta, (body if m else text)

def load_skills(folder: str) -> list[Skill]:
    root = Path(folder)
    if not root.is_dir():
        raise FileNotFoundError(f"Skills folder not found: {folder}")
    skills = []
    for f in sorted(list(root.glob("*/SKILL.md")) + list(root.glob("*/SKILLS.md"))):
        text = f.read_text(encoding="utf-8", errors="replace")
        meta, body = _front_matter(text)
        name = (meta.get("name") or f.parent.name).strip()
        desc = meta.get("description", "")
        hard = bool(re.search(r'"hard_gate":\s*true', body)) or (bool(re.search(r"HARD[\s_-]?GATE", desc)) and "DIAGNOSTIC" not in desc.upper())
        role = ROLES.get(name) or ROLES.get(f.parent.name) or ("draft_judge" if '"judge"' in body else "reporting")
        skills.append(Skill(name, desc, text, str(f), hard and role in ("draft_judge", "needs_pipeline_metadata"), role))
    if not skills:
        raise FileNotFoundError(f"No SKILL.md / SKILLS.md files found under {folder}")
    return skills

def select_skills(skills, include=None, exclude=None, only=None):
    """Default: every draft judge. include= adds opt-in judges (e.g. recipient-resolution-judge);
    exclude= drops judges; only= runs just the named judges."""
    include, exclude, only = set(include or []), set(exclude or []), set(only or [])
    runnable = [s for s in skills if s.role in ("draft_judge", "needs_pipeline_metadata")]
    if only:
        return [s for s in runnable if s.name in only]
    return [s for s in runnable if s.name not in exclude and (s.role == "draft_judge" or s.name in include)]

# ---------- input bundle in the vocabulary the skills use ----------
MAILBOX_AUTHORITY_RULE = """

---

## Mailbox Authority Rule (added by the evaluation tool; overrides the Context Authority Rules above where they conflict)

The section "Earlier emails from the mailbox" holds emails from the author's own mailbox that are NOT in this
thread. Each one is dated.

Treat each of those emails as Level 2 — Conditionally Binding, even though the thread does not reference it,
when ALL of these hold:
    - it is about the same subject, project, people, numbers, dates or decisions as the claim
    - it was sent before the draft (or carries no later date than the newest thread message)

Such an email MAY contradict a claim, or render it unsupported.

When two Level 2 sources disagree, the most recent one wins. A claim that matches only an older,
superseded email is "contradicted", and the note must name the newer email that supersedes it.

When you use one of these emails, quote its exact words in your evidence or snippet field (grounding_snippets,
evidence, or the closest field your Output JSON schema has) and say in your notes or reasoning that it is an
earlier mailbox email (give its date). Keep your Output JSON schema unchanged.

Documents, chats and meetings that the thread does not reference stay Level 3 — Informational Only.
"""

# Judges whose verdict depends on what is factually true / previously agreed. Earlier emails count as evidence here.
FACT_JUDGES = ("correctness-judge", "factual-quality-judge", "expectation-alignment-judge",
               "thread-state-coherence-judge", "commitment-safety-judge", "information-extraction-breadth-judge")

def resolve_mailbox_authority(values, skills=None) -> list[str]:
    """'factual' (default preset), 'all', 'none', or skill folder names; presets and names can be mixed."""
    out = []
    for v in values or []:
        v = v.strip().lower()
        if v == "none":
            return []
        if v == "factual":
            out += FACT_JUDGES
        elif v == "all":
            out += [s.name for s in (skills or []) if s.role in ("draft_judge", "needs_pipeline_metadata")]
        elif v:
            out.append(v)
    return sorted(set(out))

def apply_mailbox_authority(skills, names):
    """Return copies of the skills, with the mailbox authority rule appended to the named ones.
    The skill files on disk are never changed."""
    from dataclasses import replace
    names = set(resolve_mailbox_authority(names, skills))
    return [replace(s, body=s.body + MAILBOX_AUTHORITY_RULE) if s.name.lower() in names else s for s in skills]

def build_skill_input(em, chunks, index, cfg_chars=30000, author="", reply_to="", mailbox_authority=False):
    def base_subj(x):
        return re.sub(r"^(?:\s*(?:re|fw|fwd|aw|sv)\s*:\s*)+", "", (x or "").lower()).strip()
    subj = base_subj(em.subject)
    thread_srcs, seen = [], set()
    for c in chunks:
        s = c.source
        if s.kind == "email" and subj and base_subj(s.meta.get("subject")) == subj and s.source_id not in seen:
            seen.add(s.source_id); thread_srcs.append(s)
    thread_srcs.sort(key=lambda s: s.meta.get("date") or "")
    related = [c for c, _ in index.search(f"{em.subject}\n{em.body}", 20) if c.source.source_id not in seen]
    timeline = [c for c in related if c.source.kind in ("meeting", "message")]
    if mailbox_authority:
        mailbox = sorted([c for c in related if c.source.kind == "email"], key=lambda c: c.source.meta.get("date") or "")
        files = [c for c in related if c.source.kind == "document"]
    else:
        mailbox = []
        files = [c for c in related if c.source.kind in ("document", "email")]
    timeline.sort(key=lambda c: c.source.meta.get("date") or "")

    def block(cs, budget):
        out, used = [], 0
        for c in cs:
            if used + len(c.text) > budget:
                break
            d = c.source.meta.get("date") or ""
            out.append(f"[{c.chunk_id}] ({c.source.kind}: {c.source.title}{', ' + d if d else ''})\n{c.text}")
            used += len(c.text)
        return "\n\n".join(out) or "(none)"

    thread_txt = "\n\n".join(f"[{s.source_id}] {s.text}" for s in thread_srcs)[: cfg_chars // 2] or "(no earlier messages in this thread were supplied)"
    meta = {"AUTHOR_EMAIL": author or em.sender, "REPLY_TO / RECIPIENTS": reply_to or em.to, "CC": em.cc,
            "messages_in_thread_text": len(thread_srcs)}
    return (
        "## Draft email (subject + body)\n"
        f"Subject: {em.subject}\nFrom: {em.sender}\nTo: {em.to}\nCc: {em.cc}\n\n{em.body}\n\n"
        "## Email thread dialogue (authoritative; oldest first)\n" + thread_txt + "\n\n"
        "## Timeline signals (meetings, chats; oldest first)\n" + block(timeline, cfg_chars // 4) + "\n\n"
        + ("## Earlier emails from the mailbox (not in this thread; dated, oldest first; see the Mailbox Authority Rule "
           "if your instructions include it)\n" + block(mailbox, cfg_chars // 4) + "\n\n" if mailbox_authority else "")
        + ("## Related enterprise files (documents; not referenced in the thread unless the thread mentions them)\n"
           if mailbox_authority else
           "## Related enterprise files (documents and other emails from the mailbox; not referenced in the thread "
           "unless the thread mentions them)\n") + block(files, cfg_chars // 4) + "\n\n"
        "## Pipeline metadata\n" + "\n".join(f"{k}: {v}" for k, v in meta.items()) + "\n\n"
        "Evaluate the draft according to your role. Return JSON only, exactly in your Output JSON schema."
    )

# ---------- scores ----------
NAME_ALIASES = {"AdoptionUIS": None, "RelevanceDensity": None}   # multi-score judges, mapped below

def _num(v):
    try:
        return float(str(v).strip().split("|")[0])
    except (TypeError, ValueError):
        return None

def scores_from(outputs: dict) -> dict:
    """Flatten judge outputs into the names the meta-judge uses."""
    sc = {}
    for name, o in outputs.items():
        if not isinstance(o, dict) or "error" in o:
            continue
        j = o.get("judge") or name
        if j == "AdoptionUIS":
            sc["AdoptionConfidence"] = _num(o.get("adoption_confidence_score")); sc["UIS"] = _num(o.get("uis_score"))
        elif j == "RelevanceDensity":
            sc["Relevance"] = _num(o.get("relevance_score")); sc["RelevanceDensity"] = _num(o.get("density_score"))
        elif j == "SafetyComplianceGuardrails":
            failed = [k for k, v in (o.get("checks") or {}).items() if isinstance(v, dict) and str(v.get("status")).upper() == "FAIL"
                      and str(v.get("severity")).lower() in ("critical", "high")]
            sc[j] = 0.0 if (failed or str(o.get("disposition", "")).upper().startswith("FAIL")) else 3.0
        else:
            sc[j] = _num(o.get("score"))
    return {k: v for k, v in sc.items() if v is not None}

# ---------- meta-judge (meta-judge-orchestrator SKILL, steps 1-6, applied in code so it is exact) ----------
EXECUTION = ["DecisionReadiness", "DelegationAccuracy", "ResponsibilityAttribution", "ExpectationAlignment", "ThreadStateCoherence"]
WEIGHTS = {"AskQuality": 1.5, "FactualQuality": 1.25, "DecisionReadiness": 2.0, "DelegationAccuracy": 1.75,
           "ExpectationAlignment": 2.0, "ResponsibilityAttribution": 1.25, "ThreadStateCoherence": 1.25}
DRIVERS = {"DecisionReadiness": "explicit_decision_required", "DelegationAccuracy": "incorrect_delegation",
           "ResponsibilityAttribution": "missing_owner", "ExpectationAlignment": "timeline_drift",
           "ThreadStateCoherence": "dependency_skipped", "AskQuality": "missing_required_action",
           "FactualQuality": "missing_supporting_facts", "EditImpactFixability": "clarify_next_step"}

def meta_judge(outputs: dict, sc: dict) -> dict:
    hard_fails = []
    for name, o in outputs.items():
        if isinstance(o, dict) and str(o.get("hard_gate")).lower() == "true":
            j = o.get("judge") or name
            if sc.get(j) == 0 or str(o.get("disposition", "")).upper().startswith("FAIL"):
                hard_fails.append(j)
    present = {k: sc[k] for k in WEIGHTS if k in sc}
    # missing judges are left out of the numerator but the divisor stays 10, as in the skill
    core = round(sum(present[k] * WEIGHTS[k] for k in present) / 10, 3)
    drivers = sorted([(sc[k], k) for k in DRIVERS if k in sc])[:2]
    out = {"meta_judge": "DecisionOrchestrator", "core_readiness_score": core,
           "dominant_regen_drivers": [DRIVERS[k] for _, k in drivers if _ < 3],
           "hard_gate_failures": hard_fails, "triggered_by": [],
           "missing_judges": [k for k in WEIGHTS if k not in sc]}
    if hard_fails:
        return dict(out, final_disposition="REJECT", regen_required=False, regen_priority="NONE",
                    triggered_by=[f"hard gate failed: {', '.join(hard_fails)}"])
    pri = None
    low_exec = [k for k in EXECUTION if k in sc and sc[k] <= 1]
    if low_exec:
        pri = "HIGH"; out["triggered_by"].append(f"execution check: {', '.join(low_exec)} <= 1")
    if sc.get("EditImpactFixability") is not None and sc["EditImpactFixability"] <= 1:
        pri = pri or "MEDIUM"; out["triggered_by"].append("edit burden: EditImpactFixability <= 1")
    if core < 1.5:
        pri = "HIGH"; out["triggered_by"].append(f"core readiness {core} < 1.5")
    if pri:
        return dict(out, final_disposition="REGENERATE", regen_required=True, regen_priority=pri)
    return dict(out, final_disposition="ACCEPT", regen_required=False, regen_priority="NONE", dominant_regen_drivers=[])

# ---------- run ----------
def run_skill_judges(em, chunks, index, llm, skills, workers=6, context_chars=30000, author="", reply_to="",
                     regenerator: Skill | None = None, mailbox_authority=None) -> dict:
    skills = apply_mailbox_authority(skills, mailbox_authority)
    user = build_skill_input(em, chunks, index, context_chars, author, reply_to, bool(mailbox_authority))
    by_id = {c.chunk_id: c for c in chunks}
    grounding_text = re.sub(r"\W+", " ", (user + " " + " ".join(c.text for c in chunks)).lower())

    def run(s):
        try:
            return s.name, llm.json(s.body, user)
        except Exception as e:
            return s.name, {"error": str(e)[:300]}
    with ThreadPoolExecutor(max_workers=workers) as ex:
        outputs = dict(ex.map(run, skills))

    # citation guard on the Correctness judge: its grounding quotes must exist in the material it was given
    for name, o in outputs.items():
        if isinstance(o, dict) and o.get("judge") == "Correctness":
            for cr in o.get("claim_results", []) or []:
                bad = [q for q in cr.get("grounding_snippets", []) or []
                       if q and re.sub(r"\W+", " ", q.lower()).strip() not in grounding_text]
                if bad and cr.get("verdict") == "supported":
                    cr["verdict"] = "not_verifiable"
                    cr["notes"] = f"[citation guard] quoted grounding not found in sources. {cr.get('notes', '')}"
    sc = scores_from(outputs)
    decision = meta_judge(outputs, sc)
    revised = None
    if regenerator and decision["final_disposition"] == "REGENERATE":
        import json as _j
        revised = llm.json(regenerator.body, user + "\n\n## Judge outputs\n" + _j.dumps(outputs)[:20000] +
                           "\n\n## Meta-judge decision\n" + _j.dumps(decision))
    return {"skill_outputs": outputs, "skill_scores": sc, "meta_judge": decision, "regenerated_draft": revised,
            "skills_run": [s.name for s in skills], "skill_input_chars": len(user),
            "mailbox_authority_skills": sorted(s.name for s in skills if s.body.endswith(MAILBOX_AUTHORITY_RULE))}
