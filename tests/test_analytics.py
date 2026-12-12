"""v0.4 analytics: synthetic generator, store (raw -> hourly -> daily), idempotency, retention + Parquet,
queries (slices, heatmap, trend, leaderboards, teams), collectors (synthetic, API fallback, DB read-only check)."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from vicikit.analytics import queries as q
from vicikit.analytics.collectors import ApiSource, Collector, DbSource, SyntheticSource
from vicikit.analytics.statuses import StatusMap
from vicikit.analytics.store import AnalyticsStore
from vicikit.analytics.synthetic import Generator, default_scenario, phone_for

pytestmark = pytest.mark.analytics
END = datetime(2026, 11, 28)


@pytest.fixture
def store(tmp_path):
    return AnalyticsStore(str(tmp_path / "a.sqlite"))


@pytest.fixture(scope="module")
def history():
    g = Generator(seed=5)
    return g.hourly(END - timedelta(days=70), END - timedelta(days=7)), g.raw(END - timedelta(days=7), END)


def fill(store, history):
    (l, a), (c, ag) = history
    store.ingest_hourly(l, a, source="synthetic")
    store.ingest(c, ag, source="synthetic")
    return store


def test_synthetic_is_fictional_and_deterministic():
    assert {phone_for(i)[:8] for i in range(500)} == {"31255501"}
    a = Generator(seed=1).hourly(datetime(2026, 9, 1), datetime(2026, 9, 3))
    b = Generator(seed=1).hourly(datetime(2026, 9, 1), datetime(2026, 9, 3))
    assert a == b and a[0]
    sc = default_scenario()
    assert len({li.list_id for li in sc.lists}) == 6 and len({ag.skill for ag in sc.agents}) > 6


def test_synthetic_patterns_visible(store, history):
    fill(store, history)
    hm = q.heatmap(store, "contact_rate", campaigns=["SIMSALES"])
    day = {c: hm["cells"].get(("SIMSALES / 5001", c), {}).get("value") for c in hm["cols"]}
    eve = {c: hm["cells"].get(("SIMSALES / 5002", c), {}).get("value") for c in hm["cols"]}
    assert day[11] > day[19]          # daytime landlines peak late morning
    assert eve[19] > eve[10]          # evening mobiles peak in the evening


def test_raw_rollup_matches_status_definitions(store):
    t = datetime(2026, 11, 2, 10, 15)
    calls = [{"uid": f"u{i}", "ts": t, "campaign_id": "C1", "list_id": "1", "status": s, "length_sec": 60}
             for i, s in enumerate(["SALE", "NI", "DROP", "AA", "NA", "B", "INCALL", "CALLBK", "AM"])]
    agent = [{"uid": "a1", "ts": t, "user": "x", "user_group": "T", "campaign_id": "C1", "talk_sec": 100,
              "wait_sec": 50, "pause_sec": 30, "dispo_sec": 10, "status": "SALE"},
             {"uid": "a2", "ts": t, "user": "x", "user_group": "T", "campaign_id": "C1", "pause_sec": 300,
              "status": None}]
    store.ingest(calls, agent)
    r = store.query("SELECT * FROM list_hourly")[0]
    assert (r["dials"], r["contacts"], r["sales"], r["drops"], r["am"]) == (8, 3, 1, 1, 2)   # INCALL ignored
    assert (r["hod"], r["dow"], r["dom"]) == (10, 0, 2)
    lp = q.list_performance(store)[0]
    assert lp["contact_rate"] == 37.5 and lp["drop_rate"] == 25.0 and lp["am_rate"] == 25.0
    a = store.query("SELECT * FROM agent_daily")[0]
    assert (a["calls"], a["sales"], a["pause_sec"], a["user_group"]) == (1, 1, 330, "T")


def test_ingest_is_idempotent_and_overlap_safe(store, history):
    fill(store, history)
    before = store.counts()
    tot = store.query("SELECT SUM(dials) d, SUM(sales) s FROM list_daily")[0]
    fill(store, history)                       # same rows again
    (l, a), (c, ag) = history
    store.ingest(c[: len(c) // 2], ag)         # overlapping partial re-pull
    assert store.counts() == before
    assert store.query("SELECT SUM(dials) d, SUM(sales) s FROM list_daily")[0] == tot


def test_status_override_and_rebuild(store):
    t = datetime(2026, 11, 2, 10)
    store.ingest([{"uid": "1", "ts": t, "campaign_id": "C", "list_id": "1", "status": "XSALE"},
                  {"uid": "2", "ts": t, "campaign_id": "C", "list_id": "1", "status": "SALE"}])
    assert store.query("SELECT sales FROM list_hourly")[0]["sales"] == 1
    store.statuses = StatusMap.from_config({"sale_statuses": ["SALE", "XSALE"], "human_statuses": ["SALE", "XSALE"]})
    store.rebuild()
    assert store.query("SELECT sales, contacts FROM list_hourly")[0] == {"sales": 2, "contacts": 2}


def test_statusmap_from_db_flags():
    m = StatusMap.from_config({}, [{"status": "SALE", "human_answered": "Y", "sale": "Y", "answering_machine": "N"},
                                   {"status": "UPSELL", "human_answered": "Y", "sale": "Y", "answering_machine": "N"},
                                   {"status": "DROP", "human_answered": "Y", "sale": "N", "answering_machine": "N"},
                                   {"status": "VM", "human_answered": "N", "sale": "N", "answering_machine": "Y"}])
    assert m.classify("UPSELL") == {"contact": 1, "am": 0, "drop": 0, "sale": 1, "appt": 0, "xfer": 0}
    assert m.classify("DROP")["drop"] == 1 and m.classify("DROP")["contact"] == 0
    assert m.classify("VM")["am"] == 1


def test_retention_archives_whole_months_to_parquet(store, history, tmp_path):
    pq = pytest.importorskip("pyarrow.parquet")
    fill(store, history)
    store.raw_days, store.hourly_days = 3, 30
    res = store.apply_retention(now=END)
    assert res["raw_calls"] > 0 and res["list_hourly"] > 0 and res["archived_files"] > 0
    assert store.query("SELECT MIN(hour) h FROM list_hourly")[0]["h"] >= "2026-10-01"   # whole months only
    assert store.query("SELECT MIN(day) d FROM list_daily")[0]["d"] < "2026-10-01"      # daily kept forever
    files = sorted((tmp_path / "parquet" / "list_hourly").glob("month=*/part-0.parquet"))
    assert files and pq.read_table(files[0]).num_rows > 0
    again = store.apply_retention(now=END)
    assert again["list_hourly"] == 0                                                    # idempotent


def test_queries_slices_trend_leaderboard_teams(store, history, tmp_path):
    fill(store, history)
    store.snapshot_inventory(Generator().inventory())
    since, until = q.default_range(store, 28)
    lp = q.list_performance(store, since, until)
    assert {r["list_id"] for r in lp} == {"5001", "5002", "5003", "5004", "6001", "6002"}
    assert all(r["remaining_dialable"] is not None and 0 <= r["penetration"] <= 100 for r in lp)
    for by in ("hour", "dow", "dom", "week", "month", "day"):
        rows = q.slice_by(store, by, since, until)
        assert rows and sum(r["dials"] for r in rows) == sum(r["dials"] for r in lp)
    assert [r["label"] for r in q.slice_by(store, "dow", since, until)][:2] == ["Mon", "Tue"]
    ag = q.slice_by(store, "hour", since, until, level="agent")
    assert ag and "utilization" in ag[0]
    tr = q.trend(store, "contact_rate", since, until)
    assert tr["daily"][-1]["rolling_7d"] is not None and tr["weekly"] and tr["monthly"]
    lb = q.leaderboard(store, since, until, metric="conversion_rate")
    assert lb[0]["rank"] == 1 and lb[0]["conversion_rate"] >= lb[-1]["conversion_rate"]
    best = q.leaderboard(store, since, until, metric="sales")[0]["user"]
    assert best in ("sim01", "sim09", "sim02")     # high-skill agents
    teams = q.team_performance(store, since, until)
    assert {t["user_group"] for t in teams} == {"TEAM_A", "TEAM_B", "TEAM_C", "TEAM_R"}
    assert q.team_performance(store, since, until, groups=["TEAM_A"])[0]["user_group"] == "TEAM_A"
    scoped = q.list_performance(store, since, until, campaigns=["SIMRETN"])
    assert {r["campaign_id"] for r in scoped} == {"SIMRETN"}
    p = q.export(lp, str(tmp_path / "l.csv"))
    assert open(p).read().startswith("campaign_id,list_id")
    pytest.importorskip("pyarrow")
    import pyarrow.parquet as pqm
    assert pqm.read_table(q.export(lp, str(tmp_path / "l.parquet"))).num_rows == len(lp)


def test_drop_pct_for_guardrail(store, history):
    fill(store, history)
    d = store.campaign_drop_pct("SIMSALES", 30, now=END)
    assert d is not None and 0 < d < 10
    assert store.campaign_drop_pct("NOPE", 30, now=END) is None


def test_collector_watermark_and_backfill(store):
    c = Collector(store, SyntheticSource(Generator(seed=2)), lookback_hours=2, initial_hours=6)
    r1 = c.collect(now=datetime(2026, 11, 24, 15), inventory=True)
    assert r1["calls"] > 0 and r1["inventory_lists"] == 6
    r2 = c.collect(now=datetime(2026, 11, 24, 17))
    assert r2["since"] == "2026-11-24T13:00"            # watermark minus the overlap
    b = c.backfill(datetime(2026, 11, 20), datetime(2026, 11, 22))
    assert b["calls"] > 0
    n = store.counts()["list_daily"]
    c.backfill(datetime(2026, 11, 20), datetime(2026, 11, 22))
    assert store.counts()["list_daily"] == n


class FakeNA:
    """Non-Agent API stand-in for the API fallback collector."""
    name = "api"

    def __init__(self):
        self.calls = []

    def non_agent(self, fn, **kw):
        self.calls.append(fn)
        if fn == "call_status_stats":
            hourly = ",".join(f"{h:02d}-{100 if h in (10, 11) else 0}" for h in range(24))
            return f"TESTCAMP|OUTBOUND|200|20|{hourly}|SALE-4,NI-12,DROP-2,NA-150,AA-32"
        return ("user|full_name|user_group|calls|login_time|total_talk_time|avg_talk_time|avg_wait_time|pct_of_queue|"
                "pause_time|sessions|avg_session|pauses|avg_pause_time|pause_pct|pauses_per_session|wait_time|"
                "talk_time|dispo_time|dead_time\n1000|A|AGENTS|10|3000|900|90|10|50%|200|1|3000|2|100|6%|2|400|900|"
                "100|0")

    def campaigns(self):
        return []

    def list_ids(self):
        return []


def test_api_fallback_source(store):
    src = ApiSource(FakeNA(), campaigns=["TESTCAMP"])
    data = src.fetch(datetime(2026, 11, 2, 9), datetime(2026, 11, 2, 12))
    rows = data["list_hourly"]
    assert [r["dials"] for r in rows] == [100, 100] and rows[0]["list_id"] == "*"
    assert sum(r["sales"] for r in rows) == 4 and sum(r["contacts"] for r in rows) == 16
    assert len(data["agent_hourly"]) == 3 and data["agent_hourly"][0]["talk_sec"] == 900
    Collector(store, src).backfill(datetime(2026, 11, 2, 9), datetime(2026, 11, 2, 12))
    assert store.query("SELECT SUM(dials) d FROM list_daily")[0]["d"] == 200


class DayNA(FakeNA):
    """``call_status_stats`` for one campaign: ``hourly`` is {hour: dials}, ``mix`` the day's status counts."""

    def __init__(self, hourly, mix):
        super().__init__()
        self.hourly, self.mix = hourly, mix

    def non_agent(self, fn, **kw):
        if fn != "call_status_stats":
            return ""
        hourly = ",".join(f"{h:02d}-{self.hourly.get(h, 0)}" for h in range(24))
        mix = ",".join(f"{s}-{n}" for s, n in self.mix.items())
        return f"C|OUTBOUND|{sum(self.hourly.values())}|0|{hourly}|{mix}"


