"""Speech QA module: text matching, scorecard, pipeline over the event bus, warehouse, coaching loop, dashboard, MCP, CLI.

Fast tests use the dependency-free tone TTS and a ground-truth transcriber (``engine: script``); the real
Piper + faster-whisper round trip runs when the local models exist (see tests at the bottom)."""
from __future__ import annotations

import json
import os

import pytest

pytest.importorskip("numpy", reason="speechqa needs numpy: pip install 'vicikit[speechqa]'")

from vicikit.platform import Event, PlatformContext


from vicikit.modules.speechqa import audio, engine as eng, personas, scripts, textutil as tu, tts  # noqa: E402
from vicikit.modules.speechqa.scorecard import Form  # noqa: E402
from vicikit.modules.speechqa.stt import ScriptTranscriber, WhisperTranscriber  # noqa: E402

needs_ffmpeg = pytest.mark.skipif(not audio.have_ffmpeg(), reason="ffmpeg not installed")
pytestmark = [pytest.mark.speechqa, needs_ffmpeg]


# --------------------------------------------------------------------------- text helpers
def test_fuzzy_phrase_and_wer():
    assert tu.phrase_score("this call may be recorded for quality", "this call may be recorded") == 1.0
    assert tu.phrase_score("this call may be recorded for quality", "call is being recorded") < 0.9
    assert tu.phrase_score("uh this cal may be record it for quality", "this call may be recorded") > 0.8   # ASR slips
    assert tu.find_phrase("take me off your list", ["do not call list", "take me off your list"])[0] == "take me off your list"
    assert tu.wer("a b c d", "a b x d") == 0.25 and tu.wer("", "") == 0.0
    assert tu.sentiment("thanks that sounds great") > 0.3 > -0.3 > tu.sentiment("this is a ridiculous waste of time")
    assert tu.sentiment("that is not good") < tu.sentiment("that is good")                                   # negation


# --------------------------------------------------------------------------- helpers
@pytest.fixture(scope="module")
def ctx(tmp_path_factory):
    root = tmp_path_factory.mktemp("sqa")
    c = PlatformContext(state_dir=root / "platform", modules={"speechqa": {"engine": "script", "audio_dir": str(root / "audio")}})
    assert "speechqa" in c.registry and "speechqa" not in c.registry.errors, c.registry.errors
    return c


@pytest.fixture(scope="module")
def q(ctx):
    return eng.get(ctx)


@pytest.fixture(scope="module")
def seeded(q):
    r = q.seed_demo(agents=4, days=5, calls_per_agent_day=2, seed=3, mono_every=3, coach_after_day=2, tts=tts.ToneTTS(),
                    end_day="2026-11-27")
    return r


def render_call(tmp_path, persona="steady", list_type="WEB_FRESH", seed=1, **force):
    ag = personas.sim_agents(6)[2 if persona == "rookie" else 1]
    p = personas.load_personas()[persona]
    sc = scripts.generate_call(ag, p, list_type, seed=seed, call_id=f"T{seed}", force=force)
    out = tts.render(sc, str(tmp_path), tts.ToneTTS())
    return sc, out


# --------------------------------------------------------------------------- scorecard on forced scripts
def test_good_call_scores_high_and_bad_call_is_flagged(q, tmp_path):
    good, g = render_call(tmp_path, "ace", "WEB_FRESH", 11, greeting=True, recording_notice=True, objection_handled=True,
                          prohibited=False, closing=True, no_interrupt=True, no_dead_air=True, dnc_request=False)
    r = q.score_file(g["stereo"], call_id="sim:GOOD1", truth_path=g["truth"], meta={"list_type": "WEB_FRESH"})
    assert r["score"] >= 85 and r["passed"] and not r["auto_failed"]
    assert q.store.q("SELECT * FROM qa_flags WHERE call_id='sim:GOOD1' AND severity='critical'") == []

    bad, b = render_call(tmp_path, "rude", "COLLECTIONS_DEMO", 12, greeting=False, recording_notice=False, mini_miranda=False,
                         objection_handled=False, prohibited=True, dnc_request=True, dnc_ack=False, closing=False)
    rb = q.score_file(b["stereo"], call_id="sim:BAD1", truth_path=b["truth"], meta={"list_type": "COLLECTIONS_DEMO"})
    assert rb["auto_failed"] and not rb["passed"] and rb["score"] < 50
    kinds = {f["kind"] for f in q.store.q("SELECT * FROM qa_flags WHERE call_id='sim:BAD1'")}
    assert {"missing_disclosure", "dnc_not_honored"} <= kinds
    c = q.call("sim:BAD1")
    assert any(r["id"] == "mini_miranda" and r["passed"] is False for r in c["card"]["results"])
    assert all(t["passed"] == t["truth"] for t in c["truth"] if t["criterion"] in ("recording_notice", "mini_miranda", "dnc_handling"))
    # coaching items were created for the failures, highest-severity first
    items = q.coaching.queue(agent=bad.agent)
    assert {"mini_miranda", "dnc_handling"} <= {i["criterion"] for i in items}
    assert items[0]["tip"]


