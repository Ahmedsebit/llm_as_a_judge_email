"""Batch mode: judge many emails, then measure the judge against your own labels.

Drafts folder, either:
  drafts/a.eml, drafts/b.txt ...                      every draft uses the shared grounding
  drafts/case1/draft.eml + drafts/case1/grounding/    (or grounding.zip) a case's own grounding, added to the shared one

Labels CSV (optional):
  email,label,Correctness,PrivacyLeakage
  a.eml,ship,pass,pass
  case1,block,fail,
- email: the draft's file name, file stem or case folder name
- label: ship | revise | block  (also accepted: ACCEPT/REGENERATE/REJECT, good/bad, ok/flag, 0/1)
- any other column is a judge name: pass/fail (or 1/0 for pass, or a score: fail when <= 1). Blank = not labelled.

A draft is "flagged" when the verdict is revise or block. Precision/recall are reported for flagging, for blocking,
and for each labelled judge (positive = the judge failed the draft).
"""
from __future__ import annotations
import csv, json, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from .llm import make_llm
from .runner import load_grounding, judge_one, friendly_error
from .report import to_html

DRAFT_EXT = {".eml", ".msg", ".txt", ".json", ".md"}
VERDICTS = ["ship", "revise", "block"]
LABEL_MAP = {"ship": "ship", "accept": "ship", "good": "ship", "ok": "ship", "pass": "ship", "0": "ship",
             "revise": "revise", "regenerate": "revise", "fix": "revise",
             "block": "block", "reject": "block", "bad": "block", "flag": "revise", "1": "revise"}

def find_cases(drafts_dir) -> list[dict]:
    root = Path(drafts_dir)
    if not root.is_dir():
        raise FileNotFoundError(2, "drafts folder not found", str(root))
    cases = []
    for p in sorted(root.iterdir()):
        if p.name.startswith(".") or p.name.lower().startswith("labels"):
            continue
        if p.is_file() and p.suffix.lower() in DRAFT_EXT:
            cases.append({"id": p.name, "draft": p, "grounding": None})
        elif p.is_dir():
            drafts = sorted(x for x in p.iterdir() if x.is_file() and x.suffix.lower() in DRAFT_EXT
                            and (x.stem.lower() in ("draft", "email") or x.stem.lower().startswith("draft")))
            if not drafts:
                continue
            g = next((x for x in [p / "grounding", p / "grounding.zip"] if x.exists()), None)
            cases.append({"id": p.name, "draft": drafts[0], "grounding": g})
    return cases

def _pass_fail(v: str):
    v = (v or "").strip().lower()
    if not v:
        return None
    if v in ("fail", "failed", "f", "no", "bad", "false", "0"):
        return True
    if v in ("pass", "passed", "p", "yes", "good", "true", "1"):
        return False
    try:
        return float(v) <= 1
    except ValueError:
        return None

def read_labels(path) -> dict:
    out = {}
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = csv.DictReader(f)
        if not rows.fieldnames or "email" not in [h.strip().lower() for h in rows.fieldnames]:
            raise ValueError("The labels file needs a header row with an 'email' column (and usually 'label').")
        for r in rows:
            r = {(k or "").strip(): (v or "").strip() for k, v in r.items()}
            key = r.get("email") or r.get("Email") or ""
            if not key:
                continue
            lab = LABEL_MAP.get((r.get("label") or r.get("Label") or "").lower())
            judges = {k: _pass_fail(v) for k, v in r.items() if k.lower() not in ("email", "label", "notes", "comment")}
            out[key] = {"label": lab, "judges": {k: v for k, v in judges.items() if v is not None}}
    return out

def _match_label(labels, case):
    for k in (case["id"], Path(case["id"]).stem, case["draft"].name):
        if k in labels:
            return labels[k]
    return None

def judge_failed(result: dict, judge: str):
    """Did this judge fail the draft? Uses the skill output (score <= 1, FAIL, or hard gate 0), else the rubric score."""
    o = next((o for o in (result.get("skill_outputs") or {}).values()
              if isinstance(o, dict) and str(o.get("judge", "")).lower() == judge.lower()), None)
    sc = (result.get("scores") or {})
    score = sc.get(judge) if judge in sc else next((v for k, v in sc.items() if k.lower() == judge.lower()), None)
    if o is not None:
        if str(o.get("disposition", "")).upper() == "FAIL":
            return True
        if score is None:
            try:
                score = float(o.get("score"))
            except (TypeError, ValueError):
                return None
    if score is None:
        return None
    return float(score) <= (0 if (o or {}).get("hard_gate") else 1) or (o is None and float(score) < 3)

