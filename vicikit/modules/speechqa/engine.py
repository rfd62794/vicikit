"""SpeechQA runtime: recording -> transcript -> scorecard -> store / events / warehouse / coaching.

One instance per platform context (``ctx.extensions["speechqa"]``). The dashboard, CLI and MCP tools all use it,
so every surface shows the same numbers.
"""
from __future__ import annotations

import json
import logging
import os
import random
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional
from zoneinfo import ZoneInfo

from vicikit.platform.events import Event

from . import analyze as _analyze
from . import audio, personas, scripts, textutil as tu, tts as _tts
from .coaching import Calibration, Coaching, SEVERITY, TIPS
from .scorecard import Form, Result, Scorecard, Transcript, truth_pass
from .store import QAStore, now_iso
from .stt import ScriptTranscriber, WhisperTranscriber, shared_whisper

log = logging.getLogger(__name__)

SOURCE = "qa"            # event source name used in the shared event schema
CONSUMER = "speechqa"    # durable bus cursor name

# Phrases worth a human look no matter which scorecard is active (customer or agent side).
WATCHLIST = [
    {"id": "legal_threat", "label": "Legal threat", "side": "customer", "severity": "major",
     "phrases": ["i'm going to sue", "my lawyer", "my attorney", "call my attorney", "cease and desist", "i'll see you in court",
                 "file a complaint"]},
    {"id": "recording_objection", "label": "Customer objects to recording", "side": "customer", "severity": "major",
     "phrases": ["i don't consent to being recorded", "stop recording", "don't record this call"]},
    {"id": "third_party", "label": "Wrong party / third-party disclosure risk", "side": "customer", "severity": "major",
     "phrases": ["you have the wrong number", "wrong person", "he doesn't live here", "she doesn't live here"]},
    {"id": "vulnerable", "label": "Vulnerable-customer cue", "side": "customer", "severity": "major",
     "phrases": ["i'm in the hospital", "i just lost my husband", "i just lost my wife", "i'm on a fixed income",
                 "i can't afford groceries"]},
    {"id": "guarantee", "label": "Guarantee / promise language", "side": "agent", "severity": "major",
     "phrases": ["100 percent guaranteed", "guaranteed results", "risk free", "you will definitely save", "no way you can lose"]},
    {"id": "threat", "label": "Threat language", "side": "agent", "severity": "critical",
     "phrases": ["we will take you to court", "we'll garnish", "you'll go to jail", "arrest you", "ruin your credit"]},
]


def _plain(o):
    if hasattr(o, "item"):
        return o.item()
    if hasattr(o, "tolist"):
        return o.tolist()
    return str(o)


def _tz(name: str):
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError, TypeError):   # ZoneInfoNotFoundError is a KeyError
        return None


