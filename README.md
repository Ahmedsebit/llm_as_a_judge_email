# Email Judge: grounded LLM-as-a-Judge for emails

Judges an email (a draft or a sent message) against the **grounding data** it should be based on:
documents, related emails, chat messages and meeting transcripts or recordings. It answers three questions:

1. **Is it true?** Each factual statement is checked against the sources and labelled *supported*, *contradicted*, *not found* or *outdated*, with the evidence ID and a quote.
2. **Is it complete?** Did it answer what was asked in the thread and include the meeting's decisions and actions?
3. **Is it good to send?** It is scored on groundedness, completeness, correctness, relevance, clarity, tone and safety.

The result is one of three verdicts: **ship**, **revise** or **block**, with reasons.

For a walkthrough of setup, architecture, data flow, and implementation limits, read the
[project guide](docs/PROJECT_GUIDE.md).

## Quick start (four commands)

```bash
python -m email_judge init                       # creates email-judge.json + .env in this folder
#   fill in .env (model key) and email-judge.json (skills folder, author, default grounding)
python -m email_judge check                      # tests the model, embeddings, skills folder and grounding
python -m email_judge draft.eml grounding.zip    # judge one email  -> judgment.json / .md / .html
python -m email_judge web                        # or use the web app at http://127.0.0.1:8765
```

| Command | What it does |
|---|---|
| `email_judge EMAIL [GROUNDING]` | Judge one email |
| `email_judge init` | Create `email-judge.json` and `.env` templates |
| `email_judge check` | Check the setup and say what to fix |
| `email_judge batch DRAFTS [GROUNDING] --labels labels.csv` | Judge many emails; precision and recall against your labels |
| `email_judge web` | Local web app: upload, judge, read the report |
| `email_judge export graph / mbox / imap / files` | Build the grounding zip from your mail, Teams chats and meeting transcripts |

### Settings file

Any option can live in `email-judge.json` (per project) or `~/.email-judge.json` (personal defaults); command-line
options override it. Relative paths are relative to the settings file. Keys and secrets go in `.env` next to it;
values already set in the environment are never overwritten.

```json
{
  "provider": "auto",
  "skills": "C:/Users/<you>/OneDrive - Microsoft/Documents/all_skills",
  "mailbox_authority": ["factual"],
  "author": "you@microsoft.com",
  "grounding": "grounding.zip",
  "votes": 1,
  "regenerate": false
}
```

Allowed keys: provider, model, skills, mailbox_authority, author, top_k, votes, embeddings, regenerate, include,
exclude, only, transcribe, grounding, out. A typo in a key, or invalid JSON, is reported with the line to fix.
Errors are one plain-English line (add `--debug` for the full trace). Exit codes: ship 0, revise 1, block 3, error 2.

## Models

A judge model is required. The tool picks one automatically: Azure OpenAI first, then OpenAI, then a local Ollama.

```bash
# Azure OpenAI (recommended for confidential mail: data stays in your tenant)
export AZURE_OPENAI_ENDPOINT=https://<resource>.openai.azure.com
export AZURE_OPENAI_API_KEY=...
export AZURE_OPENAI_DEPLOYMENT=gpt-4o                       # the judge
export AZURE_OPENAI_EMBEDDING_DEPLOYMENT=text-embedding-3-small   # meaning-based search (optional, recommended)

python -m email_judge draft.eml grounding.zip --out out/judgment
```

| Provider | Settings | Notes |
|---|---|---|
| Azure OpenAI | `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY`, `AZURE_OPENAI_DEPLOYMENT`, optional `AZURE_OPENAI_EMBEDDING_DEPLOYMENT`, `AZURE_TRANSCRIBE_DEPLOYMENT` | Best for confidential data |
| OpenAI | `OPENAI_API_KEY`, optional `EMBEDDING_MODEL`, `OPENAI_BASE_URL` | `--model gpt-4o` (the default is gpt-4o-mini) |
| Ollama (local) | `OLLAMA_HOST`, `--model llama3.1`, `OLLAMA_EMBED_MODEL=nomic-embed-text` | Nothing leaves your machine |

Useful options:
- `--votes 3` checks each statement three times and takes the majority. It's steadier, but costs three times as much.
- `--top-k 5` sets how many evidence passages are retrieved for each statement.
- `--no-embeddings` uses keyword search only.
- `--provider offline` runs a heuristic smoke test with no model. Don't use it for real judgments.

The command writes `judgment.json` (for pipelines), `judgment.md` and `judgment.html` (for people).
The exit code is 0 for ship, 1 for revise and 3 for block, so you can use it as a gate in a batch run or a CI pipeline.

