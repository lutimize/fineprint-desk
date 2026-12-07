"""fineprint: a contest-screening desk whose every decision has a paper trail in Meko."""
from __future__ import annotations

import argparse
import json
import os
import sys

from .desk import DEFAULT_AS_OF, Desk, SimulatedCrash
from .meko import MekoError, client_from_env, is_offline
from .report import audit, explain

REQUIRED_TOOLS = ["context_search", "memory_add", "memory_get_all", "memory_promote", "conversation_create",
                  "conversation_add_message", "knowledgebase_search", "knowledgebase_upload_document",
                  "knowledgebase_document_status", "artifact_put", "artifact_get", "datapack_list", "datapack_create"]

LESSONS = {
    "L-team-later": dict(
        case="C05", verdict="STOP",
        summary="A notice that is open to individuals can still require a team in a later round (final, workshop, "
                "presentation). If any clause says entrants must present, compete or be grouped as a team, a solo "
                "applicant must stop.",
        triggers=["team of", "teams of", "as a team", "by teams"], unless=["individual", "solo", "up to"]),
    "L-build-window": dict(
        case="C07", verdict="STOP",
        summary="Some events require all work to be made inside a later build window and disqualify earlier work. "
                "The applicant prepares entries ahead, so a rule that forbids work before the window means stop.",
        triggers=["must be created during", "must be built during", "started before the window", "earlier commits"],
        unless=[]),
}

ROUND1 = [f"C{i:02d}" for i in range(1, 13)]
ROUND2 = ["C05", "C07", "C13", "C14"]


def state_dir() -> str:
    return os.environ.get("FINEPRINT_STATE", os.path.join(os.getcwd(), ".fineprint"))


def make_desk() -> Desk:
    client = client_from_env(state_dir())
    if is_offline(client):
        print("[offline] MEKO_API_KEY is not set: using the local stand-in (tests only, not Meko).", file=sys.stderr)
    return Desk(client, state_dir())