class SpeechQA:
    def __init__(self, ctx, cfg: Optional[Dict[str, Any]] = None):
        self.ctx = ctx
        self.cfg = dict(cfg or {})
        self.dir = ctx.module_state("speechqa")
        self.store = QAStore(self.cfg.get("db") or self.dir / "qa.sqlite")
        self.audio_dir = Path(self.cfg.get("audio_dir") or self.dir / "audio")
        self.form = Form.load(self.cfg.get("form"))
        self.coaching = Coaching(self.store)
        self.calibration = Calibration(self.store)
        self._tx = None
        self._lock = threading.Lock()
        self.tz = _tz(getattr(ctx, "timezone", "America/New_York"))

    # ------------------------------------------------------------------ plumbing
    def transcriber(self):
        """faster-whisper when installed with a model on disk; ``engine: script`` forces ground-truth replay."""
        if self._tx is None:
            want = (self.cfg.get("engine") or "auto").lower()
            if want in ("whisper", "auto") and WhisperTranscriber.available():
                self._tx = shared_whisper(self.cfg.get("model") or "base.en", threads=int(self.cfg.get("threads", 4)))
            elif want == "whisper":
                raise RuntimeError("faster-whisper or its model is not available (pip install faster-whisper)")
        return self._tx

    def engine_label(self) -> str:
        try:
            t = self.transcriber()
            return t.label if t else "none (needs faster-whisper)"
        except Exception as e:  # pragma: no cover
            return f"error: {e}"

    def _day_hour(self, ts: float):
        d = datetime.fromtimestamp(ts, self.tz) if self.tz else datetime.fromtimestamp(ts)
        return d.date().isoformat(), d.hour, d.isoformat(timespec="seconds")

    def publish(self, type_: str, call: Dict[str, Any], data: Dict[str, Any], ts: Optional[float] = None) -> None:
        try:
            data = json.loads(json.dumps(data, default=_plain))      # numpy scalars -> plain JSON
            self.ctx.bus.publish(Event(type=type_, source=SOURCE, call_id=call["call_id"], system=call["call_id"].split(":")[0],
                                       direction="outbound" if call.get("campaign_id") else "none", ts=ts or time.time(),
                                       campaign=call.get("campaign_id"), agent=call.get("agent"), data=data))
        except Exception:  # never let the bus break scoring
            log.exception("speechqa publish %s failed", type_)

    # ------------------------------------------------------------------ scoring
    def watch_flags(self, tr: Transcript) -> List[Dict[str, Any]]:
        out = []
        for u in tr.utterances:
            for w in WATCHLIST:
                if u["speaker"] != w["side"]:
                    continue
                h = tu.find_phrase(u["text"], w["phrases"], 0.88)
                if h:
                    out.append({"criterion": f"watch:{w['id']}", "severity": w["severity"], "kind": "watch", "phrase": h[0],
                                "t": round(u["start"], 2), "text": u["text"][:200], "label": w["label"]})
        return out

    def _flags_for(self, card: Scorecard, tr: Transcript) -> List[Dict[str, Any]]:
        flags: List[Dict[str, Any]] = []
        for r in card.results:
            if not r.applicable or r.passed:
                continue
            if r.id == "prohibited_language":
                for e in r.evidence:
                    flags.append({"criterion": r.id, "severity": "critical", "kind": "prohibited_phrase",
                                  "phrase": e.get("phrase", ""), "t": round(e.get("t", 0.0), 2), "text": e.get("text", "")[:200]})
            elif r.id == "dnc_handling":
                e = (r.evidence or [{}])[0]
                flags.append({"criterion": r.id, "severity": "critical", "kind": "dnc_not_honored", "phrase": "",
                              "t": round(e.get("t", 0.0), 2), "text": (e.get("request") or "")[:200]})
            elif r.critical:
                flags.append({"criterion": r.id, "severity": "critical", "kind": "missing_disclosure", "phrase": "",
                              "t": 0.0, "text": r.detail})
        flags += self.watch_flags(tr)
        return flags

    def score_file(self, path: str, *, call_id: str, meta: Optional[Dict[str, Any]] = None, transcriber=None,
                   truth_path: Optional[str] = None, publish: bool = True, started_ts: Optional[float] = None) -> Dict[str, Any]:
        """Transcribe + diarize + score one recording and persist everything. Returns the stored call row."""
        meta = dict(meta or {})
        tx = transcriber or (ScriptTranscriber(truth_path) if self.cfg.get("engine") == "script" and truth_path else self.transcriber())
        if tx is None:
            raise RuntimeError("no speech-to-text engine available")
        truth = None
        if truth_path and os.path.exists(truth_path):
            with open(truth_path) as fh:
                truth = json.load(fh)
        list_type = meta.get("list_type") or (truth or {}).get("list_type", "")
        out = _analyze.analyze(path, tx, self.form, list_type=list_type, companies=self.form.companies or None,
                               prefer_stereo=bool(meta.get("prefer_stereo", True)))
        tr: Transcript = out["transcript"]
        card: Scorecard = out["card"]
        ts = started_ts or meta.get("started_ts") or time.time()
        day, hour, iso = self._day_hour(ts)
        labels = (truth or {}).get("labels") or {}
        wer = diar = None
        if truth:
            ref = " ".join(t["text"] for t in truth.get("timings", []))
            wer = round(tu.wer(ref, tr.text()), 3)
            d = _analyze.diarization_accuracy(tr, truth)
            diar = round(d, 3) if d is not None else None
        row = {"call_id": call_id, "source": meta.get("source", "recording"), "campaign_id": meta.get("campaign") or (truth or {}).get("campaign"),
               "list_id": meta.get("list_id") or (truth or {}).get("list_id"), "list_type": list_type,
               "agent": meta.get("agent") or (truth or {}).get("agent"), "team": meta.get("team") or (truth or {}).get("team"),
               "persona": meta.get("persona") or (truth or {}).get("persona"), "started_at": iso, "day": day, "hour": hour,
               "duration": round(tr.duration, 1), "audio_path": os.path.abspath(path), "stereo": int(tr.stereo),
               "engine": tr.engine, "transcribe_sec": out["transcribe_sec"], "score": card.score, "raw_score": card.raw_score,
               "passed": int(card.passed), "auto_failed": int(card.auto_failed), "synthetic": int(bool(truth)),
               "wer": wer, "diar_acc": diar, "outcome": labels.get("outcome") or meta.get("outcome"),
               "truth_path": truth_path, "scored_at": now_iso(), "status": "scored",
               "card_json": json.dumps(card.to_dict(), default=_plain),
               "transcript_json": json.dumps({"utterances": tr.utterances, "duration": tr.duration, "stereo": tr.stereo,
                                              "spans": {k: [list(s) for s in v] for k, v in (tr.spans or {}).items()}}, default=str)}
        results = [{"criterion": r.id, "applicable": int(r.applicable), "passed": None if r.passed is None else int(r.passed),
                    "score": r.score, "critical": int(r.critical),
                    "truth": (None if not labels or truth_pass(r.id, labels) is None else int(bool(truth_pass(r.id, labels))))}
                   for r in card.results]
        self.store.save_call(row, results)
        flags = self._flags_for(card, tr)
        for f in flags:
            f.update(call_id=call_id, agent=row["agent"], team=row["team"], campaign_id=row["campaign_id"],
                     list_id=row["list_id"], list_type=list_type, day=day)
        new = self.store.add_flags(flags)
        failed = [r.id for r in card.results if r.applicable and not r.passed]
        self.coaching.add_failures(row, failed)
        if publish:
            self.publish("qa.transcript.ready", row, {"uri": "file://" + row["audio_path"], "words": len(tr.text().split()),
                                                      "engine": tr.engine, "stereo": bool(tr.stereo)}, ts=ts)
            self.publish("qa.scored", row, {"form": card.form, "score": card.score, "passed": card.passed,
                                            "auto_failed": card.auto_failed,
                                            "flags": [{"criterion": f["criterion"], "kind": f["kind"], "severity": f["severity"]}
                                                      for f in flags]}, ts=ts)
            for f in new:
                if f["severity"] == "critical":
                    self.publish("qa.flag", row, {k: f.get(k) for k in ("criterion", "kind", "severity", "phrase", "t", "text")}, ts=ts)
            self.store.mark_published([f["id"] for f in new])
        return row

    def rescore(self, call_ids: Optional[List[str]] = None) -> Dict[str, Any]:
        """Re-apply the current scorecard to stored transcripts (no re-transcription): change a form, see history move.

        Coaching items already raised are kept; new failures are added."""
        rows = self.store.q("SELECT * FROM qa_calls WHERE status='scored'" + (
            f" AND call_id IN ({','.join('?' * len(call_ids))})" if call_ids else ""), list(call_ids or []))
        n = 0
        for row in rows:
            t = json.loads(row["transcript_json"] or "{}")
            if not t.get("utterances"):
                continue
            tr = Transcript(utterances=t["utterances"], duration=t.get("duration", row["duration"]), stereo=bool(t.get("stereo")),
                            spans={k: [tuple(x) for x in v] for k, v in (t.get("spans") or {}).items()} or None, engine=row["engine"] or "")
            card = self.form.score(tr, list_type=row["list_type"] or "", companies=self.form.companies or None)
            labels = {}
            if row["truth_path"] and os.path.exists(row["truth_path"]):
                with open(row["truth_path"]) as fh:
                    labels = json.load(fh).get("labels") or {}
            row.update(score=card.score, raw_score=card.raw_score, passed=int(card.passed), auto_failed=int(card.auto_failed),
                       card_json=json.dumps(card.to_dict(), default=_plain), scored_at=now_iso())
            results = [{"criterion": r.id, "applicable": int(r.applicable), "passed": None if r.passed is None else int(r.passed),
                        "score": r.score, "critical": int(r.critical),
                        "truth": (None if not labels or truth_pass(r.id, labels) is None else int(bool(truth_pass(r.id, labels))))}
                       for r in card.results]
            self.store.save_call(row, results)
            with self.store.tx() as c:
                c.execute("DELETE FROM qa_flags WHERE call_id=?", (row["call_id"],))
            flags = self._flags_for(card, tr)
            for f in flags:
                f.update(call_id=row["call_id"], agent=row["agent"], team=row["team"], campaign_id=row["campaign_id"],
                         list_id=row["list_id"], list_type=row["list_type"], day=row["day"])
            self.store.add_flags(flags)
            self.coaching.add_failures(row, [r.id for r in card.results if r.applicable and not r.passed])
            n += 1
        self.store.rollup_agent_daily()
        self.sync_warehouse()
        return {"rescored": n}

    # ------------------------------------------------------------------ event consumer
    def consume(self, limit: int = 1000, publish: bool = True) -> Dict[str, Any]:
        """Score every new ``call.recording.ready`` event (durable cursor ``speechqa``)."""
        done, errors = [], []
        n = 0
        for e in self.ctx.bus.consume(CONSUMER, types=["call.recording.ready"], batch=50):
            n += 1
            d = e.data or {}
            uri = d.get("uri", "")
            path = uri[7:] if uri.startswith("file://") else uri
            if self.store.one("SELECT 1 FROM qa_calls WHERE call_id=?", (e.call_id,)):
                continue
            if not path or not os.path.exists(path):
                errors.append({"call_id": e.call_id, "error": f"recording not found: {path}"})
                continue
            meta = {"source": e.system or "event", "campaign": e.campaign, "agent": e.agent, "started_ts": e.ts,
                    **{k: d[k] for k in ("list_type", "list_id", "team", "persona", "outcome") if k in d}}
            try:
                done.append(self.score_file(path, call_id=e.call_id, meta=meta, truth_path=d.get("truth"), publish=publish,
                                            started_ts=e.ts)["call_id"])
            except Exception as ex:  # keep draining
                log.exception("scoring %s failed", e.call_id)
                errors.append({"call_id": e.call_id, "error": str(ex)})
            if n >= limit:
                break
        if done:
            self.store.rollup_agent_daily()
            self.sync_warehouse()
        return {"scored": len(done), "errors": errors, "call_ids": done}

    # ------------------------------------------------------------------ warehouse
    def sync_warehouse(self) -> Dict[str, int]:
        """Mirror per-call facts, criteria and flags into the shared Parquet/DuckDB warehouse (idempotent per day)."""
        wh = self.ctx.warehouse
        days = [r["day"] for r in self.store.q("SELECT DISTINCT day FROM qa_calls WHERE status='scored'")]
        n = {"calls": 0, "criteria": 0, "flags": 0}
        for day in days:
            calls = self.store.q("SELECT * FROM qa_calls WHERE day=? AND status='scored'", (day,))
            rows = []
            for c in calls:
                m = (json.loads(c["card_json"]) if c["card_json"] else {}).get("metrics", {})
                rows.append({"call_id": c["call_id"], "campaign": c["campaign_id"], "list_id": c["list_id"],
                             "list_type": c["list_type"], "agent": c["agent"], "team": c["team"], "hour": c["hour"],
                             "duration": c["duration"], "score": c["score"], "passed": bool(c["passed"]),
                             "auto_failed": bool(c["auto_failed"]), "outcome": c["outcome"],
                             "talk_ratio": m.get("talk_ratio"), "customer_sentiment": m.get("customer_sentiment"),
                             "agent_tone": m.get("agent_tone"), "dead_air_sec": m.get("dead_air_sec"),
                             "talkovers": m.get("agent_talkovers"), "engine": c["engine"], "wer": c["wer"]})
            wh.write("qa_scores", rows, {"date": day}, replace=True)
            n["calls"] += len(rows)
            crit = self.store.q("SELECT r.call_id, r.criterion, r.applicable, r.passed, r.score, r.critical FROM qa_results r "
                                "JOIN qa_calls c USING(call_id) WHERE c.day=?", (day,))
            wh.write("qa_criteria", crit, {"date": day}, replace=True)
            n["criteria"] += len(crit)
            fl = self.store.q("SELECT call_id, criterion, severity, kind, phrase, t, agent, campaign_id, list_type FROM qa_flags WHERE day=?", (day,))
            wh.write("qa_flags", fl, {"date": day}, replace=True)
            n["flags"] += len(fl)
        return n

    # ------------------------------------------------------------------ queries (dashboard / MCP / CLI)
    @staticmethod
    def _where(agent=None, team=None, campaign=None, since=None, until=None, list_type=None, alias=""):
        a = alias + "." if alias else ""
        sql, p = f" WHERE {a}status='scored'", []
        for col, v in (("agent", agent), ("team", team), ("campaign_id", campaign), ("list_type", list_type)):
            if v:
                sql += f" AND {a}{col}=?"
                p.append(v)
        if since:
            sql += f" AND {a}day>=?"
            p.append(since)
        if until:
            sql += f" AND {a}day<=?"
            p.append(until)
        return sql, p

    def overview(self, **flt) -> Dict[str, Any]:
        w, p = self._where(**flt)
        k = self.store.one(f"""SELECT COUNT(*) calls, AVG(score) avg_score, AVG(passed) pass_rate, SUM(auto_failed) auto_fails,
                               SUM(duration) seconds, AVG(wer) wer, AVG(diar_acc) diar_acc, AVG(transcribe_sec) tx_sec
                               FROM qa_calls{w}""", p) or {}
        wf, pf = self._where(**{**flt, "list_type": flt.get("list_type")}, alias="c")
        flags = self.store.q(f"SELECT f.severity, f.kind, COUNT(*) n FROM qa_flags f JOIN qa_calls c USING(call_id){wf} GROUP BY 1,2", pf)
        trend = self.store.q(f"SELECT day, COUNT(*) calls, AVG(score) avg_score, AVG(passed) pass_rate FROM qa_calls{w} GROUP BY day ORDER BY day", p)
        crit = self.store.q(f"""SELECT r.criterion, SUM(r.applicable) n, SUM(CASE WHEN r.applicable=1 AND r.passed=1 THEN 1 ELSE 0 END) ok
                                FROM qa_results r JOIN qa_calls c USING(call_id){wf} GROUP BY r.criterion""", pf)
        labels = self.form.labels()
        order = self.form.ids()
        crit = sorted(({"criterion": c["criterion"], "label": labels.get(c["criterion"], c["criterion"]), "n": c["n"] or 0,
                        "pass_rate": round(c["ok"] / c["n"], 3) if c["n"] else None} for c in crit),
                      key=lambda c: order.index(c["criterion"]) if c["criterion"] in order else 99)
        return {"calls": k.get("calls") or 0, "avg_score": round(k["avg_score"], 1) if k.get("avg_score") is not None else None,
                "pass_rate": round(k["pass_rate"], 3) if k.get("pass_rate") is not None else None,
                "auto_fails": int(k.get("auto_fails") or 0), "hours": round((k.get("seconds") or 0) / 3600, 2),
                "wer": round(k["wer"], 3) if k.get("wer") is not None else None,
                "diar_acc": round(k["diar_acc"], 3) if k.get("diar_acc") is not None else None,
                "transcribe_sec": round(k["tx_sec"], 1) if k.get("tx_sec") is not None else None,
                "flags": {"critical": sum(f["n"] for f in flags if f["severity"] == "critical"),
                          "major": sum(f["n"] for f in flags if f["severity"] == "major"),
                          "by_kind": {f"{f['kind']}": sum(x["n"] for x in flags if x["kind"] == f["kind"]) for f in flags}},
                "trend": [{**t, "avg_score": round(t["avg_score"], 1), "pass_rate": round(t["pass_rate"], 3)} for t in trend],
                "criteria": crit, "coaching": self.coaching.summary(), "engine": self.engine_label()}

    def calls(self, *, limit: int = 100, offset: int = 0, flagged: Optional[bool] = None, failed: Optional[bool] = None,
              order: str = "recent", **flt) -> List[Dict[str, Any]]:
        w, p = self._where(**flt)
        if flagged:
            w += " AND call_id IN (SELECT call_id FROM qa_flags WHERE severity='critical')"
        if failed:
            w += " AND (passed=0 OR auto_failed=1)"
        ob = {"recent": "started_at DESC", "worst": "score ASC", "best": "score DESC"}.get(order, "started_at DESC")
        rows = self.store.q(f"""SELECT call_id, agent, team, persona, campaign_id, list_type, started_at, day, duration, score, passed,
                                auto_failed, stereo, outcome, engine, wer FROM qa_calls{w} ORDER BY {ob} LIMIT ? OFFSET ?""",
                            p + [limit, offset])
        fl = {r["call_id"]: r["n"] for r in self.store.q("SELECT call_id, COUNT(*) n FROM qa_flags WHERE severity='critical' GROUP BY call_id")}
        for r in rows:
            r["critical_flags"] = fl.get(r["call_id"], 0)
        return rows

    def call(self, call_id: str) -> Optional[Dict[str, Any]]:
        row = self.store.one("SELECT * FROM qa_calls WHERE call_id=?", (call_id,))
        if not row:
            return None
        row["card"] = json.loads(row.pop("card_json") or "{}")
        row["transcript"] = json.loads(row.pop("transcript_json") or "{}")
        row["flags"] = self.store.q("SELECT id, criterion, severity, kind, phrase, t, text FROM qa_flags WHERE call_id=? ORDER BY t", (call_id,))
        row["truth"] = self.store.q("SELECT criterion, passed, truth FROM qa_results WHERE call_id=? AND truth IS NOT NULL", (call_id,))
        return row

    def agents(self, **flt) -> List[Dict[str, Any]]:
        w, p = self._where(**flt)
        rows = self.store.q(f"""SELECT agent, MAX(team) team, MAX(persona) persona, COUNT(*) calls, AVG(score) avg_score,
                                AVG(passed) pass_rate, SUM(auto_failed) auto_fails FROM qa_calls{w} GROUP BY agent
                                ORDER BY AVG(score) DESC""", p)
        open_c = {r["agent"]: r["n"] for r in self.store.q("SELECT agent, COUNT(*) n FROM qa_coaching WHERE status!='done' GROUP BY agent")}
        crit = {r["agent"]: r["n"] for r in self.store.q("SELECT agent, COUNT(*) n FROM qa_flags WHERE severity='critical' GROUP BY agent")}
        for r in rows:
            r["avg_score"] = round(r["avg_score"], 1)
            r["pass_rate"] = round(r["pass_rate"], 3)
            r["open_coaching"] = open_c.get(r["agent"], 0)
            r["critical_flags"] = crit.get(r["agent"], 0)
            r["auto_fails"] = int(r["auto_fails"] or 0)
        return rows

    def agent_detail(self, agent: str) -> Dict[str, Any]:
        daily = self.store.q("SELECT day, COUNT(*) calls, AVG(score) avg_score, AVG(passed) pass_rate FROM qa_calls WHERE agent=? AND status='scored' GROUP BY day ORDER BY day", (agent,))
        crit = self.store.q("""SELECT r.criterion, SUM(r.applicable) n, SUM(CASE WHEN r.applicable=1 AND r.passed=1 THEN 1 ELSE 0 END) ok
                               FROM qa_results r JOIN qa_calls c USING(call_id) WHERE c.agent=? GROUP BY r.criterion""", (agent,))
        labels, order = self.form.labels(), self.form.ids()
        crit = sorted(({"criterion": c["criterion"], "label": labels.get(c["criterion"], c["criterion"]), "n": c["n"] or 0,
                        "pass_rate": round(c["ok"] / c["n"], 3) if c["n"] else None} for c in crit),
                      key=lambda c: order.index(c["criterion"]) if c["criterion"] in order else 99)
        info = next((a for a in self.agents() if a["agent"] == agent), None)
        return {"agent": agent, "summary": info, "daily": [{**d, "avg_score": round(d["avg_score"], 1), "pass_rate": round(d["pass_rate"], 3)} for d in daily],
                "criteria": crit, "coaching": self.coaching.queue(agent=agent), "calls": self.calls(agent=agent, limit=20)}

    def flags(self, *, severity: Optional[str] = None, kind: Optional[str] = None, agent: Optional[str] = None,
              limit: int = 200) -> List[Dict[str, Any]]:
        sql, p = "SELECT f.*, c.score, c.started_at FROM qa_flags f JOIN qa_calls c USING(call_id) WHERE 1=1", []
        for col, v in (("severity", severity), ("kind", kind), ("agent", agent)):
            if v:
                sql += f" AND f.{col}=?"
                p.append(v)
        return self.store.q(sql + " ORDER BY c.started_at DESC, f.t LIMIT ?", p + [limit])

    def accuracy(self) -> Dict[str, Any]:
        """Auto-scorer vs the synthetic ground truth (only calls that have rendered truth)."""
        rows = self.store.q("""SELECT criterion, SUM(1) n, SUM(CASE WHEN passed=truth THEN 1 ELSE 0 END) agree,
                               SUM(CASE WHEN truth=0 THEN 1 ELSE 0 END) truth_fail,
                               SUM(CASE WHEN truth=0 AND passed=0 THEN 1 ELSE 0 END) caught
                               FROM qa_results WHERE truth IS NOT NULL AND applicable=1 GROUP BY criterion""")
        labels, order = self.form.labels(), self.form.ids()
        out = [{"criterion": r["criterion"], "label": labels.get(r["criterion"], r["criterion"]), "n": r["n"],
                "accuracy": round(r["agree"] / r["n"], 3), "truth_failures": r["truth_fail"],
                "recall": round(r["caught"] / r["truth_fail"], 3) if r["truth_fail"] else None}
               for r in rows]
        out.sort(key=lambda c: order.index(c["criterion"]) if c["criterion"] in order else 99)
        tot = sum(r["n"] for r in rows) or 1
        k = self.store.one("SELECT AVG(wer) wer, AVG(diar_acc) diar, COUNT(wer) n, AVG(transcribe_sec) tx, SUM(stereo) st FROM qa_calls WHERE synthetic=1") or {}
        mono = self.store.one("SELECT AVG(score) s, COUNT(*) n, AVG(diar_acc) d FROM qa_calls WHERE synthetic=1 AND stereo=0") or {}
        watch = {"n": 0, "caught": 0, "false_alarms": 0}
        for r in self.store.q("SELECT call_id, truth_path FROM qa_calls WHERE synthetic=1 AND truth_path IS NOT NULL"):
            try:
                with open(r["truth_path"]) as fh:
                    want = set((json.load(fh).get("labels") or {}).get("watch") or [])
            except OSError:
                continue
            got = {f["criterion"][6:] for f in self.store.q("SELECT criterion FROM qa_flags WHERE call_id=? AND kind='watch'", (r["call_id"],))}
            watch["n"] += len(want)
            watch["caught"] += len(want & got)
            watch["false_alarms"] += len(got - want)
        return {"watch": watch, "criteria": out, "overall_accuracy": round(sum(r["agree"] for r in rows) / tot, 3),
                "wer": round(k["wer"], 3) if k.get("wer") is not None else None,
                "diar_acc": round(k["diar"], 3) if k.get("diar") is not None else None, "calls": k.get("n") or 0,
                "mono_calls": mono.get("n") or 0, "mono_diar_acc": round(mono["d"], 3) if mono.get("d") is not None else None}

    # ------------------------------------------------------------------ synthetic demo data
    def seed_demo(self, *, agents: int = 6, days: int = 6, calls_per_agent_day: int = 2, seed: int = 7,
                  list_types: Optional[List[str]] = None, mono_every: int = 4, coach_after_day: int = 3,
                  reset: bool = False, progress=None, tts=None, end_day: Optional[str] = None) -> Dict[str, Any]:
        """Render synthetic calls (local Piper TTS), publish ``call.recording.ready`` events day by day, score them,
        and close the coaching loop: from ``coach_after_day`` on, agents whose coaching items were completed speak
        like their *coached* persona, so the dashboards show a real before/after improvement."""
        if reset:
            for t in ("qa_calls", "qa_results", "qa_flags", "qa_coaching", "qa_coaching_calls", "qa_calibration", "qa_agent_daily"):
                with self.store.tx() as c:
                    c.execute(f"DELETE FROM {t}")
        list_types = list_types or ["WEB_FRESH", "AGED_90", "COLD_PURCHASED", "COLLECTIONS_DEMO"]
        pers = personas.load_personas()
        roster = personas.sim_agents(agents)
        tts = tts or _tts.default_tts()
        rng = random.Random(seed)
        last = datetime.fromisoformat(end_day).date() if end_day else datetime.now(self.tz).date()
        first = last - timedelta(days=days - 1)
        scored, n_calls = [], 0
        for di in range(days):
            day = first + timedelta(days=di)
            events = []
            for ai, ag in enumerate(roster):
                persona = pers[ag.persona]
                done = self.coaching.done_criteria(ag.user)
                if done and di >= coach_after_day:
                    persona = persona.coached(done, 0.6)
                for ci in range(calls_per_agent_day):
                    n_calls += 1
                    lt = list_types[(ai + ci + di) % len(list_types)]
                    cid_native = f"SQA{day.strftime('%y%m%d')}-{ag.user[-2:]}-{ci + 1}"
                    script = scripts.generate_call(agent=ag, persona=persona, list_type=lt, seed=rng.randrange(10 ** 6),
                                                   call_id=cid_native, campaign="SIMCAMP")
                    out = _tts.render(script, str(self.audio_dir / day.isoformat()), tts)
                    mono = mono_every and n_calls % mono_every == 0
                    start = datetime(day.year, day.month, day.day, 9, 0, tzinfo=self.tz) + timedelta(
                        minutes=rng.randint(0, 9 * 60))
                    ts = start.timestamp()
                    events.append(Event(type="call.recording.ready", source="sim", call_id=f"sim:{cid_native}", system="sim",
                                        direction="outbound", ts=ts, campaign="SIMCAMP", agent=ag.user,
                                        data={"uri": "file://" + os.path.abspath(out["mono" if mono else "stereo"]),
                                              "format": "mp3" if mono else "wav", "seconds": out["duration"], "list_type": lt,
                                              "list_id": script.list_id, "team": ag.team, "persona": ag.persona,
                                              "truth": os.path.abspath(out["truth"])}))
                    if progress:
                        progress(n_calls, day.isoformat(), cid_native)
            self.ctx.bus.publish_many(events, notify=False)
            res = self.consume()
            scored += res["call_ids"]
            # supervisors work the coaching queue between days
            if di + 1 >= coach_after_day and di + 1 < days:
                for item in self.coaching.queue(status="active"):
                    if item["calls"] >= 2 or SEVERITY.get(item["criterion"], 1) >= 4:
                        self.coaching.set_status(item["id"], "done", by="sup_alex", coach="sup_alex",
                                                 note="Role-played with call clips")
        self.store.rollup_agent_daily()
        sess = f"cal-{last.isoformat()}"
        ids = scored[:: max(1, len(scored) // 20)][:20]
        truths = {}
        for cid in ids:
            r = self.store.one("SELECT truth_path FROM qa_calls WHERE call_id=?", (cid,))
            if r and r["truth_path"] and os.path.exists(r["truth_path"]):
                with open(r["truth_path"]) as fh:
                    truths[cid] = json.load(fh).get("labels", {})
        cal = self.calibration.run(sess, ids, truths) if ids else None
        self.sync_warehouse()
        return {"calls": len(scored), "days": days, "agents": agents, "calibration": cal and cal.get("auto_agreement"),
                "coaching": self.coaching.summary()}


def get(ctx) -> SpeechQA:
    q = ctx.extensions.get("speechqa")
    if q is None:
        q = SpeechQA(ctx, ctx.module_config("speechqa"))
        ctx.extensions["speechqa"] = q
    return q
