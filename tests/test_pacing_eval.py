"""The held-out evaluation script keeps the exact shift shapes its published table used."""
import importlib.util
from pathlib import Path

import pytest

pytestmark = pytest.mark.model
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "pacing_heldout.py"


def _load():
    spec = importlib.util.spec_from_file_location("pacing_heldout", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_shapes_seeds_and_settings_are_committed():
    m = _load()
    assert (m.SEEDS.start, m.SEEDS.stop) == (1001, 1201)
    assert len(m.SHAPES) == 4
    evening = m.SHAPES["30 agents, 20%, evening-heavy"]
    assert evening["agents"] == 30 and evening["answer_rate"] == 0.20
    assert evening["staff_curve"] == (1.0, 1.0, 0.8, 0.6, 0.6, 0.8, 1.0, 1.0)
    assert evening["answer_curve"] == (0.6, 0.6, 0.8, 0.9, 1.0, 1.2, 1.5, 1.6)
    assert m.TUNED == {"step": 0.1, "max_change": 0.1, "drop_buffer_pct": 0.25, "min_answered": 30,
                       "target_wait_sec": 20}
