"""Inbound runtime: AMI bridge + FastAGI hooks + callback placement + agent login. Runs *inside the lab pod*
(``vici inbound serve``) so it shares Asterisk's private loopback; events land in the shared platform bus (SQLite)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from ...platform.bus import Decision
from ...platform.events import Event
from . import synthetic as S
from . import tenants as T
from .agi import AgiSession, FastAgiServer
from .ami import AMIClient
from .mapper import AmiMapper

log = logging.getLogger(__name__)


def load_credentials(path: Optional[str]) -> Dict[str, str]:
    env = dict(os.environ)
    if path and Path(path).exists():
        from .labgen import read_env
        env.update(read_env(path))
    return env


DUMP_EVENTS = {"UserEvent", "QueueCallerJoin", "QueueCallerAbandon", "AgentConnect", "AgentComplete", "AgentCalled",
               "Hangup", "MixMonitorStop", "QueueMemberAdded", "QueueMemberRemoved", "QueueMemberPause", "QueueMemberStatus"}


class InboundRuntime:
    def __init__(self, ctx, cfg: Optional[Dict[str, Any]] = None, env: Optional[Dict[str, str]] = None):
        self.ctx = ctx
        self.cfg = dict(ctx.module_config("inbound") if cfg is None else cfg)
        self.env = env or ctx.env()
        self.mapper = AmiMapper(system=self.cfg.get("system", "asterisk"), rec_dir=self.cfg.get("recordings_dir", "/opt/ivrlab/recordings"))
        self.ami: Optional[AMIClient] = None
        self.agi = FastAgiServer(self.cfg.get("agi_host", "127.0.0.1"), int(self.cfg.get("agi_port", 4574)))
        for name in ("preroute", "prerecord", "lookup", "rx", "outage", "balance"):
            self.agi.route(name, getattr(self, "_agi_" + name))
        self.started = time.time()
        self.published = 0
        self._tasks: List[asyncio.Task] = []
        self.hb_path = ctx.module_state("inbound") / "runtime.json"
        # optional raw capture of the AMI events the mapper cares about (fixtures for tests): modules.inbound.ami_dump: path
        self._dump = open(self.cfg["ami_dump"], "a") if self.cfg.get("ami_dump") else None

    # ------------------------------------------------------------------ publishing
    def publish(self, evs: List[Event]):
        for e in evs:
            try:
                self.ctx.bus.publish(e)
                self.published += 1
            except Exception:
                log.exception("publish failed for %s", getattr(e, "type", e))

    def _on_ami(self, msg):
        if self._dump is not None and (msg.get("Event") in DUMP_EVENTS):
            self._dump.write(json.dumps(msg) + "\n")
            self._dump.flush()
        self.publish(self.mapper.feed(msg))
        while self.mapper.recordings:
            self._tasks.append(asyncio.ensure_future(self._announce_recording(self.mapper.recordings.pop(0))))
        while self.mapper.callbacks:
            cb = self.mapper.callbacks.pop(0)
            self._tasks.append(asyncio.ensure_future(self._place_callback(cb)))

    # ------------------------------------------------------------------ AGI hooks
    async def _call_info(self, a: AgiSession) -> Dict[str, str]:
        return {"ani": a.env.get("agi_callerid", ""), "dnis": await a.get("DID"), "tenant": await a.get("TENANT"),
                "linkedid": await a.get("CDR(linkedid)") or a.env.get("agi_uniqueid", "")}

    async def _gate(self, name: str, a: AgiSession, extra: Optional[dict] = None) -> Decision:
        info = await self._call_info(a)
        payload = {"direction": "inbound", "phone": info["ani"], "ani": info["ani"], "dnis": info["dnis"],
                   "tenant": info["tenant"], "call_id": f"{self.mapper.system}:{info['linkedid']}", **(extra or {})}
        try:
            import functools
            return await asyncio.get_event_loop().run_in_executor(
                None, functools.partial(self.ctx.bus.gate, name, payload, source="inbound", call_id=payload["call_id"]))
        except Exception as e:      # fail closed for preroute, open for recording
            return Decision(False, [f"gate-error:{e.__class__.__name__}"])

    async def _agi_preroute(self, a: AgiSession):
        d = await self._gate("preroute", a)
        await a.set("GATE", "allow" if d.allowed else "deny")
        await a.set("GATE_REASON", ",".join(d.reasons)[:60])

    async def _agi_prerecord(self, a: AgiSession):
        if not self.cfg.get("recording", True):
            return await a.set("REC_OK", 0)
        # the dialplan plays a recording disclosure first and sets REC_ANNOUNCED=1; an all-party-consent state
        # (compliance prerecord gate) only allows the recording when that announcement was played
        announced = (await a.get("REC_ANNOUNCED")) == "1"
        d = await self._gate("prerecord", a, {"announced": announced})
        await a.set("REC_OK", 1 if d.allowed else 0)

    async def _agi_lookup(self, a: AgiSession):
        c = S.lookup_ani(a.env.get("agi_callerid", ""))
        await a.set("CUST_ID", c.get("contact_id", ""))
        await a.set("CUST_NAME", c.get("name", ""))
        await a.set("CUST_TIER", c.get("tier", "unknown" if not c else "standard"))
        if c.get("tier") == "vip":
            await a.set("QUEUE_PRIO", 3)

    async def _agi_rx(self, a: AgiSession):
        await a.set("RX_OK", 1 if S.lookup_rx(await a.get("RX")) else 0)

    async def _agi_outage(self, a: AgiSession):
        z = await a.get("ZIP")
        extra = self.cfg.get("outage_zips") or S.OUTAGE_ZIPS
        await a.set("OUTAGE_KNOWN", 1 if z in extra else 0)

    async def _agi_balance(self, a: AgiSession):
        acc = S.lookup_account(await a.get("ACCT"))
        await a.set("ACCT_OK", 1 if acc else 0)
        if acc:
            await a.set("BALANCE", acc["balance"])

    async def _announce_recording(self, rec: Dict[str, Any]):
        """Wait until the MixMonitor file stops growing (the call is over), then publish call.recording.ready."""
        f, last = rec["file"], -1
        for _ in range(20):
            await asyncio.sleep(0.5)
            try:
                size = os.path.getsize(f)
            except OSError:
                continue
            if size == last and size > 44:
                ev = self.mapper.recording_event(rec["linkedid"], f)
                if ev:
                    self.publish([ev])
                return
            last = size

    # ------------------------------------------------------------------ callbacks
    async def _place_callback(self, cb: Dict[str, Any]):
        await asyncio.sleep(float(self.cfg.get("callback_delay", 12)))
        st_ev = Event(type="call.callback.placed", source="inbound", call_id=cb["call_id"], system=self.mapper.system,
                      direction="inbound", tenant=cb["tenant"], queue=cb["queue"], ani=cb["number"], dnis=cb["did"],
                      data={"queue": cb["queue"], "attempt": 1, "callback_number": cb["number"]})
        self.publish([st_ev])
        try:
            await self.ami.action("Originate", Channel=f"Local/{cb['number']}@cb-callee/n", Context="cb-connect",
                                  Exten="s", Priority="1", Async="true", Timeout=20000,
                                  CallerID=f"callback <{cb['number']}>",
                                  Variable=[f"CB_TENANT={cb['tenant']}", f"CB_DID={cb['did']}", f"CB_ORIG={cb['linkedid']}",
                                            f"QNAME={cb['queue']}", "PATIENCE=180"])
        except Exception:
            log.exception("callback originate failed")

    # ------------------------------------------------------------------ agents
    async def login_agents(self, only: Optional[List[str]] = None):
        for a in T.AGENTS:
            if only and a["id"] not in only:
                continue
            await self.ami.command(f"devstate change Custom:a{a['id']} NOT_INUSE")
            for pen, q in enumerate(a["queues"]):
                await self.ami.action("QueueAdd", Queue=q, Interface=f"Local/{a['id']}@agent-sim/n",
                                      StateInterface=f"Custom:a{a['id']}", MemberName=a["name"], Penalty=pen,
                                      Paused="false")

    async def snapshot_agents(self):
        """Publish the current member state of every queue (after a bridge restart the AMI stays quiet for members that
        are already logged in, so the store would otherwise never learn about them)."""
        r = await self.ami.action("QueueStatus")
        for m in r.get("events", []):
            if m.get("Event") == "QueueMember":
                m = dict(m, Event="QueueMemberAdded" if m.get("Paused") == "1" else "QueueMemberStatus")
                self.publish(self.mapper.feed(m))

    async def logout_agents(self, only: Optional[List[str]] = None):
        for a in T.AGENTS:
            if only and a["id"] not in only:
                continue
            for q in a["queues"]:
                await self.ami.action("QueueRemove", Queue=q, Interface=f"Local/{a['id']}@agent-sim/n")

    async def pause_agent(self, agent: str, reason: str = "Break", paused: bool = True):
        a = T.agent_by_id(agent)
        for q in a["queues"]:
            await self.ami.action("QueuePause", Interface=f"Local/{agent}@agent-sim/n", Paused="true" if paused else "false",
                                  Queue=q, Reason=reason)

    async def originate_caller(self, *, did: str, ani: str, script: List[tuple], patience: int, name: str = "") -> Dict[str, str]:
        """Place one simulated inbound call through the fake carrier. script = [(delay_s, digits), ...]."""
        sc = "&".join(f"{d}:{x}" for d, x in script) if script else ""
        return await self.ami.action("Originate", Channel=f"PJSIP/{did}@labpstn", Context="fake-caller", Exten="s",
                                     Priority="1", Async="true", Timeout=15000, CallerID=f'"{name or ani}" <{ani}>',
                                     Variable=[f"SCRIPT={sc}", f"SCRIPT_N={len(script)}", f"PATIENCE={patience}"])

    # ------------------------------------------------------------------ lifecycle
    async def connect(self):
        host = self.cfg.get("ami_host", "127.0.0.1")
        port = int(self.cfg.get("ami_port", 5038))
        self.ami = AMIClient(host, port, self.env["IVR_AMI_USER"], self.env["IVR_AMI_SECRET"], on_event=self._on_ami)
        await self.ami.connect()
        return self

    async def heartbeat(self):
        while True:
            try:
                self.hb_path.write_text(json.dumps({"pid": os.getpid(), "ts": time.time(), "started": self.started,
                                                    "published": self.published, "agi_served": self.agi.served,
                                                    "ami_connected": bool(self.ami and self.ami.connected.is_set()),
                                                    "mapper": self.mapper.stats}))
            except Exception:
                pass
            await asyncio.sleep(3)

    async def serve(self, login: bool = True):
        await self.agi.start()
        while True:
            try:
                await self.connect()
                log.info("AMI connected; AGI on %s:%s", self.agi.host, self.agi.port)
                await self.ami.command(f"dialplan set global FORCE_HOURS {self.cfg.get('hours', 'auto')}")
                await self.ami.command(f"dialplan set global SIM_TALK_MIN {int(self.cfg.get('talk_min', 8))}")
                await self.ami.command(f"dialplan set global SIM_TALK_MAX {int(self.cfg.get('talk_max', 25))}")
                if login:
                    await self.login_agents()
                await self.snapshot_agents()
                hb = asyncio.ensure_future(self.heartbeat())
                await self.ami.closed.wait()
                hb.cancel()
            except Exception as e:
                log.warning("AMI unavailable (%s); retrying", e)
            await asyncio.sleep(3)
