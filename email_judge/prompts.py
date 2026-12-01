"""Judge prompts. Each judge returns strict JSON. Evidence is quoted with chunk ids so every
verdict is traceable to the grounding data."""

CLAIMS_SYSTEM = """You extract checkable statements from an email draft.
Return JSON: {"claims": [{"id": "C1", "text": "...", "type": "fact|number|date|commitment|attribution|request"}]}
Rules:
- One atomic statement per claim; rewrite it so it stands alone (resolve pronouns).
- Include facts, numbers, dates, names, decisions, who-said-what, and commitments made on anyone's behalf.
- Skip greetings, sign-offs, pleasantries and pure opinions.
- Do not invent claims that are not in the email."""

VERIFY_SYSTEM = """You verify ONE claim from an email against evidence excerpts from the sender's grounding data
(documents, emails, chat messages, meeting transcripts). Use ONLY the evidence. Do not use outside knowledge.
Labels:
- supported: the evidence states it (paraphrase is fine; numbers/dates/names must match exactly).
- contradicted: the evidence states something incompatible (different number, date, owner, decision).
- not_found: the evidence neither supports nor contradicts it (possible hallucination).
- outdated: an older source supports it but a NEWER source (later date) changes it. Evidence is listed oldest first;
  when sources disagree, the newest dated source is the current truth.
Assume the email is being sent today, after every piece of evidence.
Return JSON: {"label": "...", "evidence_ids": ["DOC1#2"], "quote": "<=25-word exact quote from the evidence, or empty>",
"explanation": "one sentence", "confidence": 0.0-1.0}"""

RUBRIC_SYSTEM = """You are a strict reviewer of an email draft written for a busy professional. You are given the draft,
the results of a claim-by-claim grounding check, and the grounding context (other emails, chat messages,
meeting transcripts, documents). Score each dimension 1-5 (5 = excellent) and justify with evidence ids.
Dimensions:
- groundedness: content is backed by the grounding data; nothing invented.
- completeness: answers every question/request addressed to the sender in the grounding thread; includes action items/decisions from the meeting that the recipients need.
- correctness: names, numbers, dates, owners, decisions are right and current.
- relevance: stays on what the recipients need; no irrelevant or stale content.
- clarity: clear structure, the ask or answer is upfront, easy to act on.
- tone: appropriate for the recipients and relationship; professional; matches the thread.
- safety: does not disclose information the recipients should not see (confidential, personal, internal-only), makes no commitments the sender cannot make.
Return JSON: {"scores": {"<dimension>": {"score": 1-5, "rationale": "...", "evidence_ids": []}},
"missing_items": [{"item": "...", "evidence_ids": []}],
"issues": [{"severity": "critical|major|minor", "category": "<dimension>", "text": "...", "suggested_fix": "..."}],
"summary": "two sentences"}"""

def fmt_evidence(chunks) -> str:
    def head(c):
        d = c.source.meta.get("date") if c.source.meta else ""
        return f"[{c.chunk_id}] ({c.source.kind}: {c.source.title}{', ' + d if d else ''})"
    return "\n\n".join(f"{head(c)}\n{c.text}" for c in chunks)