def prf(pairs) -> dict:
    """pairs of (truth: bool, predicted: bool)."""
    tp = sum(t and p for t, p in pairs); fp = sum((not t) and p for t, p in pairs)
    fn = sum(t and (not p) for t, p in pairs); tn = sum((not t) and (not p) for t, p in pairs)
    prec = tp / (tp + fp) if tp + fp else None
    rec = tp / (tp + fn) if tp + fn else None
    f1 = 2 * prec * rec / (prec + rec) if prec and rec else (0.0 if prec == 0 or rec == 0 else None)
    return {"n": len(pairs), "tp": tp, "fp": fp, "fn": fn, "tn": tn, "precision": prec, "recall": rec, "f1": f1}

def cohen_kappa(truth, pred, cats=VERDICTS):
    n = len(truth)
    if not n:
        return None
    po = sum(t == p for t, p in zip(truth, pred)) / n
    pe = sum((truth.count(c) / n) * (pred.count(c) / n) for c in cats)
    return None if pe == 1 else (po - pe) / (1 - pe)

def score_against_labels(rows: list[dict], labels: dict) -> dict:
    lab = [(r["label"], r["verdict"]) for r in rows if r.get("label") and r.get("verdict")]
    m = {"labelled": len(lab)}
    if lab:
        t, p = [x[0] for x in lab], [x[1] for x in lab]
        m["accuracy"] = sum(a == b for a, b in lab) / len(lab)
        m["kappa"] = cohen_kappa(t, p)
        m["confusion"] = {tv: {pv: sum(1 for a, b in lab if a == tv and b == pv) for pv in VERDICTS} for tv in VERDICTS}
        m["flag"] = prf([(a != "ship", b != "ship") for a, b in lab])
        m["block"] = prf([(a == "block", b == "block") for a, b in lab])
    per = {}
    for r in rows:
        for j, truth in (r.get("judge_labels") or {}).items():
            pred = r.get("judge_pred", {}).get(j)
            if pred is not None:
                per.setdefault(j, []).append((truth, pred))
    m["judges"] = {j: prf(v) for j, v in sorted(per.items())}
    m["disagreements"] = [{"email": r["email"], "label": r["label"], "verdict": r["verdict"]}
                          for r in rows if r.get("label") and r.get("verdict") and r["label"] != r["verdict"]]
    return m

def _pct(x):
    return "" if x is None else f"{x:.0%}"

def _fmt(x):
    return "-" if x is None else f"{x:.2f}"

def summary_text(rows, metrics, errors, seconds) -> str:
    n = len(rows); c = {v: sum(r.get("verdict") == v for r in rows) for v in VERDICTS}
    L = [f"Judged {n - len(errors)} of {n} emails in {seconds:.0f}s: ship {c['ship']}, revise {c['revise']}, block {c['block']}"
         + (f", {len(errors)} failed" if errors else "")]
    if metrics.get("labelled"):
        f, b = metrics["flag"], metrics["block"]
        L.append(f"Against {metrics['labelled']} labels: accuracy {_fmt(metrics['accuracy'])}, kappa {_fmt(metrics['kappa'])}")
        L.append(f"  Flagging (revise or block): precision {_fmt(f['precision'])}, recall {_fmt(f['recall'])}, F1 {_fmt(f['f1'])}")
        L.append(f"  Blocking:                   precision {_fmt(b['precision'])}, recall {_fmt(b['recall'])}, F1 {_fmt(b['f1'])}")
        for j, s in metrics["judges"].items():
            L.append(f"  {j}: precision {_fmt(s['precision'])}, recall {_fmt(s['recall'])} (n={s['n']})")
    return "\n".join(L)

