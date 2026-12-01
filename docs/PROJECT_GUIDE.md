# Email Judge: How It Works

A guide to the grounded LLM-as-a-Judge tool for emails: what it does, how it
decides, and how to run it.

## Contents

- [1. What the tool does](#1-what-the-tool-does)
- [2. The big picture](#2-the-big-picture)
- [3. Inputs](#3-inputs)
- [4. How evidence is found](#4-how-evidence-is-found)
- [5. The built-in judge](#5-the-built-in-judge)
- [6. Skills mode: running your judge skills](#6-skills-mode-running-your-judge-skills)
- [7. The mailbox authority rule](#7-the-mailbox-authority-rule)
- [8. Setting it up](#8-setting-it-up)
- [9. Ways to run it](#9-ways-to-run-it)
- [10. Reading the report](#10-reading-the-report)
- [11. Privacy and safety](#11-privacy-and-safety)
- [12. Limits and next steps](#12-limits-and-next-steps)
- [Appendix: troubleshooting](#appendix-troubleshooting)

## 1. What the tool does

Email Judge checks an email, usually an AI-generated draft, against the material
it should be based on: documents, your earlier emails, chat messages and meeting
transcripts. This material is called the grounding. The tool answers three
questions. Is the email true, meaning its factual statements are backed by the
grounding? Is it complete, meaning it answers what was asked and carries the
relevant decisions and actions from the meeting? And is it good to send, judged
on tone, clarity, safety and the other qualities your judge skills measure?

Every successful run ends in one of three recommendations. **Ship** means the
judge found no issue requiring revision under its rules. **Revise** means it
needs changes, and the report explains why. **Block** means the judge found a
serious problem, such as a contradicted fact or a failed safety gate. A verdict
is a review aid, not a guarantee that an email is correct or safe to send.

The tool normally uses a language model as the judge. It can run in two ways.
The built-in judge is a fixed pipeline that extracts claims, verifies each one
and scores the email on seven dimensions. Skills mode runs judge skills from
your own folder, such as `all_skills`, and combines their results with
meta-judge rules implemented in Python. A separate offline mode uses heuristics
for smoke tests only.

The tool does not send emails or change a mailbox.

## 2. The big picture

A judgment moves through five stages. The command line, web app and batch mode
share the same judgment runner, although input options and report delivery
differ between interfaces.

| Stage | What happens | Where in the code |
|---|---|---|
| 1. Load | The email and grounding files become sources: one per document, mailbox email, chat file or meeting | `loaders.py` |
| 2. Clean | Mailbox entries resembling the draft are removed so the draft cannot vouch for itself | `loaders.py` |
| 3. Index | Sources are split into overlapping passages and indexed for keyword and, when available, meaning-based search | `retrieval.py` |
| 4. Judge | The built-in pipeline or selected skills assess the email against the evidence | `judge.py`, `skills.py` |
| 5. Report | Results are rendered or saved; the single-email CLI writes JSON, Markdown and HTML | `report.py`, `cli.py`, `batch.py`, `web.py` |

The package is plain Python and needs no web framework. The core runs on the
standard library; optional packages add support for PDF, Word, PowerPoint and
Outlook `.msg` grounding files.

| Module in `email_judge` | Responsibility |
|---|---|
| `loaders.py` | Reads emails, documents, mailboxes, chats, meetings and zip bundles |
| `retrieval.py` | Splits sources into passages; implements BM25, embeddings and the cache |
| `llm.py` | Connects to Azure OpenAI, OpenAI or Ollama |
| `prompts.py` | Instructions for the built-in judge |
| `judge.py` | The built-in pipeline and entry point for skills mode |
| `skills.py` | Loads skills, builds input, applies the mailbox rule and aggregates results |
| `runner.py` | Shared judgment logic, setup checks and plain-English errors |
| `settings.py` | Settings files and `.env` loading |
| `batch.py` | Judges many emails and scores against your labels |
| `web.py` | The local web app |
| `export.py` | Builds grounding data from Microsoft 365, mbox, IMAP or saved emails |
| `report.py` | Markdown and HTML reports |
| `cli.py` | Single-email judgment and the `init`, `check`, `batch`, `web` and `export` commands |

## 3. Inputs

### 3.1 The email being judged

The email can be an `.eml` file, a JSON object with `subject`, `from`, `to`, `cc`
and `body`, or a plain text file. Text files can start with header lines
(`Subject:`, `From:`, `To:`, `Cc:`), followed by a blank line and the body. In the
web app you can also paste it.

Outlook `.msg` is supported for grounding and export, but the draft loader does
not parse it as an Outlook message. Convert the email under review to `.eml`,
JSON or text first, even though CLI help and batch discovery also list `.msg`.

### 3.2 The grounding bundle

The simplest way to supply grounding is one zip file or folder with four
subfolders. Synonyms such as `docs`, `mail`, `chats` or `transcripts` are
recognised. Files outside these folders are classified using their extension
and, for JSON, their contents.

| Folder | What goes in it | Formats |
|---|---|---|
| `documents\` | Reports, specs, decks, notes | `.pdf`, `.docx`, `.pptx`, text, Markdown, HTML |
| `emails\` | The thread and wider mailbox | `.eml`, `.msg`, `.mbox`, JSON or JSONL, including Microsoft Graph format |
| `messages\` | Teams or other chats | JSON list of `from`, `time` and `text`, or plain text |
| `meetings\` | Meeting transcripts | Meetings JSON, `.vtt`, `.srt`, `.txt`; supported recordings with transcription enabled |

Plain text outside a recognised folder is treated as a document. Put chats and
transcripts in the right folder. Folders are read recursively. Explicit
`--documents`, `--emails`, `--messages` and `--meetings` flags can also be used
with the single-email command.

Recording transcription is wired into the single-email CLI through
`--transcribe` and requires a provider with speech-to-text support. For batch
and web runs, supply transcripts instead.

### 3.3 Your whole mailbox, not just the thread

You do not need an email thread. A mailbox file can hold hundreds of emails,
and each one becomes its own source, retaining its date when supplied. This
matters because the information you need is often in an older email on a
different thread.

Emails with the same subject as the draft, ignoring common reply and forward
prefixes, are treated as the thread. This is a subject-matching heuristic, not
message-ID-based conversation tracking. Other emails can be retrieved as
related mailbox evidence. Draft-copy removal also uses body-matching
heuristics, not message identities.

### 3.4 Meetings as one JSON file

A meetings JSON holds a list of meetings, each with a title, start time,
attendees and a transcript. The transcript can be a list of speaker turns,
a block of text or WebVTT text. Each meeting becomes its own source, with a
header naming the title, date and attendees.

```json
{
  "meetings": [
    {
      "title": "Pilot review",
      "start": "2026-11-24T13:00:00Z",
      "attendees": ["Alex", "Sam"],
      "transcript": [
        {
          "speaker": "Alex",
          "start": "00:00:14",
          "text": "15 January is a target, not confirmed."
        }
      ]
    }
  ]
}
```

## 4. How evidence is found

Sending every source to the model would be slow and costly, so the tool
retrieves relevant passages instead. In the built-in path retrieval happens
for each claim; skills mode builds a shared context related to the whole draft.

Each source is split into passages targeting 160 words with 30 words of overlap,
reducing the chance that context is lost at a boundary. The chunker preserves
whole lines, so a long line can exceed the target. Each passage gets an ID such
as `EML2#1` or `MTG1#3`.

Keyword search (BM25) finds passages sharing words with the query, which is
useful for names, numbers and codes. Meaning-based search uses embeddings to
find passages that say the same thing in different words. When embeddings are
available, the rankings are merged with reciprocal-rank fusion.

Source embeddings are cached in `.email_judge_cache\embeddings.jsonl`, keyed by
model name and source text. Unchanged cached passages can be reused; new or
changed passages need embedding, and search queries still make embedding calls.
If the initial embedding probe fails, the tool falls back to keyword search
and records why. Later embedding errors can still fail a run.

The built-in claim verifier receives retrieved evidence sorted by date metadata,
oldest first, and is instructed to prefer newer dated evidence when facts
change. Skills context separates the thread, timeline and other sources, with
ordering applied within relevant sections. Dates are not available for every
source, and the code does not enforce a universal historical cutoff. The
built-in verification prompt assumes the draft is sent after all supplied
evidence. Use consistently formatted dates, preferably ISO 8601.

## 5. The built-in judge

When no skills folder is active, the built-in judge runs six steps.

1. **Deterministic checks** need no model. They flag an empty body, unfilled
   placeholders such as `[Name]`, numbers, dates, links or addresses absent from
   the grounding, and excessive length.
2. **Claim extraction** asks the model for atomic factual claims: numbers,
   dates, decisions, owners and commitments. The pipeline evaluates at most
   25 claims by default, rather than guaranteeing every fact is checked.
3. **Claim verification** retrieves the best passages for each claim. The
   model labels it `supported`, `contradicted`, `not_found` or `outdated`,
   returning evidence IDs, an explanation and an optional quote.
4. **Citation guard** checks that cited passage IDs exist and that nonempty
   quotes match the cited text after normalisation. Invalid support is
   downgraded to `not_found`. A supported claim must cite evidence, but an
   empty quote is allowed. This catches some invented evidence; it does not
   prove that a passage logically supports the claim.
5. **Rubric review** scores the whole email from 1 to 5 on groundedness,
   completeness, correctness, relevance, clarity, tone and safety.
6. **Verdict rules** turn those results into a recommendation.

| Verdict | Default rule |
|---|---|
| Block | Any critical issue, including a contradicted claim, empty body, placeholder or critical rubric issue |
| Revise | Otherwise, more than 20% of claims `not_found` or `outdated`, any dimension below 3, or any major issue |
| Ship | None of the above |

Every `not_found` or `outdated` claim also becomes a major issue, so even one
can require revision below the 20% threshold.

With `--votes`, each claim is verified several times and the most frequent label
wins. This can improve stability at the cost of more model calls. A tied vote
does not have a specified stable tie-break rule. `--votes` applies to built-in
claim verification, not skills judging.

## 6. Skills mode: running your judge skills

Skills mode reads one `SKILL.md` or `SKILLS.md` per immediate subfolder of your
skills directory. Each selected skill's Markdown is used as the model's system
prompt, with the mailbox authority rule appended in memory where enabled. Each
skill is asked to return JSON in its own schema.

The tool then applies fixed meta-judge rules in code. It does not execute the
orchestrator Markdown as a model call or dynamically translate changes to that
file into new aggregation rules. Fixed aggregation does not make the model's
individual judgments deterministic.

### 6.1 Which skills run

The intended full collection described in the README has 33 skills, including
22 default draft judges. The collection itself is external: the number that
actually runs depends on the files in your configured folder and your filters.
The skills in `tests\fixtures\skills` are test inputs, not the full collection.

| Group | Skills in the described collection | How they are used |
|---|---|---|
| Draft judges (22) | Adoption confidence and UIS, ask quality, ask-response completeness, audience fit, commitment safety, correctness, decision readiness, delegation accuracy, edit impact and fixability, email object integrity, escalation appropriateness, expectation alignment, factual quality, information extraction breadth, privacy and sensitive data leakage, relevance density, responsibility attribution, safety and compliance guardrails, sensitive information request, style matching, thread state coherence, wow factor | Run by default when discovered as draft judges |
| Need pipeline data (2) | Author identity validation, recipient resolution | Opt-in because they judge a drafting pipeline's internal choices |
| Orchestrator (1) | Meta-judge orchestrator | Aggregation rules are implemented in code |
| Regenerator (1) | Email drafter regeneration | Used when requested and the result is `REGENERATE` |
| Not used for drafts (7) | Collaborator discovery, deterministic prefilter, drafting guide quality, pipeline infrastructure monitor, pipeline results logger, evaluation report generator, HTML summary | Other pipeline stages or reporting roles |

Use `--only`, `--include` and `--exclude` to choose skills. `--include` adds
opt-in pipeline-metadata judges; `--only` restricts execution to named runnable
judges.

### 6.2 What each skill receives

Every selected skill receives the same input, laid out in the vocabulary the
skills already use. The draft email comes first, then email thread dialogue:
same-subject emails, oldest first, labelled authoritative. Next come timeline
signals from related meetings and chats. With mailbox authority enabled, other
retrieved emails appear in their own dated mailbox section and documents appear
under related enterprise files. With it disabled, other mailbox emails are
grouped with those files. Pipeline metadata includes the author's address and
the recipients.

Retrieval and character budgets limit this input; the full mailbox and every
meeting are not passed to every judge.

### 6.3 Hard gates

The described full collection includes eleven hard-gate roles: ask-response
completeness, audience fit, author identity, commitment safety, correctness,
email object integrity, escalation, privacy leakage, recipient resolution,
safety and compliance guardrails, and sensitive information request. Author
identity and recipient resolution remain opt-in.

Actual enforcement depends on the returned JSON: the aggregator requires
`"hard_gate": true` (or its string equivalent) and a score of 0 or a disposition
beginning with `FAIL`. It does not enforce a hard-coded list of eleven names.
A recognised hard-gate failure rejects the email regardless of other scores.
Check that your skill outputs include the expected metadata.

### 6.4 How the meta-judge decides

Hard-gate rejection is checked first. Without a rejection, regeneration checks
can accumulate:

| Condition | Decision or priority |
|---|---|
| A recognised hard gate scores 0 or returns a failing disposition | `REJECT` |
| Decision readiness, delegation accuracy, responsibility attribution, expectation alignment or thread state coherence is 1 or below | `REGENERATE`, high priority |
| Edit impact and fixability is 1 or below | `REGENERATE`, at least medium priority |
| Core readiness is below 1.5 | `REGENERATE`, high priority |
| None of the above | `ACCEPT` |

Core readiness is the following weighted total divided by a fixed 10:

```text
(AskQuality * 1.5
 + FactualQuality * 1.25
 + DecisionReadiness * 2
 + DelegationAccuracy * 1.75
 + ExpectationAlignment * 2
 + ResponsibilityAttribution * 1.25
 + ThreadStateCoherence * 1.25) / 10
```

The weights sum to 11, so this is not a normalised weighted average. Missing
scores contribute nothing to the numerator; the divisor stays 10. Up to two
lowest available driver scores below 3 are reported as rewrite drivers. Driver
selection includes edit impact and fixability as well as the seven core scores.

`ACCEPT` maps to ship, `REGENERATE` to revise and `REJECT` to block. Individual
skill-call failures are recorded in `skill_outputs` and as issues.
`meta_judge.missing_judges` lists missing scores among the seven core dimensions,
not every skill that failed or was excluded.

The correctness skill's nonempty quotes are checked against normalised text
from the shared input and loaded chunks. Unsupported quotes can downgrade a
claim to `not_verifiable`, but the guard does not recompute the skill's original
score. Deterministic issues are also reported without independently overriding
the meta-verdict. Review the issues and raw outputs, not only the final verdict.

### 6.5 Suggested rewrites

With `--regenerate`, a `REGENERATE` decision triggers the
email-drafter-regeneration skill if it is available. It receives the shared
input, judge-output JSON truncated to 20,000 characters, and the meta-judge
decision. The revised draft is included in the result. The single-email CLI
also saves it as `<out>_regenerated.json`.

The replacement is not automatically sent or judged again.

## 7. The mailbox authority rule

Skills with Context Authority Rules may allow only the thread, or material it
refers to, to contradict a claim. Other material is informational only. When
there is no thread, this can mean a past email contradicting the draft only
makes a claim "not verifiable".

The tool relaxes this for selected judges whose verdict depends on what is true
or previously agreed. At run time it appends a Mailbox Authority Rule to their
instructions. A relevant earlier mailbox email counts as conditionally binding
(Level 2) and may contradict a claim. The rule includes timing conditions and
instructs the model to prefer the newest qualifying mailbox evidence. A claim
matching only superseded evidence should be marked contradicted with the newer
email named. Documents, chats and meetings not referenced by the thread stay
informational under this rule.

By default the rule applies to six judges: correctness, factual quality,
expectation alignment, thread state coherence, commitment safety and
information extraction breadth. Select one judge, all judges or none:

```powershell
python -m email_judge .\draft.eml .\grounding.zip --mailbox-authority correctness-judge
python -m email_judge .\draft.eml .\grounding.zip --mailbox-authority all
python -m email_judge .\draft.eml .\grounding.zip --mailbox-authority none
```

Skill files are never changed. The JSON result lists affected judges in
`mailbox_authority_skills`. The package also includes
`skill_updates\correctness-judge\SKILLS.md` with the rule written in; exclude that
judge from runtime additions if you adopt the updated file to avoid duplication.

Authority and timing are model instructions, not code-enforced evidence access
controls.

## 8. Setting it up

### 8.1 Choose a model

A real judgment requires a model. Automatic selection tries Azure OpenAI first,
then OpenAI, then a reachable Ollama instance. If none is configured it stops
with a message. `--provider offline` is a heuristic smoke test, not a real model
evaluation, and cannot run skills.

| Provider | Settings needed | When to use it |
|---|---|---|
| Azure OpenAI | `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY`, `AZURE_OPENAI_DEPLOYMENT`; optional `AZURE_OPENAI_EMBEDDING_DEPLOYMENT`, `AZURE_TRANSCRIBE_DEPLOYMENT` | An organisation-approved Azure deployment |
| OpenAI | `OPENAI_API_KEY`; optional `--model`, `OPENAI_BASE_URL`, `EMBEDDING_MODEL` | Data approved for the configured endpoint |
| Ollama | Running model; optional `OLLAMA_HOST`, `--model`, `OLLAMA_EMBED_MODEL` | Local inference when the configured host and deployment are local |

Azure configuration alone does not establish a tenant-boundary, data-residency
or retention guarantee. Use your organisation's approved service configuration.

### 8.2 Four commands to start

Run these from the repository root in PowerShell, editing the files after
`init`:

```powershell
python -m email_judge init
# Fill in .env and email-judge.json before continuing.
python -m email_judge check
python -m email_judge .\draft.eml .\grounding.zip
python -m email_judge web
```

`init` creates `email-judge.json` and `.env` without overwriting existing files.
Set the skills folder, author and grounding location. For the built-in judge,
set `"skills": null` instead of leaving the template's placeholder folder.
`EMAIL_JUDGE_SKILLS` can also supply a folder; use `--no-skills` to override it.

Remove unused provider placeholders from `.env` when using automatic detection.
`check` probes the model, embeddings, selected skills and default grounding path.
It does not fully load or validate the contents of the grounding bundle.
Embeddings are optional, so their failure does not by itself fail the check.

To try the sample without credentials:

```powershell
python -m email_judge .\examples\draft_email.txt .\examples\grounding --provider offline --no-skills --out .\out\demo
```

The sample contains questionable claims, so a nonzero verdict exit is expected.
Optional readers and pytest can be installed with
`python -m pip install -r .\requirements.txt`.

### 8.3 The settings file

Supported settings can live in project `email-judge.json`, or in
`~\.email-judge.json` as personal defaults. Project settings override personal
defaults; command-line options override both. `--config` selects a different
project file.

Relative `skills` and `grounding` paths are resolved against their settings file.
The output prefix is relative to the working directory. Escape Windows
backslashes in JSON, for example `"grounding": "data\\grounding.zip"`.

Secrets belong in `.env` or environment variables, not the JSON file. The loader
reads `.env` beside the project settings and in the working directory, without
overwriting existing environment values. Invalid JSON reports a line number;
unknown keys report allowed names. Not every command-specific option is
supported as a persistent setting.

| Setting | Meaning | Built-in default |
|---|---|---|
| `provider` | `auto`, `azure`, `openai`, `ollama` or `offline` | `auto` |
| `model` | Model or deployment name | Provider default |
| `skills` | Folder of judge skills | None |
| `mailbox_authority` | List containing `factual`, `all`, `none`, or skill names | `["factual"]` |
| `author` | Author address supplied as pipeline metadata | Empty |
| `grounding` | Default grounding zip or folder | None |
| `votes` | Verifications per built-in claim | `1` |
| `top_k` | Passages retrieved per built-in claim | `5` |
| `embeddings` | Use meaning-based search | `true` |
| `regenerate` | Request a rewrite on `REGENERATE` | `false` |
| `include`, `exclude`, `only` | Choose skills | No filters; all discovered draft judges |
| `transcribe` | Transcribe recordings in single-email CLI mode | `false` |
| `out` | Single-email output prefix | `judgment` |

## 9. Ways to run it

| Command | What it does |
|---|---|
| `python -m email_judge EMAIL [GROUNDING]` | Judges one email and writes reports |
| `python -m email_judge init` | Creates settings and `.env` templates |
| `python -m email_judge check` | Checks setup and prints what to fix |
| `python -m email_judge batch DRAFTS [GROUNDING]` | Judges many emails; optional labels measure agreement |
| `python -m email_judge web` | Opens the local web app |
| `python -m email_judge export FORMAT` | Exports data using `graph`, `mbox`, `imap` or `files` |

Errors are printed as a plain-English message; `--debug` shows the traceback for
general application errors. Single-email exit codes are ship `0`, revise `1`,
block `3`, error `2`. Batch returns `0` when no case errors occurred, regardless
of individual verdicts, and `1` for case errors; top-level errors can return `2`.

### 9.1 Judging one email

Give the email and optional grounding bundle:

```powershell
python -m email_judge .\draft.eml .\grounding.zip --out .\out\judgment
```

The tool prints the verdict, share of grounded claims and number of issues,
plus the meta-judge decision in skills mode. It writes `out\judgment.json`,
`out\judgment.md` and `out\judgment.html`.

### 9.2 Judging many emails and measuring the judge

Batch mode judges a folder of drafts. Each draft uses shared grounding and can
also sit in its own case folder with a `draft.*` and `grounding` folder or
`grounding.zip`, added to the shared set.

```powershell
python -m email_judge batch .\drafts .\grounding.zip --labels .\labels.csv --out .\batch_results --parallel 2
```

`--resume` reuses existing per-email JSON. It does not detect changed inputs,
models or settings, so use a fresh output directory when reevaluating them.

The labels CSV has an `email` column, a `label` column (`ship`, `revise` or
`block`) and optional judge columns containing `pass` or `fail`:

```csv
email,label,Correctness,PrivacyLeakage
a.eml,ship,pass,pass
case1,block,fail,
```

Metrics include verdict accuracy, Cohen's kappa and a confusion matrix;
precision, recall and F1 for flagging (`revise` or `block`) and blocking; and
per-judge precision, recall and F1 for labelled judges. Judge failure generally
means hard-gate score 0 or other skill score at most 1; exact `FAIL` dispositions
also count, and built-in rubric scores below 3 count as failures.

Outputs are `summary.html`, `results.csv`, `summary.json` and per-email JSON/HTML.
The HTML summary highlights verdict disagreements and links individual reports.

### 9.3 The web app

The web app defaults to `http://127.0.0.1:8765`. Upload or paste an email, add
grounding zips or loose files, choose whether to use skills and suggest a
rewrite, and read the report in the page. Download the full result as JSON.
Configured default grounding is added to uploaded grounding.

It uses the same settings and model as the CLI. Jobs run in background threads
and their results remain in process memory until the app stops.

### 9.4 Exporting your data

The export command builds the grounding folder, and optionally a zip, in the
expected layout. Repeated exports merge supported data and deduplicate according
to the exporter's matching rules; this is not a guarantee of perfect
deduplication.

| Source | What it exports | Sign-in |
|---|---|---|
| Microsoft 365 (`graph`) | Inbox and Sent email, Teams chats, available meeting transcripts | Access token or device-code sign-in through an approved app registration |
| Gmail Takeout (`mbox`) | Emails from an mbox file, optionally filtered | None; reads the file |
| IMAP (`imap`) | Chosen mailboxes, read-only | Password or app password supplied through an environment variable |
| Saved files (`files`) | Saved mail, including Outlook `.eml` or `.msg` | None |

```powershell
python -m email_judge export graph --since 2026-09-01 --out .\grounding --zip
python -m email_judge export mbox ".\All mail.mbox" --out .\grounding --zip
python -m email_judge export files .\outlook_drops --out .\grounding --zip
```

Graph device-code authentication requires optional `msal` and
`EMAIL_JUDGE_CLIENT_ID`; `GRAPH_TOKEN` can supply an existing token. Meeting
transcripts require permissions such as `OnlineMeetingTranscript.Read.All`,
usually with admin consent. The exporter looks up meetings through the signed-in
user's calendar and `/me/onlineMeetings`; availability depends on Graph access,
including organiser restrictions. Unavailable transcripts produce warnings,
while other permitted exports can continue.

## 10. Reading the report

The report opens with the verdict and reasons. In skills mode it also shows the
meta-judge disposition, core readiness and rewrite drivers. The JSON field
`mailbox_authority_skills` identifies judges given the mailbox rule; this list
is not currently rendered in the Markdown or HTML report.

The HTML claim table shows labels, evidence IDs, quotes and explanations when
available. Markdown has a simpler claim table. Built-in claims carry passage
IDs; skills-mode claim summaries currently have empty `evidence_ids`, so consult
the correctness quotes and raw skill output for details. Grounded-claim metrics
in skills mode come from the Correctness judge, not all skill outputs.

Citation-guard status is available in JSON as `citation_ok`, and guard notes
appear in explanations where supplied. Issues are sorted critical, major,
minor, with suggested fixes when available. Scores show the seven rubric
dimensions or parsed skill scores. Markdown can include a regenerated draft;
the HTML renderer currently does not display it.

JSON holds the fullest result: claims, raw skill outputs, meta-decision, draft,
source summaries, retrieval statistics and available model usage. It does not
embed every source's full text, and usage does not fully account for embedding
or transcription costs.

## 11. Privacy and safety

Grounding data is work data. Drafts and retrieved evidence go to the configured
judge endpoint; embedding requests send source passages and queries, and
transcription sends recordings. Use only endpoints approved for that data.
Azure OpenAI's handling depends on your service configuration and applicable
policies, not a guarantee made by this tool. Ollama keeps inference local only
when its configured host and model deployment are local.

The web app binds to loopback by default and checks host, origin and a form
token. It can be configured to listen elsewhere, so keep the default for local
use. It is not an authenticated multi-user service. Its upload directory is
deleted after each job, but zip extraction can create separate temporary
directories that the loader does not automatically clean up. Results remain
in server memory until shutdown.

Exports, reports, caches and extracted files can contain sensitive data. Keep
them on an approved device and apply your organisation's retention policy.
Export tools read mail without sending or modifying messages. `.env` is ignored
by Git, as are common default output locations, but custom output paths are not
automatically protected. Never commit real exports, reports, credentials or
sensitive grounding.

## 12. Limits and next steps

The repository includes 21 automated tests covering loading, retrieval,
built-in judging, skills, the meta-judge, mailbox authority, settings, batch
scoring, the web app and exports. They use stand-in models and fake export
services, plus a local HTTP server for web tests. Run them with
`python -m pytest -q`. They do not establish real-model judgment quality,
latency or cost; those require a separate measured evaluation.

The judge is only as good as the supplied and retrieved grounding. A fact absent
from the evidence may be `not_found`, not false. Context budgets and the claim
cap can leave material unchecked. Models can disagree with each other and with
people. The mailbox rule relies on following instructions, and timestamp
ordering is not a substitute for enforcing a historical evidence cutoff.
Transcript export depends on service access and permissions.

Start by running `init` and `check` against an approved model deployment.
Label 20 to 30 representative drafts as an initial pilot, then evaluate them in
batch mode. Inspect flagging and blocking precision and recall, disagreements,
missing judges and raw skill outputs. Expand the labelled set before treating
the results as a production gate. Recheck any suggested rewrite before sending.

## Appendix: troubleshooting

| Message or symptom | What it means | What to do |
|---|---|---|
| No model is set up | Automatic provider detection found no usable model | Run `init`, fill in `.env`, then run `check` |
| The model rejected the key (401) | Credentials were rejected | Check the relevant key or token |
| The model or deployment was not found (404) | Endpoint or deployment/model is wrong | For Azure, use the deployment name you chose, not just the model name |
| The model is rate-limiting requests (429) | Too many requests or quota pressure | Wait, lower built-in `votes`, or reduce batch parallelism |
| The model's answer was not valid JSON | Output parsing failed after the format retry | Try a model better at structured output or inspect with `--debug` |
| Unknown setting | The JSON contains an unsupported key | Use the settings listed in section 8.3 |
| Skills folder not found after `init` | The generated template still points to a placeholder | Set a real skills folder, use `"skills": null`, or pass `--no-skills` |
| No Microsoft Graph access token | No token or device-code sign-in is configured | Supply `GRAPH_TOKEN` or configure MSAL and an approved app registration |
| Keyword search only | Embeddings are disabled or unavailable | Optional: configure an embedding model and inspect the recorded fallback reason |
| Ship/revise/block differs from process exit in batch | Batch exit reports case errors, not verdicts | Read `results.csv` or `summary.json` for individual decisions |
