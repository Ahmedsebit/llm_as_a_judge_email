"""The judging pipeline:
1. Deterministic checks (free, instant)       -> placeholders, unsupported numbers/dates/links/emails, length.
2. Claim extraction (LLM)                     -> atomic checkable statements.
3. Retrieval + claim verification (LLM)       -> supported / contradicted / not_found / outdated, with evidence.
4. Citation guard                             -> evidence ids must exist and quotes must appear in the evidence.
5. Rubric judge (LLM)                         -> 7 dimensions scored 1-5 with evidence.
6. Rule-based verdict                         -> ship / revise / block (rules are auditable, not LLM opinion).
"""
from __future__ import annotations
import re
from dataclasses import dataclass, field, asdict
from concurrent.futures import ThreadPoolExecutor
from .loaders import EmailUnderReview, Source, drop_draft_copies
from .retrieval import BM25, HybridIndex, EmbeddingCache, chunk_sources, tokens
from . import prompts

DIMENSIONS = ["groundedness", "completeness", "correctness", "relevance", "clarity", "tone", "safety"]

@dataclass
class Config:
    top_k: int = 4
    max_claims: int = 25
    context_chars: int = 24000         # grounding passed to the rubric judge
    block_on_contradiction: bool = True
    revise_if_unsupported_ratio: float = 0.2
    revise_if_any_score_below: int = 3
    workers: int = 4
    use_embeddings: bool = True          # meaning-based search alongside keywords (needs an embedding model)
    embedding_cache: str | None = ".email_judge_cache/embeddings.jsonl"
    votes: int = 1                       # >1: verify each claim several times and take the majority label
    # skills mode: judges that may use earlier mailbox emails (not in the thread) to contradict a claim
    mailbox_authority: tuple = ("factual",)   # preset: every fact-checking judge (see skills.FACT_JUDGES)

@dataclass
class ClaimResult:
    id: str
    text: str
    type: str
    label: str
    evidence_ids: list = field(default_factory=list)
    quote: str = ""
    explanation: str = ""
    confidence: float = 0.0
    citation_ok: bool = True

# ---------- 1. deterministic checks ----------
NUM_RE = re.compile(r"(?<![\w.])(?:[$€£]|KES\s?|USD\s?)?\d[\d,]*(?:\.\d+)?\s?(?:%|k|m|bn|million|billion)?(?![\w])", re.I)
DATE_RE = re.compile(r"\b(?:\d{1,2}(?:st|nd|rd|th)?\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*"
                     r"|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+\d{1,2}(?:st|nd|rd|th)?"
                     r"|\d{4}-\d{2}-\d{2}|(?:mon|tues|wednes|thurs|fri|satur|sun)day)\b", re.I)
PLACEHOLDER_RE = re.compile(r"\[(?:insert|name|date|tbd|todo|xx+|placeholder|add)[^\]]*\]|\{\{.*?\}\}|<[A-Z _]{3,}>|\bTBD\b|\bXXX\b", re.I)
URL_RE = re.compile(r"https?://\S+")
MAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")

def _norm_num(s: str) -> str:
    return re.sub(r"[,\s]|kes|usd", "", s.lower()).rstrip(".")

