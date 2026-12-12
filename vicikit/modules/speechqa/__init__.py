"""Speech analytics + 100% QA coaching module for the vicikit platform.

Pipeline: ``call.recording.ready`` event -> audio -> local speech-to-text (faster-whisper) -> diarization
(dual-channel or mono voice clustering) -> scorecard (greeting, disclosures, objection handling, prohibited
language, DNC handling, sentiment, talk/listen, dead air, talk-over, closing) + compliance watchlist ->
QA store + Parquet warehouse -> ``qa.transcript.ready`` / ``qa.scored`` / ``qa.flag`` events + coaching queue ->
dashboard (``/m/speechqa``), CLI (``vici speechqa``) and MCP tools (``speechqa_*``).

Everything here is synthetic and local: Piper-generated call audio for the lab personas, no cloud speech APIs,
no real calls or PII.
"""
from __future__ import annotations

from vicikit.platform.manifest import ModuleManifest, NavItem

MODULE_ID = "speechqa"
MODULE_NAME = "Speech analytics & QA"
__all__ = ["MODULE", "MODULE_ID", "MODULE_NAME"]


def _setup(ctx):
    from . import engine
    engine.get(ctx)


def _blueprint(ctx):
    from .web import blueprint
    return blueprint(ctx)


def _tools(ctx):
    from .mcp import tools
    return tools(ctx)


def _cli():
    from .cli import group
    return group()


def _health(ctx):
    from . import engine
    from .stt import WhisperTranscriber
    from .tts import PiperTTS
    q = engine.get(ctx)
    n = q.store.one("SELECT COUNT(*) n FROM qa_calls WHERE status='scored'")["n"]
    return {"ok": True, "calls_scored": n, "stt": "faster-whisper" if WhisperTranscriber.available() else "unavailable",
            "tts": "piper" if PiperTTS.available() else "tone-fallback", "form": q.form.name,
            "queue_backlog": max(0, ctx.bus.log.last_seq() - ctx.bus.log.cursor("speechqa")) if ctx.bus.log else 0}


MODULE = ModuleManifest(
    name="speechqa", title="Speech QA", version="0.1.0", kind="qa",
    description="Local speech-to-text, diarization, QA scorecards, compliance phrase detection, sentiment/talk ratio and a coaching queue.",
    publishes=["qa.transcript.ready", "qa.scored", "qa.flag"], consumes=["call.recording.ready"],
    nav=[NavItem("Overview", "home"), NavItem("Calls", "calls"), NavItem("Agents", "agents"), NavItem("Coaching", "coaching"),
         NavItem("Compliance", "compliance"), NavItem("Model accuracy", "quality"), NavItem("Scorecard", "scorecard")],
    setup=_setup, blueprint=_blueprint, mcp_tools=_tools, cli=_cli, health=_health,
    default_config={"engine": "auto", "model": "base.en", "threads": 4, "form": None, "audio_dir": None})
