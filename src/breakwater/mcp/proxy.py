"""The MCP endpoint: one address in front of many servers.

The official SDK speaks the protocol, including header checks and older clients. This module decides
who may do what, in this order: token, rate limit, policy, scope, unchanged tool, guard, audit log, call.
The guard (guard/guard.py) then sees the result before the caller does.
"""

import asyncio
import hashlib
import logging
import os
import time
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import asyncpg
import msgspec
from mcp import MCPError
from mcp.server.lowlevel import Server
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import CallToolRequestParams, CallToolResult, ListToolsResult, Tool
from opentelemetry import trace
from redis.exceptions import RedisError

from breakwater.audit import chain
from breakwater.audit.chain import canonical_json
from breakwater.authz.oauth import Caller, InvalidToken, KeysUnavailable, TokenVerifier
from breakwater.authz.policy import Policy, PolicyStore
from breakwater.config import McpConfig
from breakwater.core.errors import GatewayError
from breakwater.db import bounded
from breakwater.guard.guard import Check, Guard
from breakwater.guard.pii import Redactor
from breakwater.guard.rules import Rules
from breakwater.guard.session import read_meta
from breakwater.limits.lease import LeasedBucket, Limit, connect
from breakwater.mcp.registry import public_name, split_name, tool_hash
from breakwater.mcp.upstream import OutcomeUnknown, Unavailable, Upstream
from breakwater.transport.rest import ClientGone, read_body

log = logging.getLogger("breakwater.mcp")
tracer = trace.get_tracer("breakwater")

CALLER = "breakwater.caller"
MAX_LOGGED = 32_768  # characters of arguments
MAX_DEPTH = 100
MAX_BODY = 2 * 2**20  # it is checked in one go, and the other callers of this worker wait meanwhile
INVALID_REQUEST, INTERNAL, REFUSED, LIMITED, UPSTREAM = -32600, -32603, -32001, -32002, -32003


@dataclass(frozen=True)
class Refusal:
    reason: str  # goes to the audit log
    message: str  # goes to the caller
    scope: str | None = None  # what to ask the authorization server for, when that would help


class Withheld(Exception):
    """The tool ran, but the guard could not check what it returned."""