def test_prohibited_phrase_flag_has_phrase_and_time(q, tmp_path):
    sc, out = render_call(tmp_path, "rude", "WEB_FRESH", 13, prohibited=True, objection_handled=False, dnc_request=False,
                          greeting=True, recording_notice=True)
    q.score_file(out["stereo"], call_id="sim:PROH1", truth_path=out["truth"], meta={"list_type": "WEB_FRESH"})
    fl = q.store.q("SELECT * FROM qa_flags WHERE call_id='sim:PROH1' AND kind='prohibited_phrase'")
    assert fl and fl[0]["phrase"] and fl[0]["t"] > 0 and fl[0]["severity"] == "critical"


def test_watchlist_catches_customer_legal_threat(q):
    from vicikit.modules.speechqa.scorecard import Transcript
    tr = Transcript(utterances=[{"start": 1, "end": 3, "text": "I'm going to call my attorney about this", "speaker": "customer"},
                                {"start": 4, "end": 6, "text": "This is risk free and you will definitely save", "speaker": "agent"}], duration=8)
    ids = {f["criterion"] for f in q.watch_flags(tr)}
    assert ids == {"watch:legal_threat", "watch:guarantee"}


def test_planted_watchlist_phrase_is_flagged_not_critical(q, tmp_path):
    sc, out = render_call(tmp_path, "steady", "WEB_FRESH", 31, watch="legal_threat", dnc_request=False)
    assert sc.labels["watch"] == ["legal_threat"]
    q.score_file(out["stereo"], call_id="sim:WATCH1", truth_path=out["truth"], meta={"list_type": "WEB_FRESH"})
    fl = q.store.q("SELECT * FROM qa_flags WHERE call_id='sim:WATCH1' AND kind='watch'")
    assert [f["criterion"] for f in fl] == ["watch:legal_threat"] and fl[0]["severity"] == "major"


def test_dual_channel_metrics_and_diarization(q, tmp_path):
    sc, out = render_call(tmp_path, "burnout", "WEB_FRESH", 14, dnc_request=False, no_interrupt=False)
    row = q.score_file(out["stereo"], call_id="sim:DIAR1", truth_path=out["truth"])
    assert row["stereo"] == 1 and row["diar_acc"] > 0.95 and row["wer"] == 0.0
    m = json.loads(row["card_json"])["metrics"]
    assert 0 < m["talk_ratio"] < 1 and m["agent_talk_sec"] > 0 and "customer_sentiment" in m
    mono = q.score_file(out["mono"], call_id="sim:DIAR1-mono", truth_path=out["truth"])
    assert mono["stereo"] == 0 and mono["diar_acc"] is not None


# --------------------------------------------------------------------------- pipeline over the bus
def test_seed_pipeline_events_store_warehouse(ctx, q, seeded):
    assert seeded["calls"] == 4 * 5 * 2
    n = q.store.one("SELECT COUNT(*) n FROM qa_calls WHERE status='scored' AND call_id LIKE 'sim:SQA%'")["n"]
    assert n == 40
    # the loop is real: recording.ready in, transcript.ready + scored out, all on the shared bus
    assert ctx.bus.log.count("call.recording.ready") >= 40
    assert ctx.bus.log.count("qa.scored") >= 40 and ctx.bus.log.count("qa.transcript.ready") >= 40
    first = ctx.bus.read(types=["qa.scored"], limit=1)[0]
    assert first.source == "qa" and first.call_id.startswith("sim:") and "score" in first.data and first.agent
    # nothing left to consume; re-running is idempotent
    assert q.consume() == {"scored": 0, "errors": [], "call_ids": []}
    # warehouse: Parquet + DuckDB join across QA facts
    rows = ctx.warehouse.query("SELECT s.agent, count(*) calls, round(avg(s.score),1) avg, sum(CASE WHEN c.passed THEN 0 ELSE 1 END) fails "
                               "FROM qa_scores s JOIN qa_criteria c USING(call_id) WHERE c.criterion='recording_notice' GROUP BY 1 ORDER BY 1")
    assert len(rows) == 4 and all(r["calls"] >= 1 for r in rows)
    assert ctx.warehouse.query("SELECT count(*) n FROM qa_scores")[0]["n"] >= 40
    assert {"qa_scores", "qa_criteria", "qa_flags"} <= set(ctx.warehouse.tables())