def _api_rows(hourly, mix, since=datetime(2026, 11, 2), until=datetime(2026, 11, 3)):
    return ApiSource(DayNA(hourly, mix), campaigns=["C"]).fetch(since, until)["list_hourly"]


def test_api_apportioning_keeps_the_day_totals():
    rows = _api_rows({h: 30 for h in range(8, 18)}, {"DROP": 4, "NI": 90, "SALE": 10, "AM": 7, "NA": 189})
    assert [sum(r[k] for r in rows) for k in ("drops", "contacts", "sales", "am")] == [4, 100, 10, 7]


@pytest.mark.parametrize("drops,contacts", [(4, 100), (1, 99), (7, 33), (0, 12), (25, 0)])
def test_api_apportioning_never_understates_the_recent_drop_rate(drops, contacts):
    hourly = {8: 3, 9: 41, 10: 1, 11: 30, 14: 17, 15: 2}
    rows = _api_rows(hourly, {"DROP": drops, "NI": contacts, "NA": 500})
    dials = sum(hourly.values())
    for k in range(1, len(rows) + 1):               # every window that ends at the latest hour
        last = rows[-k:]
        share = sum(r["dials"] for r in last) / dials
        assert sum(r["drops"] for r in last) >= drops * share - 1e-9
        assert sum(r["contacts"] for r in last) <= contacts * share + 1e-9
    assert all(r["drops"] >= 0 and r["contacts"] >= 0 for r in rows)


