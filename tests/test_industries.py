"""Industry presets: schema validity, uniqueness, and the synthetic lead generator (all data is fake)."""
import re
from datetime import datetime, timezone

import pytest

from vicikit.industries import registry
from vicikit.industries.leadgen import LeadGenerator, EMAIL_DOMAINS
from vicikit.industries.schema import validate, MAX_DROP

pytestmark = pytest.mark.industries
NOW = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)
PRESETS = registry.presets()
NAMES = sorted(PRESETS)


def test_all_presets_valid_and_unique():
    assert registry.problems(PRESETS) == []
    assert len(PRESETS) >= 13
    slots = [p["lab"]["slot"] for p in PRESETS.values()]
    cids = [p["lab"]["campaign_id"] for p in PRESETS.values()]
    assert len(set(slots)) == len(slots) and len(set(cids)) == len(cids)


def test_required_industries_present():
    need = {"medicare_aca", "final_expense", "auto_home_insurance", "solar", "home_services", "debt_settlement",
            "mortgage_refi", "collections", "healthcare_scheduling", "education_enrollment", "travel",
            "utilities_telecom", "saas_support", "nonprofit_fundraising"}
    assert need <= set(PRESETS)


@pytest.mark.parametrize("name", NAMES)
def test_preset_guardrails(name):
    p = PRESETS[name]
    assert validate(p) == []
    assert float(p["campaign"].get("max_drop_pct", 3.0)) <= MAX_DROP
    assert int(p["campaign"]["dial_timeout"]) >= 15
    h = p["compliance"]["calling_hours"]
    assert "08:00" <= h["start"] < h["end"] <= "21:00"
    for st in ("SALE", "DNC", "NI"):
        assert st not in p["campaign"]["dial_statuses"]
    assert sum(t["share"] for t in p["lists"]) == pytest.approx(1.0, abs=0.01)
    assert p["sources"] and p["compliance"]["notes"]
    # every preset documents the lead-handling method, not just the dial settings
    for k in ("speed_to_lead_sec", "max_attempts", "max_attempts_per_day", "retry_minutes", "schedule", "callbacks"):
        assert k in p["cadence"], k


@pytest.mark.parametrize("name", NAMES)
def test_profile_and_summary(name):
    p = PRESETS[name]
    s = registry.summary(p)
    assert s["campaign_id"] == p["lab"]["campaign_id"] and set(s["lists"]) == {t["tier"] for t in p["lists"]}
    prof = registry.campaign_profile(p)
    assert prof["objective"] == p["funnel"]["objective"]
    assert prof["guardrails"]["max_drop_pct"] <= MAX_DROP


@pytest.mark.parametrize("name", NAMES)
def test_generator_synthetic_and_deterministic(name):
    p = PRESETS[name]
    g1 = LeadGenerator(p, seed=7, now=NOW)
    g2 = LeadGenerator(p, seed=7, now=NOW)
    rows = list(g1.rows(300))
    assert rows == list(g2.rows(300))
    assert len({r["phone_number"] for r in rows}) == 300
    lids = set(registry.list_ids(p).values())
    tiers = set()
    for r in rows:
        tiers.add(r["tier"])
        assert r["synthetic"] == 1 and r["industry"] == name
        assert r["lead_uid"].startswith("SYN-")
        assert r["email"].split("@")[1] in EMAIL_DOMAINS
        assert re.fullmatch(r"\d{10}", r["phone_number"])
        assert r["phone_number"][3:6] == "555" or r["phone_number"][3] in "01"   # fictional / unassignable
        assert r["list_id"] in lids
        assert r["consent_type"] == "none" or r["consent_ts"]
        for c in g1.extra_columns:
            assert c in r and r[c] is not None
    assert len(tiers) >= min(2, len(p["lists"]))


def test_industry_specific_fields_sane():
    def rows(n, k=400):
        return list(LeadGenerator(PRESETS[n], seed=3, now=NOW).rows(k))
    for r in rows("debt_settlement"):
        assert r["unsecured_debt_usd"] >= 5000 and r["creditors"] >= 1
    for r in rows("mortgage_refi"):
        assert 0 < r["ltv_pct"] <= 100 and r["credit_score"] >= 500
    for r in rows("collections"):
        assert r["balance_usd"] > 0 and r["days_past_due"] >= 30
    for r in rows("healthcare_scheduling"):
        assert r["appt_type"] and r["insurance"]
    for r in rows("saas_support"):
        assert r["plan"] and r["severity"] in ("P1", "P2", "P3", "P4")
    for r in rows("nonprofit_fundraising"):
        assert r["lapsed_months"] >= 0 and r["last_gift_usd"] > 0


