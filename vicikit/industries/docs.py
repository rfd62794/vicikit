"""Render the preset inventory as Markdown (docs/industries/INDUSTRY_PRESETS.md is generated from this)."""
from __future__ import annotations

from typing import Any, Dict, Optional

from . import registry


def _fmt_range(r) -> str:
    return f"{r[0]:g}-{r[1]:g}" if isinstance(r, (list, tuple)) and len(r) == 2 else str(r)


def table(allp: Optional[Dict[str, Dict[str, Any]]] = None) -> str:
    allp = allp or registry.presets()
    rows = ["| Industry | Campaign | Out/In | Dial method | Speed to lead | Max tries (per day) | Objective | Ruleset | Lead tiers |",
            "|---|---|---|---|---|---|---|---|---|"]
    for n in sorted(allp, key=lambda k: allp[k]["lab"]["slot"]):
        p = allp[n]
        d, c, cad = p["direction"], p["campaign"], p["cadence"]
        rows.append(f"| {p['title']} (`{n}`) | `{p['lab']['campaign_id']}` | {round(d['outbound'] * 100)}/{round(d['inbound'] * 100)} "
                    f"| {c['dial_method']} | {cad['speed_to_lead_sec']} s | {cad['max_attempts']} ({cad['max_attempts_per_day']}) "
                    f"| {p['funnel']['objective']} | {p['compliance']['ruleset']} | {', '.join(t['tier'] for t in p['lists'])} |")
    return "\n".join(rows)


def detail(p: Dict[str, Any]) -> str:
    k = p["kpis"]
    out = [f"### {p['title']} (`{p['name']}`)", "", p["summary"].strip(), "",
           f"- **Components:** " + "; ".join(f"{a.replace('_', ' ')}: {b if not isinstance(b, list) else ', '.join(map(str, b))}"
                                              for a, b in p["components"].items()),
           f"- **Lead handling:** {p['cadence']['schedule']}. Callbacks: {p['cadence']['callbacks']}",
           f"- **Dispositions:** " + ", ".join(f"`{s['status']}` {s['name']}" for s in p["statuses"]),
           f"- **Compliance:** " + " ".join(n.rstrip('.') + "." for n in p["compliance"]["notes"][:2]),
           f"- **Fake lead fields:** " + ", ".join(p["generator"]["fields"]),
           f"- **Planning KPIs:** " + ", ".join(f"{a} {_fmt_range(b)}" for a, b in k.items()), ""]
    return "\n".join(out)


def render() -> str:
    allp = registry.presets()
    head = ("# Industry presets\n\nGenerated from `vicikit/industries/presets/*.yaml` by `vici industries docs`; do not hand-edit.\n"
            "All lead data is synthetic (fictional 555-01xx or unassignable numbers, `example.*` e-mail domains). KPI ranges are "
            "planning assumptions from public benchmarks, not measurements; verify legal notes with counsel.\n\n## Summary\n\n")
    body = "\n".join(detail(allp[n]) for n in sorted(allp, key=lambda k: allp[k]["lab"]["slot"]))
    return head + table(allp) + "\n\n## Details\n\n" + body
