"""``vici speechqa ...`` commands."""
from __future__ import annotations

import json
import os

import click


def group():
    from vicikit.platform.cli import platform_ctx

    from . import engine as eng

    def q():
        return eng.get(platform_ctx())

    @click.group("speechqa", help="Speech analytics & QA coaching (local faster-whisper, synthetic audio).")
    def grp():
        pass

    @grp.command("seed-demo")
    @click.option("--agents", default=6, show_default=True)
    @click.option("--days", default=6, show_default=True)
    @click.option("--calls-per-agent-day", default=2, show_default=True)
    @click.option("--seed", default=7, show_default=True)
    @click.option("--reset", is_flag=True, help="Wipe existing QA data first.")
    def seed(agents, days, calls_per_agent_day, seed, reset):
        """Render synthetic TTS calls, publish recording events, score them, run the coaching loop."""
        def prog(n, day, cid):
            click.echo(f"  {n:4d} {day} {cid}", err=True)
        click.echo(json.dumps(q().seed_demo(agents=agents, days=days, calls_per_agent_day=calls_per_agent_day, seed=seed,
                                            reset=reset, progress=prog), indent=2, default=str))

    @grp.command("worker")
    @click.option("--once", is_flag=True)
    @click.option("--interval", default=5.0, show_default=True)
    def worker(once, interval):
        """Consume call.recording.ready events and score them (durable cursor)."""
        import time
        while True:
            r = q().consume()
            if r["scored"] or r["errors"]:
                click.echo(json.dumps(r, default=str))
            if once:
                return
            time.sleep(interval)

    @grp.command("score")
    @click.argument("path", type=click.Path(exists=True, dir_okay=False))
    @click.option("--agent", "agent_id", default="unknown")
    @click.option("--list-type", default="")
    @click.option("--call-id")
    def score(path, agent_id, list_type, call_id):
        """Transcribe + score one recording file."""
        cid = call_id or f"cli:{os.path.splitext(os.path.basename(path))[0]}"
        row = q().score_file(path, call_id=cid, meta={"source": "cli", "agent": agent_id, "list_type": list_type})
        q().store.rollup_agent_daily()
        c = q().call(cid)
        click.echo(f"{cid}: score {row['score']} {'PASS' if row['passed'] else 'FAIL'}{' AUTO-FAIL' if row['auto_failed'] else ''} ({row['engine']}, {row['transcribe_sec']}s)")
        for r in c["card"]["results"]:
            mark = "n/a " if r["passed"] is None else ("pass" if r["passed"] else "FAIL")
            click.echo(f"  {mark}  {r['label']:42} {r['detail']}")
        for f in c["flags"]:
            click.echo(f"  FLAG {f['severity']:8} {f['kind']:20} t={f['t']:.1f}s {f['phrase']}")

    @grp.command("rescore")
    def rescore():
        """Re-apply the current scorecard YAML to all stored transcripts (no re-transcription)."""
        click.echo(json.dumps(q().rescore()))

    @grp.command("report")
    @click.option("--agent")
    def report(agent):
        """Overview KPIs and the agent leaderboard."""
        o = q().overview(agent=agent)
        click.echo(f"calls {o['calls']}  avg {o['avg_score']}  pass {o['pass_rate']}  critical flags {o['flags']['critical']}  coaching {o['coaching']}")
        for c in o["criteria"]:
            click.echo(f"  {c['label']:42} {c['pass_rate'] if c['pass_rate'] is not None else 'n/a'}  (n={c['n']})")
        click.echo("agents:")
        for a in q().agents():
            # live recordings (e.g. the inbound lab) have no synthetic persona, and an agent may have no score yet
            pr = f"{a['pass_rate']:.0%}" if a.get("pass_rate") is not None else "n/a"
            avg = a["avg_score"] if a.get("avg_score") is not None else "n/a"
            click.echo(f"  {a['agent'] or '-':12} {a.get('persona') or '-':8} calls={a['calls']:3} avg={avg:5} pass={pr} "
                       f"flags={a['critical_flags']} coaching={a['open_coaching']}")

    @grp.command("coaching")
    @click.option("--agent")
    @click.option("--status", default="active")
    def coaching(agent, status):
        """Coaching queue."""
        for it in q().coaching.queue(agent=agent, status=status or None):
            click.echo(f"#{it['id']:<4} {it['agent']:12} {it['criterion']:20} {it['status']:9} calls={it['calls']}  {it['tip']}")

    @grp.command("accuracy")
    def accuracy():
        """Auto-scorer accuracy vs the synthetic ground truth."""
        click.echo(json.dumps(q().accuracy(), indent=2))

    @grp.command("form")
    def form():
        """Show the active scorecard."""
        f = q().form
        click.echo(f"{f.name} (pass mark {f.pass_mark})")
        for c in f.criteria:
            click.echo(f"  {c['id']:20} {c['kind']:12} weight={c.get('weight')} {'CRITICAL' if c.get('critical') else ''} {'AUTO-FAIL' if c.get('auto_fail') else ''}")

    return grp
