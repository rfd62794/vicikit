"""Pacing (3% drop ceiling with buffer, ~10 s agent wait target, projection) and the conversion funnel
(appointments default, sales, transfer -> closer sale)."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from vicikit.analytics.balancer import Balancer
from vicikit.analytics.model import train
from vicikit.analytics.pacing import decide
from vicikit.analytics.store import AnalyticsStore
from vicikit.analytics.synthetic import Generator
from vicikit.models import Campaign, ListInfo

pytestmark = pytest.mark.model
G = {"max_drop_pct": 3.0, "max_dial_level": 4.0}


def test_hard_ceiling_steps_down_hard():
    d = decide(2.5, "RATIO", {}, G, drop_30d=3.1, wait_per_call=40)
    assert d.new == 2.0 and "ceiling" in d.reason          # long waits don't matter above the ceiling


def test_buffer_zone_steps_down():
    d = decide(2.5, "RATIO", {}, G, drop_30d=2.6, wait_per_call=40)
    assert d.new == 2.25 and d.soft_target_pct == 2.5


def test_recent_spike_beats_30_day_average():
    d = decide(2.5, "RATIO", {}, G, drop_30d=1.0, drop_recent=3.5, answered_recent=400, wait_per_call=30)
    assert d.new < 2.5 and d.effective_drop_pct == 3.5
    small = decide(2.5, "RATIO", {}, G, drop_30d=1.0, drop_recent=3.5, answered_recent=20, wait_per_call=30)
    assert small.effective_drop_pct == 1.0                 # too few answered calls to trust the spike


def test_wait_target_raises_and_lowers():
    up = decide(2.0, "RATIO", {}, G, drop_30d=1.0, wait_per_call=30)
    down = decide(2.0, "RATIO", {}, G, drop_30d=1.0, wait_per_call=3)
    hold = decide(2.0, "RATIO", {}, G, drop_30d=1.0, wait_per_call=11)
    assert up.new > 2.0 and down.new < 2.0 and hold.new == 2.0
    assert "10s target" in up.reason
    custom = decide(2.0, "RATIO", {"target_wait_sec": 30}, G, drop_30d=1.0, wait_per_call=30)
    assert custom.new == 2.0


def test_projection_caps_increase_below_soft_target():
    d = decide(2.0, "RATIO", {"max_change": 1.0}, G, drop_30d=2.2, wait_per_call=60)
    assert 2.0 <= d.new <= 2.0 * (2.5 / 2.2) ** (1 / 2.5) + 1e-9
    assert 2.2 * (d.new / 2.0) ** 2.5 < 2.5                 # projected drop stays under the soft target


def test_no_drop_data_never_increases():
    assert decide(2.0, "RATIO", {}, G, drop_30d=None, wait_per_call=60).new == 2.0


@pytest.mark.parametrize("cur", [1.2, 1.13, 1.63, 2.4, 3.9])
def test_no_drop_data_never_increases_off_the_step_grid(cur):
    for wait in (None, 10.0, 600.0):
        assert decide(cur, "RATIO", {}, G, drop_30d=None, wait_per_call=wait).new <= cur


def test_no_drop_data_is_not_raised_to_the_minimum_level():
    d = decide(1.0, "RATIO", {}, {**G, "min_dial_level": 2.0}, drop_30d=None, wait_per_call=60)
    assert d.new == 1.0


@pytest.mark.parametrize("cur,drop", [(2.0, 1.9), (1.2, 2.4), (2.4, 2.45)])
def test_rounding_never_lifts_a_level_past_the_projection_cap(cur, drop):
    d = decide(cur, "RATIO", {}, G, drop_30d=drop, wait_per_call=60)
    assert d.new <= cur or drop * (d.new / cur) ** 2.5 < 2.5


@pytest.mark.parametrize("drop", [0.5, 1.5, 2.4, 2.49, 2.5, 2.9, 3.0, 5.0])
@pytest.mark.parametrize("wait", [0.0, 5.0, 10.0, 60.0, 300.0, None])
def test_never_increases_at_or_over_soft_target(drop, wait):
    for cur in (1.0, 1.75, 2.5, 3.5):
        d = decide(cur, "RATIO", {}, G, drop_30d=drop, wait_per_call=wait, answer_ratio=0.5)
        if drop >= 2.5:
            assert d.new <= cur
        assert 1.0 <= d.new <= 4.0


def test_adaptive_methods_get_drop_target_fields():
    d = decide(2.0, "ADAPT_TAPERED", {}, G, drop_30d=1.0,
               adaptive_now={"adaptive_dropped_percentage": "3", "adaptive_maximum_level": "6"})
    assert d.adaptive == {"adaptive_dropped_percentage": "2.5", "adaptive_maximum_level": "4"}
    ok = decide(2.0, "ADAPT_AVERAGE", {}, G, drop_30d=1.0,
                adaptive_now={"adaptive_dropped_percentage": "2", "adaptive_maximum_level": "3"})
    assert ok.adaptive == {}


def test_manual_has_no_level():
    assert decide(0, "MANUAL", {}, G, drop_30d=1.0).new is None


# ---------------------------------------------------------------- funnel
AS_OF = datetime(2026, 11, 29)


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    s = AnalyticsStore(str(tmp_path_factory.mktemp("f") / "a.sqlite"))
    g = Generator(seed=5)
    l, a = g.hourly(AS_OF - timedelta(days=120), AS_OF - timedelta(days=2))
    s.ingest_hourly(l, a)
    c, ag = g.raw(AS_OF - timedelta(days=2), AS_OF)
    s.ingest(c, ag)
    return s


def test_raw_rollup_counts_appts_xfers_and_closer_sales(store):
    raw = store.query("SELECT SUM(status='APPT') a, SUM(status='XFER' AND direction='out') x, "
                      "SUM(status='SALE' AND direction='in') xs FROM raw_calls")[0]
    hourly = store.query("SELECT SUM(appts) a, SUM(xfers) x, SUM(xfer_sales) xs FROM list_hourly "
                         "WHERE day >= ?", [(AS_OF - timedelta(days=2)).strftime("%Y-%m-%d")])[0]
    assert raw["a"] == hourly["a"] > 0 and raw["x"] == hourly["x"] > 0 and raw["xs"] == hourly["xs"] > 0
    agents = store.query("SELECT SUM(appts) a, SUM(xfers) x FROM agent_daily")[0]
    assert agents["a"] > 0 and agents["x"] > 0
    # closer legs must not inflate outbound dials
    dials = store.query("SELECT SUM(dials) d FROM list_hourly WHERE day >= ?",
                        [(AS_OF - timedelta(days=2)).strftime("%Y-%m-%d")])[0]["d"]
    out = store.query("SELECT COUNT(*) n FROM raw_calls WHERE direction='out' AND status NOT IN "
                      "('NEW','QUEUE','INCALL','DISPO')")[0]["n"]
    assert dials == out


@pytest.fixture(scope="module")
def model(store):
    return train(store, AS_OF, lookback_days=120)


def _lists():
    return [ListInfo(list_id=x, list_name=x, campaign_id="SIMSALES", active="Y", dialable_count=900)
            for x in ("5001", "5002", "5003", "5004")]


CAMP = Campaign(campaign_id="SIMSALES", campaign_name="s", active="Y", dial_method="RATIO", dial_level=2.0)


def test_default_objective_is_appointments(model):
    r = Balancer(model).recommend(CAMP, _lists(), datetime(2026, 12, 2, 19), drop_pct=1.0)
    assert r.objective == "appointment" and model.meta["tuned_on"] == "appt"
    top = r.lists[0]
    assert "appts/100 dials expected (contact" in top.reason and "appts/contact" in top.reason
    assert top.score == pytest.approx(top.contact_pct * top.conv_per_contact_pct / 100, rel=0.02)


@pytest.mark.parametrize("objective,unit", [("sale", "sales"), ("transfer", "transfers"),
                                            ("transfer_sale", "closed transfers"), ("contact", "contacts")])
def test_other_objectives(model, objective, unit):
    r = Balancer(model, {"objective": objective}).recommend(CAMP, _lists(), datetime(2026, 12, 2, 14), drop_pct=1.0)
    assert r.objective == objective and f"{unit}/100 dials" in r.lists[0].reason
    if objective == "transfer_sale":
        assert "x close" in r.lists[0].reason


def test_unknown_objective_rejected(model):
    with pytest.raises(ValueError, match="objective"):
        Balancer(model, {"objective": "revenue"}).recommend(CAMP, _lists(), datetime(2026, 12, 2, 14), drop_pct=1.0)


def test_pacing_stats_feed_the_recommendation(model, store):
    st = store.campaign_pacing_stats("SIMSALES", hours=48, now=AS_OF)
    assert st["wait_per_call"] is not None and st["answered_recent"] > 0
    r = Balancer(model).recommend(CAMP, _lists(), datetime(2026, 12, 2, 14), drop_pct=1.0,
                                  stats={**st, "wait_per_call": 45.0, "drop_pct_recent": 1.0})
    calm = Balancer(model).recommend(CAMP, _lists(), datetime(2026, 12, 2, 14), drop_pct=1.0,
                                     stats={**st, "wait_per_call": 10.0, "drop_pct_recent": 1.0})
    assert r.dial_level_new > calm.dial_level_new and "45.0s per call" in r.dial_reason and "raise" in r.dial_reason
    r2 = Balancer(model).recommend(CAMP, _lists(), datetime(2026, 12, 2, 14), drop_pct=1.0,
                                   stats={"wait_per_call": 45.0, "drop_pct_recent": 3.4, "answered_recent": 500})
    assert r2.dial_level_new < 2.0 and "ceiling" in r2.dial_reason


def test_adaptive_campaign_changes_go_through_core(model):
    camp = Campaign(campaign_id="SIMSALES", campaign_name="s", active="Y", dial_method="ADAPT_TAPERED", dial_level=2.0,
                    extra={"adaptive_dropped_percentage": "3", "adaptive_maximum_level": "3"})
    r = Balancer(model).recommend(camp, _lists(), datetime(2026, 12, 2, 14), drop_pct=1.0)
    ch = {c.field: c.after for c in r.to_changes() if c.kind == "campaign"}
    assert ch.get("adaptive_dropped_percentage") == "2.5"
