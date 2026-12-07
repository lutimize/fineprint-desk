"""The screening desk: five agents that share one Meko datapack.

  clerk        files each notice as a conversation turn
  eligibility  checks the notice against the applicant's facts (applicant datapack)
  logistics    fees, paid tools, deadline, mandatory in-person dates (applicant calendar)
  arbiter      asks Meko for lessons and precedents, decides GO or STOP, writes the trace
  reviewer     a person who overrides a decision and teaches a lesson (promoted to shared knowledge)

Only eligibility and logistics may read the applicant datapack. The arbiter,
which writes into the shared desk datapack, never sees the applicant's facts,
only the screeners' findings.
"""
from __future__ import annotations

import base64
import json
import os
import time
from datetime import date, datetime, timezone

from . import notices as N
from .meko import MekoClient, MekoError

DESK_DP = "fineprint-desk"
APPLICANT_DP = "fineprint-applicant"
DEFAULT_AS_OF = "2026-12-01"

RULE_HINT = {
    "R-FEE": "entry fee purchase", "R-TOOL": "required paid tools plan", "R-AGE": "age limits",
    "R-RESIDENCE": "where the applicant must live", "R-EDUCATION": "school degree requirements",
    "R-BUSINESS": "business ownership pre-founders", "R-TEAM": "team requirements",
    "R-DEADLINE": "deadline already passed", "R-INPERSON": "mandatory in-person events calendar",
    "R-AIPOLICY": "AI-generated content rules",
}

ACCESS = {
    "clerk": {DESK_DP},
    "eligibility": {DESK_DP, APPLICANT_DP},
    "logistics": {DESK_DP, APPLICANT_DP},
    "arbiter": {DESK_DP},
    "reviewer": {DESK_DP},
    "auditor": {DESK_DP},
    "desk": {DESK_DP},
    "setup": {DESK_DP, APPLICANT_DP},
}