def summary_html(rows, metrics, text) -> str:
    from html import escape
    head = "<tr><th>Email</th><th>Label</th><th>Verdict</th><th>Grounded</th><th>Issues</th><th>Report</th></tr>"
    body = "".join(
        f"<tr class='{'bad' if r.get('label') and r.get('verdict') and r['label'] != r['verdict'] else ''}'>"
        f"<td>{escape(r['email'])}</td><td>{escape(r.get('label') or '')}</td><td><b>{escape(r.get('verdict') or 'error')}</b></td>"
        f"<td>{_pct(r.get('grounded'))}</td>"
        f"<td>{r.get('issues', '')}</td><td>{'<a href=\"' + escape(r['report']) + '\">open</a>' if r.get('report') else escape(r.get('error', ''))}</td></tr>"
        for r in rows)
    jt = "".join(f"<tr><td>{escape(j)}</td><td>{_fmt(s['precision'])}</td><td>{_fmt(s['recall'])}</td><td>{_fmt(s['f1'])}</td><td>{s['n']}</td></tr>"
                 for j, s in (metrics.get("judges") or {}).items())
    return f"""<!doctype html><meta charset="utf-8"><title>Batch judgment</title>
<style>body{{font-family:Segoe UI,Arial,sans-serif;margin:2rem;color:#222}}table{{border-collapse:collapse;margin:1rem 0}}
td,th{{border:1px solid #ddd;padding:.35rem .6rem;text-align:left}}th{{background:#f3f3f3}}tr.bad{{background:#fff1f0}}pre{{background:#f7f7f7;padding:1rem}}</style>
<h1>Batch judgment</h1><pre>{escape(text)}</pre>
{('<h2>Per judge</h2><table><tr><th>Judge</th><th>Precision</th><th>Recall</th><th>F1</th><th>n</th></tr>' + jt + '</table>') if jt else ''}
<h2>Emails</h2><p>Rows in red disagree with your label.</p><table>{head}{body}</table>"""

def run_batch(drafts_dir, s: dict, labels=None, out_dir="batch_results", parallel=2, resume=False,
              progress=lambda m: None, llm=None) -> dict:
    t0 = time.time()
    cases = find_cases(drafts_dir)
    if not cases:
        raise FileNotFoundError(2, "no drafts (.eml, .msg, .txt, .json, .md) found in", str(drafts_dir))
    lab = read_labels(labels) if labels else {}
    out = Path(out_dir); (out / "emails").mkdir(parents=True, exist_ok=True)
    llm = llm if llm is not None else make_llm(s.get("provider") or "auto", s.get("model"))
    shared = load_grounding(s.get("grounding")) if s.get("grounding") else []
    labelled_judges = sorted({j for v in lab.values() for j in v["judges"]})

    def one(i_case):
        i, c = i_case
        stem = Path(c["id"]).stem
        jpath = out / "emails" / f"{stem}.json"
        row = {"email": c["id"]}
        L = _match_label(lab, c)
        if L:
            row["label"], row["judge_labels"] = L["label"], L["judges"]
        try:
            if resume and jpath.exists():
                result = json.loads(jpath.read_text(encoding="utf-8"))
            else:
                sources = shared + (load_grounding(str(c["grounding"])) if c["grounding"] else [])
                result = judge_one(c["draft"], sources, llm, s)
                jpath.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
                jpath.with_suffix(".html").write_text(to_html(result), encoding="utf-8")
            row.update(verdict=result["verdict"], grounded=result.get("grounded_claim_rate"),
                       issues=len(result.get("issues", [])), report=f"emails/{stem}.html",
                       disposition=(result.get("meta_judge") or {}).get("final_disposition", ""),
                       judge_pred={j: judge_failed(result, j) for j in labelled_judges})
            progress(f"[{i}/{len(cases)}] {c['id']}: {result['verdict']}")
        except Exception as e:
            row["error"] = friendly_error(e)
            progress(f"[{i}/{len(cases)}] {c['id']}: ERROR {row['error']}")
        return row

    with ThreadPoolExecutor(max_workers=max(1, parallel)) as ex:
        rows = list(ex.map(one, enumerate(cases, 1)))
    errors = [r for r in rows if r.get("error")]
    metrics = score_against_labels(rows, lab) if lab else {"labelled": 0, "judges": {}}
    text = summary_text(rows, metrics, errors, time.time() - t0)
    with open(out / "results.csv", "w", newline="", encoding="utf-8") as f:
        cols = ["email", "label", "verdict", "disposition", "grounded", "issues", "error"] + [f"{j} failed" for j in labelled_judges]
        w = csv.writer(f); w.writerow(cols)
        for r in rows:
            w.writerow([r.get("email"), r.get("label", ""), r.get("verdict", ""), r.get("disposition", ""),
                        "" if r.get("grounded") is None else r["grounded"], r.get("issues", ""), r.get("error", "")]
                       + ["" if (r.get("judge_pred") or {}).get(j) is None else int(r["judge_pred"][j]) for j in labelled_judges])
    (out / "summary.json").write_text(json.dumps({"metrics": metrics, "rows": rows, "text": text}, indent=2, default=str), encoding="utf-8")
    (out / "summary.html").write_text(summary_html(rows, metrics, text), encoding="utf-8")
    return {"rows": rows, "metrics": metrics, "errors": errors, "text": text + f"\nSaved: {out}/summary.html, results.csv"}
