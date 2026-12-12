"""Bulk DNC / blacklist scrubbing: buckets, both engines agree, outputs, CLI, audit."""
from __future__ import annotations

import csv
import json
import random

import pytest
from click.testing import CliRunner

from vicikit.dnc import Scrubber, is_valid, normalize


def test_normalize_and_validate():
    assert normalize("(312) 555-0101") == "3125550101" == normalize("1-312-555-0101") == normalize("+1 312.555.0101")
    assert is_valid("3125550101") and not is_valid("1125550101") and not is_valid("3121550101")
    assert not is_valid("312555010") and not is_valid("")


def _files(tmp_path, n=3000, seed=3):
    rng = random.Random(seed)
    nums = [f"555{rng.randint(200, 999)}{rng.randint(0, 9999):04d}" for _ in range(n)]
    bl = nums[::5]
    (tmp_path / "dnc.txt").write_text("\n".join(bl) + "\n")
    (tmp_path / "internal.csv").write_text("phone,note\n" + "".join(f"({p[:3]}) {p[3:6]}-{p[6:]},x\n"
                                                                    for p in nums[1::7]))
    rows = [{"lead_id": str(i), "phone_number": p if i % 3 else f"1-{p[:3]}-{p[3:6]}-{p[6:]}", "first": "T"}
            for i, p in enumerate(nums)]
    rows += [{"lead_id": "dup1", "phone_number": nums[2], "first": "T"},
             {"lead_id": "bad1", "phone_number": "12345", "first": "T"},
             {"lead_id": "bad2", "phone_number": "", "first": "T"}]
    with open(tmp_path / "leads.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["lead_id", "phone_number", "first"])
        w.writeheader()
        w.writerows(rows)
    return nums, rows


@pytest.mark.parametrize("engine", ["duckdb", "python"])
def test_buckets_and_outputs(tmp_path, engine):
    if engine == "duckdb":
        pytest.importorskip("duckdb")
    nums, rows = _files(tmp_path)
    s = Scrubber(engine=engine, workdir=str(tmp_path / f"w_{engine}"))
    s.add_blacklist("federal", str(tmp_path / "dnc.txt"))
    s.add_blacklist("internal", str(tmp_path / "internal.csv"), column="phone")
    clean, removed = tmp_path / f"c_{engine}.csv", tmp_path / f"r_{engine}.csv"
    r = s.scrub(str(tmp_path / "leads.csv"), "phone_number", str(clean), str(removed))
    assert r["input"] == len(rows) == r["clean"] + r["invalid"] + r["duplicate"] + r["dnc"]
    assert r["invalid"] == 2 and r["duplicate"] >= 1
    assert r["removed_by"]["federal"] > 0 and r["removed_by"]["internal"] > 0
    cl = list(csv.DictReader(open(clean)))
    rm = list(csv.DictReader(open(removed)))
    assert len(cl) == r["clean"] and len(rm) == r["input"] - r["clean"]
    bad = set(nums[::5]) | set(nums[1::7])
    assert not any(normalize(x["phone_number"]) in bad for x in cl)
    assert {x["removed_as"] for x in rm} == {"invalid", "duplicate", "dnc"}
    assert list(cl[0].keys()) == ["lead_id", "phone_number", "first"]      # original columns kept, in order



def test_engines_agree(tmp_path):
    pytest.importorskip("duckdb")
    _files(tmp_path, n=8000, seed=11)
    out = {}
    for eng in ("duckdb", "python"):
        s = Scrubber(engine=eng, workdir=str(tmp_path / eng))
        s.add_blacklist("federal", str(tmp_path / "dnc.txt"))
        out[eng] = s.scrub(str(tmp_path / "leads.csv"), "phone_number")
    for k in ("input", "clean", "invalid", "duplicate", "dnc", "removed_by"):
        assert out["duckdb"][k] == out["python"][k], k


def test_in_memory_rows_and_bad_column(tmp_path):
    s = Scrubber(engine="python", workdir=str(tmp_path))
    s.add_blacklist("x", ["3125550101"])
    r = s.scrub([{"p": "312-555-0101"}, {"p": "312-555-0102"}], "p")
    assert r["dnc"] == 1 and r["clean"] == 1
    with pytest.raises(ValueError, match="phone column"):
        s.scrub([{"p": "1"}], "phone")
    with pytest.raises(ValueError):
        s.add_blacklist("bad name!", [])


def test_throughput_floor(tmp_path):
    pytest.importorskip("duckdb")
    rng = random.Random(1)
    with open(tmp_path / "big.csv", "w") as f:
        f.write("phone_number\n")
        for _ in range(300_000):
            f.write(f"555{rng.randint(200, 999)}{rng.randint(0, 9999):04d}\n")
    (tmp_path / "bl.txt").write_text("".join(f"555{rng.randint(200, 999)}{rng.randint(0, 9999):04d}\n"
                                             for _ in range(200_000)))
    s = Scrubber(engine="duckdb", workdir=str(tmp_path))
    s.add_blacklist("bl", str(tmp_path / "bl.txt"))
    r = s.scrub(str(tmp_path / "big.csv"), out_clean=str(tmp_path / "c.csv"))
    assert r["rows_per_sec"] > 100_000


def test_cli_and_audit(tmp_path, monkeypatch):
    from vicikit.cli import cli
    _files(tmp_path)
    cfg = tmp_path / "c.yaml"
    cfg.write_text(f'client: t\nserver: {{base_url: "http://127.0.0.1:9"}}\nbackend: api\n'
                   f'credentials: {{user_env: NOPE_U, pass_env: NOPE_P}}\ndefaults: {{state_dir: "{tmp_path.as_posix()}/state"}}\n')
    r = CliRunner().invoke(cli, ["-c", str(cfg), "--json", "dnc", "scrub", str(tmp_path / "leads.csv"),
                                 "-b", str(tmp_path / "dnc.txt"), "--out-dir", str(tmp_path / "out")],
                           catch_exceptions=False)
    assert r.exit_code == 0, r.output
    d = json.loads(r.output)
    assert d["dnc"] > 0 and (tmp_path / "out" / "leads.clean.csv").exists()
    rows = [json.loads(x) for x in (tmp_path / "state" / "audit.jsonl").read_text().splitlines()]
    assert rows[-1]["action"] == "dnc_scrub" and rows[-1]["dnc"] == d["dnc"]
