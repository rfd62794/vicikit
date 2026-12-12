"""FastAGI server (asyncio): the dialplan's synchronous hooks into the platform.

``AGI(agi://127.0.0.1:4574/<name>)`` -> ``preroute`` (compliance gate), ``prerecord`` (consent gate), ``lookup``
(ANI -> synthetic CRM contact -> queue priority, screen-pop event), ``rx`` / ``outage`` / ``balance`` (self-service
data). Handlers get an ``AGI`` helper with get()/set(); results come back to the dialplan as channel variables.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable, Dict, Optional

log = logging.getLogger(__name__)


class AgiSession:
    def __init__(self, reader, writer, env: Dict[str, str]):
        self.r, self.w, self.env = reader, writer, env

    async def _cmd(self, line: str) -> str:
        self.w.write((line + "\n").encode())
        await self.w.drain()
        resp = (await self.r.readline()).decode().strip()
        return resp

    async def get(self, var: str) -> str:
        resp = await self._cmd(f"GET VARIABLE {var}")
        # 200 result=1 (value)
        if "result=1" in resp and "(" in resp:
            return resp[resp.index("(") + 1:resp.rindex(")")]
        return ""

    async def set(self, var: str, value) -> None:
        v = str(value).replace('"', "'")
        await self._cmd(f'SET VARIABLE {var} "{v}"')

    async def verbose(self, msg: str) -> None:
        await self._cmd(f'VERBOSE "{msg}" 3')


Handler = Callable[[AgiSession], Awaitable[None]]


class FastAgiServer:
    def __init__(self, host: str = "127.0.0.1", port: int = 4574):
        self.host, self.port = host, port
        self.handlers: Dict[str, Handler] = {}
        self._server: Optional[asyncio.AbstractServer] = None
        self.served = 0

    def route(self, name: str, fn: Handler):
        self.handlers[name] = fn

    async def start(self):
        self._server = await asyncio.start_server(self._client, self.host, self.port)
        return self

    async def stop(self):
        if self._server:
            self._server.close()
            await self._server.wait_closed()

    async def _client(self, reader, writer):
        env: Dict[str, str] = {}
        try:
            while True:
                line = (await reader.readline()).decode().strip()
                if not line:
                    break
                k, _, v = line.partition(": ")
                env[k] = v
            name = env.get("agi_network_script") or env.get("agi_request", "").rsplit("/", 1)[-1]
            h = self.handlers.get(name)
            sess = AgiSession(reader, writer, env)
            if h is None:
                log.warning("no AGI handler %r", name)
            else:
                await h(sess)
            self.served += 1
        except Exception:
            log.exception("AGI handler error")
        finally:
            try:
                writer.close()
            except Exception:
                pass