class SimulatedCrash(RuntimeError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def mem_text(row: dict) -> str:
    return row.get("memory") or row.get("data") or row.get("text") or ""


class Desk:
    def __init__(self, client: MekoClient, state_dir: str):
        self.m = client
        self.state_dir = state_dir
        self.state_path = os.path.join(state_dir, "state.json")
        self.state = {"datapacks": {}, "conversations": {}, "batches": {}, "lessons": [], "epoch": 1}
        if os.path.exists(self.state_path):
            with open(self.state_path, encoding="utf-8") as f:
                self.state = json.load(f)
        self.state.setdefault("epoch", 1)
        self._steps: list[dict] | None = None
        self._agent = ""
        self.m.on_call.append(self._record)

    # --- plumbing -------------------------------------------------------
    def save(self) -> None:
        os.makedirs(self.state_dir, exist_ok=True)
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.state, f, indent=1, ensure_ascii=False)
        os.replace(tmp, self.state_path)

    def _record(self, event: dict) -> None:
        if self._steps is not None:
            self._steps.append({"agent": self._agent, **event})

    def call(self, agent: str, dp: str, tool: str, **args):
        """Every Meko call goes through here, so access rules hold for every agent."""
        if dp not in ACCESS.get(agent, set()):
            raise PermissionError(f"agent {agent!r} may not use datapack {dp!r}")
        dp_id = self.state["datapacks"].get(dp)
        if not dp_id:
            raise RuntimeError("run `fineprint setup` first")
        self._agent = agent
        if tool not in ("datapack_describe", "datapack_metrics", "artifact_get", "artifact_put", "knowledgebase_search",
                        "knowledgebase_upload_document", "knowledgebase_document_status", "memory_promote"):
            args.setdefault("agent_id", agent)
        return self.m.call(tool, datapack_id=dp_id, **args)

    def conversation(self, batch: str, agent: str) -> str:
        key = f"{batch}:{agent}"  # conversations are reset with the epoch
        if key not in self.state["conversations"]:
            res = self.call(agent, DESK_DP, "conversation_create", session_id=f"fineprint-e{self.epoch}-{batch}-{agent}",
                            title=f"Fine Print {batch} / {agent}", metadata={"app": "fineprint", "batch": batch, "agent": agent})
            self.state["conversations"][key] = res.get("id") or res.get("conversation_id")
            self.save()
        return self.state["conversations"][key]

    def turn(self, batch: str, agent: str, input: str, output: str, reasoning: str = "", plan=None, metadata=None) -> str:
        cid = self.conversation(batch, agent)
        res = self.call(agent, DESK_DP, "conversation_add_message", conversation_id=cid, input=input, output=output,
                        reasoning=reasoning or None, plan=plan or None, metadata=metadata or None)
        return res.get("message_id", "")

    @property
    def epoch(self) -> int:
        return int(self.state.get("epoch", 1))

    def reset(self) -> int:
        """Start a fresh story in the same datapacks: later decisions ignore lessons,
        precedents and checkpoints from earlier epochs. Nothing in Meko is deleted."""
        self.state["epoch"] = self.epoch + 1
        self.state["batches"], self.state["lessons"], self.state["conversations"] = {}, [], {}
        self.save()
        return self.epoch

    # --- setup ----------------------------------------------------------
    def setup(self, profile_path: str | None = None) -> dict:
        self._agent = "setup"
        for name, desc in ((DESK_DP, "Fine Print screening desk: playbook, lessons, decisions, traces"),
                           (APPLICANT_DP, "Fine Print applicant facts and calendar (screeners only)")):
            if name not in self.state["datapacks"]:
                self.state["datapacks"][name] = self.m.ensure_datapack(name, desc)
        self.save()
        with open(os.path.join(N.DATA, "playbook.md"), "rb") as f:
            playbook = f.read()
        kb = self.m.upload_knowledge(self.state["datapacks"][DESK_DP], "screening-playbook.md", playbook)
        self.state["playbook"] = {"key": kb.get("key"), "state": kb.get("state")}
        existing = self.call("setup", APPLICANT_DP, "memory_get_all", page_size=100)
        have = {N.parse_trailer(mem_text(r)).get("fact") for r in existing.get("memories", [])}
        with open(profile_path or os.path.join(N.DATA, "applicant.json"), encoding="utf-8") as f:
            profile = json.load(f)
        added = 0
        if "born" not in have:
            for text in N.profile_memories(profile):
                self.call("setup", APPLICANT_DP, "memory_add", text=text, metadata={"kind": "applicant_fact"})
                added += 1
        self.save()
        return {"datapacks": self.state["datapacks"], "playbook": self.state["playbook"], "facts_added": added}

    # --- screening ------------------------------------------------------
    def load_profile(self, agent: str) -> tuple[dict, dict]:
        res = self.call(agent, APPLICANT_DP, "memory_get_all", page_size=100)
        rows = [(r.get("id"), mem_text(r)) for r in res.get("memories", [])]
        return N.profile_from_memories(rows)

    def cite(self, rule: str, cache: dict) -> dict | None:
        if rule.startswith("L-"):
            return None
        if rule in cache:
            return cache[rule]
        res = self.call("arbiter", DESK_DP, "knowledgebase_search", query=f"{rule} {RULE_HINT.get(rule, '')}", limit=5)
        hit = next((r for r in res.get("results", []) if rule in (r.get("chunk_text") or "")), None)
        cache[rule] = {"chunk_id": hit.get("id"), "document_id": hit.get("document_id"),
                       "text": hit.get("chunk_text", "")[:600]} if hit else None
        return cache[rule]

    def lessons_for(self, text: str, conv_id: str) -> tuple[list[dict], dict]:
        query = text[:1000]
        res = self.call("arbiter", DESK_DP, "context_search", query=query, conversation_id=conv_id, limit=5)
        results = res.get("results", {}) or {}
        # Meko Cloud stores a promoted lesson in the knowledge base but does not hand it
        # back in context_search's knowledge_base bucket, so the knowledge base is asked
        # directly as well; the search returns the lesson verbatim, trailer included.
        kb = self.call("arbiter", DESK_DP, "knowledgebase_search", query=query, limit=5)
        results = {**results, "knowledge_base": (results.get("knowledge_base") or []) + (kb.get("results") or [])}
        found: dict[str, dict] = {}
        for source, key in (("memory", "memory"), ("knowledge_base", "chunk_text")):
            for r in results.get(source) or []:
                tr = N.parse_trailer(r.get(key) or "")
                if "lesson" in tr and tr["lesson"] not in found and tr.get("epoch", "1") == str(self.epoch):
                    found[tr["lesson"]] = {**tr, "source": source, "id": r.get("id"),
                                           "score": r.get("score", None if source == "knowledge_base" else 0),
                                           "distance": r.get("distance"), "text": (r.get(key) or "")[:600]}
        return list(found.values()), res.get("token_savings") or {}

    def screen(self, n: N.Notice, batch: str, as_of: date, cite_cache: dict) -> dict:
        self._steps = []
        t0 = time.perf_counter()
        started = _now()
        try:
            self.turn(batch, "clerk", input=n.public_text,
                      output=f"Filed {n.id}: {len(n.sections)} sections, {len(n.clauses)} clauses.",
                      metadata={"case": n.id, "batch": batch})

            profile, fact_ids = self.load_profile("eligibility")
            elig = N.check_eligibility(n, profile, as_of)
            for f in elig:
                if f.evidence.get("profile_fact"):
                    f.evidence["profile_memory_ids"] = fact_ids.get(f.evidence["profile_fact"], [])
            self.turn(batch, "eligibility", input=f"Screen {n.id} {n.title} against the applicant's facts.",
                      output=_findings_line(elig), reasoning="Read the Eligibility section; compared each limit with "
                      "the applicant facts loaded from the applicant datapack.",
                      plan=["load applicant facts", "read Eligibility section", "report findings"],
                      metadata={"case": n.id, "batch": batch})

            profile2, fact_ids2 = self.load_profile("logistics")
            logi = N.check_logistics(n, profile2, as_of)
            for f in logi:
                if f.evidence.get("profile_fact") == "calendar":
                    cal_ids = fact_ids2.get("calendar", [])
                    idx = profile2["calendar"].index(f.evidence["calendar_entry"])
                    f.evidence["profile_memory_ids"] = cal_ids[idx:idx + 1]
            self.turn(batch, "logistics", input=f"Check fees, tools, deadline and in-person dates for {n.id}.",
                      output=_findings_line(logi), reasoning="Scanned every section for fees and paid tools, the "
                      "Submission section for the deadline, and mandatory events against the calendar.",
                      plan=["scan fees and tools", "check deadline", "check calendar"],
                      metadata={"case": n.id, "batch": batch})

            arb_conv = self.conversation(batch, "arbiter")
            lesson_findings, lessons_seen, savings = [], {}, {"tokens_sent": 0, "tokens_if_raw": 0, "tokens_saved": 0}
            for sec, text in n.sections.items():
                if sec.lower() == "overview":
                    continue
                lessons, ts = self.lessons_for(f"{sec}: {text}", arb_conv)
                one = _token_savings(ts)
                for k in savings:
                    savings[k] += one[k]
                for les in lessons:
                    lessons_seen[les["lesson"]] = les
                    for c in n.clauses:
                        if c.section != sec:
                            continue
                        trig = N.lesson_applies(les, c.text)
                        if trig:
                            lesson_findings.append(N.Finding(
                                "arbiter", les["lesson"], les.get("verdict", "STOP"), c,
                                f"lesson {les['lesson']} (taught by {les.get('by')} on {les.get('learned_from')}) "
                                f"fires on \"{trig}\"",
                                {"lesson": {k: les.get(k) for k in ("source", "id", "score", "distance", "text",
                                                                    "learned_from", "by")}}))
            prec = self.call("arbiter", DESK_DP, "context_search", query=f"DECISION {n.organizer} {n.title}",
                             conversation_id=arb_conv, force_source="memory", limit=5)
            precedents = []
            for r in ((prec.get("results") or {}).get("memory") or []):
                t = mem_text(r)
                if t.startswith("DECISION") and n.organizer in t and not t.startswith(f"DECISION {n.id} ") \
                        and f"epoch {self.epoch}," in t:
                    precedents.append({"memory_id": r.get("id"), "score": r.get("score"), "text": t[:400]})

            findings = elig + logi + lesson_findings
            for f in findings:
                if f.verdict == "STOP":
                    f.evidence["policy"] = self.cite(f.rule, cite_cache)
            stops = [f for f in findings if f.verdict == "STOP"]
            verdict = "STOP" if stops else "GO"
            summary = (f"STOP: {stops[0].why}" + ("." if stops[0].rule in stops[0].why else f" ({stops[0].rule}).")
                       if stops else
                       "GO: no rule in the playbook or the desk's lessons blocks this entry.")
            unverified = []
            if not any(f.rule == "R-DEADLINE" for f in findings):
                unverified.append("No submission deadline date could be read from the Submission section.")
            notes = [f.why for f in findings if f.verdict == "NOTE"] + \
                    [f.why for f in findings if f.rule == "R-INPERSON" and f.verdict == "GO"]
            trace = {
                "app": "fineprint", "version": 1, "batch": batch, "case_id": n.id, "title": n.title,
                "organizer": n.organizer, "as_of": as_of.isoformat(), "started_at": started,
                "verdict": verdict, "summary": summary,
                "reasons": [f.as_dict() for f in stops],
                "checks": [f.as_dict() for f in findings if f.verdict != "STOP"],
                "lessons_retrieved": list(lessons_seen.values()),
                "precedents": precedents, "notes": notes, "unverified": unverified,
                "conversations": {a: self.state["conversations"].get(f"{batch}:{a}")
                                  for a in ("clerk", "eligibility", "logistics", "arbiter")},
                "context_tokens": savings,
                "steps": list(self._steps),
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            }
            raw = json.dumps(trace, ensure_ascii=False, indent=1).encode()
            art = self.call("arbiter", DESK_DP, "artifact_put", filename=f"trace-{batch}-{n.id}.json",
                            content_base64=base64.b64encode(raw).decode(), content_type="application/json",
                            agent_id="arbiter")
            h = art.get("content_hash")
            dec = self.call("arbiter", DESK_DP, "memory_add",
                            text=f"DECISION {n.id} {n.title} ({n.organizer}), epoch {self.epoch}, batch {batch}: {summary} trace={h}",
                            metadata={"kind": "decision", "case": n.id, "batch": batch, "verdict": verdict, "trace": h})
            dec_id = ((dec.get("results") or [{}])[0]).get("id")
            self.turn(batch, "arbiter", input=f"Decide {n.id} {n.title}.", output=f"{verdict}. {summary} trace={h}",
                      reasoning=_reasoning(stops, lessons_seen, precedents),
                      plan=["read screeners' findings", "ask Meko for lessons per section", "ask Meko for precedents",
                            "cite the playbook", "decide and store the trace"],
                      metadata={"case": n.id, "batch": batch, "verdict": verdict, "trace": h})
            return {"verdict": verdict, "summary": summary, "trace_hash": h, "decision_memory_id": dec_id,
                    "title": n.title, "lessons_applied": sorted({f.rule for f in lesson_findings}),
                    "meko_calls": len(trace["steps"])}
        finally:
            self._steps = None

    def run(self, batch: str, case_ids: list[str] | None = None, as_of: str = DEFAULT_AS_OF,
            fail_after: int | None = None, resume: bool = False, progress=print) -> dict:
        cases = N.load_cases(case_ids)
        b = self.state["batches"].setdefault(batch, {"as_of": as_of, "cases": {}, "created_at": _now()})
        as_of_d = date.fromisoformat(b["as_of"])
        done: list[str] = []
        if resume:
            done = self.last_checkpoint(batch)
            progress(f"resume: Meko checkpoint for {batch} says done = {', '.join(done) or 'nothing'}")
        cite_cache: dict = {}
        processed = 0
        for n in cases:
            if n.id in done:
                continue
            if fail_after is not None and processed >= fail_after:
                raise SimulatedCrash(f"simulated crash after {processed} cases (next: {n.id})")
            res = self.screen(n, batch, as_of_d, cite_cache)
            b["cases"][n.id] = res
            done.append(n.id)
            self.call("desk", DESK_DP, "memory_add",
                      text=f"CHECKPOINT batch={batch} done={','.join(done)} [checkpoint={batch}@{self.epoch}; done={'|'.join(done)}]",
                      metadata={"kind": "checkpoint", "batch": batch})
            self.save()
            processed += 1
            progress(f"{n.id}  {res['verdict']:<4}  {n.title}" +
                     (f"   (lesson {', '.join(res['lessons_applied'])})" if res["lessons_applied"] else ""))
        return b

    def last_checkpoint(self, batch: str) -> list[str]:
        res = self.call("desk", DESK_DP, "memory_get_all", page_size=100)
        best: list[str] = []
        for r in res.get("memories", []):
            tr = N.parse_trailer(mem_text(r))
            if tr.get("checkpoint") == f"{batch}@{self.epoch}":
                d = [x for x in tr.get("done", "").split("|") if x]
                if len(d) > len(best):
                    best = d
        return best

    # --- learning -------------------------------------------------------
    def review(self, batch: str, case_id: str, verdict: str, lesson_id: str, summary: str,
               triggers: list[str], unless: list[str], promote: bool = True) -> dict:
        b = self.state["batches"].get(batch, {}).get("cases", {}).get(case_id)
        old = b["verdict"] if b else "unknown"
        text = N.lesson_text(lesson_id, summary, verdict, triggers, unless, case_id, "reviewer", self.epoch)
        add = self.call("reviewer", DESK_DP, "memory_add", text=text,
                        metadata={"kind": "lesson", "lesson": lesson_id, "learned_from": case_id})
        mid = ((add.get("results") or [{}])[0]).get("id")
        promoted = {}
        searchable = None
        if promote and mid:
            promoted = self.call("reviewer", DESK_DP, "memory_promote", memory_ids=[mid], agent_id="reviewer")
            searchable = self.wait_until_searchable(lesson_id, summary)
        self.turn(batch, "reviewer", input=f"Override {case_id}: the desk said {old}; the reviewer says {verdict}.",
                  output=text, reasoning="A person read the whole notice and found a rule the screeners missed.",
                  metadata={"case": case_id, "batch": batch, "lesson": lesson_id})
        entry = {"lesson": lesson_id, "memory_id": mid, "promoted": promoted, "searchable": searchable,
                 "learned_from": case_id,
                 "batch": batch, "old_verdict": old, "verdict": verdict, "at": _now()}
        self.state["lessons"].append(entry)
        if b is not None:
            b["override"] = {"verdict": verdict, "lesson": lesson_id}
        self.save()
        return entry

    def wait_until_searchable(self, lesson_id: str, summary: str, timeout_s: float = 90.0) -> dict:
        """A promoted lesson is embedded before it can be found. Wait for the knowledge
        base to return it, so the next round really is screened with the lesson in hand."""
        t0 = time.perf_counter()
        tries = 0
        while True:
            tries += 1
            res = self.call("arbiter", DESK_DP, "knowledgebase_search", query=f"{lesson_id} {summary}", limit=5)
            for r in res.get("results") or []:
                if lesson_id in (r.get("chunk_text") or ""):
                    return {"found": True, "tries": tries, "waited_ms": round((time.perf_counter() - t0) * 1000, 1)}
            if time.perf_counter() - t0 >= timeout_s:
                return {"found": False, "tries": tries, "waited_ms": round((time.perf_counter() - t0) * 1000, 1)}
            time.sleep(3)

    def evaluate(self, batch: str) -> list[dict]:
        rows = []
        cases = {n.id: n for n in N.load_cases()}
        for cid, res in sorted(self.state["batches"].get(batch, {}).get("cases", {}).items()):
            exp = cases[cid].expected if cid in cases else ""
            rows.append({"case": cid, "title": res["title"], "desk": res["verdict"], "expected": exp,
                         "correct": res["verdict"] == exp, "lessons": res.get("lessons_applied", []),
                         "meko_calls": res.get("meko_calls", 0)})
        return rows

    def trace(self, batch: str, case_id: str) -> dict:
        res = self.state["batches"][batch]["cases"][case_id]
        art = self.call("auditor", DESK_DP, "artifact_get", content_hash=res["trace_hash"], agent_id="auditor")
        return json.loads(base64.b64decode(art["content_base64"]))


