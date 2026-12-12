"""Pacing: dial level from the drop-rate ceiling and the agents' wait time.

Rules, in priority order (the drop ceiling always wins):

1. Hard ceiling. ``max_drop_pct`` (default 3.0, the FTC TSR / Ofcom abandoned-call
   limit, measured per campaign over 30 days) is never to be crossed. The pacer
   aims below it, at ``ceiling - drop_buffer_pct`` (default 3.0 - 0.5 = 2.5%).
   It reads two figures: the long-window (30-day, regulatory) rate and a
   rolling-window estimate of what the floor is doing now (the recent-hours
   rate, trusted once it has ``min_answered`` answered calls).
     * either figure >= ceiling       -> step down by 0.5 (hard)
     * rolling >= soft target         -> step down by ``step``
     * long >= soft target            -> never increase; step down too unless
       the rolling window is trusted and under the soft target (then hold)
     * no drop data                   -> never increase
   A drop-driven step down always lands on a lower step (down to the minimum)
   and is not limited by ``max_change``.
2. Agent wait. With drops under the soft target, move toward
   ``target_wait_sec`` (default 10 s average wait between calls per agent):
   wait well above target -> raise; wait below ``target_wait_sec - tolerance``
   -> lower (agents are saturated, the next answered call is likely a drop).
   The size of the move is proportional to log(wait / target), at most
   ``max_change`` per decision.
3. Projection. An increase is refused if the projected drop rate at the new
   level, ``drop * (new/cur) ** drop_elasticity`` (default 2.5 - drops grow
   faster than linearly with lines per agent), would reach the soft target.
   ``drop`` is the worse of the long-window and rolling figures.
4. List mix. The recommended lists' expected human-answer rate vs the
   campaign norm scales the result (more answers per dial -> fewer lines).
   It never raises a level that rule 1 lowers or holds.
5. Clamp to [min, max] and the guardrails' min/max_dial_level, round to
   ``step``. An increase is re-checked after this: clamping and rounding never
   raise a level that rules 1 and 3 hold.

For VICIdial's ADAPT_* methods (the dialer paces itself) the pacer instead
recommends ``adaptive_dropped_percentage`` <= the soft target and
``adaptive_maximum_level`` <= the max dial level.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ..errors import ConfigError

PACING_DEFAULTS = {
    "enabled": True, "min": 1.0, "max": 4.0, "step": 0.25, "max_change": 0.5,
    "drop_buffer_pct": 0.5, "target_wait_sec": 10.0, "wait_tolerance_sec": 3.0,
    "drop_elasticity": 2.5, "min_answered": 100, "recent_hours": 3,
}


CEILING_STEP = 0.5      # step down at/over the ceiling; max_change does not limit it
# Allowed ``dial_level`` values. A level is rounded to 2 decimals, so a step far below 0.001 can never
# move it (and the search for the next lower step would run for millions of rounds).
CONFIG_BOUNDS = {"step": (0.001, 10.0), "max_change": (0.0, 10.0)}


@dataclass
class PacingDecision:
    current: Optional[float]
    new: Optional[float]
    reasons: List[str] = field(default_factory=list)
    effective_drop_pct: Optional[float] = None
    soft_target_pct: float = 2.5
    ceiling_pct: float = 3.0
    adaptive: Dict[str, Any] = field(default_factory=dict)     # ADAPT_* field recommendations
    drop_long_pct: Optional[float] = None                      # long-window (regulatory) figure
    drop_rolling_pct: Optional[float] = None                   # rolling estimate; None if too few calls

    @property
    def reason(self) -> str:
        return "; ".join(self.reasons)


def _check_config(c: Dict) -> None:
    for key, (lo, hi) in CONFIG_BOUNDS.items():
        try:
            v = math.nan if isinstance(c[key], bool) else float(c[key])
        except (TypeError, ValueError):
            v = math.nan
        if not lo <= v <= hi:       # also refuses NaN
            raise ConfigError(f"dial_level.{key} must be a number from {lo:g} to {hi:g}, got {c[key]!r}")


def _round(x: float, step: float) -> float:
    return round(round(x / step) * step, 2)


def _step_down(cur: float, target: float, step: float, lo: float, hi: float) -> float:
    """The step at or under ``target``, always under ``cur`` unless ``cur`` is already at ``lo``."""
    k = math.floor(target / step + 1e-9)
    new = round(k * step, 2)
    while new >= cur and new > lo:      # 2-decimal rounding of a fine step can land back on cur
        k -= 1
        new = round(k * step, 2)
    return min(cur, hi, max(lo, new))


def decide(cur: Optional[float], dial_method: str, cfg: Dict, guard: Dict, *, drop_30d: Optional[float],
           drop_recent: Optional[float] = None, answered_recent: int = 0, wait_per_call: Optional[float] = None,
           answer_ratio: float = 1.0, adaptive_now: Optional[Dict] = None) -> PacingDecision:
    c = {**PACING_DEFAULTS, **(cfg or {})}
    _check_config(c)
    ceiling = float(guard.get("max_drop_pct", 3.0))
    soft = max(0.1, ceiling - max(0.0, float(c["drop_buffer_pct"])))   # never aim above the ceiling
    if "target_drop_pct" in (cfg or {}):                 # v0.4 early config name
        soft = min(soft, float(cfg["target_drop_pct"]))
    lo = max(float(c["min"]), float(guard.get("min_dial_level", c["min"])))
    hi = min(float(c["max"]), float(guard.get("max_dial_level", c["max"])))
    dec = PacingDecision(current=cur, new=cur, ceiling_pct=ceiling, soft_target_pct=soft)
    method = (dial_method or "").upper()
    rolling = drop_recent if answered_recent >= c["min_answered"] else None
    drops = [d for d in (drop_30d, rolling) if d is not None]
    eff = max(drops) if drops else None
    dec.effective_drop_pct, dec.drop_long_pct, dec.drop_rolling_pct = eff, drop_30d, rolling
    if method in ("MANUAL", "INBOUND_MAN"):
        dec.new = None
        dec.reasons.append(f"dial method {dial_method}: dial level not used")
        return dec
    if method.startswith("ADAPT"):
        a = adaptive_now or {}
        dp, ml = a.get("adaptive_dropped_percentage"), a.get("adaptive_maximum_level")
        if dp is None or float(dp) > soft:
            dec.adaptive["adaptive_dropped_percentage"] = _fmt(soft)
        if ml is None or float(ml) > hi:
            dec.adaptive["adaptive_maximum_level"] = _fmt(hi)
        dec.reasons.append(f"{method}: VICIdial paces itself; its drop target is held at <= {soft:g}% "
                           f"({ceiling:g}% ceiling - {c['drop_buffer_pct']:g} buffer) and max level <= {hi:g}")
        dec.new = cur
        return dec
    if cur is None or not c.get("enabled", True):
        return dec
    step, mx = float(c["step"]), float(c["max_change"])
    new = cur
    step_down = False
    if eff is None:
        dec.reasons.append("no drop-rate data -> no increase")
        allow_up = False
    elif eff >= ceiling:
        new = cur - CEILING_STEP
        dec.reasons.append(f"drop rate {eff:.2f}% is at/above the {ceiling:g}% ceiling -> step down {CEILING_STEP:g}")
        allow_up, step_down = False, True
    elif eff >= soft and (rolling is None or rolling >= soft):
        new = cur - step
        dec.reasons.append(f"drop rate {eff:.2f}% >= {soft:g}% (ceiling {ceiling:g}% - buffer) -> step down {step:g}")
        allow_up, step_down = False, True
    elif eff >= soft:
        dec.reasons.append(f"long-window drop rate {eff:.2f}% >= {soft:g}% but the rolling window is at "
                           f"{rolling:.2f}% -> hold")
        allow_up = False
    else:
        dec.reasons.append(f"drop rate {eff:.2f}% under the {soft:g}% target")
        allow_up = True
    if allow_up and wait_per_call is not None:
        tgt, tol = float(c["target_wait_sec"]), float(c["wait_tolerance_sec"])
        if wait_per_call > tgt + tol or wait_per_call < tgt - tol:
            move = max(-mx, min(mx, 0.5 * math.log(max(wait_per_call, 0.5) / tgt) * cur))
            new = cur + move
            dec.reasons.append(f"agents wait {wait_per_call:.1f}s per call vs {tgt:g}s target -> "
                               f"{'raise' if move > 0 else 'lower'} {abs(move):.2f}")
        else:
            dec.reasons.append(f"agents wait {wait_per_call:.1f}s per call (target {tgt:g}s +/- {tol:g}) -> hold")
    elif wait_per_call is None:
        dec.reasons.append("no agent wait data")
    if not allow_up:
        answer_ratio = min(answer_ratio, 1.0)       # a richer list mix must not undo a step down
    if abs(answer_ratio - 1.0) > 0.02:
        new = new * answer_ratio
        dec.reasons.append(f"list mix answer rate x{answer_ratio:.2f}")
    if new > cur and not allow_up:
        new = cur
    if new > cur and eff is not None and eff > 0:
        proj = eff * (new / cur) ** float(c["drop_elasticity"])
        if proj >= soft:
            # largest level whose projection stays under the soft target
            cap = cur * (soft / eff) ** (1 / float(c["drop_elasticity"]))
            new = max(cur, min(new, cap - 1e-9))
            dec.reasons.append(f"projected drop {proj:.2f}% at the higher level would reach {soft:g}% -> capped")
    if step_down:
        dec.new = _step_down(cur, new, step, lo, hi)
        return dec
    new = min(max(new, cur - mx), cur + mx)
    new = _round(min(max(new, lo), hi), step)
    if new > cur:                       # the limits on an increase must hold after clamping and rounding too
        if not allow_up:
            new = cur
        else:
            cap = (cur * (soft / eff) ** (1 / float(c["drop_elasticity"]))
                   if eff > 0 and cur > 0 else math.inf)
            top = min(hi, max(lo, cur + mx))
            # Checked on the value that is returned: rounding (to the step, then to 2 decimals)
            # can land above a limit, so walk down the steps until it does not.
            k = round(new / step)
            while new > cur and (new >= cap or new > top + 1e-9):
                k -= 1
                new = max(cur, round(k * step, 2))
    dec.new = new
    return dec


def _fmt(x: float) -> str:
    return f"{x:g}"