def print_eval(rows):
    print(f"{'case':<5} {'desk':<5} {'expected':<8} {'ok':<3} lessons")
    for r in rows:
        print(f"{r['case']:<5} {r['desk']:<5} {r['expected']:<8} {'yes' if r['correct'] else 'NO':<3} "
              f"{', '.join(r['lessons']) or '-'}   {r['title']}")
    ok = sum(r["correct"] for r in rows)
    print(f"agreement: {ok}/{len(rows)}")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="fineprint", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("doctor", help="check the Meko connection and tools (no writes)")
    sub.add_parser("setup", help="create datapacks, upload the playbook, store applicant facts")
    r = sub.add_parser("run", help="screen a batch of notices")
    r.add_argument("batch")
    r.add_argument("--cases", help="comma-separated case ids (default: C01-C12)")
    r.add_argument("--as-of", default=DEFAULT_AS_OF)
    r.add_argument("--fail-after", type=int, help="simulate a crash after N cases")
    r.add_argument("--resume", action="store_true", help="continue from the last checkpoint stored in Meko")
    v = sub.add_parser("review", help="override a decision and teach the desk a lesson")
    v.add_argument("batch")
    v.add_argument("case")
    v.add_argument("--lesson", required=True, help=f"lesson id; presets: {', '.join(LESSONS)}")
    v.add_argument("--verdict", default="STOP")
    v.add_argument("--summary")
    v.add_argument("--triggers", help="phrases separated by |")
    v.add_argument("--unless", default="", help="phrases separated by |")
    v.add_argument("--no-promote", action="store_true")
    e = sub.add_parser("eval", help="compare a batch with the labelled answers")
    e.add_argument("batch")
    x = sub.add_parser("explain", help="explain one decision from its trace in Meko")
    x.add_argument("batch")
    x.add_argument("case")
    x.add_argument("--json", action="store_true")
    a = sub.add_parser("audit", help="write the audit report for a batch (stored as a Meko artifact)")
    a.add_argument("batch")
    a.add_argument("--out")
    s = sub.add_parser("serve", help="local trace viewer on 127.0.0.1")
    s.add_argument("--port", type=int, default=8765)
    sub.add_parser("demo", help="the whole story: round 1, two lessons, round 2, audit, crash and resume")
    sub.add_parser("reset", help="start a fresh story in the same datapacks (nothing in Meko is deleted)")
    args = p.parse_args(argv)

    try:
        if args.cmd == "doctor":
            client = client_from_env(state_dir())
            client.connect()
            tools = client.list_tools()
            missing = [t for t in REQUIRED_TOOLS if t not in tools]
            print(json.dumps({"server": client.server_info, "offline_stand_in": is_offline(client),
                              "tools": len(tools), "missing_required": missing}, indent=1))
            return 1 if missing else 0
        desk = make_desk()
        if args.cmd == "setup":
            print(json.dumps(desk.setup(), indent=1))
        elif args.cmd == "run":
            cases = args.cases.split(",") if args.cases else ROUND1
            try:
                desk.run(args.batch, cases, args.as_of, args.fail_after, args.resume)
            except SimulatedCrash as ex:
                print(f"!! {ex}. Run again with --resume.")
                return 3
        elif args.cmd == "review":
            preset = LESSONS.get(args.lesson, {})
            summary = args.summary or preset.get("summary")
            triggers = args.triggers.split("|") if args.triggers else preset.get("triggers")
            unless = [u for u in args.unless.split("|") if u] if args.unless else preset.get("unless", [])
            if not summary or not triggers:
                p.error("a new lesson needs --summary and --triggers")
            print(json.dumps(desk.review(args.batch, args.case, args.verdict, args.lesson, summary, triggers, unless,
                                         promote=not args.no_promote), indent=1))
        elif args.cmd == "eval":
            print_eval(desk.evaluate(args.batch))
        elif args.cmd == "explain":
            t = desk.trace(args.batch, args.case)
            print(json.dumps(t, indent=1, ensure_ascii=False) if args.json else explain(t))
        elif args.cmd == "audit":
            text, h = audit(desk, args.batch)
            if args.out:
                with open(args.out, "w", encoding="utf-8") as f:
                    f.write(text)
            print(f"audit report stored in Meko as artifact {h}" + (f" and written to {args.out}" if args.out else ""))
        elif args.cmd == "serve":
            from .web import serve
            serve(desk, args.port)
        elif args.cmd == "reset":
            print(f"epoch {desk.reset()}: earlier lessons, precedents and checkpoints are ignored from now on")
        elif args.cmd == "demo":
            return demo(desk)
    except MekoError as ex:
        print(f"Meko error: {ex}", file=sys.stderr)
        return 2
    return 0


def demo(desk: Desk) -> int:
    if desk.state["batches"]:
        print(f"== earlier run found: starting epoch {desk.reset()} (lessons from earlier epochs are ignored)")
    print("== setup"); print(json.dumps(desk.setup()))
    print("\n== round 1: twelve notices, no lessons yet")
    desk.run("round-1", ROUND1)
    print_eval(desk.evaluate("round-1"))
    print("\n== a reviewer overrides the two misses and teaches the desk")
    for lid, les in LESSONS.items():
        e = desk.review("round-1", les["case"], les["verdict"], lid, les["summary"], les["triggers"], les["unless"])
        print(f"   {lid}: memory {e['memory_id']} promoted -> {e['promoted']}")
    print("\n== round 2: the two misses again, plus two new notices with the same traps")
    desk.run("round-2", ROUND2)
    print_eval(desk.evaluate("round-2"))
    print("\n== explain C13 from its trace in Meko\n")
    print(explain(desk.trace("round-2", "C13")))
    print("\n== audit report")
    _, h = audit(desk, "round-2")
    print(f"stored as artifact {h}")
    print("\n== crash and resume")
    try:
        desk.run("round-3", ["C01", "C02", "C03", "C04"], fail_after=2)
    except SimulatedCrash as ex:
        print(f"!! {ex}")
    desk.run("round-3", ["C01", "C02", "C03", "C04"], resume=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
