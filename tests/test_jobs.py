from datetime import datetime

import pytest

from vicikit.jobs import JobRunner, parse_interval
from vicikit.jobs.runner import in_window


def runner(api, tmp_path, jobs, dry=False):
    return JobRunner(api, jobs, state_dir=str(tmp_path), dry_run=dry)


def test_parse_interval():
    assert parse_interval("30s") == 30 and parse_interval("5m") == 300 and parse_interval("2h") == 7200
    assert parse_interval(45) == 45


def test_windows():
    sat_noon = datetime(2026, 11, 28, 12, 0)
    assert in_window(sat_noon, "08:00-21:00", "mon-sat")
    assert not in_window(sat_noon, "08:00-21:00", "mon-fri")
    assert not in_window(datetime(2026, 11, 28, 22, 0), "08:00-21:00")
    assert in_window(datetime(2026, 11, 28, 23, 30), "22:00-02:00")   # overnight window


def test_unknown_job_type(api, tmp_path):
    from vicikit.errors import ConfigError
    with pytest.raises(ConfigError):
        runner(api, tmp_path, [{"name": "x", "type": "nope"}])


def test_hopper_watchdog_streak_alert(api, server, tmp_path):
    alerts = []
    r = JobRunner(api, [{"name": "hw", "type": "hopper_watchdog", "params": {"campaign_id": "TESTCAMP", "min_leads": 5}}],
                  state_dir=str(tmp_path), alert_hook=lambda n, res: alerts.append(n))
    res = r.run_once("hw")["hw"]
    assert res.data["count"] == 2 and res.alert and alerts == ["hw"]


def test_dial_level_balancer_raises_level(api, server, tmp_path):
    # 1 READY, 1 INCALL -> idle ratio 0.5 > 0.4 -> +0.25
    j = [{"name": "dl", "type": "dial_level_balancer", "params": {"campaign_id": "TESTCAMP", "min_agents": 2}}]
    res = runner(api, tmp_path, j).run_once()["dl"]
    assert res.data["new"] == 1.25
    assert server.state.db["campaigns"]["TESTCAMP"]["auto_dial_level"] == "1.25"
    # everyone busy -> back off
    server.state.db["agents"]["1000"]["status"] = "INCALL"
    res = runner(api, tmp_path, j).run_once()["dl"]
    assert res.data["new"] == 1.0


def test_dial_level_balancer_dry_run(api, server, tmp_path):
    j = [{"name": "dl", "type": "dial_level_balancer", "params": {"campaign_id": "TESTCAMP"}}]
    res = runner(api, tmp_path, j, dry=True).run_once()["dl"]
    assert res.actions and res.actions[0].startswith("[dry-run]")
    assert server.state.db["campaigns"]["TESTCAMP"]["auto_dial_level"] == "1.0"


def test_list_rotation(api, server, tmp_path):
    j = [{"name": "rot", "type": "list_rotation", "params": {"campaign_id": "TESTCAMP", "lists": ["101", "102"], "min_dialable": 5}}]
    res = runner(api, tmp_path, j).run_once()["rot"]
    assert res.summary == "rotated 101 -> 102"
    lists = server.state.db["lists"]
    assert lists["101"]["active"] == "N" and lists["102"]["active"] == "Y"


def test_pause_monitor_codes(api, server, tmp_path):
    j = [{"name": "pm", "type": "pause_monitor", "params": {"allowed_codes": ["LUNCH"]}}]
    res = runner(api, tmp_path, j).run_once()["pm"]
    assert res.data["flagged"][0]["user"] == "1002" and res.alert


def test_dnc_sync_remembers(api, server, tmp_path):
    csv = tmp_path / "dnc.csv"
    csv.write_text("phone_number\n727-555-0001\n7275550002\n")
    j = [{"name": "dnc", "type": "dnc_sync", "params": {"csv_path": str(csv)}}]
    assert runner(api, tmp_path, j).run_once()["dnc"].data["added"] == 2
    assert runner(api, tmp_path, j).run_once()["dnc"].data["added"] == 0   # state remembered
    assert {"7275550001", "7275550002"} <= server.state.db["dnc"]["SYSTEM_INTERNAL"]


def test_lead_drop_folder(api, server, tmp_path):
    inc = tmp_path / "incoming"
    inc.mkdir()
    (inc / "a.csv").write_text("phone,first\n3125552222,Al\n7275551001,Dup\n")
    j = [{"name": "drop", "type": "lead_drop_folder",
          "params": {"pattern": str(inc / "*.csv"), "list_id": "101", "archive_dir": str(tmp_path / "done")}}]
    res = runner(api, tmp_path, j).run_once()["drop"]
    assert res.data["added"] == 1 and res.data["skipped"] == 1
    assert (tmp_path / "done" / "a.csv").exists() and not (inc / "a.csv").exists()


def test_failing_job_does_not_crash_loop(api, server, tmp_path):
    j = [{"name": "bad", "type": "hopper_watchdog", "every": "1s", "params": {"campaign_id": "NOPE"}},
         {"name": "good", "type": "hopper_watchdog", "every": "1s", "params": {"campaign_id": "TESTCAMP", "min_leads": 1}}]
    r = runner(api, tmp_path, j)
    r.run_forever(tick=0, max_loops=1)
    hist = (tmp_path / "history.jsonl").read_text().splitlines()
    assert len(hist) == 2 and '"ok": false' in hist[0] and '"ok": true' in hist[1]


def test_recording_export(api, server, tmp_path):
    j = [{"name": "rec", "type": "recording_export",
          "params": {"dest_dir": str(tmp_path / "rec"), "agent_users": ["1001"], "date": "2026-11-28"}}]
    res = runner(api, tmp_path, j).run_once()["rec"]
    assert res.data["new"] == 1
    f = tmp_path / "rec" / "2026-11-28" / "20261128_100000_7275551002_1001-all.wav"
    assert f.exists() and f.read_bytes().startswith(b"RIFF")
    assert "534820" in (tmp_path / "rec" / "manifest.csv").read_text()
    assert runner(api, tmp_path, j).run_once()["rec"].data["new"] == 0   # not downloaded twice
