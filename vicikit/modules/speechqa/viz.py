"""Tiny dependency-free SVG helpers for the coaching dashboard (returned as Markup)."""
from __future__ import annotations

from html import escape
from typing import Any, Dict, List, Optional, Sequence

from markupsafe import Markup

INK, MUTED, LINE, BRAND, OK, BAD, WARN = "#1b2430", "#6b7686", "#e3e7ee", "#1f5eff", "#0f8a5f", "#c0362c", "#a35b00"


def _short(t: str, n: int) -> str:
    return t if len(t) <= n else t[: n - 1] + "…"


def score_color(s: Optional[float], good: float = 80, mid: float = 65) -> str:
    if s is None:
        return MUTED
    return OK if s >= good else WARN if s >= mid else BAD


def line_chart(series: Sequence[Dict[str, Any]], *, key: str = "avg_score", label: str = "day", w: int = 560, h: int = 190,
               ymin: float = 0, ymax: float = 100, ref: Optional[float] = 80, fmt: str = "{:.0f}") -> Markup:
    """One line over ``series`` rows (x = row[label]); optional dashed reference line (pass mark)."""
    pts = [(i, r.get(key)) for i, r in enumerate(series) if r.get(key) is not None]
    if not pts:
        return Markup(f'<svg class="chart" viewBox="0 0 {w} {h}"><text x="12" y="30" fill="{MUTED}" font-size="13">No data yet</text></svg>')
    L, R, T, B = 36, 12, 12, 26
    n = max(1, len(series) - 1)

    def X(i):
        return L + (w - L - R) * (i / n if n else 0.5)

    def Y(v):
        return T + (h - T - B) * (1 - (v - ymin) / max(1e-9, ymax - ymin))
    o = [f'<svg class="chart wide" viewBox="0 0 {w} {h}" role="img" aria-label="{escape(key)} trend">']
    for g in range(5):
        v = ymin + (ymax - ymin) * g / 4
        o.append(f'<line x1="{L}" x2="{w - R}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" stroke="{LINE}"/>'
                 f'<text x="{L - 5}" y="{Y(v) + 4:.1f}" font-size="10" fill="{MUTED}" text-anchor="end">{fmt.format(v)}</text>')
    if ref is not None:
        o.append(f'<line x1="{L}" x2="{w - R}" y1="{Y(ref):.1f}" y2="{Y(ref):.1f}" stroke="{OK}" stroke-dasharray="5 4" opacity=".7"/>'
                 f'<text x="{w - R}" y="{Y(ref) - 4:.1f}" font-size="10" fill="{OK}" text-anchor="end">pass mark {ref:.0f}</text>')
    o.append(f'<polyline fill="none" stroke="{BRAND}" stroke-width="2.4" points="{" ".join(f"{X(i):.1f},{Y(v):.1f}" for i, v in pts)}"/>')
    for i, v in pts:
        o.append(f'<circle cx="{X(i):.1f}" cy="{Y(v):.1f}" r="3.4" fill="#fff" stroke="{BRAND}" stroke-width="2"><title>{escape(str(series[i].get(label)))}: {fmt.format(v)}</title></circle>')
    step = max(1, len(series) // 8)
    for i, r in enumerate(series):
        if i % step == 0 or i == len(series) - 1:
            o.append(f'<text x="{X(i):.1f}" y="{h - 8}" font-size="10" fill="{MUTED}" text-anchor="middle">{escape(str(r.get(label))[5:])}</text>')
    o.append("</svg>")
    return Markup("".join(o))


def hbars(rows: Sequence[Dict[str, Any]], *, label: str = "label", value: str = "pass_rate", w: int = 640, bar_h: int = 24,
          pct: bool = True) -> Markup:
    rows = list(rows)
    h = bar_h * len(rows) + 8
    lw = 270
    o = [f'<svg class="chart" viewBox="0 0 {w} {h}" role="img" aria-label="{escape(value)} by {escape(label)}">']
    for i, r in enumerate(rows):
        v = r.get(value)
        y = 4 + i * bar_h
        o.append(f'<text x="{lw - 8}" y="{y + 15}" font-size="12" fill="{INK}" text-anchor="end">{escape(_short(str(r.get(label)), 40))}<title>{escape(str(r.get(label)))}</title></text>'
                 f'<rect x="{lw}" y="{y + 3}" width="{w - lw - 56}" height="{bar_h - 8}" rx="4" fill="#eef1f6"/>')
        if v is not None:
            frac = max(0.0, min(1.0, v if pct else v / 100))
            col = OK if frac >= .85 else WARN if frac >= .65 else BAD
            o.append(f'<rect x="{lw}" y="{y + 3}" width="{(w - lw - 56) * frac:.1f}" height="{bar_h - 8}" rx="4" fill="{col}"/>'
                     f'<text x="{w - 6}" y="{y + 14}" font-size="12" fill="{INK}" text-anchor="end" font-weight="600">{frac:.0%}</text>')
        else:
            o.append(f'<text x="{w - 6}" y="{y + 14}" font-size="12" fill="{MUTED}" text-anchor="end">n/a</text>')
    o.append("</svg>")
    return Markup("".join(o))


def spark(values: Sequence[Optional[float]], w: int = 110, h: int = 26, lo: float = 0, hi: float = 100) -> Markup:
    v = [x for x in values if x is not None]
    if len(v) < 2:
        return Markup("")
    n = len(values) - 1
    pts = " ".join(f"{2 + (w - 4) * i / n:.1f},{h - 3 - (h - 6) * (x - lo) / max(1e-9, hi - lo):.1f}"
                   for i, x in enumerate(values) if x is not None)
    col = OK if v[-1] >= v[0] else BAD
    return Markup(f'<svg viewBox="0 0 {w} {h}" width="{w}" height="{h}"><polyline points="{pts}" fill="none" stroke="{col}" stroke-width="2"/></svg>')


def timeline(spans: Dict[str, List[Sequence[float]]], duration: float, *, flags: Sequence[Dict[str, Any]] = (),
             gaps: Sequence[Dict[str, float]] = (), overlaps: Sequence[Dict[str, float]] = (), w: int = 900) -> Markup:
    """Talk timeline: agent lane, customer lane, dead-air bands, talk-over marks, flag pins."""
    duration = max(duration, 1.0)
    lane_h, top = 26, 18
    h = top + lane_h * 2 + 34
    L, R = 70, 10

    def X(t):
        return L + (w - L - R) * t / duration
    o = [f'<svg class="chart" viewBox="0 0 {w} {h}" role="img" aria-label="talk timeline">']
    for gp in gaps:
        o.append(f'<rect x="{X(gp["at"]):.1f}" y="{top - 4}" width="{max(2, X(gp["at"] + gp["seconds"]) - X(gp["at"])):.1f}" height="{lane_h * 2 + 8}" fill="{WARN}" opacity=".16"><title>dead air {gp["seconds"]:.1f}s</title></rect>')
    for i, (spk, col) in enumerate((("agent", BRAND), ("customer", "#8a4fd6"))):
        y = top + i * lane_h
        o.append(f'<text x="{L - 8}" y="{y + 16}" font-size="12" fill="{INK}" text-anchor="end">{spk}</text>'
                 f'<line x1="{L}" x2="{w - R}" y1="{y + 12}" y2="{y + 12}" stroke="{LINE}"/>')
        for s, e in spans.get(spk, []):
            o.append(f'<rect x="{X(s):.1f}" y="{y + 3}" width="{max(1.5, X(e) - X(s)):.1f}" height="18" rx="3" fill="{col}" opacity=".85"/>')
    for ov in overlaps:
        o.append(f'<rect x="{X(ov["at"]):.1f}" y="{top - 4}" width="{max(3, X(ov["at"] + ov["seconds"]) - X(ov["at"])):.1f}" height="{lane_h * 2 + 8}" fill="{BAD}" opacity=".28"><title>talk-over {ov["seconds"]:.1f}s</title></rect>')
    for f in flags:
        x = X(f.get("t", 0))
        c = BAD if f.get("severity") == "critical" else WARN
        o.append(f'<path d="M{x:.1f},{top + lane_h * 2 + 6} l-5,10 h10 z" fill="{c}"><title>{escape(str(f.get("kind")))}: {escape(str(f.get("phrase") or f.get("criterion")))}</title></path>')
    step = max(5, int(duration // 8 // 5 * 5) or 5)
    for t in range(0, int(duration) + 1, step):
        o.append(f'<text x="{X(t):.1f}" y="{h - 4}" font-size="10" fill="{MUTED}" text-anchor="middle">{t}s</text>')
    o.append("</svg>")
    return Markup("".join(o))