class McpApp:
    def __init__(self, cfg: McpConfig, pool: asyncpg.Pool) -> None:
        self._cfg, self._pool = cfg, pool
        parts = urlsplit(cfg.resource)
        self._endpoint = parts.path or "/"
        self._metadata = "/.well-known/oauth-protected-resource" + parts.path.rstrip("/")
        self._metadata_url = f"{parts.scheme}://{parts.netloc}{self._metadata}"
        self.paths = {self._endpoint, self._metadata}
        self._tokens = TokenVerifier(cfg.issuer, cfg.resource, cfg.jwks_url, cfg.tenant_claim)
        self._policies = PolicyStore(pool)
        self._redis = connect(os.environ[cfg.redis_url_env])
        self._guard = Guard(cfg.guard, self._redis) if cfg.guard else None
        self._limit = Limit(cfg.rate, cfg.burst, cfg.batch)
        self._buckets: dict[str, LeasedBucket] = {}
        self.upstreams = {name: Upstream(name, c) for name, c in cfg.servers.items()}
        self._server: Server[Any] = Server(
            "breakwater", on_list_tools=self._list_tools, on_call_tool=self._call_tool
        )
        self._http = self._server.streamable_http_app(
            streamable_http_path=self._endpoint,
            stateless_http=True,  # any worker can answer any request
            transport_security=TransportSecuritySettings(
                validate_host=False,  # DNS rebinding needs ambient credentials; a bearer token is not one
                allowed_origins=cfg.allowed_origins,
            ),
        )
        self._running: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._writing: set[asyncio.Task[None]] = set()  # results still on their way to the audit log

    async def start(self) -> None:
        for u in self.upstreams.values():
            u.start()
        started = asyncio.Event()

        async def run() -> None:  # the SDK's task group must be entered and left by the same task
            async with self._server.session_manager.run():
                started.set()
                await self._stop.wait()

        self._running = asyncio.create_task(run())
        await started.wait()

    async def stop(self) -> None:
        self._stop.set()
        if self._running:
            await self._running
        await asyncio.gather(*self._writing)
        await asyncio.gather(*(u.stop() for u in self.upstreams.values()))
        await self._redis.aclose()
        if self._guard:
            self._guard.close()

    # --- HTTP: everything that has its own status code ---

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["path"] == self._metadata:
            return await _json(send, 200, {
                "resource": self._cfg.resource,
                "authorization_servers": [self._cfg.issuer],
                "bearer_methods_supported": ["header"],
            })  # fmt: skip
        headers = dict(scope["headers"])
        kind, _, token = headers.get(b"authorization", b"").decode("latin-1").partition(" ")
        if kind.lower() != "bearer" or not token.strip():
            return await self._refuse_token(send, None)
        try:
            caller = await self._tokens.verify(token.strip())
        except InvalidToken as e:
            log.info("token refused: %s", e)
            return await self._refuse_token(send, "invalid_token")
        except KeysUnavailable:
            return await _rpc_error(send, 503, None, INTERNAL, "cannot check tokens right now")
        wait = await self._bucket(caller.tenant).acquire()
        if wait is not None:
            retry = [(b"retry-after", str(max(1, round(wait))).encode())]
            return await _rpc_error(send, 429, None, LIMITED, "rate limit reached", retry)
        if scope["method"] == "POST":
            try:
                body = await read_body(receive, MAX_BODY)
                named = _called_tool(body)
            except ClientGone:
                return
            except GatewayError as e:
                return await _rpc_error(send, e.status, None, INVALID_REQUEST, e.message)
            receive = _replay(body, receive)
            # Scope problems need HTTP 403, which the SDK cannot send from inside a tool handler. The
            # handler decides again on what the SDK parsed, so this look-ahead is not what protects.
            if named:
                request_id, name, arguments = named
                try:
                    refusal = await self._decide(caller, name, arguments)
                    if isinstance(refusal, Refusal):
                        await self._log_refusal(caller, name, arguments, refusal)
                except Unavailable as e:
                    return await _rpc_error(send, 503, request_id, UPSTREAM, str(e))
                except (asyncpg.PostgresError, OSError, TimeoutError):
                    log.exception("cannot decide or log")
                    return await _rpc_error(send, 503, request_id, INTERNAL, "cannot check access right now")
                if isinstance(refusal, Refusal):
                    challenge = 'Bearer error="insufficient_scope"'
                    if refusal.scope:
                        challenge += f', scope="{refusal.scope}"'
                    challenge += f', resource_metadata="{self._metadata_url}"'
                    extra = [(b"www-authenticate", challenge.encode())]
                    return await _rpc_error(send, 403, request_id, REFUSED, refusal.message, extra)
        scope = {**scope, CALLER: caller}
        await self._http(scope, receive, send)

    async def _refuse_token(self, send: Any, error: str | None) -> None:
        challenge = f'Bearer resource_metadata="{self._metadata_url}"'
        if error:
            challenge = f'Bearer error="{error}", resource_metadata="{self._metadata_url}"'
        await _rpc_error(
            send, 401, None, REFUSED, "a valid access token is needed",
            [(b"www-authenticate", challenge.encode())],
        )  # fmt: skip

    def _bucket(self, tenant: str) -> LeasedBucket:
        if tenant not in self._buckets:  # tenants come from signed tokens, so callers cannot invent them
            self._buckets[tenant] = LeasedBucket(self._redis, f"mcp:{tenant}", self._limit)
        return self._buckets[tenant]

    # --- decisions ---

    async def _decide(self, caller: Caller, name: str, arguments: Any) -> Refusal | Policy:
        server, tool = split_name(name)
        if "\0" in name:  # PostgreSQL cannot even look for it
            return Refusal("no_policy", "no such tool")
        policy = await bounded(self._policies.one(caller.tenant, server, tool))
        if policy is None or server not in self.upstreams:
            return Refusal("no_policy", f"{name} is not allowed")
        if policy.scope not in caller.scopes:
            return Refusal("missing_scope", f"{name} needs the scope {policy.scope}", policy.scope)
        offered = (await self.upstreams[server].tools(caller.subject)).get(tool)
        if offered is None:
            return Refusal("tool_gone", f"{server} no longer offers {tool}")
        if tool_hash(offered) != policy.tool_hash:
            return Refusal("tool_changed", f"{name} changed since it was approved")
        if policy.rules and not self._guard:
            return Refusal("guard_off", f"{name} has argument rules, but the guard is switched off")
        known = offered.input_schema.get("properties", {})
        if policy.rules and isinstance(arguments, dict) and (extra := arguments.keys() - known.keys()):
            # No rule can look at what whoever approved the tool never saw.
            return Refusal("unknown_argument", f"{name} has no argument {ascii(min(extra))[:100]}")
        return policy

    async def _append(self, tenant: str, event: dict[str, Any]) -> None:
        await bounded(chain.append(self._pool, tenant, event))

    async def _log_refusal(
        self, caller: Caller, name: str, arguments: Any, refusal: Refusal, check: Check | None = None
    ) -> None:
        log.warning("refused %s for tenant %s: %s", name[:200], caller.tenant, refusal.reason)
        await self._append(caller.tenant, {
            "type": "refusal", "subject": caller.subject, "tool": Redactor().text(name[:200]),
            "arguments": _loggable(arguments), "reason": refusal.reason,
            "asked_user": check is not None and check.approval is not None, **(check.notes if check else {}),
        })  # fmt: skip

    # --- MCP methods, called by the SDK once the message is known to be well formed ---

    async def _list_tools(self, ctx: Any, params: Any) -> ListToolsResult:
        caller: Caller = ctx.request.scope[CALLER]
        allowed = [
            p for p in await bounded(self._policies.all(caller.tenant))
            if p.scope in caller.scopes and p.server in self.upstreams
        ]  # fmt: skip
        servers = sorted({p.server for p in allowed})
        found = await asyncio.gather(
            *(self.upstreams[s].tools(caller.subject) for s in servers), return_exceptions=True
        )
        offered: dict[str, dict[str, Tool]] = {}
        for server, tools in zip(servers, found, strict=True):
            if isinstance(tools, BaseException):  # one broken server must not hide the others
                log.warning("leaving out the tools of %s: %r", server, tools)
            else:
                offered[server] = tools
        listed = []
        for p in allowed:
            tool = offered.get(p.server, {}).get(p.tool)
            if tool and tool_hash(tool) == p.tool_hash:
                listed.append(tool.model_copy(update={"name": public_name(p.server, p.tool)}))
        # Private: it depends on the caller's scopes. No lifetime: approvals can be withdrawn at any time.
        return ListToolsResult(tools=listed, ttl_ms=0, cache_scope="private")

    async def _call_tool(self, ctx: Any, params: CallToolRequestParams) -> CallToolResult:
        caller: Caller = ctx.request.scope[CALLER]
        server, tool = split_name(params.name)
        with tracer.start_as_current_span(f"execute_tool {params.name}") as span:
            span.set_attribute("gen_ai.operation.name", "execute_tool")
            span.set_attribute("gen_ai.tool.name", params.name)
            try:
                policy = await self._decide(caller, params.name, params.arguments)
                if isinstance(policy, Refusal):
                    await self._log_refusal(caller, params.name, params.arguments, policy)
                    raise MCPError(REFUSED, policy.message)
                check = None
                if self._guard:
                    check = await self._guard.before(
                        caller.tenant, caller.subject, params.name, policy.rules or Rules(),
                        params.arguments or {}, read_meta(params.meta),
                    )  # fmt: skip
                    if check.blocked:
                        await self._log_refusal(
                            caller, params.name, params.arguments, Refusal(check.blocked, ""), check
                        )
                        raise _blocked(params.name, check)
                call_id = uuid.uuid4().hex
                await self._append(caller.tenant, {
                    "type": "intent", "call_id": call_id, "subject": caller.subject, "tool": params.name,
                    "arguments": _loggable(params.arguments), **(check.notes if check else {}),
                })  # fmt: skip
            except Unavailable as e:
                raise MCPError(UPSTREAM, str(e)) from e
            except (asyncpg.PostgresError, OSError, TimeoutError, ValueError, RedisError) as e:
                log.exception("the call was not checked or logged, so it is not made")
                raise MCPError(INTERNAL, "cannot check or log this call, so it was not made") from e
            outcome, began = "cancelled", time.monotonic()
            try:
                result = await self.upstreams[server].call(caller.tenant, tool, params.arguments)
                outcome = "tool_error" if result.is_error else "ok"
                if self._guard and check:
                    try:
                        return await self._guard.after(check, params.name, result)
                    except Exception as e:
                        raise Withheld from e
                return result
            except Withheld as e:
                outcome += ", result withheld"
                log.exception("a result of %s could not be checked", params.name)
                text = f"{params.name} ran, but its result could not be checked and is withheld"
                raise MCPError(INTERNAL, text) from e
            except Unavailable as e:
                outcome = "not_sent"
                raise MCPError(UPSTREAM, str(e)) from e
            except OutcomeUnknown as e:
                outcome = "unknown"
                raise MCPError(UPSTREAM, f"{e}. It may have taken effect; it was not repeated.") from e
            except MCPError as e:
                outcome = "refused_by_server"
                if self._guard and check:
                    try:
                        checked = await self._guard.after_error(check, params.name, e)
                    except Exception as broken:
                        outcome += ", result withheld"
                        log.exception("an error of %s could not be checked", params.name)
                        text = f"{params.name} failed, and its error could not be checked and is withheld"
                        raise MCPError(INTERNAL, text) from broken
                    raise checked from e
                raise
            except Exception as e:
                outcome = "unknown"
                log.exception("call to %s failed", params.name)
                raise MCPError(UPSTREAM, f"{server} sent something that is not a valid answer") from e
            finally:
                span.set_attribute("breakwater.outcome", outcome)
                event = {
                    "type": "result", "call_id": call_id, "outcome": outcome,
                    "duration_ms": round((time.monotonic() - began) * 1000),
                    **({"detector": check.notes["detector"]} if check and "detector" in check.notes else {}),
                }  # fmt: skip
                # The caller hanging up must not stop this row from being written.
                writing = asyncio.create_task(self._log_result(caller.tenant, event))
                self._writing.add(writing)
                writing.add_done_callback(self._writing.discard)
                await asyncio.shield(writing)

    async def _log_result(self, tenant: str, event: dict[str, Any]) -> None:
        try:
            await self._append(tenant, event)
        except Exception:
            # The tool has run; failing the call now would invite a repeat. The lone intent says "unknown".
            log.exception("could not log the result of call %s", event["call_id"])