**How the model is used**
- Search combines keywords with meaning (embeddings), so evidence phrased differently is still found. For example, "go-live is locked" still matches "launch confirmed".
- The mailbox is embedded once and cached in `.email_judge_cache/`, so later runs are fast and cheap.
- Evidence is given to the judge oldest first, with dates. The newest source counts as the current truth, which is how a statement gets marked **outdated**.
- Each statement costs one model call (or one per vote), plus one call for claim extraction and one for the overall review.

## Earlier emails as evidence (mailbox authority)

Your skills' Context Authority Rules let only the thread (Level 1/2) contradict a claim. Without a thread,
earlier emails could only make a claim "not verifiable". The tool relaxes this for every **fact-checking judge**:

- Earlier mailbox emails get their own input section, dated, oldest first.
- At run time a *Mailbox Authority Rule* is appended to those judges' instructions: an earlier email on the same
  topic counts as Level 2 and may contradict a claim; when sources disagree the newest wins.
- Documents, chats and meetings the thread does not reference stay Level 3.
- Your skill files are never changed. The report lists which judges ran with the rule.

The `factual` preset (default) covers: correctness, factual-quality, expectation-alignment, thread-state-coherence,
commitment-safety and information-extraction-breadth. Each judge keeps its own Output JSON schema.

```
--mailbox-authority                                   # default: factual
--mailbox-authority correctness-judge                 # only the correctness judge
--mailbox-authority all                               # every draft judge
--mailbox-authority none                              # original thread-only behaviour
```

`skill_updates/correctness-judge/SKILLS.md` is your correctness skill with the rule written in, if you would rather
update the skill itself in `all_skills` (then leave that judge out of `mailbox_authority` so it is not added twice).

## Inputs

**Easiest: one zip (or one folder) with everything.**

```bash
python -m email_judge draft.eml grounding.zip --out out/judgment
```

Layout inside the zip; the folder names decide the type:

```
grounding.zip
├── documents/   reports, specs, slides (pdf, docx, pptx, md, txt, html)
├── emails/      the thread and/or your WHOLE mailbox export (.mbox, .json, .jsonl, .eml, .msg)
├── messages/    chat exports (.json, .txt)
└── meetings/    meetings.json (many meetings with transcripts), .vtt, .srt, .txt or recordings
```

Synonyms also work: docs, mail, chats, teams, transcripts, recordings. Any file outside these folders is classified by its extension. For example, `.eml` is treated as an email, `.vtt` or `.mp4` as a meeting and `.pdf` as a document. A single wrapping top folder is fine.
Plain `.txt` files outside a named folder are treated as documents, so put chat or transcript `.txt` files in the right folder.

**Or pass each type separately** (files or folders, as many as you like; can be combined with `--grounding`):

| Input | Flag | Formats |
|---|---|---|
| Email to judge | `--email` | `.eml`, `.json` `{subject, from, to, cc, body}`, `.txt` with optional `Subject:/From:/To:` headers |
| Documents | `--documents` | `.pdf`, `.docx`, `.pptx`, `.md`, `.txt`, `.html` |
| Emails: a thread, your whole mailbox, or both | `--emails` | `.mbox` (Gmail Takeout, Thunderbird), `.json`/`.jsonl` (simple or Microsoft Graph format), `.eml`, `.msg`, folders of these |
| Messages (Teams, Slack, WhatsApp exports) | `--messages` | `.json` list of `{from, time, text}` or `.txt` |
| Meetings | `--meetings` | `meetings.json` holding many meetings and their transcripts; `.vtt` (speaker tags kept), `.srt`, `.txt`; recordings `.mp3 .mp4 .m4a .wav .webm` with `--transcribe` |

Folders are read recursively. Each source gets an ID (DOC1, EML1, MSG1, MTG1), and each passage gets a chunk ID (`MTG1#3`). Every verdict cites these IDs.

## Using your judge skills (`--skills`)

Point the tool at a folder of judge skills, with one `SKILL.md` or `SKILLS.md` per sub-folder (for example your `all_skills` folder). Each skill's markdown is used **unchanged** as the judge's instructions. The tool supplies the inputs the skills expect, runs them in parallel and combines them using the **meta-judge orchestrator** rules.

```bash
python -m email_judge --email draft.eml --grounding grounding.zip \
  --skills "C:/Users/<you>/OneDrive - Microsoft/Documents/all_skills" --regenerate
# or set EMAIL_JUDGE_SKILLS once in .env
```

