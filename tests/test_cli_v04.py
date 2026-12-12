"""v0.4 CLI: users/teams via the core, analytics synth/query/export, train/backtest, balancer recommend."""
from __future__ import annotations

import json
import re

import pytest
from click.testing import CliRunner

from vicikit.cli import cli
from vicikit.dashboard.demo import seed_analytics_demo, seed_demo


def write_cfg(tmp_path, url):
    p = tmp_path / "client.yaml"
    p.write_text(f"""client: t
server: {{base_url: "{url}"}}
backend: api
credentials: {{user_env: T_USER, pass_env: T_PASS}}
defaults: {{campaign_id: SIMSALES, state_dir: "{tmp_path.as_posix()}/state"}}
analytics:
  source: synthetic
  balancer: {{min_dialable: 5}}
""")
    return str(p)


@pytest.fixture
def run(server, tmp_path, monkeypatch):
    monkeypatch.setenv("T_USER", "6666")
    monkeypatch.setenv("T_PASS", "1234")
    seed_demo(server.state.db)
    seed_analytics_demo(server.state.db)
    cfg = write_cfg(tmp_path, server.url)

    def go(*args, input=None, ok=True):
        r = CliRunner().invoke(cli, ["-c", cfg, *args], input=input, catch_exceptions=False)
        if ok:
            assert r.exit_code == 0, r.output
        return r
    return go


def test_users_add_list_reset_delete(run, server, tmp_path):
    r = run("users", "add", "cli01", "--name", "Cli One", "--group", "TEAM_A", "--yes")
    pw = re.search(r"cli01\s*[:=]?\s*(\S{10,})", r.output.split("emporary")[-1]).group(1)
    assert server.state.db["users"]["cli01"]["pass"] == pw
    assert pw not in (tmp_path / "state" / "audit.jsonl").read_text()
    r = run("--json", "users", "list", "--group", "TEAM_A")
    assert "cli01" in {u["user"] for u in json.loads(r.output)}
    r = run("users", "delete", "cli01", ok=False)                      # no phrase, declined prompt
    assert r.exit_code != 0 and "cli01" in server.state.db["users"]
    run("users", "delete", "cli01", "--confirm", "DELETE 1")
    assert "cli01" not in server.state.db["users"]
    rows = [json.loads(x) for x in (tmp_path / "state" / "audit.jsonl").read_text().splitlines()]
    assert any(x.get("actor_kind") == "cli" and x.get("target") == "cli01" for x in rows)


def test_users_prompt_decline_changes_nothing(run, server):
    r = run("users", "edit", "sim01", "--name", "Changed", input="n\n", ok=False)
    assert server.state.db["users"]["sim01"]["full_name"] != "Changed"


def test_bulk_add_and_guardrail_refusal(run, server, tmp_path):
    p = tmp_path / "u.csv"
    p.write_text("user,full_name,user_level,user_group\nbk1,B1,1,TEAM_B\nbk2,B2,1,TEAM_B\n")
    run("users", "bulk-add", str(p), "--yes")
    assert {"bk1", "bk2"} <= set(server.state.db["users"])
    r = run("users", "edit", "6666", "--active", "N", "--yes", ok=False)
    assert r.exit_code != 0 and ("protected" in r.output or "admin" in r.output)


def test_analytics_synth_query_export(run, tmp_path):
    r = run("--json", "analytics", "synth", "--days", "40", "--raw-days", "2")
    assert json.loads(r.output)["hourly_rows"] > 0
    r = run("--json", "analytics", "lists", "--days", "14")
    rows = json.loads(r.output)
    assert {"5001", "6001"} <= {x["list_id"] for x in rows}
    out = tmp_path / "lists.csv"
    run("analytics", "lists", "--days", "14", "--out", str(out))
    assert out.read_text().startswith("campaign_id,list_id")
    pq = tmp_path / "heat.parquet"
    run("analytics", "heatmap", "--days", "28", "--out", str(pq))
    import pyarrow.parquet as papq
    assert papq.read_table(pq).num_rows > 0
    r = run("--json", "analytics", "slice", "dow", "--days", "28")
    assert len(json.loads(r.output)) >= 5
    run("analytics", "archive")
    assert list((tmp_path / "state").rglob("*.parquet"))


def test_train_backtest_recommend(run):
    run("analytics", "synth", "--days", "90", "--raw-days", "1")
    r = run("--json", "analytics", "train", "--lookback-days", "90", "--backtest-weeks", "2", "--promote", "always")
    d = json.loads(r.output)
    assert d["promoted"] and "sale" in d["backtest"]
    r = run("--json", "analytics", "models")
    assert [m["version"] for m in json.loads(r.output) if m["active"]] == [d["version"]]
    r = run("balancer", "recommend", "--campaign", "SIMSALES", "--at", "2026-12-01 19:00")
    assert "SIMSALES" in r.output and "rank 1/" in r.output