def _token_savings(ts: dict) -> dict:
    """context_search reports its savings flat offline and per source on Meko Cloud
    ({"total_tokens": …, "tokens_saved": …, "memory": {"tokens_sent": …}}); read both."""
    sent = int(ts.get("tokens_sent") or 0)
    saved = int(ts.get("tokens_saved") or 0)
    for v in ts.values():
        if isinstance(v, dict):
            sent += int(v.get("tokens_sent") or 0)
            if not ts.get("tokens_saved"):
                saved += int(v.get("tokens_saved") or 0)
    raw = int(ts.get("tokens_if_raw") or 0) or sent + saved
    return {"tokens_sent": sent, "tokens_if_raw": raw, "tokens_saved": saved}


def _findings_line(fs: list[N.Finding]) -> str:
    if not fs:
        return "No findings."
    return " | ".join(f"{f.rule} {f.verdict}: {f.why}" for f in fs)


def _reasoning(stops, lessons_seen, precedents) -> str:
    parts = []
    if stops:
        parts.append("Blocking findings: " + "; ".join(f"{f.rule} ({f.agent}) on {f.clause.ref}" for f in stops) + ".")
    else:
        parts.append("No blocking findings.")
    if lessons_seen:
        parts.append("Lessons Meko returned: " + ", ".join(sorted(lessons_seen)) + ".")
    if precedents:
        parts.append(f"{len(precedents)} precedent decision(s) for this organizer.")
    return " ".join(parts)