# --------------------------------------------------------------------------- module, docs, bulk output
def test_module_manifest_and_tools():
    from vicikit.modules.industries import MODULE, tools, health
    MODULE.validate()
    specs = {t.name: t for t in tools(None)}
    assert set(specs) == {"list", "get", "sample_leads", "profile", "load_plan", "slots"} and not any(t.write for t in specs.values())
    assert len(specs["list"].fn(None)) == len(PRESETS)
    assert specs["get"].fn(None, "solar")["lab"]["campaign_id"] == "ISOLAR"
    leads = specs["sample_leads"].fn(None, "collections", n=5000)          # capped
    assert len(leads) == 200 and all(r["synthetic"] == 1 for r in leads)
    assert specs["profile"].fn(None, "mortgage_refi")["objective"] == "sale"
    assert health(None)["ok"]


def test_lookup_by_prefix_and_error():
    assert registry.get("medicare")["name"] == "medicare_aca"
    with pytest.raises(registry.PresetError):
        registry.get("nonexistent")


def test_docs_table_is_current():
    from pathlib import Path
    from vicikit.industries import docs
    md = docs.render()
    for n, p in PRESETS.items():
        assert f"`{n}`" in md and p["title"] in md
    f = Path(__file__).resolve().parents[1] / "docs" / "industries" / "INDUSTRY_PRESETS.md"
    assert f.read_text().strip() == md.strip(), "regenerate with: vici industries docs"


def test_generate_csv_and_parquet(tmp_path):
    from vicikit.industries.leadgen import generate
    import csv
    s = generate(PRESETS["healthcare_scheduling"], 1200, str(tmp_path / "h.csv"), seed=5, now=NOW)
    rows = list(csv.DictReader(open(tmp_path / "h.csv")))
    assert s["rows"] == len(rows) == 1200 and set(s["tiers"]) == {t["tier"] for t in PRESETS["healthcare_scheduling"]["lists"]}
    assert all(r["synthetic"] == "1" for r in rows)
    s2 = generate(PRESETS["utilities_telecom"], 600, str(tmp_path / "u.parquet"), seed=5, now=NOW)
    import pyarrow.parquet as pq
    assert pq.read_table(tmp_path / "u.parquet").num_rows == 600 and s2["format"] == "parquet"


def test_tier_mix_follows_shares():
    for n in ("solar", "debt_settlement", "nonprofit_fundraising"):
        p = PRESETS[n]
        rows = list(LeadGenerator(p, seed=11, now=NOW).rows(4000))
        for t in p["lists"]:
            got = sum(1 for r in rows if r["tier"] == t["tier"]) / len(rows)
            assert abs(got - t["share"]) < 0.04, (n, t["tier"], got)


def test_state_and_hours_consistency():
    for r in LeadGenerator(PRESETS["collections"], seed=2, now=NOW).rows(200):
        assert len(r["state"]) == 2 and r["timezone"].startswith(("America/", "Pacific/", "US/"))
        assert -11 <= r["gmt_offset_now"] <= -4


def test_regulated_presets_encode_their_rules():
    c = PRESETS["collections"]
    assert c["compliance"]["ruleset"] == "fdcpa_regf"
    assert c["cadence"]["max_attempts"] <= 7 and c["cadence"]["max_attempts_per_day"] == 1       # Reg F 7-in-7
    assert PRESETS["debt_settlement"]["compliance"]["ruleset"] == "tsr_debt_relief"
    assert PRESETS["healthcare_scheduling"]["compliance"]["ruleset"] == "hipaa_patient"
    assert PRESETS["nonprofit_fundraising"]["compliance"]["ruleset"] == "charitable"
    assert PRESETS["medicare_aca"]["compliance"]["ruleset"] == "cms_medicare"
    assert PRESETS["healthcare_scheduling"]["cadence"]["max_attempts_per_day"] == 1             # TCPA healthcare 1/day
    for n in ("collections", "healthcare_scheduling", "debt_settlement"):
        assert any(i.get("critical") for i in PRESETS[n]["qa_scorecard"])


def test_cli_roundtrip(tmp_path):
    from click.testing import CliRunner
    from vicikit.modules.industries import cli
    g, r = cli(), CliRunner()
    out = r.invoke(g, ["list"])
    assert out.exit_code == 0 and "debt_settlement" in out.output
    assert r.invoke(g, ["show", "travel"]).exit_code == 0
    f = tmp_path / "x.csv"
    out = r.invoke(g, ["generate", "saas_support", "-n", "50", "-o", str(f)])
    assert out.exit_code == 0 and f.exists()


def test_enabled_through_platform(tmp_path):
    from vicikit.platform import PlatformContext
    ctx = PlatformContext(state_dir=tmp_path, modules={"industries": {}})
    names = [m.name for m in ctx.registry]
    assert names == ["industries"] and not ctx.registry.errors
    assert ctx.registry.health(ctx)["industries"]["ok"]
