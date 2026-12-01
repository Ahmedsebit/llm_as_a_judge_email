"""Render the judgment as Markdown and a self-contained HTML page."""
from __future__ import annotations
import json
from html import escape

COLOR = {"ship": "#1e7b34", "revise": "#a86400", "block": "#b3261e",
         "supported": "#1e7b34", "contradicted": "#b3261e", "not_found": "#a86400", "outdated": "#6a4c93",
         "critical": "#b3261e", "major": "#a86400", "minor": "#555"}

def to_markdown(r: dict) -> str:
    L = [f"# Email judgment: **{r['verdict'].upper()}**", ""]
    if r["verdict_reasons"]:
        L.append("Reasons: " + "; ".join(r["verdict_reasons"]))
    c = r["claim_counts"]
    L += ["", f"Grounded claims: {r['grounded_claim_rate']:.0%} "
              f"({c['supported']} supported, {c['contradicted']} contradicted, {c['not_found']} not found, {c['outdated']} outdated)",
          f"Mode: {r['mode']}", ""]
    if r.get("meta_judge"):
        mj = r["meta_judge"]
        L += [f"**Meta-judge:** {mj['final_disposition']} (regen priority {mj['regen_priority']}), "
              f"core readiness {mj['core_readiness_score']}, drivers: {', '.join(mj['dominant_regen_drivers']) or '-'}", ""]
        if mj.get("missing_judges"):
            L += [f"Judges missing from core readiness: {', '.join(mj['missing_judges'])}", ""]
    if r["scores"]:
        L += ["| Dimension | Score |", "|---|---|"] + [f"| {d} | {s} |" for d, s in r["scores"].items()] + [""]
    L += ["## Issues", ""] + [f"- **{i['severity']}** ({i.get('category','')}): {i['text']}"
                               + (f" — fix: {i['suggested_fix']}" if i.get("suggested_fix") else "") for i in r["issues"]]
    L += ["", "## Claims", "", "| # | Claim | Verdict | Evidence |", "|---|---|---|---|"]
    for cl in r["claims"]:
        L.append(f"| {cl['id']} | {cl['text'].replace('|', '/')} | {cl['label']} | {', '.join(cl['evidence_ids']) or '-'} |")
    if r.get("rubric") and r["rubric"].get("missing_items"):
        L += ["", "## Missing from the email", ""] + [f"- {m['item']} ({', '.join(m.get('evidence_ids', []))})"
                                                     for m in r["rubric"]["missing_items"]]
    if r.get("regenerated_draft"):
        rd = r["regenerated_draft"]
        L += ["", "## Regenerated draft", "", "```", json.dumps(rd, indent=2, ensure_ascii=False)[:6000], "```"]
    return "\n".join(L) + "\n"

def to_html(r: dict) -> str:
    def badge(t):
        return f'<span class="b" style="background:{COLOR.get(t, "#555")}">{escape(t)}</span>'
    c = r["claim_counts"]
    scores = "".join(f"<tr><td>{escape(d)}</td><td>{s if s is not None else '-'}</td>"
                     f"<td>{escape(((r.get('rubric') or {}).get('scores', {}).get(d) or {}).get('rationale', ''))}</td></tr>"
                     for d, s in r["scores"].items())
    issues = "".join(f"<li>{badge(i['severity'])} <b>{escape(i.get('category',''))}</b> {escape(i['text'])}"
                     + (f"<br><i>Fix: {escape(i['suggested_fix'])}</i>" if i.get("suggested_fix") else "") + "</li>"
                     for i in r["issues"]) or "<li>None</li>"
    claims = "".join(f"<tr><td>{cl['id']}</td><td>{escape(cl['text'])}</td><td>{badge(cl['label'])}</td>"
                     f"<td>{escape(', '.join(cl['evidence_ids']))}</td><td>{escape(cl['quote'])}<br><small>{escape(cl['explanation'])}</small></td></tr>"
                     for cl in r["claims"])
    srcs = "".join(f"<li><b>{s['id']}</b> {escape(s['kind'])}: {escape(s['title'])}</li>" for s in r["sources"])
    e = r["email"]
    summary = escape((r.get("rubric") or {}).get("summary", ""))
    return f"""<!doctype html><html><head><meta charset="utf-8"><title>Email judgment</title><style>
body{{font-family:Segoe UI,system-ui,sans-serif;max-width:1000px;margin:24px auto;padding:0 16px;color:#1b1b1b}}
.b{{color:#fff;border-radius:4px;padding:1px 7px;font-size:12px;text-transform:uppercase}}
table{{border-collapse:collapse;width:100%;margin:8px 0}}td,th{{border:1px solid #ddd;padding:6px;vertical-align:top;font-size:14px}}
th{{background:#f3f3f3;text-align:left}}pre{{white-space:pre-wrap;background:#f7f7f7;padding:12px;border-radius:6px}}
.v{{font-size:28px;font-weight:600;color:{COLOR[r['verdict']]}}}</style></head><body>
<h1>Email judgment</h1><div class="v">{r['verdict'].upper()}</div><p>{escape('; '.join(r['verdict_reasons']))}</p>
<p>{summary}</p>
<p><b>Grounded claims:</b> {r['grounded_claim_rate']:.0%} — {c['supported']} supported, {c['contradicted']} contradicted,
{c['not_found']} not found, {c['outdated']} outdated. <small>Mode: {escape(r['mode'])}</small></p>
{'<h2>Scores</h2><table><tr><th>Dimension</th><th>Score</th><th>Rationale</th></tr>' + scores + '</table>' if scores else ''}
{('<p><b>Meta-judge:</b> ' + escape(r['meta_judge']['final_disposition']) + ' &middot; core readiness ' + str(r['meta_judge']['core_readiness_score']) + ' &middot; drivers: ' + escape(', '.join(r['meta_judge']['dominant_regen_drivers']) or '-') + '</p>') if r.get('meta_judge') else ''}
<h2>Issues</h2><ul>{issues}</ul>
<h2>Claims</h2><table><tr><th>#</th><th>Claim</th><th>Verdict</th><th>Evidence</th><th>Quote / why</th></tr>{claims}</table>
<h2>Email reviewed</h2><pre>Subject: {escape(e['subject'])}\nTo: {escape(e['to'])}\n\n{escape(e['body'])}</pre>
<h2>Grounding sources</h2><ul>{srcs}</ul></body></html>"""