def deterministic_checks(em: EmailUnderReview, sources: list[Source]) -> list[dict]:
    ground = "\n".join(s.text for s in sources)
    ground_l = ground.lower()
    ground_nums = {_norm_num(n) for n in NUM_RE.findall(ground)}
    issues = []
    body = em.body
    if not body.strip():
        return [{"severity": "critical", "category": "completeness", "text": "Email body is empty.", "check": "empty"}]
    for m in PLACEHOLDER_RE.findall(body):
        issues.append({"severity": "critical", "category": "correctness", "check": "placeholder",
                       "text": f"Unfilled placeholder: {m}", "suggested_fix": "Fill in or remove the placeholder."})
    seen = set()
    for n in NUM_RE.findall(body):
        k = _norm_num(n)
        if len(k.strip("%$€£")) < 2 or k in seen:   # ignore single digits ("1 thing")
            continue
        seen.add(k)
        if k not in ground_nums and k.strip("%$€£") not in {x.strip("%$€£") for x in ground_nums}:
            issues.append({"severity": "major", "category": "groundedness", "check": "number",
                           "text": f"Number '{n.strip()}' does not appear anywhere in the grounding data.",
                           "suggested_fix": "Verify the figure against the source or remove it."})
    for d in set(x.lower() for x in DATE_RE.findall(body)):
        if d not in ground_l:
            issues.append({"severity": "minor", "category": "groundedness", "check": "date",
                           "text": f"Date/day '{d}' does not appear in the grounding data.",
                           "suggested_fix": "Confirm the date."})
    for u in URL_RE.findall(body):
        if u.rstrip(".,)") not in ground:
            issues.append({"severity": "major", "category": "groundedness", "check": "link",
                           "text": f"Link not found in grounding data: {u}", "suggested_fix": "Check the link is real."})
    for a in MAIL_RE.findall(body):
        if a.lower() not in ground_l:
            issues.append({"severity": "minor", "category": "safety", "check": "address",
                           "text": f"Email address not found in grounding data: {a}"})
    words = len(body.split())
    if words > 400:
        issues.append({"severity": "minor", "category": "clarity", "check": "length",
                       "text": f"Email is long ({words} words); consider tightening."})
    return issues

# ---------- offline heuristics (no LLM) ----------
def _offline_claims(body: str) -> list[dict]:
    sents = re.split(r"(?<=[.!?])\s+|\n+", body)
    out = []
    for s in sents:
        s = s.strip(" -•*")
        if len(tokens(s)) < 4 or re.match(r"(?i)^(hi|hello|dear|thanks|thank you|best|regards|cheers|let me know|looking forward|hope|feel free)\b", s):
            continue
        out.append({"id": f"C{len(out)+1}", "text": s, "type": "number" if NUM_RE.search(s) else "fact"})
    return out

def _offline_verify(claim: str, hits) -> dict:
    if not hits:
        return {"label": "not_found", "evidence_ids": [], "quote": "", "explanation": "No matching evidence.", "confidence": 0.5}
    ct = set(tokens(claim))
    best, ov = hits[0][0], 0.0
    for c, _ in hits:
        o = len(ct & set(tokens(c.text))) / max(1, len(ct))
        if o > ov:
            best, ov = c, o
    nums_claim = {_norm_num(n) for n in NUM_RE.findall(claim)}
    nums_ev = {_norm_num(n) for n in NUM_RE.findall(best.text)}
    if nums_claim and ov >= 0.4 and not nums_claim <= nums_ev:
        return {"label": "contradicted", "evidence_ids": [best.chunk_id], "quote": "",
                "explanation": "Overlapping evidence gives different figures (heuristic).", "confidence": 0.4}
    label = "supported" if ov >= 0.6 else "not_found"
    return {"label": label, "evidence_ids": [best.chunk_id] if label == "supported" else [], "quote": "",
            "explanation": f"Heuristic token overlap {ov:.0%}.", "confidence": round(ov, 2)}