def test_api_apportioning_keeps_totals_when_status_counts_and_hourly_dials_disagree():
    for dials in (7, 70):                           # hourly breakdown under / over the status total
        rows = _api_rows({10: dials, 11: dials}, {"DROP": 3, "NI": 20})
        assert (sum(r["drops"] for r in rows), sum(r["contacts"] for r in rows)) == (3, 20)


def test_api_incremental_collection_keeps_the_day_totals(store):
    na = DayNA({h: 30 for h in range(8, 12)}, {"DROP": 2, "NI": 38})
    c = Collector(store, ApiSource(na, campaigns=["C"]), lookback_hours=2)
    c.collect(now=datetime(2026, 11, 2, 12), inventory=False)
    na.hourly, na.mix = {h: 30 for h in range(8, 18)}, {"DROP": 3, "NI": 97}
    c.collect(now=datetime(2026, 11, 2, 18), inventory=False)     # window starts at 10:00
    tot = store.query("SELECT SUM(dials) d, SUM(drops) p, SUM(contacts) c FROM list_daily WHERE day=?", ("2026-11-02",))[0]
    assert tot == {"d": 300, "p": 3, "c": 97}


class _Cur:
    def __init__(self, grants):
        self.grants = grants

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, *a):
        pass

    def fetchall(self):
        return [{"Grants": g} for g in self.grants]


