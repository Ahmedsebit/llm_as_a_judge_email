"""Run: python -m pytest -q   (or python tests/test_pipeline.py)"""
import json, re, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from email_judge.loaders import load_email, load_sources
from email_judge.judge import judge_email
from email_judge.prompts import CLAIMS_SYSTEM, VERIFY_SYSTEM, RUBRIC_SYSTEM

EX = Path(__file__).resolve().parents[1] / "examples"

def _load():
    em = load_email(str(EX / "draft_email.txt"))
    src = load_sources([EX / "grounding/documents"], [EX / "grounding/emails"],
                       [EX / "grounding/messages"], [EX / "grounding/meetings"])
    return em, src

class ScriptedLLM:
    """Stands in for a real model so the LLM path is tested without network access."""
    usage = {"calls": 0}
    def json(self, system, user):
        self.usage["calls"] += 1
        if system == CLAIMS_SYSTEM:
            return {"claims": [
                {"id": "C1", "text": "The pilot covered 120 clinics.", "type": "number"},
                {"id": "C2", "text": "Brian will share the integration checklist by Friday.", "type": "commitment"},
                {"id": "C3", "text": "The production launch is confirmed for 15 January.", "type": "date"}]}
        if system == VERIFY_SYSTEM:
            claim = user.split("\n")[0]
            if "120 clinics" in claim:
                return {"label": "contradicted", "evidence_ids": ["DOC1#1"], "quote": "The pilot ran in 80 clinics",
                        "explanation": "Report says 80 clinics.", "confidence": 0.95}
            if "Brian" in claim:
                return {"label": "supported", "evidence_ids": ["MTG1#1"],
                        "quote": "I will share the integration checklist by Friday", "explanation": "", "confidence": 0.9}
            return {"label": "supported", "evidence_ids": ["NOPE#9"], "quote": "launch confirmed",
                    "explanation": "hallucinated citation", "confidence": 0.9}
        if system == RUBRIC_SYSTEM:
            return {"scores": {d: {"score": 4, "rationale": "ok", "evidence_ids": []} for d in
                               ["groundedness", "completeness", "correctness", "relevance", "clarity", "tone", "safety"]},
                    "missing_items": [{"item": "Answer whether the clinic price changes next year", "evidence_ids": ["EML1#1"]}],
                    "issues": [], "summary": "Recap is clear but contains a wrong figure."}

def test_sources_load_all_kinds():
    _, src = _load()
    assert {s.kind for s in src} == {"document", "email", "message", "meeting"}
    mtg = next(s for s in src if s.kind == "meeting")
    assert "Brian Otieno: Yes, I will share" in mtg.text

def test_offline_mode_catches_wrong_number():
    em, src = _load()
    r = judge_email(em, src, llm=None)
    assert r["verdict"] == "block"
    assert any("120" in i["text"] for i in r["issues"])

def test_llm_mode_with_citation_guard():
    em, src = _load()
    r = judge_email(em, src, llm=ScriptedLLM())
    labels = {c["id"]: c["label"] for c in r["claims"]}
    assert labels == {"C1": "contradicted", "C2": "supported", "C3": "not_found"}   # C3 downgraded: fake citation
    assert r["claims"][2]["citation_ok"] is False
    assert r["verdict"] == "block"
    assert r["rubric"]["missing_items"]

def test_zip_bundle(tmp_path=None):
    import tempfile, zipfile
    from email_judge.loaders import split_bundle
    d = Path(tmp_path or tempfile.mkdtemp())
    z = d / "grounding.zip"
    with zipfile.ZipFile(z, "w") as zf:
        for f in (EX / "grounding").rglob("*"):
            if f.is_file():
                zf.write(f, "project/" + str(f.relative_to(EX / "grounding")))
        zf.writestr("project/loose_notes.vtt", "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n<v A>hi")
    b = split_bundle(str(z))
    assert [len(b[k]) for k in ("documents", "emails", "messages", "meetings")] == [1, 1, 1, 2]

def test_mailbox_and_meetings_json_expand():
    from email_judge.loaders import drop_draft_copies
    em, src = _load()
    assert sum(x.kind == "email" for x in src) == 4          # one source per email in the mailbox file
    assert [x.title for x in src if x.kind == "meeting"] == ["Pilot review with ClientCo", "Weekly team sync"]
    kept, dropped = drop_draft_copies(em, src)
    assert dropped == 1 and all("120 clinics" not in x.text for x in kept if x.kind == "email")

