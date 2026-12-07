import base64
import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from fineprint import notices as N
from fineprint.cli import LESSONS, ROUND1, ROUND2
from fineprint.desk import APPLICANT_DP, Desk, SimulatedCrash
from fineprint.fake import FakeMeko, InProcessTransport, serve_http
from fineprint.meko import HttpTransport, MekoClient, MekoError
from fineprint.report import audit, explain
from fineprint.web import make_handler


def offline_desk(tmp_path):
    return Desk(MekoClient(InProcessTransport(FakeMeko(str(tmp_path / "meko.json")))), str(tmp_path / "state"))


def teach(desk):
    for lid, les in LESSONS.items():
        desk.review("round-1", les["case"], les["verdict"], lid, les["summary"], les["triggers"], les["unless"])


def quiet(*a):
    pass


@pytest.fixture
def desk(tmp_path):
    d = offline_desk(tmp_path)
    d.setup()
    return d


def test_round_one_misses_exactly_the_two_hidden_traps(desk):
    desk.run("round-1", ROUND1, progress=quiet)
    rows = desk.evaluate("round-1")
    misses = [r["case"] for r in rows if not r["correct"]]
    assert misses == ["C05", "C07"]


def test_lessons_change_later_decisions_through_meko(desk):
    desk.run("round-1", ROUND1, progress=quiet)
    teach(desk)
    desk.run("round-2", ROUND2, progress=quiet)
    rows = {r["case"]: r for r in desk.evaluate("round-2")}
    assert all(r["correct"] for r in rows.values())
    assert rows["C13"]["lessons"] == ["L-team-later"]
    assert rows["C14"]["lessons"] == ["L-build-window"]
    t = desk.trace("round-2", "C13")
    lesson = t["reasons"][0]["evidence"]["lesson"]
    # promoted, so Meko returned it from shared knowledge, not private memory
    assert lesson["source"] == "knowledge_base" and lesson["learned_from"] == "C05"


def test_without_the_lessons_the_new_traps_get_through(desk):
    desk.run("round-2", ["C13", "C14"], progress=quiet)
    assert [r["desk"] for r in desk.evaluate("round-2")] == ["GO", "GO"]


def test_lesson_exceptions_keep_individual_or_team_notices_go(desk):
    desk.run("round-1", ROUND1, progress=quiet)
    teach(desk)
    desk.run("round-2b", ["C01", "C04", "C10", "C12"], progress=quiet)
    verdicts = {r["case"]: r["desk"] for r in desk.evaluate("round-2b")}
    assert verdicts == {"C01": "GO", "C04": "STOP", "C10": "GO", "C12": "GO"}


def test_lesson_applies_respects_unless():
    les = N.parse_trailer(N.lesson_text("L-x", "s", "STOP", ["teams of"], ["up to"], "C05", "reviewer"))
    assert N.lesson_applies(les, "Grouped into teams of four.") == "teams of"
    assert N.lesson_applies(les, "Individuals or teams of up to four.") is None


def test_arbiter_cannot_read_the_applicant_datapack(desk):
    with pytest.raises(PermissionError):
        desk.call("arbiter", APPLICANT_DP, "memory_get_all")
    desk.load_profile("eligibility")  # allowed


def test_every_stop_reason_cites_clause_and_rule(desk):
    desk.run("round-1", ROUND1, progress=quiet)
    for cid in ("C02", "C03", "C04", "C06", "C08", "C09", "C11"):
        t = desk.trace("round-1", cid)
        assert t["verdict"] == "STOP"
        r = t["reasons"][0]
        assert r["clause"]["text"] and r["rule"].startswith("R-")
        assert r["evidence"]["policy"]["text"].startswith(f"## {r['rule']}")
    t = desk.trace("round-1", "C06")
    assert len(t["reasons"][0]["evidence"]["profile_memory_ids"]) == 1


def test_precedent_recalled_for_same_organizer(desk):
    desk.run("round-1", ROUND1, progress=quiet)
    t = desk.trace("round-1", "C11")
    assert t["precedents"] and t["precedents"][0]["text"].startswith("DECISION C02 ")


