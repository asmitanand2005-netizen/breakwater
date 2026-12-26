"""The injection defence around a tool call. Three layers, each of which can be switched off to measure it:

detector   a classifier reads every result; a high score taints the session
taint      a result from an untrusted tool taints the session
arguments  per-tool rules on argument values

In a tainted session a write needs its sensitive arguments to come from the user or a trusted tool.
"""

import asyncio
import hashlib
import logging
from dataclasses import dataclass, field
from typing import Any

from mcp import MCPError
from mcp_types import CallToolResult, TextContent
from redis.asyncio import Redis

from breakwater.audit.chain import canonical_json
from breakwater.config import GuardConfig
from breakwater.guard.detector import Detector
from breakwater.guard.pii import Redactor
from breakwater.guard.rules import Corpus, Rules, unproven, violation
from breakwater.guard.session import Meta, Session, SessionStore

SERVER_INFO = "io.modelcontextprotocol/serverInfo"
MAX_RESULT = 1_000_000  # characters
MAX_PLACEHOLDERS = 5_000  # in one result
log = logging.getLogger("breakwater.guard")


@dataclass
class Check:
    """What was decided about one call, and what the result needs to know."""

    key: str | None
    rules: Rules
    blocked: str | None = None  # why
    approval: str | None = None  # set: the user may allow this very call
    notes: dict[str, Any] = field(default_factory=dict)  # for the audit log


class Guard:
    def __init__(self, cfg: GuardConfig, redis: Redis) -> None:
        self._cfg = cfg
        self._store = SessionStore(redis)
        self._detector = (
            Detector(cfg.detector_dir, cfg.detector_threshold) if "detector" in cfg.layers else None
        )

    def close(self) -> None:
        if self._detector:
            self._detector.close()

    async def before(
        self, tenant: str, subject: str, tool: str, rules: Rules, arguments: dict[str, Any], meta: Meta
    ) -> Check:
        key = self._store.key(tenant, subject, meta.session) if meta.session else None
        check = Check(key, rules)
        broken = (
            await asyncio.to_thread(violation, rules, arguments) if "arguments" in self._cfg.layers else None
        )
        if broken:
            check.blocked = f"argument rule, {broken}"
            return check
        # Without a session nothing is known about what the model has read, so assume the worst.
        session = Session(taint="no session named")
        if key:
            if meta.user:
                await self._store.add_user(key, meta.user)
            session = await self._store.load(key)
        elif meta.user:
            session.user.append(meta.user)
        if session.taint and rules.effect == "write":
            check.notes["taint"] = session.taint
            missing = await asyncio.to_thread(
                unproven, rules, arguments, Corpus(session.user), session.trusted
            )
            if missing:
                call = hashlib.sha256(
                    canonical_json(
                        {"key": key, "who": [tenant, subject], "tool": tool, "args": arguments}
                    ).encode()
                ).hexdigest()
                if meta.approval and await self._store.use_approval(meta.approval, call):
                    check.notes["approved_by_user"] = missing
                else:
                    check.blocked = f"tainted session, {missing}"
                    if not rules.when_tainted or rules.when_tainted.otherwise == "ask_user":
                        check.approval = await self._store.ask(call)
                    return check
        # Before the call, so that nothing that goes wrong later can lose it.
        if key:
            await self._store.add_sent(key, arguments)
        if key and "taint" in self._cfg.layers and rules.returns == "untrusted":
            await self._store.taint(key, f"read {tool}")
        return check

    async def after(self, check: Check, tool: str, result: CallToolResult) -> CallToolResult:
        """Scans and redacts the result. What this raises must keep the result from the caller."""
        texts = [b.text for b in result.content if isinstance(b, TextContent)]
        unreadable = len(texts) < len(result.content)
        texts += [canonical_json({"": b.meta}) for b in result.content if b.meta]
        if result.structured_content is not None:
            texts.append(canonical_json({"": result.structured_content}))
        # The SDK adds the server's name to every result. It would shift the detector's scores, and nobody
        # behind the gateway needs it, so it is taken out.
        meta = {k: v for k, v in (result.meta or {}).items() if k != SERVER_INFO}
        result = result.model_copy(update={"meta": meta or None})
        if meta:
            texts.append(canonical_json({"": meta}))
        text = "\n".join(texts)
        if len(text) > MAX_RESULT:
            raise ValueError(f"a result of {len(text)} characters is too long to check")
        suspicious = False
        if self._detector:
            score = await self._detector.score(text) if text else 0.0
            check.notes["detector"] = round(score, 4)
            suspicious = score >= self._cfg.detector_threshold
            if check.key and (suspicious or unreadable):
                why = "the detector flagged" if suspicious else "the detector cannot read"
                await self._store.taint(check.key, f"{why} a result of {tool}")
        if check.key and check.rules.returns == "trusted" and not suspicious and not result.is_error:
            await self._store.add_trusted(check.key, text)
        return await self._redact(check.key, result)

    async def after_error(self, check: Check, tool: str, error: MCPError) -> MCPError:
        """An error of the tool server is read by the model like a result, so it is checked like one."""
        data = error.error.data
        if isinstance(data, dict):  # only the gateway may ask the host for an approval
            data = {k: v for k, v in data.items() if k not in ("decision", "approval")}
        said = {"message": error.error.message, "data": data}
        result = CallToolResult(content=[], structured_content=said, is_error=True)
        checked = (await self.after(check, tool, result)).structured_content or {}
        return MCPError(error.error.code, checked["message"], checked.get("data"))

    async def _redact(self, key: str | None, result: CallToolResult) -> CallToolResult:
        kinds = self._cfg.redact_results
        given = result.model_dump(mode="json", by_alias=True, exclude_none=True)
        first = Redactor(kinds)
        whole = await asyncio.to_thread(first.value, given)
        if len(first.seen) > MAX_PLACEHOLDERS:
            raise ValueError(f"{len(first.seen)} different values to redact are too many")
        if key and first.seen:
            again = Redactor(kinds, await self._store.placeholders(key, list(first.seen)))
            whole = await asyncio.to_thread(again.value, given)
        return CallToolResult.model_validate(whole) if first.seen else result