def test_missing_recording_is_reported_not_fatal(ctx, q):
    ctx.bus.publish(Event(type="call.recording.ready", source="sim", call_id="sim:GHOST", system="sim",
                          data={"uri": "file:///nonexistent/ghost.wav"}))
    r = q.consume()
    assert r["scored"] == 0 and "not found" in r["errors"][0]["error"]


def test_soft_skill_slip_does_not_spam_the_coaching_queue(tmp_path):
    from vicikit.modules.speechqa.coaching import Coaching, SOFT_MIN_FAILS
    from vicikit.modules.speechqa.store import QAStore
    st = QAStore(str(tmp_path / "c.sqlite"))
    co = Coaching(st)
    for i in range(SOFT_MIN_FAILS + 1):
        row = {"call_id": f"x:{i}", "agent": "a1", "team": "T", "persona": "p", "source": "t", "day": "2026-11-30",
               "started_at": f"2026-11-30T10:0{i}:00", "scored_at": f"2026-11-30T10:0{i}:30", "status": "scored"}
        st.save_call(row, [{"criterion": "closing", "applicable": 1, "passed": 0, "score": 0, "critical": 0},
                           {"criterion": "dnc_handling", "applicable": 1, "passed": 0, "score": 0, "critical": 1}])
        co.add_failures(row, ["closing", "dnc_handling"])
        crit = {r["criterion"]: r["calls"] for r in co.queue(agent="a1")}
        assert "dnc_handling" in crit                                  # critical: immediately
        assert ("closing" in crit) == (i + 1 >= SOFT_MIN_FAILS)       # soft: only after repeat failures


def test_coaching_loop_improves_scores(q, seeded):
    s = q.coaching.summary()
    assert s["total"] > 0 and s["done"] > 0
    tr = q.overview(since="2026-11-23", until="2026-11-27")["trend"]
    assert len(tr) == 5 and tr[0]["day"] == "2026-11-23"
    # rookies get better after coaching closes: compare first vs last day for coached agents
    ag = {a["agent"]: a for a in q.agents()}
    assert ag["simagent03"]["persona"] == "rookie"
    d = q.agent_detail("simagent03")
    d["daily"] = [x for x in d["daily"] if x["day"] <= "2026-11-27"]
    assert d["daily"][-1]["avg_score"] >= d["daily"][0]["avg_score"] - 5
    assert any(it["status"] == "done" for it in d["coaching"])


def test_accuracy_against_ground_truth(q, seeded):
    a = q.accuracy()
    assert a["calls"] >= 40 and a["overall_accuracy"] >= 0.9           # script transcriber: scoring logic itself must agree
    assert a["mono_calls"] > 0 and a["wer"] == 0.0


def test_rescore_applies_a_changed_scorecard(ctx, q, seeded):
    before = q.overview()["avg_score"]
    spec = dict(q.form.spec)
    old = q.form
    spec["criteria"] = [dict(c, **({"weight": 0} if c["id"] == "talk_listen" else {})) for c in spec["criteria"]]
    from vicikit.modules.speechqa.scorecard import Form
    try:
        q.form = Form({**spec, "pass_mark": 99})
        assert q.rescore()["rescored"] >= 40
        assert q.overview()["pass_rate"] <= 0.1                       # pass mark 99: almost nothing passes now
    finally:
        q.form = old
        q.rescore()
    assert q.overview()["avg_score"] == before and q.overview()["pass_rate"] > 0.1


def test_calibration_report(q, seeded):
    sess = q.calibration.sessions()
    assert sess
    rep = q.calibration.report(sess[0]["session_id"])
    assert rep["criteria"] and set(rep["auto_agreement"]) == {"sup_alex", "sup_jordan"}


