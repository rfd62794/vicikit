"""Held-out evaluation of the pacer on the dialer-floor simulator. Synthetic data only.

Usage: python scripts/pacing_heldout.py PATH_TO_DIALER_FLOOR [--pacing OTHER_PACING_PY] [--workers N]

The simulator and its balancer adapter come from dialer-floor (``site/py``,
published table: commit d8fead7); ``pacing.py`` comes from this checkout, or
from ``--pacing`` to measure another version. Nothing in the simulator is
changed. Settings were chosen on seeds 1-100; SEEDS are held out from that.
The "guard off" pass is a diagnostic: it removes the simulator's 3% line guard
to show what the pacer does alone.
"""
from __future__ import annotations

import argparse
import importlib.util
import statistics
import sys
from dataclasses import replace
from multiprocessing import Pool
from pathlib import Path

PACING = Path(__file__).resolve().parents[1] / "vicikit" / "analytics" / "pacing.py"
SEEDS = range(1001, 1201)
LEVELS = (1.5, 2.0, 2.5, 3.0)
TUNED = {"step": 0.1, "max_change": 0.1, "drop_buffer_pct": 0.25, "min_answered": 30, "target_wait_sec": 20}
SHAPES = {
    "default 20 agents, 25%, 180s": {},
    "10 agents, 40%": {"agents": 10, "answer_rate": 0.40},
    "40 agents, 15%": {"agents": 40, "answer_rate": 0.15},
    "30 agents, 20%, evening-heavy": {
        "agents": 30, "answer_rate": 0.20,
        "staff_curve": (1.0, 1.0, 0.8, 0.6, 0.6, 0.8, 1.0, 1.0),
        "answer_curve": (0.6, 0.6, 0.8, 0.9, 1.0, 1.2, 1.5, 1.6)},
}

_sim = _balancer = _guard = _base = None


def _init(floor: str, pacing: str) -> None:
    global _sim, _balancer, _guard, _base
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location("pacing", pacing)
    module = importlib.util.module_from_spec(spec)
    sys.modules["pacing"] = module                  # the adapter does ``from pacing import decide``
    spec.loader.exec_module(module)
    sys.path.insert(0, str(Path(floor) / "site" / "py"))
    import balancer
    import sim
    _sim, _balancer, _guard, _base = sim, balancer, sim.guard_allows, dict(balancer.CONFIG)


def _run(job):
    config, level, seed, shape, guard = job
    _sim.guard_allows = _guard if guard else (lambda *a: True)
    _balancer.CONFIG.clear()
    _balancer.CONFIG.update({**_base, **config})
    params = _sim.Params(seed=seed, **shape)
    if level is None:
        return _sim.run(params, "balancer", keep_frames=False)["summary"]
    return _sim.run(replace(params, manual_level=level), "manual", keep_frames=False)["summary"]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("floor", help="path to a dialer-floor checkout")
    ap.add_argument("--pacing", default=str(PACING))
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args()
    sides = [(f"fixed {lv}", {}, lv) for lv in LEVELS] + [("balancer default", {}, None), ("balancer tuned", TUNED, None)]
    with Pool(a.workers, _init, (a.floor, a.pacing)) as pool:
        for guard in (True, False):
            print(f"\n## 3% line guard {'on' if guard else 'off (diagnostic)'}")
            for name, shape in SHAPES.items():
                print(f"== {name}\n{'side':18}{'conn/h':>8}{'drop':>7}{'p50':>7}{'p95':>7}{'max':>7}{'>3%':>5}")
                for side, config, level in sides:
                    runs = pool.map(_run, [(config, level, seed, shape, guard) for seed in SEEDS])
                    connects = statistics.mean(r["connects_per_hour"] for r in runs)
                    drops = sorted(r["drop_pct"] for r in runs)
                    n = len(drops)
                    print(f"{side:18}{connects:8.1f}{statistics.mean(drops):7.2f}{drops[n // 2 - 1]:7.2f}"
                          f"{drops[n * 95 // 100 - 1]:7.2f}{drops[-1]:7.2f}{sum(d > 3 for d in drops):5}", flush=True)


if __name__ == "__main__":
    main()