| How a skill is used | Skills |
|---|---|
| **Run on every email** (22 draft judges; hard gates marked) | correctness ●, commitment-safety ●, privacy-sensitive-data-leakage ●, sensitive-information-request ●, safety-compliance-guardrails ●, audience-fit ●, escalation-appropriateness ●, email-object-integrity ●, ask-response-completeness-alignment ●, ask-quality, factual-quality, decision-readiness, delegation-accuracy, responsibility-attribution, expectation-alignment, thread-state-coherence, edit-impact-fixability, relevance-density, adoption-confidence-uis, style-matching, information-extraction-breadth, wow-factor |
| **Opt-in** with `--include` (these check a drafting pipeline's identity and recipient choices) | author-identity-validation-judge, recipient-resolution-judge |
| **Combines the results** (rules applied in code, exactly as written in the skill) | meta-judge-orchestrator |
| **Runs on REGENERATE with `--regenerate`** | email-drafter-regeneration (writes `<out>_regenerated.json`) |
| **Not run** (they judge other pipeline stages, not a draft) | collaborator-discovery, email-drafting-guide-quality, deterministic-prefilter, pipeline-infrastructure-monitor, pipeline-results-logger |
| **Not used** (this tool writes its own reports) | email-evaluation-report-generator, html-summary |

How the result is decided (from the meta-judge-orchestrator skill):
- Any hard gate scoring 0, or returning FAIL_DO_NOT_SEND, means **REJECT** (shown as block).
- Any execution judge at or below 1, EditImpactFixability at or below 1, or a core readiness score below 1.5 means **REGENERATE** (shown as revise).
- Otherwise the result is **ACCEPT** (shown as ship).

Core readiness uses the skill's weights and divides by 10. If a judge fails to run, it is listed under `missing_judges`.

What the skills see, using their own section names:
- **Draft email**;
- **Email thread dialogue**: earlier emails with the same subject, oldest first;
- **Timeline signals**: relevant meetings and chats, with dates;
- **Related enterprise files**: relevant documents and other mailbox emails;
- **Pipeline metadata**: author and recipients.

The correctness skill treats thread content as authoritative. Mailbox emails and documents that the thread doesn't mention are informational only: they can't contradict a claim, so claims they disagree with come back as *not verifiable* rather than *contradicted*.

Other controls:
- `--only correctness-judge commitment-safety-judge` runs just the named skills.
- `--exclude wow-factor-judge` skips a skill.
- The citation guard also checks the correctness skill's quotes. A "supported" claim whose quote isn't in the sources is downgraded.

Cost: 22 model calls per email, run in parallel, plus one more with `--regenerate`. The skills replace the built-in claim check and rubric. Without `--skills`, the built-in judge runs instead.

## Whole mailbox (no thread needed)

You don't need the thread. Give it your whole mailbox, and the judge finds the earlier emails that matter for each statement:

- Every email in a mailbox file becomes its own source (`EML1`, `EML2`, …), so each citation points at one email, with its date.
- Evidence is **retrieved** for each statement, so thousands of unrelated emails don't affect the result. The overall review sees the same-subject thread if there is one, the passages most related to the draft, and the evidence cited for each claim.
- Dates are shown to the judge, so a newer email that changes a fact, such as a price update, can mark a statement **outdated**.
- If the mailbox contains a copy of the email being judged (in Drafts or Sent), it is **ignored automatically**, so the email can't vouch for itself.

Simple JSON mailbox format (Microsoft Graph's `{"value": [...]}` with `receivedDateTime`, `from.emailAddress.address`, `body.content` also works):

```json
[{"subject": "Pricing for next year", "from": "finance@x.com", "to": "me@x.com",
  "date": "2026-11-25T14:30:00Z", "body": "From 1 March the clinic tier moves to KES 6,500."}]
```

## Meetings JSON

One file can hold many meetings. Each becomes its own source (`MTG1`, `MTG2`, …):

```json
{"meetings": [
  {"title": "Pilot review", "start": "2026-11-24T13:00:00Z", "attendees": ["Grace", "Ahmed"],
   "transcript": [{"speaker": "Grace", "start": "00:00:14", "text": "15 January is a target, not confirmed."}]},
  {"title": "Weekly sync", "date": "2026-11-18", "transcript": "Kevin: Office move is next month."}
]}
```

`transcript` can be a list of turns (`speaker`/`text`, with optional `start`), plain text or WebVTT text. The tool also recognises common alternatives: `subject`/`name` for the title, `startDateTime`/`date` for the date, `participants` for attendees, and `segments`/`utterances`/`entries`/`content` for the transcript. A top-level list, or a `{"value": [...]}` wrapper, is also accepted.

## How it judges

```
email ─► 1 deterministic checks ─► 2 claim extraction ─► 3 retrieve evidence (BM25) + verify each claim
                                                         └► 4 citation guard ─► 5 rubric judge ─► 6 rule-based verdict
```

1. **Deterministic checks** are free and instant. They flag unfilled placeholders, and numbers, dates, links or email addresses that appear nowhere in the grounding data. They also flag excessive length.
2. **Claim extraction:** the model splits the email into atomic, checkable statements, such as facts, numbers, dates, commitments and who-said-what.
3. **Claim verification:** for each claim, the best-matching passages are retrieved and the judge labels the claim using only that evidence.
4. **Citation guard:** a "supported" verdict that cites a missing passage, or quotes text that isn't in the passage, is downgraded to *not found*. This stops the judge from inventing evidence.
5. **Rubric judge:** scores 7 dimensions from 1 to 5 with evidence, lists items the email should have covered, and suggests fixes.
6. **Verdict:** follows fixed rules you can audit, set in `Config`:
   - any critical issue (a contradiction or placeholder) means **block**;
   - more than 20% of claims unsupported, any score below 3, or any major issue means **revise**;
   - otherwise **ship**.

## Judge many emails and measure the judge (`batch`)

```bash
python -m email_judge batch drafts/ grounding.zip --labels labels.csv --out batch_results --parallel 2
```

`drafts/` holds draft files (`.eml .msg .txt .json .md`), or case folders each with a `draft.*` and its own
`grounding/` folder or `grounding.zip` (added to the shared grounding). `--resume` skips emails already judged.

`labels.csv`, your ground truth:

```
email,label,Correctness,PrivacyLeakage
a.eml,ship,pass,pass
case1,block,fail,
```

- `label`: ship, revise or block (also ACCEPT/REGENERATE/REJECT, good/bad).
- Any other column is a judge name: pass or fail. Blank means not labelled.

Output: `summary.html` (metrics and a table with disagreements in red, linking each email's report),
`results.csv`, `summary.json` and one report per email. Metrics:

- accuracy and Cohen's kappa of the verdict against your label, plus a confusion matrix;
- **flagging** precision/recall/F1 (positive = revise or block);
- **blocking** precision/recall/F1;
- per judge precision/recall (positive = the judge failed the draft: hard gate at 0, other judges at 1 or below).

## Web app (`web`)

```bash
python -m email_judge web            # opens http://127.0.0.1:8765
```

Upload or paste the email, add the grounding zip (or loose files), tick *Use my judge skills* and *Suggest a
rewrite* if wanted, and read the report in the page; download the JSON. Uses the same settings file and model.
It listens only on this computer, checks that requests come from its own page, and deletes uploads after each
judgment. No extra packages are needed.

## Export your data into a grounding zip (`export`)

```bash
# Microsoft 365: mail (Inbox + Sent), Teams chats and meeting transcripts via Microsoft Graph
python -m email_judge export graph --since 2026-09-01 --out grounding --zip
# Gmail / Google Takeout
python -m email_judge export mbox "All mail.mbox" --since 2026-09-01 --zip
IMAP_PASSWORD=<app password> python -m email_judge export imap --host imap.gmail.com --user me@gmail.com \
    --password-env IMAP_PASSWORD --mailbox INBOX --mailbox "[Gmail]/Sent Mail"
# Outlook: drag messages into a folder as .eml/.msg files
python -m email_judge export files outlook_drops/ --out grounding --zip
```

Exports merge into the same folder (duplicates removed), so you can combine several sources.

- **Graph sign-in:** pass a token (`GRAPH_TOKEN`), or `pip install msal` and set `EMAIL_JUDGE_CLIENT_ID` (an app
  registration your admin approved; optional `EMAIL_JUDGE_TENANT`) for device-code sign-in.
- **Transcripts** need `OnlineMeetingTranscript.Read.All`, which usually needs admin consent, and are found only
  for meetings you organised. Missing permissions give warnings, not a failed export.
- Exports contain work data: keep them on a managed device and follow your organisation's data policy.

## Using it from Python

```python
from email_judge.loaders import load_email, load_sources
from email_judge.judge import judge_email, Config
from email_judge.llm import make_llm

result = judge_email(load_email("draft.eml"),
                     load_sources(documents=["docs/"], messages=["chat.json"], meetings=["call.vtt"]),
                     llm=make_llm("azure"), cfg=Config(top_k=5))
print(result["verdict"], result["grounded_claim_rate"])
```

## Calibrating before you trust it

A judge must be measured like any other model. Label 50 to 100 emails yourself (ship, revise or block, and claim labels). Run the tool on them and compare precision and recall per label, especially for *contradicted* and *not found*. Then adjust the thresholds in `Config` and the prompts in `prompts.py`. Use temperature 0. Keep the judge model different from the model that wrote the drafts, so it doesn't favour its own writing.

## Privacy

Grounding data often contains confidential mail, chats and recordings. Send it only to a model endpoint you're allowed to use for that data, such as your organisation's Azure tenant or a local Ollama model. The offline mode sends nothing anywhere.

## Tests

`python tests/test_pipeline.py`, `python tests/test_batch_web.py`, `python tests/test_export.py`, or `pytest -q`. The model path is tested with a scripted stand-in, so no network is needed.
