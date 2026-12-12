"""Minimal asyncio Asterisk Manager Interface client (no third-party dependency).

Parses the ``Key: Value`` blocks into dicts, correlates ``Action`` responses by ActionID, and hands every event to a
callback. Localhost only; the secret comes from the caller (mode-600 credentials file), never from this file.
"""
from __future__ import annotations

import asyncio
import itertools
import logging
from typing import Any, Awaitable, Callable, Dict, List, Optional

log = logging.getLogger(__name__)
Msg = Dict[str, str]


class AMIError(RuntimeError):
    pass


def parse_block(text: str) -> Msg:
    msg: Msg = {}
    for line in text.split("\r\n"):
        if ": " in line:
            k, v = line.split(": ", 1)
            msg[k] = v
        elif line.endswith(":"):
            msg[line[:-1]] = ""
    return msg


class AMIClient:
    def __init__(self, host: str, port: int, user: str, secret: str,
                 on_event: Optional[Callable[[Msg], Any]] = None):
        self.host, self.port, self.user, self.secret = host, int(port), user, secret
        self.on_event = on_event
        self._r: Optional[asyncio.StreamReader] = None
        self._w: Optional[asyncio.StreamWriter] = None
        self._ids = itertools.count(1)
        self._wait: Dict[str, asyncio.Future] = {}
        self._collect: Dict[str, List[Msg]] = {}
        self._task: Optional[asyncio.Task] = None
        self.connected = asyncio.Event()
        self.closed = asyncio.Event()

    async def connect(self, timeout: float = 10):
        self._r, self._w = await asyncio.wait_for(asyncio.open_connection(self.host, self.port), timeout)
        banner = await asyncio.wait_for(self._r.readline(), timeout)
        if not banner.startswith(b"Asterisk Call Manager"):
            raise AMIError(f"unexpected AMI banner {banner!r}")
        self._task = asyncio.ensure_future(self._reader())
        r = await self.action("Login", Username=self.user, Secret=self.secret, Events="on")
        if r.get("Response") != "Success":
            raise AMIError(f"AMI login failed: {r.get('Message')}")
        self.connected.set()
        return self

    async def _reader(self):
        buf = b""
        try:
            while True:
                chunk = await self._r.read(65536)
                if not chunk:
                    break
                buf += chunk
                while b"\r\n\r\n" in buf:
                    block, buf = buf.split(b"\r\n\r\n", 1)
                    self._dispatch(parse_block(block.decode("utf-8", "replace")))
        except (asyncio.CancelledError, ConnectionError):
            pass
        finally:
            self.connected.clear()
            self.closed.set()
            for f in self._wait.values():
                if not f.done():
                    f.set_exception(AMIError("AMI connection closed"))

    def _dispatch(self, m: Msg):
        aid = m.get("ActionID")
        if "Response" in m and aid in self._wait:
            fut = self._wait[aid]
            if m.get("EventList") == "start":      # list-style response: collect until *Complete
                self._collect[aid] = []
                return
            if not fut.done():
                fut.set_result(m)
            return
        if "Event" in m:
            if aid in self._collect:
                if m.get("EventList") == "Complete":
                    fut = self._wait.get(aid)
                    if fut and not fut.done():
                        fut.set_result({"Response": "Success", "events": self._collect.pop(aid)})
                else:
                    self._collect[aid].append(m)
                return
            if self.on_event:
                try:
                    res = self.on_event(m)
                    if asyncio.iscoroutine(res):
                        asyncio.ensure_future(res)
                except Exception:   # a bad handler never kills the connection
                    log.exception("AMI event handler failed for %s", m.get("Event"))

    async def action(self, name: str, timeout: float = 15, **fields) -> Msg:
        aid = f"vk{next(self._ids)}"
        fut = asyncio.get_event_loop().create_future()
        self._wait[aid] = fut
        lines = [f"Action: {name}", f"ActionID: {aid}"]
        for k, v in fields.items():
            if isinstance(v, (list, tuple)):          # repeated headers, e.g. Variable
                lines += [f"{k}: {x}" for x in v]
            elif v is not None:
                lines.append(f"{k.replace('_', '-') if k in ('Early_Media',) else k}: {v}")
        self._w.write(("\r\n".join(lines) + "\r\n\r\n").encode())
        await self._w.drain()
        try:
            return await asyncio.wait_for(fut, timeout)
        finally:
            self._wait.pop(aid, None)
            self._collect.pop(aid, None)

    async def command(self, cmd: str) -> str:
        r = await self.action("Command", Command=cmd)
        return r.get("Output", "") or "\n".join(f"{k}: {v}" for k, v in r.items())

    async def close(self):
        if self._w:
            try:
                await self.action("Logoff", timeout=2)
            except Exception:
                pass
            self._w.close()
        if self._task:
            self._task.cancel()