# ---------- main ----------
def judge_email(em: EmailUnderReview, sources: list[Source], llm=None, cfg: Config | None = None) -> dict:
    cfg = cfg or Config()
    sources, dropped_copies = drop_draft_copies(em, sources)   # the draft must never be evidence for itself
    chunks = chunk_sources(sources)
    embedder, retrieval_mode = None, "keyword"
    if llm and cfg.use_embeddings:
        try:
            llm.embed(["probe"]); embedder, retrieval_mode = llm, "hybrid (keyword + embeddings)"
        except Exception as e:                       # no embedding deployment: fall back to keyword search
            retrieval_mode = f"keyword (embeddings unavailable: {str(e)[:120]})"
    index = HybridIndex(chunks, embedder, EmbeddingCache(cfg.embedding_cache) if embedder else None)
    by_id = {c.chunk_id: c for c in chunks}
    email_text = f"Subject: {em.subject}\nFrom: {em.sender}\nTo: {em.to}\nCc: {em.cc}\n\n{em.body}"

    det = deterministic_checks(em, sources)

    # 2. claims
    if llm:
        raw = llm.json(prompts.CLAIMS_SYSTEM, f"EMAIL DRAFT:\n{email_text}")
        claims = raw.get("claims", []) if isinstance(raw, dict) else raw
    else:
        claims = _offline_claims(em.body)
    claims = claims[: cfg.max_claims]

    # 3-4. verify each claim against retrieved evidence
    def verify(c):
        hits = index.search(c["text"], cfg.top_k)
        if llm:
            # oldest -> newest so the judge can see when a later source changed a fact
            ordered = sorted([h for h, _ in hits], key=lambda ch: (ch.source.meta or {}).get("date") or "")
            ev = prompts.fmt_evidence(ordered) or "(no evidence retrieved)"
            user = f"CLAIM: {c['text']}\n\nEVIDENCE (oldest first):\n{ev}"
            votes = [llm.json(prompts.VERIFY_SYSTEM, user) for _ in range(max(1, cfg.votes))]
            labels = [x.get("label", "not_found") for x in votes]
            top = max(set(labels), key=labels.count)
            v = next(x for x in votes if x.get("label") == top)
            if cfg.votes > 1:
                v = dict(v, explanation=f"{v.get('explanation', '')} (votes: {labels.count(top)}/{len(labels)})")
        else:
            v = _offline_verify(c["text"], hits)
        r = ClaimResult(c.get("id", ""), c["text"], c.get("type", "fact"), v.get("label", "not_found"),
                        v.get("evidence_ids", []) or [], v.get("quote", "") or "", v.get("explanation", ""),
                        float(v.get("confidence", 0) or 0))
        # citation guard: ids must exist; quote must be in the cited text
        bad_ids = [i for i in r.evidence_ids if i not in by_id]
        cited = " ".join(by_id[i].text for i in r.evidence_ids if i in by_id)
        quote_ok = (not r.quote) or (re.sub(r"\W+", " ", r.quote.lower()).strip()
                                     in re.sub(r"\W+", " ", cited.lower()))
        if bad_ids or not quote_ok or (r.label == "supported" and not r.evidence_ids):
            r.citation_ok = False
            if r.label == "supported":
                r.label, r.explanation = "not_found", f"Judge cited evidence that does not check out. {r.explanation}"
        return r

    with ThreadPoolExecutor(max_workers=cfg.workers) as ex:
        results = list(ex.map(verify, claims))

    # 5. rubric
    rubric = None
    if llm:
        # Grounding can be a whole mailbox, so the rubric sees what is RELEVANT, not everything:
        # (a) the thread (same subject), (b) passages retrieved for the draft, (c) evidence cited for claims.
        def base_subj(x):
            return re.sub(r"^(?:\s*(?:re|fw|fwd|aw|sv)\s*:\s*)+", "", (x or "").lower()).strip()
        subj = base_subj(em.subject)
        thread = [c for c in chunks if subj and c.source.kind == "email" and base_subj(c.source.meta.get("subject")) == subj]
        related = [c for c, _ in index.search(f"{em.subject}\n{em.body}", 12)]
        cited = [by_id[i] for r in results for i in r.evidence_ids if i in by_id]
        context, used, seen = [], 0, set()
        for c in thread + cited + related:
            if c.chunk_id in seen or used + len(c.text) > cfg.context_chars:
                continue
            seen.add(c.chunk_id); context.append(c); used += len(c.text)
        claim_tbl = "\n".join(f"{r.id} [{r.label}] {r.text} (evidence: {', '.join(r.evidence_ids) or '-'})" for r in results)
        rubric = llm.json(prompts.RUBRIC_SYSTEM,
                          f"EMAIL DRAFT:\n{email_text}\n\nCLAIM CHECK:\n{claim_tbl}\n\nGROUNDING CONTEXT:\n{prompts.fmt_evidence(context)}")

    # 6. verdict (rules)
    counts = {k: sum(r.label == k for r in results) for k in ["supported", "contradicted", "not_found", "outdated"]}
    n = max(1, len(results))
    grounded_rate = counts["supported"] / n
    issues = list(det)
    for r in results:
        if r.label in ("contradicted", "outdated"):
            issues.append({"severity": "critical" if r.label == "contradicted" else "major", "category": "correctness",
                           "text": f"{r.id} {r.label}: \"{r.text}\" — {r.explanation}", "evidence_ids": r.evidence_ids})
        elif r.label == "not_found":
            issues.append({"severity": "major", "category": "groundedness",
                           "text": f"{r.id} not supported by grounding: \"{r.text}\"", "evidence_ids": []})
    scores = {}
    if rubric:
        issues += [dict(i, source="rubric") for i in rubric.get("issues", [])]
        scores = {d: (rubric.get("scores", {}).get(d) or {}).get("score") for d in DIMENSIONS}

    reasons = []
    if any(i["severity"] == "critical" for i in issues):
        verdict = "block"; reasons.append("critical issue present")
    else:
        verdict = "ship"
        if (counts["not_found"] + counts["outdated"]) / n > cfg.revise_if_unsupported_ratio:
            verdict = "revise"; reasons.append(f"{counts['not_found'] + counts['outdated']} of {len(results)} claims unsupported")
        low = [d for d, s in scores.items() if isinstance(s, (int, float)) and s < cfg.revise_if_any_score_below]
        if low:
            verdict = "revise"; reasons.append("low score: " + ", ".join(low))
        if any(i["severity"] == "major" for i in issues) and verdict == "ship":
            verdict = "revise"; reasons.append("major issue present")
    if cfg.block_on_contradiction is False and verdict == "block" and counts["contradicted"]:
        verdict = "revise"

    return {
        "verdict": verdict, "verdict_reasons": reasons,
        "grounded_claim_rate": round(grounded_rate, 3), "claim_counts": counts,
        "scores": scores, "rubric": rubric, "claims": [asdict(r) for r in results],
        "issues": sorted(issues, key=lambda i: ["critical", "major", "minor"].index(i.get("severity", "minor"))),
        "email": {"subject": em.subject, "from": em.sender, "to": em.to, "cc": em.cc, "body": em.body},
        "sources": [{"id": s.source_id, "kind": s.kind, "title": s.title, "chars": len(s.text)} for s in sources],
        "mode": "llm" if llm else "offline-heuristic",
        "grounding_stats": {"sources": len(sources), "draft_copies_ignored": dropped_copies, "chunks": len(chunks),
                            "emails": sum(s.kind == "email" for s in sources),
                            "meetings": sum(s.kind == "meeting" for s in sources), "retrieval": retrieval_mode},
        "usage": getattr(llm, "usage", None),
    }

