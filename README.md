# Fine Print

**A contest-screening desk whose every GO or STOP has a paper trail in Meko.**

ContextCon theme: **07 Best auditability, "Show Your Work"**, with a shared-memory learning loop.

![Trace viewer: decision C13, stopped by a lesson a reviewer taught after case C05](docs/viewer-c13.png)

## The problem

People who enter hackathons, grants and design contests lose days to notices they should have stopped reading on page one. The deal-breakers are rarely in the eligibility section where you look for them:

- "Open to individuals and teams", and three paragraphs later: "each finalist must present as a team of at least three".
- "Free and open to everyone", and in the rules: "all code must be created during the jam window; work started before it is disqualified".
- A handling fee, a required paid plan, a mandatory in-person screening on the one day you have an exam.

An assistant that says "skip this one" is only useful if you can check why in a minute, and if it never makes the same mistake twice. Fine Print is built around those two requirements.

## What it does

Five agents share one Meko datapack and screen a batch of contest notices against an applicant's facts:

| Agent | Reads | Writes |
| --- | --- | --- |
| `clerk` | the notice | the notice as a conversation turn |
| `eligibility` | applicant facts (applicant datapack), the Eligibility section | its findings as a conversation turn |
| `logistics` | applicant calendar, fees, paid tools, deadline, in-person dates | its findings as a conversation turn |
| `arbiter` | the screeners' findings, **lessons and precedents from Meko** (`context_search`), the playbook (`knowledgebase_search`) | the decision, a trace artifact, a decision memory, a checkpoint |
| `reviewer` (a person) | a decision the desk got wrong | a lesson (`memory_add`), promoted to shared knowledge (`memory_promote`) |
| `auditor` | traces, read back with `artifact_get` | plain-English explanations and an audit report artifact |

The screeners are deliberately literal, like a person skimming the section a rule is about. What they miss, the desk learns: when a reviewer overrides a decision, the lesson is written to Meko and promoted to the datapack's shared knowledge. From then on the arbiter asks Meko, section by section, which lessons apply, and a lesson that comes back and fires on a clause becomes a finding with its own citation: who taught it, after which case, and which Meko record it came from.

```
notice ─► clerk ─► eligibility ─┐
                   logistics ───┼─► arbiter ── context_search (lessons, precedents) ──► GO / STOP
                                │      │                                                   │
                                │      └─ knowledgebase_search (playbook rule)            ├─ artifact_put  (trace JSON)
applicant datapack ─────────────┘                                                         ├─ memory_add    (decision, checkpoint)
(only the two screeners may read it)                                                      └─ conversation_add_message
reviewer ── memory_add (lesson) ── memory_promote ──► shared knowledge ──► every later decision
auditor  ── artifact_get ──► "explain this decision" / audit report (artifact_put)
```

## The story the demo tells

```
fineprint demo
```

1. **Round 1**: twelve notices, no lessons. The desk agrees with the labelled answers on 10 of 12. It says GO to C05 (team required in the final round) and C07 (all work inside a later jam window).
2. **A reviewer overrides both** and teaches two lessons, `L-team-later` and `L-build-window`, each with trigger phrases and exceptions ("individuals or teams of up to four" must not fire). Both are promoted from private memory to shared knowledge.
3. **Round 2**: C05 and C07 again, plus two new notices, C13 and C14, that hide the same traps in different words. All four are STOP, and every trace names the lesson, the reviewer and the case it was learned from.
4. **Explain**: `fineprint explain round-2 C13` prints the decision for a non-engineer, rebuilt only from the trace stored in Meko.
5. **Audit**: `fineprint audit round-2` writes a report of every decision, the lessons in force and every Meko call, and stores it as an artifact.
6. **Crash and resume**: a run is killed after two cases; `--resume` reads the last checkpoint from Meko and continues with case three.

Then `fineprint serve` opens the trace viewer on `http://127.0.0.1:8765/`.

## Use of Meko

| Meko feature | How Fine Print uses it |
| --- | --- |
| Datapacks | `fineprint-desk` (shared: playbook, lessons, decisions, traces) and `fineprint-applicant` (facts and calendar). Only the two screeners may touch the applicant datapack; every call goes through one access check, and a test proves the arbiter is refused. |
| Knowledge base | The screening playbook is uploaded with `knowledgebase_upload_document` (presigned multipart upload, then `knowledgebase_document_status`). Every STOP cites the playbook chunk it applied. |
| Memory | Applicant facts, decisions (used as precedents for the same organizer), checkpoints, and reviewer lessons. |
| Learnings and promotion | A reviewer's lesson is promoted with `memory_promote`, so it moves from one person's memory into the datapack's shared knowledge. Later traces record that the lesson came from `knowledge_base`. |
| `context_search` | The arbiter's way to learn: one search per notice section, plus one `knowledgebase_search` for the same section (see *Against Meko Cloud*), returns the lessons that apply, and one memory search returns precedents. Its `token_savings` estimate is kept in each trace. |
| Conversations | Every agent keeps one conversation per batch; every turn carries input, output, reasoning, plan and metadata (case, verdict, trace hash). |
| Artifacts | Each decision trace (JSON) and each audit report (Markdown) is stored with `artifact_put`, content-addressed. Explanations and the viewer read them back with `artifact_get`. |
| Decision traces | Each trace lists every Meko call that produced the decision: agent, tool, arguments, latency, result counts and returned ids. |
| Trace and resume | After each case the desk writes a checkpoint memory; `--resume` continues from it. |