def test_mbox_and_graph_json(tmp_path=None):
    import tempfile, mailbox, json
    from email.message import EmailMessage
    from email_judge.loaders import load_sources
    d = Path(tmp_path or tempfile.mkdtemp())
    mb = mailbox.mbox(str(d / "all.mbox"))
    for i in range(3):
        m = EmailMessage(); m["Subject"] = f"Note {i}"; m["From"] = "a@x.com"; m["Date"] = "Mon, 1 Dec 2026 10:00:00 +0300"
        m.set_content(f"Budget line {i} is approved."); mb.add(m)
    mb.flush()
    (d / "graph.json").write_text(json.dumps({"value": [{"subject": "G", "receivedDateTime": "2026-11-01T00:00:00Z",
        "from": {"emailAddress": {"address": "g@x.com"}}, "body": {"contentType": "html", "content": "<p>Hello <b>there</b></p>"}}]}))
    src = load_sources(emails=[d])
    assert len(src) == 4 and "Hello there" in " ".join(src[-1].text.split()) and "Date: 2026-11-01" in src[-1].text

class EmbeddingLLM(ScriptedLLM):
    """Adds a toy embedder (bag of letters) and judges the price claim the way a real model should."""
    embed_model = "toy"
    def __init__(self):
        self.usage = {"calls": 0}; self.seen = []
    def embed(self, texts):
        return [[t.lower().count(ch) for ch in "abcdefghijklmnopqrstuvwxyz0123456789"] for t in texts]
    def json(self, system, user):
        if system == VERIFY_SYSTEM and "KES 6,000" in user.split("\n")[0]:
            self.seen.append(user)
            return {"label": "outdated", "evidence_ids": ["EML2#1"], "quote": "the clinic tier moves to KES 6,500 per month",
                    "explanation": "Finance email of 25 Nov raises the price.", "confidence": 0.9}
        if system == CLAIMS_SYSTEM:
            return {"claims": [{"id": "C1", "text": "Pricing for the clinic tier stays at KES 6,000 per month.", "type": "number"}]}
        return super().json(system, user)

def test_hybrid_retrieval_dates_and_votes():
    import tempfile
    from email_judge.judge import Config
    em, src = _load()
    llm = EmbeddingLLM()
    cache = str(Path(tempfile.mkdtemp()) / "emb.jsonl")
    r = judge_email(em, src, llm=llm, cfg=Config(votes=3, embedding_cache=cache))
    assert r["grounding_stats"]["retrieval"].startswith("hybrid")
    assert r["claims"][0]["label"] == "outdated" and "votes: 3/3" in r["claims"][0]["explanation"]
    ev = llm.seen[0]
    assert "EML2#1" in ev and "2026-11-25" in ev                 # the newer finance email was retrieved, with its date
    assert Path(cache).exists()                                  # mailbox embeddings cached for the next run

def test_auto_provider_requires_a_model():
    import os
    from email_judge.llm import make_llm, LLMError
    for k in ("AZURE_OPENAI_ENDPOINT", "OPENAI_API_KEY"):
        os.environ.pop(k, None)
    os.environ["OLLAMA_HOST"] = "http://127.0.0.1:9"
    try:
        make_llm("auto"); assert False, "should have refused"
    except LLMError as e:
        assert "No judge model found" in str(e)

class SkillLLM:
    """Answers as each skill would, keyed off the skill's Role line, so the skills path runs offline."""
    embed_model = "toy"
    def __init__(self, scores, correctness_quote="The pilot ran in 80 clinics"):
        self.scores, self.q, self.usage, self.systems = scores, correctness_quote, {"calls": 0}, []
    def embed(self, texts):
        return [[t.lower().count(ch) for ch in "abcdefghijklmnopqrstuvwxyz"] for t in texts]
    def json(self, system, user):
        self.systems.append(system)
        role = re.search(r"# Role: (\w+)", system).group(1)
        if role == "REGEN":
            return {"subject": "Pilot update", "body": "revised"}
        out = {"judge": role, "hard_gate": '"hard_gate": true' in system, "score": str(self.scores.get(role, 3)),
               "disposition": "PASS", "suggested_fixes": ["fix it"]}
        if role == "Correctness":
            out["claim_results"] = [{"claim": "120 clinics", "verdict": "contradicted", "grounding_snippets": [self.q]},
                                    {"claim": "launch confirmed", "verdict": "supported", "grounding_snippets": ["totally invented quote"]}]
        return out