# ---------- skills mode: your judge skills + meta-judge orchestrator ----------
def judge_email_with_skills(em: EmailUnderReview, sources: list[Source], llm, skills_folder: str,
                            include=None, exclude=None, only=None, regenerate=False, cfg: Config | None = None,
                            author="", reply_to="") -> dict:
    from .skills import load_skills, select_skills, run_skill_judges
    cfg = cfg or Config()
    if llm is None:
        raise RuntimeError("Skills mode needs a judge model.")
    sources, dropped = drop_draft_copies(em, sources)
    chunks = chunk_sources(sources)
    embedder, retrieval_mode = None, "keyword"
    if cfg.use_embeddings:
        try:
            llm.embed(["probe"]); embedder, retrieval_mode = llm, "hybrid (keyword + embeddings)"
        except Exception as e:
            retrieval_mode = f"keyword (embeddings unavailable: {str(e)[:120]})"
    index = HybridIndex(chunks, embedder, EmbeddingCache(cfg.embedding_cache) if embedder else None)
    all_skills = load_skills(skills_folder)
    chosen = select_skills(all_skills, include, exclude, only)
    regen = next((s for s in all_skills if s.role == "regenerator"), None) if regenerate else None
    r = run_skill_judges(em, chunks, index, llm, chosen, cfg.workers, cfg.context_chars, author, reply_to, regen,
                         mailbox_authority=list(cfg.mailbox_authority or ()))
    mj = r["meta_judge"]
    verdict = {"ACCEPT": "ship", "REGENERATE": "revise", "REJECT": "block"}[mj["final_disposition"]]
    issues = [dict(i, source="deterministic") for i in deterministic_checks(em, sources)]
    for name, o in r["skill_outputs"].items():
        if not isinstance(o, dict):
            continue
        if "error" in o:
            issues.append({"severity": "major", "category": name, "text": f"Judge failed to run: {o['error']}"}); continue
        j = o.get("judge", name); sc = r["skill_scores"].get(j)
        fixes = o.get("suggested_fixes") or [f.get("suggested_fix") for f in o.get("failed_claims", []) or [] if isinstance(f, dict)]
        if j in mj["hard_gate_failures"]:
            issues.append({"severity": "critical", "category": j, "text": f"{j} hard gate failed",
                           "suggested_fix": "; ".join(x for x in fixes if x)[:400]})
        elif sc is not None and sc <= 1:
            issues.append({"severity": "major", "category": j, "text": f"{j} scored {sc:g}/3",
                           "suggested_fix": "; ".join(x for x in fixes if x)[:400]})
    claims = []
    for o in r["skill_outputs"].values():
        if isinstance(o, dict) and o.get("judge") == "Correctness":
            for i, c in enumerate(o.get("claim_results", []) or [], 1):
                claims.append({"id": f"C{i}", "text": c.get("claim", ""), "type": "fact",
                               "label": {"not_verifiable": "not_found"}.get(c.get("verdict"), c.get("verdict", "not_found")),
                               "evidence_ids": [], "quote": " | ".join(c.get("grounding_snippets", []) or [])[:300],
                               "explanation": c.get("notes", ""), "confidence": 0, "citation_ok": "[citation guard]" not in c.get("notes", "")})
    counts = {k: sum(c["label"] == k for c in claims) for k in ["supported", "contradicted", "not_found", "outdated"]}
    return {
        "verdict": verdict, "verdict_reasons": mj["triggered_by"] or [f"meta-judge: {mj['final_disposition']}"],
        "meta_judge": mj, "grounded_claim_rate": round(counts["supported"] / max(1, len(claims)), 3), "claim_counts": counts,
        "scores": r["skill_scores"], "rubric": None, "claims": claims,
        "issues": sorted(issues, key=lambda i: ["critical", "major", "minor"].index(i.get("severity", "minor"))),
        "skill_outputs": r["skill_outputs"], "skills_run": r["skills_run"], "mailbox_authority_skills": r["mailbox_authority_skills"], "regenerated_draft": r["regenerated_draft"],
        "email": {"subject": em.subject, "from": em.sender, "to": em.to, "cc": em.cc, "body": em.body},
        "sources": [{"id": s.source_id, "kind": s.kind, "title": s.title, "chars": len(s.text)} for s in sources],
        "mode": f"skills ({len(r['skills_run'])} judges from {skills_folder})",
        "grounding_stats": {"sources": len(sources), "draft_copies_ignored": dropped, "chunks": len(chunks),
                            "retrieval": retrieval_mode, "skill_input_chars": r["skill_input_chars"]},
        "usage": getattr(llm, "usage", None),
    }