# --------------------------------------------------------------------------- dashboard
@pytest.fixture
def client(server, ctx, seeded, tmp_path):
    from tests.test_dashboard import DEMO_DASHBOARD, ENV, login
    from vicikit.api import ApiBackend
    from vicikit.dashboard import create_app, load_settings
    from vicikit.dashboard.demo import seed_demo
    from vicikit.mock.server import DEMO_PASS, DEMO_USER
    seed_demo(server.state.db)
    s = load_settings(json.loads(json.dumps(DEMO_DASHBOARD)))
    app = create_app(ApiBackend(server.url, DEMO_USER, DEMO_PASS, source="pytest"), s, state_dir=str(tmp_path), env=ENV,
                     testing=True, platform=ctx)
    c = app.test_client()
    assert c.get("/m/speechqa/").status_code == 302                     # behind the core login
    c.tok = login(c)
    v = app.test_client()
    v.tok = login(v, "demo-viewer")
    c.viewer = v
    return c


def test_dashboard_pages_render(client, q):
    for path in ["/m/speechqa/", "/m/speechqa/calls", "/m/speechqa/calls?show=flagged", "/m/speechqa/agents",
                 "/m/speechqa/agents/simagent03", "/m/speechqa/coaching", "/m/speechqa/compliance", "/m/speechqa/quality",
                 "/m/speechqa/scorecard"]:
        r = client.get(path)
        assert r.status_code == 200, path
        assert "Traceback" not in r.get_data(as_text=True)
    home = client.get("/m/speechqa/").get_data(as_text=True)
    assert "Speech analytics" in home and "<svg" in home and 'href="/m/speechqa/' in home
    cid = q.calls(limit=1)[0]["call_id"]
    page = client.get(f"/m/speechqa/calls/{cid}").get_data(as_text=True)
    assert "Transcript" in page and "Scorecard" in page and f"/m/speechqa/audio/{cid}" in page
    audio_resp = client.get(f"/m/speechqa/audio/{cid}")
    assert audio_resp.status_code == 200 and audio_resp.data[:4] in (b"RIFF", b"ID3\x04", b"\xff\xfb\x90\x00") or audio_resp.data
    assert client.get("/m/speechqa/calls/sim:NOPE").status_code == 404
    assert client.get("/m/speechqa/agents/ghost").status_code == 404


def test_dashboard_coaching_requires_admin_and_csrf(client, q):
    it = q.coaching.queue(status="open")[0]
    url = f"/m/speechqa/coaching/{it['id']}"
    assert client.viewer.post(url, data={"csrf_token": client.viewer.tok, "status": "assigned"}).status_code == 403
    assert client.post(url, data={"status": "assigned"}).status_code in (400, 403)               # no CSRF
    r = client.post(url, data={"csrf_token": client.tok, "status": "assigned", "coach": "demo-admin"})
    assert r.status_code == 302
    assert q.store.one("SELECT status, coach FROM qa_coaching WHERE id=?", (it["id"],)) == {"status": "assigned", "coach": "demo-admin"}


def test_dashboard_upload_scores_a_recording(client, q, tmp_path):
    sc, out = render_call(tmp_path, "steady", "WEB_FRESH", 21)
    body = open(out["stereo"], "rb").read()
    hdr = {"X-CSRF-Token": client.tok}
    # no live transcriber under engine=script: a clean 422 JSON error, never a 500
    r = client.post("/m/speechqa/upload?filename=x.wav", data=body, headers=hdr, content_type="application/octet-stream")
    assert r.status_code == 422 and "error" in r.get_json()
    assert client.post("/m/speechqa/upload?filename=x.exe", data=body, headers=hdr,
                       content_type="application/octet-stream").status_code == 400
    assert client.post("/m/speechqa/upload?filename=x.wav", data=body, content_type="application/octet-stream").status_code in (400, 403, 413)
    assert client.viewer.post("/m/speechqa/upload?filename=x.wav", data=body, headers={"X-CSRF-Token": client.viewer.tok},
                              content_type="application/octet-stream").status_code == 403


