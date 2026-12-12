"""Integrated build: inbound's ``call.recording.ready`` flows through the shared bus into speechqa (and on to the stores).

Fast test: inbound's real AMI mapper + a rendered synthetic call (tone TTS, ground-truth transcript).
Real-audio test (opt-in by environment): recordings the Asterisk lab actually wrote + local faster-whisper."""
from __future__ import annotations

import glob
import os
import shutil
import subprocess

import pytest

pytest.importorskip("numpy", reason="speechqa needs numpy")

from vicikit.modules.inbound.mapper import AmiMapper                          # noqa: E402
from vicikit.modules.inbound.store import InboundStore                        # noqa: E402
from vicikit.modules.speechqa import engine as eng, personas, scripts, tts    # noqa: E402
from vicikit.modules.speechqa.stt import WhisperTranscriber                   # noqa: E402
from vicikit.platform import PlatformContext                                  # noqa: E402

from tests.test_inbound_mapper import answered_call, vk                       # noqa: E402

pytestmark = [pytest.mark.inbound, pytest.mark.speechqa]


def make_ctx(tmp_path, rec_dir, **sqa):
    ctx = PlatformContext(state_dir=tmp_path / "platform", modules={
        "inbound": {"recordings_dir": str(rec_dir)},
        "speechqa": {"audio_dir": str(tmp_path / "audio"), **sqa},
        "compliance": {}, "crm": {"catch_up": False}})
    assert not ctx.registry.errors, ctx.registry.errors
    return ctx


def publish(ctx, evs):
    for e in evs:
        ctx.bus.publish(e.validate())


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_recording_ready_flows_inbound_to_speechqa_end_to_end(tmp_path):
    lid = "1796215060.1"
    rec = tmp_path / "rec"
    ctx = make_ctx(tmp_path, rec, engine="script")
    # 1. a call goes through the inbound mapper exactly as AMI events would drive it
    m = AmiMapper(clock=lambda: 130.0, rec_dir=str(rec))
    publish(ctx, answered_call(m))
    # 2. the call's recording lands where MixMonitor writes it: <recordings_dir>/<tenant>/<linkedid>.wav
    ag = personas.sim_agents(6)[1]
    sc = scripts.generate_call(ag, personas.load_personas()["steady"], "WEB_FRESH", seed=11, call_id="E2E1",
                               force=dict(greeting=True, recording_notice=True, prohibited=False, closing=True, dnc_request=False))
    out = tts.render(sc, str(tmp_path / "render"), tts.ToneTTS())
    (rec / "clinic").mkdir(parents=True)
    # Asterisk's MixMonitor writes 8 kHz 16-bit PCM wav; convert the rendered call to that (what speechqa sees in the lab)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", out["mono"], "-ar", "8000", "-ac", "1", "-c:a", "pcm_s16le",
                    str(rec / "clinic" / f"{lid}.wav")], check=True)
    ev = m.recording_event(lid)
    assert ev is not None and ev.type == "call.recording.ready" and ev.call_id == f"asterisk:{lid}"
    assert ev.data["uri"] == f"file://{rec}/clinic/{lid}.wav" and ev.data["seconds"] > 5
    ev.data["truth"] = out["truth"]                      # script engine: the synthetic ground-truth transcript (tests only)
    ctx.bus.publish(ev.validate())
    # 3. speechqa consumes it from the shared durable log and scores it
    q = eng.get(ctx)
    res = q.consume()
    assert res["scored"] == 1 and res["errors"] == [] and res["call_ids"] == [f"asterisk:{lid}"], res
    row = q.store.one("SELECT * FROM qa_calls WHERE call_id=?", (f"asterisk:{lid}",))
    assert row["status"] == "scored" and row["source"] == "asterisk" and row["agent"] == "1002" and row["duration"] > 5
    published = {e.type for e in ctx.bus.read() if e.call_id == f"asterisk:{lid}"}
    assert {"call.offered", "call.answered", "call.ended", "call.recording.ready", "qa.transcript.ready", "qa.scored"} <= published
    scored = [e for e in ctx.bus.read(types=["qa.scored"]) if e.call_id == f"asterisk:{lid}"][0]
    assert scored.data["score"] == row["score"] and scored.source in ("qa", "speechqa")
    # 4. the same log feeds inbound's own store: the call row carries the recording, with the QA events alongside
    st = InboundStore(ctx)
    st.sync()
    call = st._c.execute("SELECT * FROM calls WHERE call_id=?", (f"asterisk:{lid}",)).fetchone()
    assert call["recording"] == ev.data["uri"] and call["status"] == "ended"
    # 5. consuming again is a no-op (durable cursor, idempotent on call_id)
    assert q.consume()["scored"] == 0


def test_missing_recording_file_is_reported_not_fatal(tmp_path):
    ctx = make_ctx(tmp_path, tmp_path / "rec", engine="script")
    m = AmiMapper(clock=lambda: 1.0, rec_dir=str(tmp_path / "rec"))
    publish(ctx, answered_call(m))
    ev = m.recording_event("1796215060.1", str(tmp_path / "rec" / "clinic" / "gone.wav"))
    assert ev is None                                    # the mapper itself never announces a file that is not on disk
    from vicikit.platform import Event
    ctx.bus.publish(Event(type="call.recording.ready", source="inbound", call_id="asterisk:1.1", system="asterisk",
                          direction="inbound", data={"uri": f"file://{tmp_path}/nope.wav", "format": "wav", "seconds": 3}))
    res = eng.get(ctx).consume()
    assert res["scored"] == 0 and len(res["errors"]) == 1 and "not found" in res["errors"][0]["error"]