def test_resume_from_meko_checkpoint(desk):
    seen = []
    with pytest.raises(SimulatedCrash):
        desk.run("r3", ["C01", "C02", "C03", "C04"], fail_after=2, progress=seen.append)
    assert desk.last_checkpoint("r3") == ["C01", "C02"]
    seen.clear()
    desk.run("r3", ["C01", "C02", "C03", "C04"], resume=True, progress=seen.append)
    screened = [s.split()[0] for s in seen if s.startswith("C")]
    assert screened == ["C03", "C04"]
    assert sorted(desk.state["batches"]["r3"]["cases"]) == ["C01", "C02", "C03", "C04"]


def test_explain_and_audit_are_built_from_meko(desk):
    desk.run("round-1", ROUND1, progress=quiet)
    teach(desk)
    desk.run("round-2", ROUND2, progress=quiet)
    text = explain(desk.trace("round-2", "C13"))
    assert "grouped into teams of four" in text and "L-team-later" in text and "after case C05" in text
    md, h = audit(desk, "round-2")
    art = desk.call("auditor", "fineprint-desk", "artifact_get", content_hash=h)
    assert base64.b64decode(art["content_base64"]).decode() == md
    assert "4 of 4" in md


@pytest.mark.parametrize("mode", ["json", "sse"])
def test_http_transport_against_streamable_http(tmp_path, mode):
    fake = FakeMeko(str(tmp_path / "m.json"))
    srv, url = serve_http(fake, mode=mode, token="mko_tkn_test")
    try:
        client = MekoClient(HttpTransport(url, "mko_tkn_test"))
        assert "context_search" in client.list_tools()
        assert client.t.session_id and client.t.session_id.startswith("sess-")
        d = Desk(client, str(tmp_path / "state"))
        out = d.setup()
        assert out["playbook"]["state"] == "completed"  # presigned multipart upload went through
        d.run("http", ["C02"], progress=quiet)
        assert d.evaluate("http")[0]["desk"] == "STOP"
        with pytest.raises(MekoError) as ex:
            MekoClient(HttpTransport(url, "wrong")).list_tools()
        assert ex.value.code == "unauthorized"
    finally:
        srv.shutdown()


def test_tool_error_reply_raises(tmp_path):
    client = MekoClient(InProcessTransport(FakeMeko()))
    with pytest.raises(MekoError) as ex:
        client.call("artifact_get", content_hash="nope")
    assert ex.value.code == "ARTIFACT_NOT_FOUND"


def test_viewer_api_reads_traces(desk):
    desk.run("round-1", ["C02", "C05"], progress=quiet)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(desk))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        b = json.loads(urllib.request.urlopen(base + "/api/batches").read())
        assert [c["case"] for c in b["batches"][0]["cases"]] == ["C02", "C05"]
        t = json.loads(urllib.request.urlopen(base + "/api/trace?batch=round-1&case=C02").read())
        assert t["trace"]["verdict"] == "STOP" and "USD 25" in t["explain"]
        html = urllib.request.urlopen(base + "/").read().decode()
        assert "<title>Fine Print trace viewer</title>" in html
    finally:
        srv.shutdown()


def test_demo_can_be_repeated_in_the_same_datapacks(tmp_path):
    import contextlib, io
    from fineprint import cli
    fake = FakeMeko(str(tmp_path / "meko.json"))
    for _ in range(2):
        d = Desk(MekoClient(InProcessTransport(fake)), str(tmp_path / "state"))
        with contextlib.redirect_stdout(io.StringIO()):
            cli.demo(d)
        assert [r["case"] for r in d.evaluate("round-1") if not r["correct"]] == ["C05", "C07"]
        assert all(r["correct"] for r in d.evaluate("round-2"))
    assert d.epoch == 2
    assert len(fake.db["datapacks"]) == 3  # default + the two Fine Print datapacks, reused