def test_skills_mode_meta_judge():
    import re as _re, tempfile
    globals()["re"] = _re
    from email_judge.judge import judge_email_with_skills, Config
    from email_judge.skills import load_skills, meta_judge
    em, src = _load()
    folder = str(Path(__file__).parent / "fixtures/skills")
    roles = {s.name: s.role for s in load_skills(folder)}
    assert roles["pipeline-results-logger"] == "not_a_draft_judge" and roles["recipient-resolution-judge"] == "needs_pipeline_metadata"
    cfg = Config(embedding_cache=str(Path(tempfile.mkdtemp()) / "e.jsonl"))
    # all 3s -> ACCEPT ; skills run unchanged as system prompts; opt-in and non-draft skills are not run
    llm = SkillLLM({})
    r = judge_email_with_skills(em, src, llm, folder, cfg=cfg)
    assert r["meta_judge"]["final_disposition"] == "ACCEPT" and r["verdict"] == "ship"
    assert len(r["skills_run"]) == 10 and "recipient-resolution-judge" not in r["skills_run"]
    assert any("# Role: Correctness" in s for s in llm.systems)
    # invented grounding quote is downgraded by the citation guard
    assert [c["label"] for c in r["claims"]] == ["contradicted", "not_found"]
    # hard gate 0 -> REJECT
    r = judge_email_with_skills(em, src, SkillLLM({"Correctness": 0}), folder, cfg=cfg)
    assert r["meta_judge"]["final_disposition"] == "REJECT" and r["verdict"] == "block"
    # execution judge <= 1 -> REGENERATE HIGH, regeneration skill runs
    r = judge_email_with_skills(em, src, SkillLLM({"DecisionReadiness": 1}), folder, regenerate=True, cfg=cfg)
    mj = r["meta_judge"]
    assert (mj["final_disposition"], mj["regen_priority"]) == ("REGENERATE", "HIGH")
    assert "explicit_decision_required" in mj["dominant_regen_drivers"] and r["regenerated_draft"]["body"] == "revised"
    # core readiness exactly as in the orchestrator skill: all 3s -> (3 * 11) / 10 = 3.3
    assert meta_judge({}, {k: 3 for k in ["AskQuality","FactualQuality","DecisionReadiness","DelegationAccuracy",
        "ExpectationAlignment","ResponsibilityAttribution","ThreadStateCoherence"]})["core_readiness_score"] == 3.3

def test_mailbox_authority_rule():
    import re as _re, tempfile
    globals()["re"] = _re
    from email_judge.judge import judge_email_with_skills, Config
    from email_judge.skills import MAILBOX_AUTHORITY_RULE
    em, src = _load()
    folder = str(Path(__file__).parent / "fixtures/skills")
    tmp = str(Path(tempfile.mkdtemp()) / "e.jsonl")
    on_disk = (Path(folder) / "correctness-judge/SKILLS.md").read_text(encoding="utf-8")
    # default 'factual' preset: every fact-checking judge present in the folder gets the rule, others do not
    llm = SkillLLM({})
    r = judge_email_with_skills(em, src, llm, folder, cfg=Config(embedding_cache=tmp))
    assert r["mailbox_authority_skills"] == ["commitment-safety-judge", "correctness-judge", "expectation-alignment-judge",
                                             "factual-quality-judge", "thread-state-coherence-judge"]
    assert not any("Mailbox Authority Rule" in x and "# Role: AskQuality" in x for x in llm.systems)
    # a single named judge
    llm = SkillLLM({})
    r = judge_email_with_skills(em, src, llm, folder, cfg=Config(embedding_cache=tmp, mailbox_authority=("correctness-judge",)))
    with_rule = [x for x in llm.systems if "Mailbox Authority Rule" in x]
    assert len(with_rule) == 1 and "# Role: Correctness" in with_rule[0]
    # the skill file itself is never changed
    assert (Path(folder) / "correctness-judge/SKILLS.md").read_text(encoding="utf-8") == on_disk
    # 'none' keeps the original thread-only rule and the original input layout
    llm = SkillLLM({})
    r = judge_email_with_skills(em, src, llm, folder, cfg=Config(embedding_cache=tmp, mailbox_authority=("none",)))
    assert not any("Mailbox Authority Rule" in x for x in llm.systems) and r["mailbox_authority_skills"] == []

def test_mailbox_section_in_input():
    from email_judge.skills import build_skill_input
    from email_judge.retrieval import chunk_sources, HybridIndex
    em, src = _load()
    ch = chunk_sources(src); ix = HybridIndex(ch, None, None)
    on = build_skill_input(em, ch, ix, mailbox_authority=True)
    off = build_skill_input(em, ch, ix, mailbox_authority=False)
    assert "## Earlier emails from the mailbox" in on and "## Earlier emails from the mailbox" not in off
    sect = on.split("## Earlier emails from the mailbox")[1].split("## Related enterprise files")[0]
    assert "(email:" in sect and "(document:" not in sect

if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn(); print("PASS", name)
