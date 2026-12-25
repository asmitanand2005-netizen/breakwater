"""One connection to one MCP server, kept alive by a supervisor task.

A call that fails is never repeated here: the tool may already have had its effect.
"""

import asyncio
import logging
import os
import sys
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx2
from mcp import Client, ConnectionClosedError, RequestTimeoutError, StdioServerParameters
from mcp.client.streamable_http import streamable_http_client
from mcp_types import CallToolResult, Tool

from breakwater.config import McpServerConfig

log = logging.getLogger("breakwater.mcp")

LAUNCHER = str(Path(__file__).with_name("launcher.py"))
OLD_SERVER_TTL = 60.0  # servers from before the 2026-07-28 spec do not say how long a list is good for
PING_TIMEOUT = 5.0
CACHED_USERS = 1000


class Unavailable(Exception):
    """The server is not connected, so nothing was sent."""


class OutcomeUnknown(Exception):
    """The call was sent and no answer came. It may or may not have taken effect."""


@dataclass
class _Listing:
    tools: dict[str, Tool] = field(default_factory=dict)
    good_until: float = 0.0


class Upstream:
    def __init__(self, name: str, cfg: McpServerConfig) -> None:
        self.name, self._cfg = name, cfg
        self._client: Client | None = None
        self._ready, self._broken = asyncio.Event(), asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._restarts: deque[float] = deque()
        self.gave_up = False
        self._listings: OrderedDict[str | None, _Listing] = OrderedDict()  # None: shared by every user
        self._listing_locks: dict[str, asyncio.Lock] = {}

    def start(self) -> None:
        self._task = asyncio.create_task(self._supervise(), name=f"mcp-{self.name}")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    def _target(self) -> Any:
        c = self._cfg
        if c.url:
            headers = {}
            if c.credential_env:  # the gateway's own credential; the caller's token never leaves it
                headers["Authorization"] = f"Bearer {os.environ[c.credential_env]}"
            http = httpx2.AsyncClient(headers=headers, timeout=httpx2.Timeout(c.timeout, connect=10))
            return streamable_http_client(c.url, http_client=http, keep_open_on_network_error=True)
        return StdioServerParameters(
            command=sys.executable,
            args=["-I", "-S", LAUNCHER, str(c.memory_mb), *c.command],
            env={k: os.environ[k] for k in c.env},
            cwd=c.cwd,
        )

    async def _supervise(self) -> None:
        delay = 0.5
        while True:
            self._broken.clear()
            began = time.monotonic()
            try:
                async with Client(
                    self._target(), cache=None, validate_tool_results=False,
                    read_timeout_seconds=self._cfg.timeout,
                ) as client:  # fmt: skip
                    self._client = client
                    self._listings.clear()  # a restarted server may offer other tools
                    self._ready.set()
                    log.info("mcp server %s connected, protocol %s", self.name, client.protocol_version)
                    await self._broken.wait()
            except Exception as e:
                log.warning("mcp server %s: %r", self.name, e)
            finally:
                self._client = None
                self._ready.clear()
            now = time.monotonic()
            if self._cfg.command:
                self._restarts.append(now)
                while self._restarts[0] < now - self._cfg.restart_window:
                    self._restarts.popleft()
                if len(self._restarts) > self._cfg.max_restarts:
                    log.error("mcp server %s keeps failing, giving up on it", self.name)
                    self.gave_up = True
                    return
            delay = 0.5 if now - began > 60 else min(delay * 2, 30)
            await asyncio.sleep(delay)

    def _drop(self, client: Client) -> None:
        """Take a dead connection out of use at once, so no later call can pick it up."""
        if client is self._client:
            self._client = None
            self._ready.clear()
            self._broken.set()

    async def _connected(self) -> Client:
        if self.gave_up:
            raise Unavailable(f"{self.name} failed too often and was stopped")
        try:
            async with asyncio.timeout(self._cfg.connect_wait):
                await self._ready.wait()
        except TimeoutError:
            raise Unavailable(f"{self.name} is not connected") from None
        if self._client is None:
            raise Unavailable(f"{self.name} is not connected")
        return self._client

    async def tools(self, user: str) -> dict[str, Tool]:
        """The server's current tools. A list the server calls private is only reused for the same user."""
        for key in (None, user):
            if (hit := self._listings.get(key)) and time.monotonic() < hit.good_until:
                return hit.tools
        lock = self._listing_locks.setdefault(user, asyncio.Lock())
        try:
            async with lock:
                hit = self._listings.get(user)
                if hit and time.monotonic() < hit.good_until:
                    return hit.tools
                return await self._fetch_tools(user)
        finally:
            if not lock.locked():
                self._listing_locks.pop(user, None)

    async def _fetch_tools(self, user: str) -> dict[str, Tool]:
        client = await self._connected()
        tools: dict[str, Tool] = {}
        ttl, shared, cursor = float("inf"), True, None
        asked = time.monotonic()
        try:
            while True:
                page = await client.list_tools(cursor=cursor)
                tools |= {t.name: t for t in page.tools}
                told = "ttl_ms" in page.model_fields_set
                ttl = min(ttl, page.ttl_ms / 1000 if told else OLD_SERVER_TTL)
                shared = shared and page.cache_scope == "public"
                cursor = page.next_cursor
                if not cursor:
                    break
        except ConnectionClosedError as e:
            self._drop(client)
            raise Unavailable(f"{self.name} closed the connection") from e
        except RequestTimeoutError as e:
            self._drop(client)
            raise Unavailable(f"{self.name} did not list its tools in time") from e
        key = None if shared else user
        self._listings[key] = _Listing(tools, asked + ttl)
        self._listings.move_to_end(key)
        while len(self._listings) > CACHED_USERS:
            self._listings.popitem(last=False)
        return tools

    async def call(self, tool: str, arguments: dict[str, Any] | None) -> CallToolResult:
        client = await self._connected()
        try:
            return await client.call_tool(tool, arguments, read_timeout_seconds=self._cfg.timeout)
        except ConnectionClosedError as e:
            self._drop(client)
            raise OutcomeUnknown(f"{self.name} closed the connection during the call") from e
        except RequestTimeoutError as e:
            await self._restart_if_stuck(client)
            raise OutcomeUnknown(f"{self.name} did not answer within {self._cfg.timeout:g} s") from e

    async def _restart_if_stuck(self, client: Client) -> None:
        """One slow tool is no reason to kill the calls beside it. A server that answers nothing is."""
        try:
            async with asyncio.timeout(PING_TIMEOUT):
                await client.list_tools()
        except Exception:
            self._drop(client)
