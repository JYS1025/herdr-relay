"""Typed wrapper around the `herdr agent` CLI and its JSON responses.

Tested against the Herdr CLI reference (herdr.dev/tui/docs/cli-reference):
``herdr agent list`` returns ``{"result": {"agents": [AgentInfo, ...]}}`` and
``herdr agent read`` returns ``{"result": {"read": {"text": "..."}}}``.
Parsing is deliberately tolerant of a bare list or an ``ok/result`` envelope so
a CLI update does not silently break the relay.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, replace
from typing import Any, Iterable, Sequence

from .config import (
    Settings,
    validate_key,
    validate_target,
)

log = logging.getLogger("herdr_relay.herdr")

UI_STATUSES = ("working", "blocked", "done", "idle")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


class HerdrError(RuntimeError):
    """An error reported by the herdr CLI itself (not by the transport)."""

    def __init__(self, code: str, message: str = "", raw: Any = None):
        super().__init__(message or code)
        self.code = code
        self.message = message
        self.raw = raw

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message}


@dataclass(frozen=True)
class AgentListing:
    """One snapshot across all servers, and which servers answered.

    ``servers_ok`` lets the cache prune only servers that really replied: a
    machine that timed out keeps its last known rooms instead of losing them.
    """

    agents: list[HerdrAgent]
    servers: list[str]
    servers_ok: set[str]

    @property
    def multi_server(self) -> bool:
        return len([label for label in self.servers if label]) > 1


@dataclass(frozen=True)
class HerdrAgent:
    id: str
    pane_id: str
    status: str  # working | blocked | done | idle
    raw_status: str = "idle"
    name: str | None = None
    kind: str | None = None
    title: str | None = None
    cwd: str | None = None
    workspace_id: str | None = None
    tab_id: str | None = None
    server: str = ""
    focused: bool = False
    interactive_ready: bool = False
    updated_at: float = 0.0

    @property
    def display_name(self) -> str:
        return self.name or self.title or self.pane_id

    @property
    def target(self) -> str:
        """What `herdr agent <cmd>` takes on the far side (name or pane id)."""
        return self.name or self.pane_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "display_name": self.display_name,
            "pane_id": self.pane_id,
            "status": self.status,
            "raw_status": self.raw_status,
            "kind": self.kind,
            "title": self.title,
            "cwd": self.cwd,
            "workspace_id": self.workspace_id,
            "tab_id": self.tab_id,
            "server": self.server,
            "focused": self.focused,
            "interactive_ready": self.interactive_ready,
            "updated_at": self.updated_at,
        }


_STATUS_ALIASES = {
    "working": "working",
    "busy": "working",
    "running": "working",
    "blocked": "blocked",
    "waiting": "blocked",
    "done": "done",
    "complete": "done",
    "completed": "done",
    "idle": "idle",
    "ready": "idle",
    "unknown": "idle",
}


def normalize_status(raw: str | None) -> tuple[str, str]:
    value = str(raw or "idle").strip().lower()
    return _STATUS_ALIASES.get(value, "idle"), value


def clean_terminal_text(text: str) -> str:
    """Strip ANSI escapes and normalise newlines from a terminal read."""
    if not text:
        return ""
    cleaned = _ANSI_RE.sub("", text.replace("\x00", ""))
    return cleaned.replace("\r\n", "\n").replace("\r", "\n")


def _loads(raw: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not isinstance(raw, str):
        return raw
    text = raw.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _result_payload(raw: Any) -> Any:
    data = _loads(raw)
    if isinstance(data, dict):
        if "result" in data:
            return data["result"]
        if "error" in data:
            return data
    return data


def parse_error(raw_stdout: str, raw_stderr: str) -> HerdrError | None:
    """Return a HerdrError when the CLI printed an error envelope."""
    for raw in (raw_stderr, raw_stdout):
        if not raw:
            continue
        data = _loads(raw)
        if isinstance(data, dict) and "error" in data:
            err = data["error"]
            if isinstance(err, dict):
                code = str(err.get("code") or err.get("kind") or "herdr_error")
                message = str(err.get("message") or err.get("detail") or "")
            else:
                code = str(err)
                message = ""
            return HerdrError(code, message, raw=data)
    return None


def parse_agent_list(
    raw: Any, now: float = 0.0, default_server: str = ""
) -> list[HerdrAgent]:
    payload = _result_payload(raw)
    if isinstance(payload, dict):
        items = payload.get("agents", payload.get("items"))
    else:
        items = payload
    if not isinstance(items, list):
        return []

    agents: list[HerdrAgent] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        pane_id = str(item.get("pane_id") or item.get("paneId") or "").strip()
        name = item.get("name")
        name = str(name).strip() if name else None
        legacy_agent = item.get("agent")
        kind = str(item.get("kind") or legacy_agent or "").strip() or None
        agent_id = name or pane_id
        if not agent_id:
            continue
        status, raw_status = normalize_status(
            item.get("agent_status") or item.get("status")
        )
        title = (
            item.get("title")
            or item.get("display_agent")
            or item.get("terminal_title_stripped")
            or item.get("terminal_title")
        )
        server = str(item.get("server") or default_server or "").strip()
        agents.append(
            HerdrAgent(
                id=agent_id,
                pane_id=pane_id or agent_id,
                status=status,
                raw_status=raw_status,
                name=name,
                kind=kind,
                title=str(title).strip() if title else None,
                cwd=item.get("cwd") or item.get("foreground_cwd"),
                workspace_id=item.get("workspace_id"),
                tab_id=item.get("tab_id"),
                server=server,
                focused=bool(item.get("focused", False)),
                interactive_ready=bool(item.get("interactive_ready", False)),
                updated_at=now,
            )
        )
    return sort_agents(agents)


def sort_agents(agents: Iterable[HerdrAgent]) -> list[HerdrAgent]:
    """Blocked first, then working, done, idle; stable within a status."""
    order = {"blocked": 0, "working": 1, "done": 2, "idle": 3}
    return sorted(
        agents,
        key=lambda a: (
            order.get(a.status, 9),
            a.server or "",
            a.updated_at and -a.updated_at,
            a.workspace_id or "",
            a.tab_id or "",
            a.pane_id,
        ),
    )


def parse_read(raw: Any) -> str:
    """Extract terminal text from `herdr agent read` output."""
    payload = _result_payload(raw)
    if isinstance(payload, dict):
        read = payload.get("read")
        if isinstance(read, dict):
            return clean_terminal_text(str(read.get("text") or ""))
        text = payload.get("text")
        if isinstance(text, str):
            return clean_terminal_text(text)
        return ""
    if isinstance(payload, str):
        return clean_terminal_text(payload)
    return ""


def parse_agent(raw: Any, now: float = 0.0, default_server: str = "") -> HerdrAgent | None:
    payload = _result_payload(raw)
    if isinstance(payload, dict) and isinstance(payload.get("agent"), dict):
        parsed = parse_agent_list(
            {"agents": [payload["agent"]]}, now=now, default_server=default_server
        )
        return parsed[0] if parsed else None
    return None


def diff_append(previous: str, current: str) -> str:
    """Return the part of ``current`` not already present at the end of ``previous``.

    ``read --source recent --lines N`` returns a rolling terminal window, so the
    new read may (a) start with the old text (plain append), (b) equal a suffix
    of the old text (nothing new), (c) contain the old text somewhere after its
    top was trimmed, or (d) be trimmed at the top and appended at the bottom.
    The overlap scan only tests line boundaries, which keeps it cheap and makes
    every stored delta start on a line boundary.
    """
    old = clean_terminal_text(previous or "")
    new = clean_terminal_text(current or "")
    if not new:
        return ""
    if not old:
        return new
    if new == old:
        return ""
    if new.startswith(old):
        return new[len(old):]
    if new.endswith(old):
        return ""
    if new in old:
        return ""
    index = new.find(old)
    if index >= 0:
        return new[index + len(old):]

    # Trimmed at the top and appended at the bottom: find the longest prefix of
    # `new` that is a suffix of `old`, testing only line boundaries.
    candidates = [match.end() for match in re.finditer("\n", new)]
    candidates = [pos for pos in candidates if pos <= len(old)]
    for pos in reversed(candidates[:400]):
        if pos and old.endswith(new[:pos]):
            return new[pos:]
    return new


def split_chunks(text: str, limit: int = 3500) -> list[str]:
    """Split a delta into message-sized chunks without dropping characters."""
    text = text.rstrip()
    if not text:
        return []
    chunks: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(text[: cut + 1].rstrip("\n"))
        text = text[cut + 1 :]
    chunks.append(text)
    return [chunk for chunk in chunks if chunk.strip()]


class HerdrClient:
    """Semantic operations on top of a validated transport.

    One relay watches every configured server.  A transport announces its
    servers with ``server_labels()``; ``list_agents`` reads each of them and
    every other operation names the server it belongs to, so a prompt for
    ``gpu-node-02`` never lands on ``gpu-node-01``.
    """

    def __init__(self, transport: Any, settings: Settings):
        self.transport = transport
        self.settings = settings

    async def list_agents(self) -> AgentListing:
        labels = [str(label) for label in self.transport.server_labels()]
        agents: list[HerdrAgent] = []
        ok: set[str] = set()
        failure: Exception | None = None
        now = time.time()
        for label in labels:
            try:
                result = await self.transport.run("list", [], server=label)
                error = _error_from(result)
                if error:
                    raise error
                agents.extend(
                    parse_agent_list(result.stdout, now=now, default_server=label)
                )
                ok.add(label)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # one unreachable server must not hide the rest
                log.warning("herdr list failed on %s: %s", label or "server", exc)
                failure = failure or exc
        if not ok:
            raise failure or HerdrError(
                "list_failed", "herdr agent list failed on every server"
            )
        listing = AgentListing(agents=agents, servers=labels, servers_ok=ok)
        if listing.multi_server:
            # Two machines often run agents with the same name ("reviewer").
            # The id is the relay's key — DB row, chat URL, WebSocket room — so
            # it carries the server whenever more than one server is watched.
            # A single-server relay keeps the bare name, as it always has.
            agents = [replace(agent, id=f"{agent.server}:{agent.id}") for agent in agents]
        return AgentListing(
            agents=sort_agents(agents), servers=labels, servers_ok=ok
        )

    async def read(self, target: str, server: str | None = None) -> str:
        target = validate_target(target)
        args: Sequence[str] = [
            target,
            "--source",
            "recent-unwrapped",
            "--lines",
            str(int(self.settings.herdr_read_lines)),
        ]
        result = await self.transport.run("read", list(args), server=server)
        error = _error_from(result)
        if error:
            raise error
        return parse_read(result.stdout)

    async def prompt(
        self, target: str, text: str, server: str | None = None
    ) -> HerdrAgent | None:
        target = validate_target(target)
        if not isinstance(text, str) or not text.strip():
            raise ValueError("prompt text is empty")
        if "\x00" in text:
            raise ValueError("prompt text contains a NUL byte")
        if len(text) > self.settings.max_prompt_chars:
            raise ValueError(
                f"prompt is longer than {self.settings.max_prompt_chars} characters"
            )
        result = await self.transport.run("prompt", [target, text], server=server)
        error = _error_from(result)
        if error:
            raise error
        return parse_agent(result.stdout, now=time.time(), default_server=server or "")

    async def send_key(
        self, target: str, action: str, server: str | None = None
    ) -> str:
        target = validate_target(target)
        key = validate_key(action)
        result = await self.transport.run("send-keys", [target, key], server=server)
        error = _error_from(result)
        if error:
            raise error
        return key


def _error_from(result: Any) -> HerdrError | None:
    if getattr(result, "returncode", 0) == 0:
        return None
    error = parse_error(
        getattr(result, "stdout", ""), getattr(result, "stderr", "")
    )
    if error:
        return error
    stderr = (getattr(result, "stderr", "") or "").strip()
    return HerdrError("herdr_command_failed", stderr or "herdr command failed")


def apply_status(agent: HerdrAgent, status: str, now: float) -> HerdrAgent:
    normalized, raw = normalize_status(status)
    return replace(agent, status=normalized, raw_status=raw, updated_at=now)
