"""v0.4 Balancer v2: model training/explanations, backtest vs naive, registry, recommendations and guardrails."""
from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from vicikit.analytics.balancer import Balancer
from vicikit.analytics.model import BalancerModel, ModelRegistry, NaiveModel, Params, backtest, load_rows, score, train
from vicikit.analytics.store import AnalyticsStore
from vicikit.analytics.synthetic import Generator, default_scenario
from vicikit.models import Campaign, ListInfo

pytestmark = pytest.mark.model
AS_OF = datetime(2026, 11, 29)


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    s = AnalyticsStore(str(tmp_path_factory.mktemp("m") / "a.sqlite"))
    l, a = Generator(seed=3).hourly(AS_OF - timedelta(days=150), AS_OF)
    s.ingest_hourly(l, a, source="synthetic")
    return s


@pytest.fixture(scope="module")
def model(store):
    return train(store, AS_OF, lookback_days=150)


def test_model_learns_hour_patterns_and_explains_exactly(model):
    day_am = model.predict("contact", "SIMSALES", "5001", 11, 1)
    day_pm = model.predict("contact", "SIMSALES", "5001", 19, 1)
    eve_am = model.predict("contact", "SIMSALES", "5002", 10, 1)
    eve_pm = model.predict("contact", "SIMSALES", "5002", 19, 1)
    assert day_am > day_pm and eve_pm > eve_am
    ex = model.explain("sale", "SIMSALES", "5002", 18, 0, 3)
    recon = ex["list_rate"] * ex["hour_lift"] * ex["dow_lift"] * ex["dom_lift"]
    assert recon == pytest.approx(ex["rate"], rel=1e-6)
    assert ex["lcb"] < ex["rate"] and ex["evidence_dials"] > 0 and ex["level"] == "list x hour x weekday"


def test_model_falls_back_for_unknown_cells(model):
    unseen_hour = model.explain("contact", "SIMSALES", "5001", 3, 6)
    assert unseen_hour["level"] in ("list", "list x hour") and unseen_hour["rate"] > 0
    new_list = model.explain("contact", "SIMSALES", "NEWLIST", 12, 2)
    assert new_list["level"] == "campaign"


def test_dom_lift_captures_paydays(model):
    payday = model.targets["contact"].dom_lift.get("SIMRETN|6001|0")      # 1st-3rd bucket
    mid = model.targets["contact"].dom_lift.get("SIMRETN|6001|4")         # 18th-24th
    assert payday and mid and payday > mid


def test_backtest_beats_naive_baseline(store, model):
    bt = backtest(store, AS_OF, weeks=4, lookback_days=120, params=model.params)
    assert len(bt["weeks"]) == 4
    for t in ("contact", "sale"):
        s = bt["summary"][t]
        assert s["beats_naive"], s
        assert s["model"]["mae_rate_pp"] < s["naive"]["mae_rate_pp"]
        assert s["model"]["top_pick_uplift_pct"] > s["naive"]["top_pick_uplift_pct"]


def test_tuning_and_serialization_roundtrip(model):
    assert model.meta["tuning"] and model.params.half_life_days in (14, 28, 56)
    m2 = BalancerModel.from_dict(json.loads(json.dumps(model.to_dict())))
    for args in [("sale", "SIMSALES", "5004", 15, 2, 1), ("contact", "SIMRETN", "6002", 18, 4, 20)]:
        assert m2.predict(*args) == pytest.approx(model.predict(*args))


def test_registry_versions_promotion_and_pruning(tmp_path, store, model):
    reg = ModelRegistry(str(tmp_path / "models"), keep=3)
    good = {"summary": {"appt": {"beats_naive": True}}}
    bad = {"summary": {"appt": {"beats_naive": False}}}
    e1 = reg.save(model, good)
    assert e1["promoted"] and reg.index()["active"] == e1["version"]
    e2 = reg.save(model, bad)
    assert not e2["promoted"] and reg.index()["active"] == e1["version"]     # worse model is not promoted
    for _ in range(4):
        reg.save(model, bad)
    idx = reg.index()
    assert len(idx["versions"]) == 3 and idx["active"] == e1["version"]       # active never pruned
    assert reg.load().meta["version"] == e1["version"]
    reg.promote(idx["versions"][-1]["version"])
    assert reg.index()["active"] == idx["versions"][-1]["version"]


def _lists(dialable=500, active=("5001", "5002")):
    sc = default_scenario()
    return [ListInfo(list_id=li.list_id, list_name=li.name, campaign_id=li.campaign_id,
                     active="Y" if li.list_id in active else "N", dialable_count=dialable)
            for li in sc.lists if li.campaign_id == "SIMSALES"]


CAMP = Campaign(campaign_id="SIMSALES", campaign_name="s", active="Y", dial_method="RATIO", dial_level=2.5)