class _Conn:
    def __init__(self, grants):
        self.grants = grants
        self.closed = False

    def cursor(self):
        return _Cur(self.grants)

    def close(self):
        self.closed = True


@pytest.mark.parametrize("grants,bad", [
    (["GRANT SELECT ON `asterisk`.* TO `ro`@`%`"], []),
    (["GRANT USAGE ON *.* TO `x`@`%`", "GRANT SELECT, INSERT, UPDATE ON `asterisk`.* TO `x`@`%`"], ["INSERT", "UPDATE"]),
    (["GRANT ALL PRIVILEGES ON *.* TO `root`@`localhost` WITH GRANT OPTION"], ["ALL PRIVILEGES", "GRANT OPTION"]),
])
def test_db_source_detects_write_privileges(grants, bad):
    s = DbSource("127.0.0.1", "u", "p")
    s._conn = _Conn(grants)
    assert s.write_privileges() == bad


def test_db_source_refuses_write_user(monkeypatch):
    import pymysql
    conn = _Conn(["GRANT SELECT, DELETE ON `asterisk`.* TO `x`@`%`"])
    monkeypatch.setattr(pymysql, "connect", lambda **kw: conn)
    s = DbSource("127.0.0.1", "x", "p")
    with pytest.raises(PermissionError, match="can write"):
        s.conn
    assert conn.closed
