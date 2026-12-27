"""Handlers that used to catch every Exception now catch only the failures they expect."""
from __future__ import annotations

import base64
import json
import time
import types
import wave
from pathlib import Path

import pytest
import requests


def test_wav_seconds_bad_files(tmp_path):
    from vicikit.modules.inbound.mapper import wav_seconds
    good = tmp_path / "ok.wav"
    with wave.open(str(good), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000); w.writeframes(b"\0\0" * 8000)
    assert wav_seconds(str(good)) == 1.0
    (tmp_path / "junk.wav").write_bytes(b"not a wav at all")
    assert wav_seconds(str(tmp_path / "junk.wav")) is None
    (tmp_path / "empty.wav").write_bytes(b"")
    assert wav_seconds(str(tmp_path / "empty.wav")) is None
    assert wav_seconds(str(tmp_path / "missing.wav")) is None
    # a damaged header: wave raises a bare RuntimeError for this chunk size
    (tmp_path / "damaged.wav").write_bytes(bytes.fromhex(
        "52494646ec00000057415645666d74201000006101000100401f0000803e0000ff00100064917461c800000000000000"))
    assert wav_seconds(str(tmp_path / "damaged.wav")) is None


def test_wav_seconds_does_not_hide_programming_errors():
    from vicikit.modules.inbound.mapper import wav_seconds
    with pytest.raises((TypeError, AttributeError)):
        wav_seconds(12345)            # not a path: a caller bug, not a bad recording


def test_speechqa_tz():
    pytest.importorskip("numpy", reason="speechqa needs numpy: pip install 'vicikit[speechqa]'")
    from vicikit.modules.speechqa.engine import _tz
    assert _tz("America/New_York") is not None
    assert _tz("Not/AZone") is None
    assert _tz("") is None


def _ctx(tmp_path, runtime=None):
    d = tmp_path / "inbound"
    d.mkdir(exist_ok=True)
    if runtime is not None:
        (d / "runtime.json").write_text(runtime)
    return types.SimpleNamespace(module_state=lambda name: d, bus=types.SimpleNamespace(log=None))


def test_inbound_health_heartbeat(tmp_path):
    from vicikit.modules.inbound.tools import health
    assert health(_ctx(tmp_path))["bridge"] == "not running"
    ok = health(_ctx(tmp_path, json.dumps({"ts": time.time(), "ami_connected": True, "published": 3})))
    assert ok["bridge"] == "running" and ok["published"] == 3
    assert health(_ctx(tmp_path, "{half-written"))["bridge"] == "heartbeat unreadable"
    assert health(_ctx(tmp_path, "[1, 2]"))["bridge"] == "heartbeat unreadable"


def test_crm_finds_industries_registry():
    from vicikit.modules.crm.presets import _industries_registry
    reg = _industries_registry()
    assert reg is not None and hasattr(reg, "presets")


def test_mock_admin_bad_basic_auth_is_401(server):
    url = server.url.rstrip("/") + "/vicidial/admin.php"
    for header in ("Basic !!!not-base64!!!", "Basic " + base64.b64encode(b"\xff\xfe:\xff").decode()):
        r = requests.get(url, headers={"Authorization": header}, timeout=5)
        assert r.status_code == 401


def test_crm_import_bad_created_at_falls_back(tmp_path):
    from vicikit.core.actor import Actor
    from vicikit.platform import PlatformContext
    ctx = PlatformContext(state_dir=tmp_path / "p", strict=True, modules={"crm": {"catch_up": False}})
    crm = ctx.extensions["crm"]
    rows = [{"lead_uid": "u1", "first_name": "Synth", "last_name": "One", "phone_number": "3125550101",
             "created_at": "not-a-date"},
            {"lead_uid": "u2", "first_name": "Synth", "last_name": "Two", "phone_number": "3125550102",
             "created_at": None},
            {"lead_uid": "u3", "first_name": "Synth", "last_name": "Three", "phone_number": "3125550103",
             "created_at": "2026-11-30T15:00:00Z"}]
    res = crm.import_rows(Actor(name="t", role="admin", kind="cli"), rows, industry="solar")
    assert res["imported"] == 3
