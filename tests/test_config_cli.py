import json

import pytest
from click.testing import CliRunner

from vicikit.cli import cli
from vicikit.config import load_config, make_backend
from vicikit.errors import ConfigError


def write_cfg(tmp_path, url, backend="api", extra=""):
    p = tmp_path / "client.yaml"
    p.write_text(f"""client: t
server: {{base_url: "{url}"}}
backend: {backend}
credentials: {{user_env: T_USER, pass_env: T_PASS}}
defaults: {{campaign_id: TESTCAMP, list_id: "101", state_dir: "{tmp_path.as_posix()}/state"}}
{extra}
""")
    return str(p)


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("T_USER", "6666")
    monkeypatch.setenv("T_PASS", "1234")


def test_literal_password_rejected(tmp_path):
    p = tmp_path / "bad.yaml"
    p.write_text("server: {base_url: http://x}\ncredentials: {password: hunter2}\n")
    with pytest.raises(ConfigError, match="literal secret"):
        load_config(p)


def test_missing_env_vars(tmp_path, monkeypatch):
    monkeypatch.delenv("T_USER", raising=False)
    cfg = load_config(write_cfg(tmp_path, "http://x"))
    with pytest.raises(ConfigError, match="T_USER"):
        make_backend(cfg)


def test_bad_backend_name(tmp_path):
    with pytest.raises(ConfigError):
        load_config(write_cfg(tmp_path, "http://x", backend="soap"))


def test_auto_falls_back_to_selenium_when_api_disabled(tmp_path, env, monkeypatch):
    """backend: auto -> API refused -> Selenium chosen (constructor patched, no browser)."""
    from vicikit.mock.server import MockServer
    import vicikit.web as web
    made = {}

    class FakeSel:
        name = "selenium"

        def __init__(self, *a, **kw):
            made["args"] = a

        def close(self):
            pass

    monkeypatch.setattr(web, "SeleniumBackend", FakeSel)
    with MockServer(api_enabled=False) as srv:
        b = make_backend(load_config(write_cfg(tmp_path, srv.url, backend="auto")))
        assert b.name == "selenium" and made["args"][0] == srv.url
    with MockServer() as srv:
        assert make_backend(load_config(write_cfg(tmp_path, srv.url, backend="auto"))).name == "api"


def run(args, cfg):
    r = CliRunner().invoke(cli, ["-c", cfg, "--json"] + args)
    return r


def test_cli_end_to_end(server, tmp_path, env):
    cfg = write_cfg(tmp_path, server.url)
    r = run(["info"], cfg)
    assert r.exit_code == 0, r.output
    assert json.loads(r.output)["backend"] == "api"

    r = run(["leads", "add", "3125550101", "--first", "Cli", "-f", "city=Tampa"], cfg)
    assert r.exit_code == 0, r.output
    lead_id = json.loads(r.output)["id"]
    assert server.state.db["leads"][lead_id]["city"] == "Tampa"
    assert server.state.db["leads"][lead_id]["list_id"] == "101"     # from defaults

    assert run(["leads", "update", lead_id, "status=SALE"], cfg).exit_code == 0
    assert json.loads(run(["leads", "get", lead_id], cfg).output)["status"] == "SALE"
    assert run(["campaign", "set-dial-level", "TESTCAMP", "2.25"], cfg).exit_code == 0
    assert server.state.db["campaigns"]["TESTCAMP"]["auto_dial_level"] == "2.25"
    assert json.loads(run(["campaign", "hopper", "TESTCAMP", "--count"], cfg).output)["count"] == 2
    assert run(["agents", "pause", "1000", "--code", "BREAK"], cfg).exit_code == 0
    assert server.state.db["agents"]["1000"]["pause_code"] == "BREAK"
    assert run(["dnc", "add", "7275550001", "7275550002"], cfg).exit_code == 0
    assert run(["lists", "deactivate", "101"], cfg).exit_code == 0
    assert server.state.db["lists"]["101"]["active"] == "N"


def test_cli_errors_are_clean(server, tmp_path, env):
    cfg = write_cfg(tmp_path, server.url)
    r = run(["campaign", "set", "TESTCAMP", "dial_method=BOGUS"], cfg)
    assert r.exit_code == 1 and "DIAL METHOD IS NOT VALID" in r.output and "Traceback" not in r.output
    r = run(["leads", "get", "424242"], cfg)
    assert r.exit_code == 1 and "not found" in r.output


def test_cli_upload_csv(server, tmp_path, env):
    cfg = write_cfg(tmp_path, server.url)
    csv = tmp_path / "leads.csv"
    csv.write_text("Phone,First Name,Last Name,Zip,Favorite\n(312) 555-0199,Amy,Ng,33601,x\n1-727-555-1001,Dup,Lead,33602,y\nbad,No,Phone,,\n")
    r = run(["leads", "upload", str(csv), "--dry-run"], cfg)
    d = json.loads(r.output)
    assert d["valid_rows"] == 2 and d["sample"][0]["phone_number"] == "3125550199" and d["sample"][0]["postal_code"] == "33601"
    r = run(["leads", "upload", str(csv), "--dup", "DUPLIST"], cfg)
    d = json.loads(r.output)
    assert (d["added"], d["skipped"]) == (1, 1)


def test_cli_jobs(server, tmp_path, env):
    extra = """jobs:
  - {name: hop, type: hopper_watchdog, every: 1m, params: {campaign_id: TESTCAMP, min_leads: 5, action: reset}}"""
    cfg = write_cfg(tmp_path, server.url, extra=extra)
    r = run(["jobs", "run", "hop", "--dry-run"], cfg)
    assert r.exit_code == 0, r.output
    assert "[dry-run] reset hopper" in r.output
    assert len(server.state.db["hopper"]["TESTCAMP"]) == 2            # untouched
    r = run(["jobs", "run", "hop"], cfg)
    assert server.state.db["hopper"]["TESTCAMP"] == []
    assert (tmp_path / "state" / "history.jsonl").exists()
