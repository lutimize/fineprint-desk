"""Explanations and audit reports, built only from traces read back from Meko."""
from __future__ import annotations

import base64
from collections import Counter

from .desk import DESK_DP, Desk

AGENT_NAMES = {"eligibility": "the eligibility screener", "logistics": "the logistics screener",
               "arbiter": "the arbiter (applying a lesson)"}


def explain(trace: dict) -> str:
    """A plain-English account a non-engineer can read in two minutes."""
    lines = [f"Decision {trace['case_id']}: {trace['title']} ({trace['organizer']})",
             f"Verdict: {trace['verdict']}  (screened as of {trace['as_of']}, batch {trace['batch']})", ""]
    if trace["verdict"] == "STOP":
        lines.append("Why the desk said stop:")
        for i, r in enumerate(trace["reasons"], 1):
            who = AGENT_NAMES.get(r["agent"], r["agent"])
            lines.append(f"  {i}. {r['why']}.")
            lines.append(f"     The notice says (section \"{r['clause']['section']}\"): \"{r['clause']['text']}\"")
            lines.append(f"     Found by {who}, under rule {r['rule']}.")
            les = r["evidence"].get("lesson")
            if les:
                lines.append(f"     This rule is not in the original playbook. A reviewer taught it after case "
                             f"{les.get('learned_from')}; Meko returned it from {('shared knowledge' if les.get('source') == 'knowledge_base' else 'memory')} "
                             f"(id {les.get('id')}).")
            pol = r["evidence"].get("policy")
            if pol:
                first = pol["text"].splitlines()[0].lstrip("# ").strip()
                lines.append(f"     Playbook rule cited: \"{first}\" (knowledge chunk {pol.get('chunk_id')}).")
            if r["evidence"].get("profile_memory_ids"):
                lines.append(f"     Applicant facts used: memory {', '.join(r['evidence']['profile_memory_ids'][:2])}.")
    else:
        lines.append("Why the desk said go: every check passed.")
        for c in trace["checks"][:6]:
            lines.append(f"  - {c['rule']}: {c['why']}.")
    if trace.get("precedents"):
        lines += ["", "Earlier decisions about the same organizer that Meko recalled:"]
        lines += [f"  - {p['text'][:160]}" for p in trace["precedents"][:3]]
    if trace.get("notes"):
        lines += ["", "Notes: " + " ".join(n.rstrip(".") + "." for n in trace["notes"])]
    if trace.get("unverified"):
        lines += ["", "Not verified: " + " ".join(trace["unverified"])]
    agents = Counter(s["agent"] for s in trace["steps"])
    lines += ["", f"Behind this decision: {len(trace['steps'])} Meko calls by "
              + ", ".join(f"{a} ({k})" for a, k in agents.items())
              + f", {trace['elapsed_ms']:.0f} ms in all. Lessons retrieved: "
              + (", ".join(lz["lesson"] for lz in trace["lessons_retrieved"]) or "none") + "."]
    return "\n".join(lines)


def audit(desk: Desk, batch: str) -> tuple[str, str]:
    """Returns (markdown, artifact content hash). The auditor reads every trace from Meko."""
    b = desk.state["batches"][batch]
    traces = [desk.trace(batch, cid) for cid in sorted(b["cases"])]
    evals = {r["case"]: r for r in desk.evaluate(batch)}
    md = [f"# Fine Print audit report: batch `{batch}`", "",
          f"Screened as of {b['as_of']}. {len(traces)} decisions, every one rebuilt from its trace artifact in Meko.", "",
          "| Case | Notice | Verdict | Expected | Deciding rule | Lesson used | Meko calls |",
          "| --- | --- | --- | --- | --- | --- | --- |"]
    for t in traces:
        rule = t["reasons"][0]["rule"] if t["reasons"] else "-"
        lessons = ", ".join(sorted({r["rule"] for r in t["reasons"] if r["agent"] == "arbiter"})) or "-"
        exp = evals.get(t["case_id"], {}).get("expected", "")
        mark = "" if t["verdict"] == exp else " (missed)"
        md.append(f"| {t['case_id']} | {t['title']} | {t['verdict']}{mark} | {exp} | {rule} | {lessons} | {len(t['steps'])} |")
    correct = sum(1 for t in traces if t["verdict"] == evals.get(t["case_id"], {}).get("expected"))
    calls = [s for t in traces for s in t["steps"]]
    tools = Counter(s["tool"] for s in calls)
    sent = sum(t["context_tokens"].get("tokens_sent", 0) for t in traces)
    raw = sum(t["context_tokens"].get("tokens_if_raw", 0) for t in traces)
    md += ["", "## Summary", "",
           f"- Agreement with the labelled answers: {correct} of {len(traces)}.",
           f"- Meko calls: {len(calls)} ({', '.join(f'{k} {v}' for k, v in tools.most_common())}).",
           f"- Failed calls: {sum(1 for s in calls if not s['ok'])}.",
           f"- Context sent by context_search, Meko's estimate: {sent:,} tokens against {raw:,} if the whole "
           f"knowledge base were sent each time.",
           "", "## Lessons in force", ""]
    for les in desk.state.get("lessons", []):
        md.append(f"- `{les['lesson']}`: taught after {les['learned_from']} (desk said {les['old_verdict']}, reviewer "
                  f"said {les['verdict']}), memory {les['memory_id']}, promoted to shared knowledge: "
                  f"{bool(les.get('promoted'))}.")
    if not desk.state.get("lessons"):
        md.append("- None yet.")
    md += ["", "## Decisions", ""]
    for t in traces:
        md += [f"### {t['case_id']} {t['title']}", "", "```", explain(t), "```", ""]
    text = "\n".join(md)
    art = desk.call("auditor", DESK_DP, "artifact_put", filename=f"audit-{batch}.md",
                    content_base64=base64.b64encode(text.encode()).decode(), content_type="text/markdown",
                    agent_id="auditor")
    desk.turn(batch, "auditor", input=f"Write the audit report for batch {batch}.",
              output=f"Audit report stored as artifact {art.get('content_hash')}. {correct}/{len(traces)} decisions "
                     f"match the labels.", metadata={"batch": batch, "report": art.get("content_hash")})
    return text, art.get("content_hash", "")