def _blocked(name: str, check: Check) -> MCPError:
    if not check.approval:
        return MCPError(REFUSED, f"{name} was blocked: {check.blocked}", {"decision": "deny"})
    # For the host application: show the user the call, and if they agree repeat it with this approval.
    data = {"decision": "ask_user", "approval": check.approval}
    return MCPError(REFUSED, f"{name} needs the user's approval: {check.blocked}", data)


def _loggable(arguments: Any) -> Any:
    """Redacted, and only a fingerprint of very long ones, which would fill the disk."""
    text = canonical_json({"": arguments})
    if len(text) <= MAX_LOGGED:
        return Redactor().value(arguments)
    return {"too_long_to_keep": len(text), "sha256": hashlib.sha256(text.encode()).hexdigest()}


def _depth(value: Any) -> int:
    """Levels of nesting, counted without recursion."""
    depth, level = 0, [value]
    while level:
        level = [
            x for v in level if isinstance(v, dict | list) for x in (v.values() if isinstance(v, dict) else v)
        ]
        depth += 1
    return depth


def _called_tool(body: bytes) -> tuple[Any, str, Any] | None:
    """Also refuses what the SDK could read differently, or the log not hold: NaN, 1e999, deep nesting."""
    try:
        message = msgspec.json.decode(body)
        if _depth(message) > MAX_DEPTH:
            raise RecursionError
        canonical_json({"": message}).encode()
        if message["method"] == "tools/call" and isinstance(message["params"]["name"], str):
            return message.get("id"), message["params"]["name"], message["params"].get("arguments")
    except RecursionError as e:
        raise GatewayError(400, "invalid_request_error", "The body is nested too deeply") from e
    except (msgspec.DecodeError, ValueError) as e:
        raise GatewayError(400, "invalid_request_error", "The body is not valid JSON") from e
    except (KeyError, TypeError):
        pass  # the SDK answers malformed messages
    return None


def _replay(body: bytes, receive: Any) -> Any:
    sent = False

    async def again() -> Any:
        nonlocal sent
        if sent:
            return await receive()  # the disconnect, when it comes
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return again


async def _json(send: Any, status: int, body: Any, extra: list[tuple[bytes, bytes]] | None = None) -> None:
    data = msgspec.json.encode(body)
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(data)).encode())]
    await send({"type": "http.response.start", "status": status, "headers": headers + (extra or [])})
    await send({"type": "http.response.body", "body": data})


async def _rpc_error(
    send: Any, status: int, request_id: Any, code: int, message: str,
    extra: list[tuple[bytes, bytes]] | None = None,
) -> None:  # fmt: skip
    error = {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}
    await _json(send, status, error, extra)