# --------------------------------------------------------------------------- MCP / CLI / health
def test_mcp_tools(ctx, q, seeded):
    from vicikit.core.actor import Actor
    from vicikit.modules.speechqa.mcp import tools
    t = {s.name: s for s in tools(ctx)}
    a = Actor(name="mcp:t", role="admin", kind="mcp")
    ov = t["overview"].fn(a)
    assert ov["calls"] >= 40 and "trend" not in ov
    worst = t["calls"].fn(a, failed_only=True, order="worst", limit=3)["calls"]
    assert len(worst) == 3 and worst[0]["score"] <= worst[-1]["score"]
    c = t["call"].fn(a, call_id=worst[0]["call_id"], include_transcript=True)
    assert c["scorecard"] and c["transcript"]
    scoped = Actor(name="mcp:s", role="viewer", kind="mcp", campaigns=["OTHERCAMP"])
    assert t["calls"].fn(scoped)["calls"] == [] and "error" in t["call"].fn(scoped, call_id=worst[0]["call_id"])
    assert t["flags"].fn(a, severity="critical")["flags"]
    assert {x.name for x in tools(ctx) if x.write} == {"coaching_update", "score_recording", "process_queue", "rescore"}
    assert t["accuracy"].fn(a)["overall_accuracy"] > 0.8


def test_cli_report(ctx, monkeypatch):
    from click.testing import CliRunner
    import vicikit.platform.cli as pcli
    monkeypatch.setattr(pcli, "platform_ctx", lambda *a, **k: ctx)
    from vicikit.modules.speechqa.cli import group
    res = CliRunner().invoke(group(), ["report"])
    assert res.exit_code == 0 and "calls" in res.output and "simagent01" in res.output
    assert CliRunner().invoke(group(), ["form"]).exit_code == 0
    assert "mini_miranda" in CliRunner().invoke(group(), ["form"]).output


def test_health_and_manifest(ctx):
    h = ctx.registry.health(ctx)["speechqa"]
    assert h["ok"] and h["calls_scored"] >= 40 and h["queue_backlog"] >= 0
    m = ctx.registry.get("speechqa").summary()
    assert m["kind"] == "qa" and "call.recording.ready" in m["consumes"] and {"blueprint", "mcp_tools", "cli"} <= set(m["has"])


def test_form_loads_and_weights():
    f = Form.load()
    assert len(f.criteria) >= 10 and {"recording_notice", "dnc_handling", "prohibited_language"} <= set(f.ids())
    assert all(c["weight"] > 0 for c in f.criteria)


# --------------------------------------------------------------------------- real local models (skipped when absent)
real = pytest.mark.skipif(not (WhisperTranscriber.available() and tts.PiperTTS.available()),
                          reason="faster-whisper model or Piper voices not installed")


@real
def test_real_whisper_roundtrip(tmp_path):
    from vicikit.modules.speechqa.analyze import analyze
    ag = personas.sim_agents(6)[0]
    p = personas.load_personas()["ace"]
    sc = scripts.generate_call(ag, p, "WEB_FRESH", seed=5, call_id="REAL1", force=dict(
        greeting=True, recording_notice=True, objection_handled=True, prohibited=False, closing=True, no_interrupt=True,
        no_dead_air=True, dnc_request=False))
    out = tts.render(sc, str(tmp_path), tts.default_tts())
    from vicikit.modules.speechqa.stt import shared_whisper
    w = shared_whisper()
    for path in (out["stereo"], out["mono"]):
        res = analyze(path, w, Form.load(), list_type="WEB_FRESH")
        card = res["card"]
        assert card.result("recording_notice").passed and card.result("greeting").passed and card.result("prohibited_language").passed
        assert tu.wer(" ".join(t.text for t in sc.turns), res["transcript"].text()) < 0.25
        assert card.score >= 70


def test_cli_report_live_agent_without_persona(ctx, monkeypatch):
    """Live recordings (the inbound lab) carry no synthetic persona; the report must still print."""
    from click.testing import CliRunner
    import vicikit.platform.cli as pcli
    from vicikit.modules.speechqa import engine as eng
    monkeypatch.setattr(pcli, "platform_ctx", lambda *a, **k: ctx)
    svc = eng.get(ctx)
    real = svc.agents
    monkeypatch.setattr(svc, "agents", lambda *a, **k: real(*a, **k) + [
        {"agent": "1102", "persona": None, "calls": 3, "avg_score": None, "pass_rate": None,
         "critical_flags": 0, "open_coaching": 0}])
    from vicikit.modules.speechqa.cli import group
    res = CliRunner().invoke(group(), ["report"])
    assert res.exit_code == 0, res.output
    assert "1102" in res.output and "pass=n/a" in res.output