LAB_REC = "/opt/ivrlab/recordings"
REAL = pytest.mark.skipif(not (glob.glob(f"{LAB_REC}/*/*.wav") and WhisperTranscriber.available()),
                          reason="no lab recordings under /opt/ivrlab/recordings or no local faster-whisper model")


@REAL
def test_real_lab_recordings_flow_into_speechqa(tmp_path):
    """Recordings Asterisk really wrote in the inbound lab, announced by the mapper, transcribed by local faster-whisper."""
    files = sorted(glob.glob(f"{LAB_REC}/*/*.wav"), key=os.path.getsize)[-2:]       # the two longest (most speech)
    ctx = make_ctx(tmp_path, LAB_REC)
    m = AmiMapper(clock=lambda: 0.0, rec_dir=LAB_REC)
    expect = []
    for f in files:
        tenant, lid = os.path.basename(os.path.dirname(f)), os.path.basename(f)[:-4]
        publish(ctx, m.feed(vk(1, "offered", tenant=tenant, lid=lid)))
        ev = m.recording_event(lid)
        assert ev is not None and ev.data["uri"] == "file://" + f
        ctx.bus.publish(ev.validate())
        expect.append(f"asterisk:{lid}")
    q = eng.get(ctx)
    res = q.consume()
    assert res["errors"] == [] and sorted(res["call_ids"]) == sorted(expect), res
    for cid in expect:
        row = q.store.one("SELECT * FROM qa_calls WHERE call_id=?", (cid,))
        assert row["status"] == "scored" and row["engine"] and row["source"] == "asterisk"
    assert {e.call_id for e in ctx.bus.read(types=["qa.scored"])} == set(expect)


def test_integrated_demo_config_enables_all_five_modules(tmp_path, monkeypatch):
    import yaml
    from pathlib import Path
    from vicikit.config import load_config
    cfg_path = Path(__file__).resolve().parents[1] / "config" / "integrated-demo.yaml"
    raw = yaml.safe_load(cfg_path.read_text())
    raw["platform"] = {**raw.get("platform", {}), "state_dir": str(tmp_path / "platform")}
    raw["modules"]["inbound"]["recordings_dir"] = str(tmp_path / "rec")
    monkeypatch.setenv("VICI_MOCK_USER", "u"); monkeypatch.setenv("VICI_MOCK_PASS", "p")
    p = tmp_path / "c.yaml"
    p.write_text(yaml.safe_dump(raw))
    cfg = load_config(str(p))
    ctx = PlatformContext.from_config(cfg, cached=False)
    assert not ctx.registry.errors, ctx.registry.errors
    assert sorted(m.name for m in ctx.registry) == ["compliance", "crm", "inbound", "industries", "speechqa"]
    h = ctx.registry.health(ctx)
    assert all(v.get("ok") for v in h.values()), h
    assert h["crm"]["predial_gate"] and h["industries"]["presets"] == 14
    assert ctx.extensions["crm"].c2d.dialer.name == "backend"


def test_all_modules_in_one_dashboard_do_not_clash(server, tmp_path):
    """Every module's blueprint, filters and nav in one app: core pages still render and no module overrides a core filter."""
    import json
    from tests.test_dashboard import DEMO_DASHBOARD, ENV, login
    from vicikit.api import ApiBackend
    from vicikit.dashboard import create_app, load_settings
    from vicikit.dashboard.demo import seed_demo
    from vicikit.mock.server import DEMO_PASS, DEMO_USER
    seed_demo(server.state.db)
    mods = {"compliance": {}, "industries": {}, "inbound": {"recordings_dir": str(tmp_path / "rec")},
            "speechqa": {"audio_dir": str(tmp_path / "audio")}, "crm": {"catch_up": False}}

    def app_for(platform):
        s = load_settings(json.loads(json.dumps(DEMO_DASHBOARD)))
        return create_app(ApiBackend(server.url, DEMO_USER, DEMO_PASS, source="pytest"), s, state_dir=str(tmp_path),
                          env=ENV, testing=True, platform=platform)

    bare = app_for(None)
    full = app_for(PlatformContext(state_dir=tmp_path / "platform", modules=mods))
    for name, fn in bare.jinja_env.filters.items():
        got = full.jinja_env.filters[name]       # create_app builds fresh closures per app: compare where they were defined
        assert (got.__module__, got.__qualname__) == (fn.__module__, fn.__qualname__), f"a module overrode core filter {name!r}"
    c = full.test_client()
    login(c)
    for path, needle in [("/", "Dialer"), ("/m/compliance/", "compliance"), ("/m/crm/", "CRM"), ("/m/industries/", "Industry presets"),
                         ("/m/inbound/", "Inbound"), ("/m/speechqa/", "Speech")]:
        r = c.get(path)
        assert r.status_code == 200, (path, r.status_code)
        assert needle.lower() in r.get_data(as_text=True).lower(), path