## Run it

Python 3.11+. No third-party packages.

```
pip install -e .            # or: python -m fineprint ...
set MEKO_API_KEY=mko_tkn_...   # Meko portal, Settings > API Keys (PowerShell: $env:MEKO_API_KEY="...")
fineprint doctor            # checks the connection and the tools, writes nothing
fineprint demo              # the whole story above
fineprint serve             # trace viewer on 127.0.0.1:8765
```

Commands one by one:

```
fineprint setup
fineprint run round-1
fineprint eval round-1
fineprint review round-1 C05 --lesson L-team-later
fineprint review round-1 C07 --lesson L-build-window
fineprint run round-2 --cases C05,C07,C13,C14
fineprint explain round-2 C13
fineprint audit round-2 --out audit.md
fineprint run round-3 --cases C01,C02,C03,C04 --fail-after 2
fineprint run round-3 --cases C01,C02,C03,C04 --resume
```

`fineprint reset` starts a fresh story in the same datapacks: later decisions ignore lessons, precedents and checkpoints from earlier runs, and nothing in Meko is deleted (Free-plan datapack slots do not come back when a datapack is deleted). `fineprint demo` does this by itself when it finds an earlier run.

A new lesson: `fineprint review <batch> <case> --lesson L-my-rule --summary "..." --triggers "phrase one|phrase two" --unless "exception"`.

`MEKO_MCP_URL` points the client at another Meko, for example a local one (`http://127.0.0.1:7777/mcp` with the token from `meko token`).

### Against Meko Cloud

The whole story above was run against Meko Cloud (`mcp.mekodata.ai`, server 3.2.4, 57 tools) on 2026-12-07: round 1 agreed on 10 of 12, two lessons were promoted, round 2 caught all four, and the viewer screenshots in `docs/` are from that run. Three things the Cloud does that a reading of the API reference does not show, and how the client handles them:

- **Every call is nested under a stored conversation.** A call without `conversation_id` is refused with `conversation_id_required`, so `MekoClient` reads the tool schemas at connect time, makes one conversation on first use, and fills it in for every tool that takes it (`fineprint/meko.py`).
- **A promoted lesson lives in the knowledge base, but `context_search` does not return it.** Its `knowledge_base` bucket stays empty even with `force_source="knowledge_base"`, while `knowledgebase_search` returns the same lesson verbatim, trailer included. The arbiter therefore asks the knowledge base directly as well as through `context_search`.
- **A promoted lesson is not searchable the instant `memory_promote` returns.** `review` waits for the knowledge base to return the lesson (up to 90 s) and records how long it took, so the next round really is screened with the lesson in hand.

One more: `memory_search` answers with mem0's extracted facts as well as the rows the desk wrote, so Fine Print keeps its machine-readable fields in a trailer on the text it stores and reads them back from the verbatim rows (`memory_get_all`, `knowledgebase_search`), never from a paraphrase.

### Offline stand-in (tests only)

Without `MEKO_API_KEY`, the CLI uses `fineprint/fake.py`, an in-process stand-in that implements the tools Fine Print calls with the reply shapes from Meko's own API reference. Its search is a plain TF-IDF cosine. It exists so the tests run anywhere; it is not Meko. The tests also run the real HTTP transport against the stand-in served over MCP Streamable HTTP, in JSON and SSE modes, with bearer auth and a presigned upload.

```
pip install -e .[test]
pytest
```

### Free-tier budget

On Meko's Free plan the meters are one-time allowances. One full `fineprint demo` makes 364 Meko calls: 83 conversation turns, 74 `context_search` calls, 65 knowledge-base searches, 50 memory adds, 42 memory reads, 21 artifact writes and 2 promotions (counted on the stand-in, which makes the same calls). If every search counts against the Free allowance of 1,000, that is about seven full demos; the 1,000-turn allowance covers twelve. A second `setup` reuses the datapacks, so it uses no new datapack slots.

## Design choices

- **Deterministic screeners, learned exceptions.** The screeners are plain rules so that each finding can be replayed exactly. What makes the desk better over time is not a bigger prompt but lessons that live in Meko, are retrieved by relevance, and are cited when they fire. An LLM can be added as another screener; its turns would carry the same trace fields.
- **Lessons have triggers and exceptions.** A lesson only fires when Meko returns it for that section and one of its phrases is in a clause, and none of its exceptions is. "Individuals or teams of up to four" stays GO after the team lesson is taught; a test checks it.
- **The applicant's facts stay with the screeners.** The arbiter, which writes to the shared datapack, only sees findings. Meko API keys are account-wide, so this separation is enforced in the app (one access check for every call) and tested.
- **Synthetic data.** The fourteen notices and the applicant are invented for the demo. Labels (`expected:` in each notice) are used only by `eval` and `audit`; agents never read them.

## Layout

```
fineprint/meko.py      MCP client (Streamable HTTP, JSON or SSE, session ids, presigned uploads)
fineprint/desk.py      the agents, access rules, traces, checkpoints, reviews
fineprint/notices.py   notice parsing, base checks, lesson matching
fineprint/report.py    explain and audit, from traces read back from Meko
fineprint/web.py       local trace viewer (fineprint/web/index.html)
fineprint/fake.py      offline stand-in for tests
fineprint/data/        playbook, synthetic applicant, 14 synthetic notices
tests/                 pytest suite
```

Built with Claude Code. MIT licence.