def test_recommendation_picks_evening_list_in_evening(model):
    b = Balancer(model, {"min_active_lists": 1})
    eve = b.recommend(CAMP, _lists(), datetime(2026, 12, 1, 19), drop_pct=1.0)
    morning = b.recommend(CAMP, _lists(), datetime(2026, 12, 1, 10), drop_pct=1.0)
    rank_e = [l.list_id for l in eve.lists]
    rank_m = [l.list_id for l in morning.lists]
    assert rank_e.index("5002") < rank_e.index("5001") and rank_m.index("5001") < rank_m.index("5002")
    assert rank_e[-1] == "5003"                                              # aged list last in the evening
    assert all(l.reason for l in eve.lists) and "x" in eve.lists[0].reason
    assert sum(l.weight for l in eve.lists) == pytest.approx(1.0, abs=0.01)
    ch = eve.to_changes()
    assert all(c.kind in ("list", "campaign") for c in ch) and eve.explanations()[0].startswith("SIMSALES")


def test_min_dialable_and_keep_one(model):
    b = Balancer(model, {"min_dialable": 1000})
    r = b.recommend(CAMP, _lists(dialable=10), datetime(2026, 12, 1, 12), drop_pct=1.0)
    assert sum(l.recommend_active for l in r.lists) == 1 and r.notes
    r2 = Balancer(model, {"min_dialable": 100, "min_active_lists": 2}).recommend(
        CAMP, _lists(dialable=500), datetime(2026, 12, 1, 12), drop_pct=1.0)
    assert sum(l.recommend_active for l in r2.lists) >= 2


def test_protected_list_untouched(model):
    b = Balancer(model, {"min_active_lists": 1}, {"protected_lists": ["5003"]})
    r = b.recommend(CAMP, _lists(active=("5003",)), datetime(2026, 12, 1, 19), drop_pct=1.0)
    l3 = next(l for l in r.lists if l.list_id == "5003")
    assert l3.recommend_active and l3.action == "unchanged (protected)"
    assert not any(c.target == "5003" for c in r.to_changes())


@pytest.mark.parametrize("drop,expect", [(3.4, "down"), (2.7, "no_up"), (None, "no_up")])
def test_dial_level_respects_drop_ceiling(model, drop, expect):
    camp = Campaign(campaign_id="SIMSALES", campaign_name="s", active="Y", dial_method="RATIO", dial_level=1.0)
    b = Balancer(model, {"dial_level": {"min": 1.0, "max": 4.0}}, {"max_drop_pct": 3.0, "max_dial_level": 3.0})
    hi = Campaign(**{**camp.__dict__, "dial_level": 2.5})
    r = b.recommend(hi if expect == "down" else camp, _lists(), datetime(2026, 12, 1, 14), drop_pct=drop)
    if expect == "down":
        assert r.dial_level_new < 2.5 and "ceiling" in r.dial_reason
    else:
        assert r.dial_level_new <= 1.0


def test_dial_level_clamped_by_guardrail_max(model):
    camp = Campaign(campaign_id="SIMSALES", campaign_name="s", active="Y", dial_method="RATIO", dial_level=3.0)
    b = Balancer(model, {"dial_level": {"max_change": 2.0, "max": 5.0}}, {"max_dial_level": 3.0, "max_drop_pct": 3.0})
    r = b.recommend(camp, _lists(active=("5003",)), datetime(2026, 12, 1, 7), drop_pct=0.5)
    assert r.dial_level_new <= 3.0


def test_manual_campaign_has_no_dial_level(model):
    camp = Campaign(campaign_id="SIMSALES", campaign_name="s", active="Y", dial_method="MANUAL", dial_level=0.0)
    r = Balancer(model).recommend(camp, _lists(), datetime(2026, 12, 1, 14), drop_pct=0.5)
    assert r.dial_level_new is None and "MANUAL" in r.dial_reason


def test_naive_and_score_shapes(store):
    rows = load_rows(store, "2026-11-01", "2026-11-29")
    n = NaiveModel("contact").fit(rows, AS_OF)
    s = score(n, rows, "contact")
    assert s["decisions"] > 0 and 0 <= s["top_pick_hit_rate"] <= 1


def test_backtest_records_predicted_vs_actual_per_list(tmp_path, store, model):
    bt = backtest(store, AS_OF, weeks=2, lookback_days=120, params=model.params)
    cells = bt["weeks"][0]["sale"]["by_list"]
    assert "SIMSALES|5001" in cells
    assert sum(c["dials"] for c in cells.values()) == bt["weeks"][0]["sale"]["model"]["dials"]
    assert all(c["predicted"] > 0 and c["actual"] >= 0 for c in cells.values())
    reg = ModelRegistry(str(tmp_path / "m"))
    entry = reg.save(model, bt, promote="always")
    assert reg.backtest_for(entry["version"])["weeks"][0]["sale"]["by_list"].keys() == cells.keys()
    assert reg.backtest_for("v-none") is None


def test_recommendation_carries_factors_that_multiply_to_the_estimate(model):
    camp = Campaign(campaign_id="SIMSALES", campaign_name="s", active="Y", dial_method="RATIO", dial_level=2.0)
    lists = [ListInfo(list_id=i, list_name=i, campaign_id="SIMSALES", active="Y") for i in ("5001", "NEWLIST")]
    rec = Balancer(model).recommend(camp, lists, datetime(2026, 11, 30, 11))
    by_id = {l.list_id: l for l in rec.lists}
    f = by_id["5001"].factors
    assert f["list_avg"] * f["hour"] * f["weekday"] * f["day_of_month"] == pytest.approx(f["estimate"], rel=0.05)
    assert f["low"] < f["estimate"] < f["high"]
    assert by_id["NEWLIST"].factors == {}
