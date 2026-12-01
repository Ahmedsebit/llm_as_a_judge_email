# Email Judge: project guide

## What this project does

Email Judge reviews a draft or sent email against supporting documents, mailbox
messages, chats, and meeting transcripts. It produces a **ship**, **revise**, or
**block** recommendation, together with issues and supporting evidence.

The project is a Python command-line application with a local web interface,
batch evaluation, and data-export commands. It does not send emails or change a
mailbox. An optional regeneration skill can suggest a replacement draft, but
the replacement is not automatically sent or judged again.

There are two evaluation paths:

| Mode | How it works | When to use it |
|---|---|---|
| Built-in judge | Extracts claims, retrieves evidence for each, verifies citations, and scores a seven-dimension rubric | Evaluate an email without a separate skills collection |
| Skills judge | Runs selected Markdown judge skills in parallel and combines their scores using rules implemented in Python | Apply a team's specialized evaluation criteria |

Offline mode is a heuristic smoke test for the built-in path, not a substitute
for an LLM judgment. Skills mode requires a model.

## Run it locally

Run commands from the repository root. The core application uses the Python
standard library; `requirements.txt` lists optional document readers and pytest.
Python 3.9 or later is the stated minimum. The following examples use PowerShell.

### Try the bundled example without credentials

```powershell
python -m email_judge .\examples\draft_email.txt .\examples\grounding --provider offline --no-skills --out .\out\demo
```

Open `out\demo.html` for the report. The same run writes `out\demo.json` and
`out\demo.md`. The example intentionally contains questionable claims, so a
nonzero verdict exit code is expected.

### Configure a real model

```powershell
python -m email_judge init
```

Edit the generated `email-judge.json` and `.env` files. For the built-in judge,
set `"skills": null`; the generated template points to a placeholder external
skills folder. Set `"grounding": "examples\\grounding"` to use the bundled
sources, or replace it with your own bundle path.

For example, a minimal project configuration is:

```json
{
  "provider": "openai",
  "model": "gpt-4o-mini",
  "skills": null,
  "grounding": "examples\\grounding",
  "out": "out\\judgment"
}
```

