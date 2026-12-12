"""MCP tools for the speech QA module (namespaced ``speechqa_*`` by the platform)."""
from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

from vicikit.platform.manifest import ToolSpec

from . import engine as eng


def tools(ctx) -> List[ToolSpec]:
    q = lambda: eng.get(ctx)  # noqa: E731

    def _scoped(actor, rows):
        return [r for r in rows if actor.can_campaign(r.get("campaign_id") or r.get("campaign"))]

    def overview(actor, agent: str = "", team: str = "", list_type: str = "", since: str = "", until: str = "") -> Dict[str, Any]:
        o = q().overview(agent=agent or None, team=team or None, list_type=list_type or None, since=since or None, until=until or None)
        o.pop("trend", None)
        return o

    def calls(actor, agent: str = "", failed_only: bool = False, flagged_only: bool = False, order: str = "recent",
              limit: int = 25) -> Dict[str, Any]:
        rows = q().calls(agent=agent or None, failed=failed_only, flagged=flagged_only, order=order, limit=min(limit, 200))
        return {"calls": _scoped(actor, rows)}

    def call(actor, call_id: str, include_transcript: bool = False) -> Dict[str, Any]:
        c = q().call(call_id)
        if not c or not actor.can_campaign(c.get("campaign_id")):
            return {"error": f"no scored call {call_id}"}
        out = {k: c[k] for k in ("call_id", "agent", "team", "persona", "list_type", "started_at", "duration", "score", "passed",
                                  "auto_failed", "stereo", "engine", "outcome", "wer", "diar_acc")}
        out["scorecard"] = [{k: r[k] for k in ("id", "label", "passed", "score", "detail")} for r in c["card"]["results"]]
        out["metrics"] = c["card"].get("metrics")
        out["flags"] = c["flags"]
        if include_transcript:
            out["transcript"] = [{"t": u["start"], "speaker": u["speaker"], "text": u["text"]} for u in c["transcript"]["utterances"]]
        return out

    def agents(actor, team: str = "") -> Dict[str, Any]:
        return {"agents": q().agents(team=team or None)}

    def agent(actor, agent: str) -> Dict[str, Any]:
        d = q().agent_detail(agent)
        d.pop("calls", None)
        return d

    def flags(actor, severity: str = "", kind: str = "", agent: str = "", limit: int = 50) -> Dict[str, Any]:
        return {"flags": _scoped(actor, q().flags(severity=severity or None, kind=kind or None, agent=agent or None, limit=min(limit, 500)))}

    def coaching(actor, agent: str = "", status: str = "active") -> Dict[str, Any]:
        return {"summary": q().coaching.summary(), "items": q().coaching.queue(agent=agent or None, status=status or None)}

    def coaching_update(actor, item_id: int, status: str, coach: str = "", note: str = "") -> Dict[str, Any]:
        row = q().coaching.set_status(item_id, status, by=actor.name, coach=coach, note=note)
        ctx.audit.write(action="speechqa.coaching", user=actor.label(), item=item_id, status=status, agent=row["agent"],
                        criterion=row["criterion"])
        return row

    def accuracy(actor) -> Dict[str, Any]:
        return q().accuracy()

    def score_recording(actor, path: str, agent_id: str = "unknown", list_type: str = "", call_id: str = "") -> Dict[str, Any]:
        """Transcribe + score a local audio file (synthetic/test audio only). Scores are stored and events published."""
        if not os.path.isfile(path):
            return {"error": f"file not found: {path}"}
        cid = call_id or f"mcp:{os.path.splitext(os.path.basename(path))[0]}"
        row = q().score_file(path, call_id=cid, meta={"source": "mcp", "agent": agent_id, "list_type": list_type})
        q().store.rollup_agent_daily()
        return {"call_id": cid, "score": row["score"], "passed": bool(row["passed"]), "auto_failed": bool(row["auto_failed"])}

    def process_queue(actor) -> Dict[str, Any]:
        return q().consume()

    def rescore(actor) -> Dict[str, Any]:
        return q().rescore()

    return [
        ToolSpec("overview", overview, "QA KPIs: calls scored, avg score, pass rate, flags, coaching queue, criterion pass rates."),
        ToolSpec("calls", calls, "List scored calls (filter by agent / failed / critical-flagged; order recent|worst|best)."),
        ToolSpec("call", call, "One scored call: scorecard criteria, talk/sentiment metrics, flags, optional transcript."),
        ToolSpec("agents", agents, "Agent QA leaderboard (avg score, pass rate, flags, open coaching)."),
        ToolSpec("agent", agent, "One agent's QA trend, criteria pass rates and coaching plan."),
        ToolSpec("flags", flags, "Compliance phrase flags (missing disclosures, prohibited phrases, DNC not honored, watchlist)."),
        ToolSpec("coaching", coaching, "Coaching queue items with tips (status open|assigned|done|active)."),
        ToolSpec("coaching_update", coaching_update, "Assign or close a coaching item (open|assigned|done).", write=True),
        ToolSpec("accuracy", accuracy, "Auto-scorer accuracy vs synthetic ground truth (WER, diarization, per-criterion agreement)."),
        ToolSpec("score_recording", score_recording, "Transcribe and score a local recording file (local engine, synthetic data only).", write=True),
        ToolSpec("rescore", rescore, "Re-apply the current scorecard to all stored transcripts (no re-transcription).", write=True),
        ToolSpec("process_queue", process_queue, "Score all new call.recording.ready events from the bus.", write=True),
    ]
