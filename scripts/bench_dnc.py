"""Benchmark bulk DNC scrubbing: N synthetic leads vs an M-number blacklist.

    python scripts/bench_dnc.py --leads 5000000 --dnc 2000000 [--engine duckdb|python|both] [--dir /tmp/bench]

Synthetic numbers use area code 555, which is not assigned to any real
service in the NANP - nothing generated here can be a real phone number. The
mix: ~3% malformed, ~2% repeats, ~20% of leads on the blacklist, mixed
formatting ("(555) 234-5678", "1-555-...", bare digits).
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from vicikit.dnc import Scrubber  # noqa: E402


def gen(path_leads, path_dnc, n, m, seed=1):
    rng = random.Random(seed)
    if os.path.exists(path_leads) and os.path.exists(path_dnc):
        return
    t = time.time()

    def num():
        return f"555{rng.randint(200, 999)}{rng.randint(0, 9999):04d}"
    pool = [num() for _ in range(m)]
    with open(path_dnc, "w") as f:
        f.write("\n".join(pool))
        f.write("\n")
    with open(path_leads, "w") as f:
        f.write("lead_id,phone_number,first_name,list_id\n")
        prev = []
        for i in range(n):
            u = rng.random()
            if u < 0.03:
                p = str(rng.randint(1000, 99999999))                    # malformed
            elif u < 0.05 and prev:
                p = rng.choice(prev)                                       # repeat
            elif u < 0.25:
                p = rng.choice(pool)                                       # on the blacklist
            else:
                p = num()
            if len(prev) < 5000:
                prev.append(p)
            fmt = i % 4
            if fmt == 1 and len(p) == 10:
                p = f"({p[:3]}) {p[3:6]}-{p[6:]}"
            elif fmt == 2 and len(p) == 10:
                p = f"1-{p[:3]}-{p[3:6]}-{p[6:]}"
            f.write(f"{i},{p},Test,{9000 + i % 7}\n")
    print(f"generated {n:,} leads + {m:,} DNC numbers in {time.time() - t:.1f}s", file=sys.stderr)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--leads", type=int, default=5_000_000)
    ap.add_argument("--dnc", type=int, default=2_000_000)
    ap.add_argument("--engine", default="duckdb", choices=["duckdb", "python", "both"])
    ap.add_argument("--dir", default="/tmp/vicikit-bench")
    a = ap.parse_args()
    os.makedirs(a.dir, exist_ok=True)
    leads, dnc = os.path.join(a.dir, f"leads_{a.leads}.csv"), os.path.join(a.dir, f"dnc_{a.dnc}.txt")
    gen(leads, dnc, a.leads, a.dnc)
    out = {}
    for eng in (["duckdb", "python"] if a.engine == "both" else [a.engine]):
        s = Scrubber(engine=eng, workdir=a.dir)
        t = time.time()
        s.add_blacklist("federal", dnc)
        load = time.time() - t
        r = s.scrub(leads, "phone_number", out_clean=os.path.join(a.dir, f"clean_{eng}.csv"),
                    out_removed=os.path.join(a.dir, f"removed_{eng}.csv"))
        r["blacklist_load_s"] = round(load, 3)
        out[eng] = r
        print(json.dumps({eng: r}, indent=1))
    if len(out) == 2:
        keys = ("input", "clean", "invalid", "duplicate", "dnc")
        assert all(out["duckdb"][k] == out["python"][k] for k in keys), "engines disagree"
        print("engines agree on every bucket")


if __name__ == "__main__":
    main()