Set `OPENAI_API_KEY` in `.env`, or configure Azure OpenAI or Ollama using the
[README's model settings](../README.md#models). Remove unused placeholder values
from `.env` when using automatic provider detection: Azure credentials take
precedence over OpenAI, followed by a reachable Ollama instance.

```powershell
python -m email_judge check
python -m email_judge .\examples\draft_email.txt
python -m email_judge web
```

The web app defaults to `http://127.0.0.1:8765`. Its model calls still go to the
configured provider; a local interface does not imply local inference.

If you need PDF, Word, PowerPoint, or Outlook `.msg` readers, install the
optional requirements:

```powershell
python -m pip install -r .\requirements.txt
```

## Architecture and data flow

```text
CLI / batch / local web interface
                |
      settings + shared runner
                |
    draft loader + grounding loaders
                |
      remove mailbox draft copies
                |
    chunks + keyword/hybrid retrieval
                |
       +--------+---------+
       |                  |
 built-in pipeline    skill judges
       |                  |
 claim/rubric rules   meta-judge rules
       |                  |
       +--------+---------+
                |
     result dictionary + reports
```

### 1. Load settings and inputs

Settings are merged in increasing precedence: built-in defaults, personal
`~\.email-judge.json`, project `email-judge.json` (or `--config`), and CLI options.
Relative `skills` and `grounding` paths are resolved against their settings file;
the output prefix is used relative to the process working directory.

The settings loader reads `.env` next to the selected project configuration and
in the working directory without replacing existing environment variables.
`EMAIL_JUDGE_SKILLS` can supply a skills folder when none is configured;
`--no-skills` explicitly selects the built-in path.

Grounding can be a folder, a zip, or explicit `--documents`, `--emails`,
`--messages`, and `--meetings` inputs. Use this folder layout to avoid ambiguous
file classification:

```text
grounding\
  documents\   reports, specifications, slides
  emails\      mailbox exports or individual messages
  messages\    chat exports
  meetings\    transcripts, meeting JSON, or recordings
```

Loaders normalize inputs into `Source` objects. Each mailbox email and each
meeting in a JSON collection becomes an individual source. IDs such as `DOC1`,
`EML2`, `MSG1`, and `MTG3` identify their type and position in the loaded data.
Recordings need `--transcribe` and a provider with speech-to-text support in the
single-email CLI path; supplying transcripts works across interfaces.

Before retrieval, mailbox entries resembling the draft are removed using
normalized body comparisons so a copy cannot serve as evidence for itself.
This is a heuristic, not identity-based deduplication.

### 2. Build the evidence index

Sources are packed into line-preserving chunks, targeting 160 words with
30-word overlap. Long individual lines can exceed that target. Chunk IDs such
as `EML2#1` identify passages within a source.

BM25 provides keyword retrieval without external dependencies. With a configured
embedding model, `HybridIndex` combines BM25 and cosine-similarity rankings using
reciprocal-rank fusion. Source embeddings are cached by model name and text hash
in `.email_judge_cache\embeddings.jsonl`; query embeddings are requested during
search.

The pipeline probes embeddings before building the index. If that probe fails,
it records the reason and uses keyword search. Later embedding failures can
still fail a run. Use `--no-embeddings` to explicitly choose keyword-only search.

### 3. Evaluate the draft

#### Built-in path

1. Deterministic checks flag empty bodies, placeholders, unsupported numbers,
   dates, links, addresses, and excessive length.
2. The model extracts atomic claims, capped at 25 by default.
3. Each claim retrieves evidence and is labeled `supported`, `contradicted`,
   `not_found`, or `outdated`. Claims are checked in parallel. `--votes` repeats
   each verification and selects a majority label.
4. The citation guard checks evidence IDs and normalizes quoted text before
   matching it against the cited passages. Invalid support is downgraded to
   `not_found`. A supported claim must cite evidence, but an empty quote is
   currently permitted.
5. A separate model call reviews groundedness, completeness, correctness,
   relevance, clarity, tone, and safety on a 1-5 scale. Its context combines the
   same-subject thread, cited passages, and draft-related retrieval results.
6. Python rules determine the final verdict rather than asking the model to
   choose it directly.

With the default configuration, critical issues block the email. Otherwise,
more than 20% unsupported or outdated claims, a rubric score below 3, or any
major issue triggers revision. Contradictions are critical; outdated claims and
claims not found in evidence are major issues. Consequently, even one
`not_found` claim can trigger revision below the percentage threshold.

#### Skills path

`load_skills` discovers one `SKILL.md` or `SKILLS.md` per immediate subfolder.
Default selection runs draft judges; pipeline-metadata judges are opt-in.
`--only`, `--include`, and `--exclude` control selection. The fixture skills
under `tests\fixtures\skills` are test inputs, not a complete production suite.

Each selected skill receives the draft, same-subject email thread, relevant
meetings/chats, related files, and author/recipient metadata. Skill Markdown
provides the model instructions. With mailbox authority enabled, a rule is
appended in memory for selected judges, permitting relevant earlier mailbox
emails to act as stronger evidence. Skill files on disk are not modified.

The meta-judge is implemented in Python, not an additional orchestrator model
call. A hard-gate output with score 0 or a failing disposition maps to
`REJECT`/`block`. Low execution or fixability scores, or core readiness below
1.5, map to `REGENERATE`/`revise`; otherwise the result is `ACCEPT`/`ship`.
Core readiness uses fixed weights and divides by 10 even when judges are missing.

Individual skill errors are recorded rather than aborting all judges.
Deterministic checks are included as issues, but do not independently override
the skills meta-verdict. The correctness citation guard can downgrade claim
details without recomputing the skill's original score. Inspect issues,
`skill_outputs`, and `meta_judge.missing_judges`, not just the final disposition.

When `--regenerate` is enabled and an email-drafter-regeneration skill is
available, a `REGENERATE` decision triggers one rewrite call.

### 4. Produce reports

The single-email command writes JSON, Markdown, and HTML using the `--out`
prefix. A generated replacement is also written as `<out>_regenerated.json`.
The result includes the draft, source summaries, claim labels, issues, scores,
retrieval statistics, and model usage when available. Skills mode adds raw
skill outputs and the meta-judge decision.

Single-email exit codes are `0` for ship, `1` for revise, `3` for block, and
`2` for an application error. Batch mode instead returns success when cases ran
without errors, even if individual emails were revised or blocked.

## Other workflows

**Batch evaluation:** `python -m email_judge batch .\drafts .\grounding.zip`
evaluates multiple drafts with shared grounding and optional per-case bundles.
Add `--labels .\labels.csv` for accuracy, Cohen's kappa, flagging/blocking
precision and recall, and per-judge metrics. Outputs include per-email JSON/HTML,
`results.csv`, `summary.json`, and `summary.html`. `--resume` reuses existing
per-email JSON; use a fresh output directory after changing inputs or settings.

**Web interface:** uploads and pasted drafts use the same runner. Jobs execute
in background threads, reports remain in process memory, and the per-job upload
directory is removed afterward. Keep the default loopback binding; this is a
local utility, not an authenticated multi-user service.

**Export:** `python -m email_judge export` supports Microsoft Graph, mbox, IMAP,
and folders of mail files. Exports normalize data into the grounding layout and
merge with existing output. Graph requires an access token or optional MSAL
device-code authentication and appropriate permissions. See the
[export instructions](../README.md#export-your-data-into-a-grounding-zip-export).

## Source map

| File | Responsibility |
|---|---|
| `email_judge\__main__.py`, `cli.py` | Module entry point, commands, exit codes, report files |
| `email_judge\settings.py` | Configuration precedence, `.env`, setup templates |
| `email_judge\runner.py` | Shared grounding loading, judgment dispatch, setup checks, friendly errors |
| `email_judge\loaders.py` | Drafts, source formats, bundles, draft-copy filtering |
| `email_judge\retrieval.py` | Chunking, BM25, embeddings cache, hybrid search |
| `email_judge\llm.py` | Provider HTTP clients, JSON parsing/retry, embeddings, transcription |
| `email_judge\judge.py`, `prompts.py` | Built-in pipeline, prompts, result assembly, skills entry point |
| `email_judge\skills.py` | Skill discovery, context construction, parallel execution, aggregation |
| `email_judge\report.py` | Markdown and HTML rendering |
| `email_judge\batch.py`, `web.py`, `export.py` | Batch metrics, local HTTP interface, grounding exports |
| `examples\` | Sample draft, grounding bundle, example reports |
| `skill_updates\` | Optional standalone skill update |
| `tests\` | Scripted-model, retrieval, skills, settings, batch, web, and export tests |

Run the existing tests without model credentials:

```powershell
python -m pytest -q
```

Alternatively, run `python .\tests\test_pipeline.py`,
`python .\tests\test_batch_web.py`, and `python .\tests\test_export.py`.
Tests use scripted models and fake export services; web tests exercise a local
HTTP server.

## Trust and data-handling limits

The verdict is a review aid, not proof of factual accuracy. Retrieval can miss
relevant passages, context is bounded, and both prompts and skills depend on
model behavior. Dates influence ordering and model instructions; the code does
not enforce a universal cutoff excluding evidence created after the draft.
Compare decisions against human-labeled examples before using them as a gate.

Drafts, retrieved evidence, and optionally recording content go to the configured
model endpoint. Only use endpoints approved for the data. Azure configuration
alone does not establish a data-residency or retention guarantee. Ollama is local
only when its configured host and deployment are local.

Reports contain draft text, evidence excerpts, and potentially sensitive
metadata. Exports, embedding caches, and zip-extraction temporary directories
also need appropriate storage and retention controls. Bundle extraction creates
temporary directories that are not generally cleaned up by the loader, even
when the web upload directory is deleted. Prefer grounding folders if avoiding
those extracted copies is important.

Keep `.env`, real mailbox exports, generated reports, and caches out of commits.
The repository ignores common default locations, not every custom output path.
