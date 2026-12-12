"""`vici crm ...` end to end through the real CLI + a client YAML with `modules: {crm: ...}`; also the preset integration."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from vicikit.cli import cli

pytestmark = pytest.mark.crm

FIX = str(Path(__file__).parent / "crm_fixtures")


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setenv("T_USER", "6666")
    monkeypatch.setenv("T_PASS", "1234")
    cfg = tmp_path / "client.yaml"
    cfg.write_text(f"""client: t
server: {{base_url: "http://127.0.0.1:9"}}
backend: api
credentials: {{user_env: T_USER, pass_env: T_PASS}}
defaults: {{campaign_id: ISOLT, state_dir: "{tmp_path.as_posix()}/state"}}
modules:
  crm: {{presets_dir: ["{Path(FIX).as_posix()}"], catch_up: false}}
""")

    def go(*args, ok=True):
        r = CliRunner().invoke(cli, ["-c", str(cfg), *args], catch_exceptions=False)
        if ok:
            assert r.exit_code == 0, r.output
        return r
    return go


def test_cli_flow(run):
    assert "crm" in run("modules", "list").output
    assert json.loads(run("crm", "status").output)["ok"] is True
    assert "solar_demo" in run("crm", "industries").output
    out = json.loads(run("crm", "seed", "solar_demo", "-n", "30").output)
    assert out["imported"] == 30
    ls = run("crm", "leads", "--industry", "solar_demo", "-n", "3").output
    assert "30 leads" in ls
    lid = int(ls.splitlines()[1].split()[0])
    assert "INSTAL" in run("crm", "dispositions", "--industry", "solar_demo").output
    assert "status=won" in run("crm", "disposition", str(lid), "INSTAL", "--value", "15000").output
    assert "Contract signed" in run("crm", "timeline", str(lid)).output
    lid2 = int(run("crm", "leads", "--status", "open", "-n", "1").output.splitlines()[1].split()[0])
    run("crm", "callback", "add", str(lid2), "+3h", "--owner", "a1")
    assert f"lead {lid2}" in run("crm", "callback", "list", "--owner", "a1").output
    assert "New lead" in run("crm", "board", "solar_demo").output
    pre = json.loads(run("crm", "precheck", str(lid2)).output)
    assert pre["allowed"] is True and pre["no_gate"] is True
    # dial without --yes only previews
    run("crm", "dial", str(lid2))
    assert json.loads(run("crm", "stats").output)["won"] == 1
    sp = json.loads(run("crm", "screenpop", "--lead", str(lid2)).output)
    assert sp["matched"] and sp["lead"]["id"] == lid2
    bad = run("crm", "disposition", "99999", "NA", ok=False)
    assert bad.exit_code == 1 and "no lead 99999" in bad.output and "Traceback" not in bad.output


def test_industries_module_presets_are_consumed(tmp_path):
    """If the `industries` package is importable (module-industries branch), its presets drive CRM pipelines."""
    pytest.importorskip("vicikit.industries.registry")
    from vicikit.core.actor import Actor
    from vicikit.platform import PlatformContext
    ctx = PlatformContext(state_dir=tmp_path, modules={"crm": {"catch_up": False}})
    crm = ctx.extensions["crm"]
    names = {i["name"] for i in crm.industries()}
    assert "medicare_aca" in names
    pl = crm.pipeline("medicare_aca")
    assert pl["stages"][pl["won_index"]] == "Enrolled"
    r = crm.seed_synthetic(Actor(name="t", role="admin", kind="cli"), "medicare_aca", 25)
    assert r["generator"] == "industries" and r["imported"] == 25
    l = crm.list_leads(industry="medicare_aca", limit=1)["leads"][0]
    assert l["fields"].get("product_line") in ("medicare", "aca")        # industry-specific generator fields kept
    assert {d["code"] for d in crm.dispositions("medicare_aca")} >= {"ENRL", "SOA", "DNCMED"}
