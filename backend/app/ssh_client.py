"""Transports that execute allowlisted `herdr agent` commands.

`SSHHerdrTransport` keeps one persistent asyncssh session to the lab server,
serialises commands, health-checks it and reconnects on failure.
`MockHerdrTransport` reproduces the same JSON envelopes so the whole app and
the PWA can run on a laptop or in CI with no lab server at all.

Neither transport accepts a shell string from callers: the only input is
(subcommand, argv), and the command line is assembled by
``Settings.remote_command`` after the allowlist and quoting checks.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Sequence

from .config import Settings

log = logging.getLogger("herdr_relay.transport")


class TransportError(RuntimeError):
    """The SSH session could not deliver the command."""


@dataclass
class CommandResult:
    stdout: str = ""
    stderr: str = ""
    returncode: int = 0

    @classmethod
    def ok(cls, payload: dict[str, Any]) -> "CommandResult":
        return cls(stdout=json.dumps(payload, ensure_ascii=False), returncode=0)

    @classmethod
    def error(cls, code: str, message: str = "") -> "CommandResult":
        return cls(
            stdout="",
            stderr=json.dumps({"error": {"code": code, "message": message}}),
            returncode=1,
        )


class SSHHerdrTransport:
    """One persistent SSH connection, reconnected and health-checked."""

    name = "ssh"

    def __init__(self, settings: Settings):
        self.settings = settings
        self._conn: Any = None
        self._lock = asyncio.Lock()

    async def _connect(self) -> Any:
        import asyncssh

        if not self.settings.ssh_host:
            raise TransportError("SSH_HOST is not configured")
        kwargs: dict[str, Any] = {
            "host": self.settings.ssh_host,
            "port": int(self.settings.ssh_port),
            "username": self.settings.ssh_user or None,
            "connect_timeout": float(self.settings.ssh_connect_timeout_s),
            "keepalive_interval": 30,
            "keepalive_count_max": 3,
        }
        if self.settings.ssh_key_path:
            kwargs["client_keys"] = [self.settings.ssh_key_path]
            kwargs["preferred_auth"] = "publickey"
        if self.settings.ssh_known_hosts:
            kwargs["known_hosts"] = self.settings.ssh_known_hosts
        else:
            # Convenient for a first run on a home relay; set SSH_KNOWN_HOSTS
            # once the lab server key is verified.
            kwargs["known_hosts"] = None
        log.info("ssh: connecting to %s:%s", self.settings.ssh_host, self.settings.ssh_port)
        self._conn = await asyncssh.connect(**kwargs)
        return self._conn

    async def _ensure_connected(self) -> Any:
        if self._conn is None:
            await self._connect()
        return self._conn

    async def _drop(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
                await conn.wait_closed()
            except Exception:  # pragma: no cover - best effort close
                pass

    async def run(
        self,
        subcommand: str,
        args: Sequence[str],
        timeout: float | None = None,
    ) -> CommandResult:
        command = self.settings.remote_command(subcommand, args)
        timeout = float(timeout or self.settings.command_timeout_s)
        last_error: Exception | None = None
        async with self._lock:
            for attempt in (1, 2):
                try:
                    conn = await self._ensure_connected()
                    completed = await asyncio.wait_for(
                        conn.run(command, check=False), timeout=timeout
                    )
                    return CommandResult(
                        stdout=(completed.stdout or ""),
                        stderr=(completed.stderr or ""),
                        returncode=int(getattr(completed, "exit_status", 0) or 0),
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # asyncssh errors and timeouts
                    last_error = exc
                    log.warning("ssh: command failed (attempt %s): %s", attempt, exc)
                    await self._drop()
            raise TransportError(f"herdr command failed over SSH: {last_error}")

    async def healthcheck(self) -> tuple[bool, str]:
        try:
            result = await self.run("list", [], timeout=10)
        except Exception as exc:
            return False, str(exc)
        if result.returncode != 0:
            return False, (result.stderr or "herdr agent list failed").strip()
        return True, "ok"

    async def close(self) -> None:
        async with self._lock:
            await self._drop()


@dataclass
class _MockAgent:
    pane_id: str
    kind: str
    status: str
    title: str
    cwd: str
    name: str | None = None
    lines: list[str] = field(default_factory=list)
    queue: list[str] = field(default_factory=list)

    def info(self) -> dict[str, Any]:
        return {
            "pane_id": self.pane_id,
            "name": self.name,
            "agent": self.kind,
            "agent_status": self.status,
            "title": self.title,
            "display_agent": self.title,
            "cwd": self.cwd,
            "workspace_id": self.pane_id.split(":")[0],
            "tab_id": self.pane_id.split(":")[0] + ":t1",
            "focused": self.pane_id == "w1:p1",
            "interactive_ready": self.status in {"idle", "done"},
        }


class MockHerdrTransport:
    """A deterministic in-memory Herdr for local development and tests.

    Reads advance a scripted output queue, so a working agent produces one new
    chat message per poll and then settles to `done` — the same rhythm the real
    relay sees over SSH.
    """

    name = "mock"

    def __init__(self, settings: Settings | None = None):
        self.settings = settings
        self._lock = asyncio.Lock()
        self.read_count = 0
        self.prompt_count = 0
        self.key_count = 0
        self._agents: dict[str, _MockAgent] = {
            "reviewer": _MockAgent(
                pane_id="w1:p1",
                name="reviewer",
                kind="claude",
                status="working",
                title="Review auth middleware",
                cwd="/home/lab/projects/api",
                lines=[
                    "$ claude",
                    "✻ Reviewing src/auth/middleware.ts",
                    "  - session refresh path",
                    "  - token rotation on 401",
                    "  - tests: 3 failing",
                ],
                queue=[
                    "  ↳ opening src/auth/session.ts",
                    "  ↳ reading tests/auth.test.ts (412 lines)",
                    "✓ tests pass: 18/18",
                ],
            ),
            "builder": _MockAgent(
                pane_id="w1:p2",
                name="builder",
                kind="codex",
                status="blocked",
                title="Deploy staging build",
                cwd="/home/lab/projects/api",
                lines=[
                    "$ codex",
                    "Build succeeded in 42.1s",
                    "",
                    "Deploy to staging now? (y/N)",
                ],
            ),
            "docs": _MockAgent(
                pane_id="w1:p3",
                name="docs",
                kind="gemini",
                status="done",
                title="API reference pass",
                cwd="/home/lab/projects/api/docs",
                lines=[
                    "$ gemini",
                    "✓ docs/api.md updated (12 sections)",
                    "✓ all cross-links resolve",
                ],
            ),
            "scratch": _MockAgent(
                pane_id="w2:p1",
                name=None,
                kind="copilot",
                status="idle",
                title="Scratch shell",
                cwd="/home/lab",
                lines=["$ copilot", "Ready."],
            ),
        }

    # ------------------------------------------------------------- internals
    def _resolve(self, target: str) -> _MockAgent | None:
        for agent in self._agents.values():
            if agent.name == target or agent.pane_id == target:
                return agent
        return None

    def _list_payload(self) -> dict[str, Any]:
        return {
            "id": "cli:agent:list",
            "result": {"agents": [agent.info() for agent in self._agents.values()]},
        }

    def _read_payload(self, agent: _MockAgent) -> dict[str, Any]:
        if agent.queue:
            agent.lines.append(agent.queue.pop(0))
            if not agent.queue and agent.status == "working":
                agent.status = "done"
        return {
            "id": "cli:agent:read",
            "result": {
                "read": {
                    "text": "\n".join(agent.lines) + "\n",
                    "source": "recent-unwrapped",
                    "pane_id": agent.pane_id,
                }
            },
        }

    # ------------------------------------------------------------------- API
    async def run(
        self,
        subcommand: str,
        args: Sequence[str],
        timeout: float | None = None,
    ) -> CommandResult:
        async with self._lock:
            if subcommand == "list":
                self.read_count += 0  # list is not a read
                return CommandResult.ok(self._list_payload())
            if subcommand == "read":
                self.read_count += 1
                agent = self._resolve(args[0] if args else "")
                if agent is None:
                    return CommandResult.error("agent_not_found", "no such agent")
                return CommandResult.ok(self._read_payload(agent))
            if subcommand == "prompt":
                self.prompt_count += 1
                if len(args) < 2:
                    return CommandResult.error("invalid_params", "prompt text missing")
                agent = self._resolve(args[0])
                if agent is None:
                    return CommandResult.error("agent_not_found", "no such agent")
                if agent.status == "blocked":
                    return CommandResult.error(
                        "agent_blocked", "agent is waiting for an answer"
                    )
                text = args[1]
                agent.status = "working"
                agent.lines.append(f"› {text.splitlines()[0][:120]}")
                agent.queue = [
                    "  applying changes…",
                    "  running tests…",
                    "✓ done",
                ]
                return CommandResult.ok(
                    {
                        "id": "cli:agent:prompt",
                        "result": {"agent": agent.info()},
                    }
                )
            if subcommand == "send-keys":
                self.key_count += 1
                if len(args) < 2:
                    return CommandResult.error("invalid_params", "key missing")
                agent = self._resolve(args[0])
                if agent is None:
                    return CommandResult.error("agent_not_found", "no such agent")
                key = args[1]
                if key == "enter":
                    if agent.status == "blocked":
                        agent.lines.append("> approved")
                        agent.status = "working"
                        agent.queue = [
                            "  continuing: deploy staging",
                            "  uploading build (18 MB)…",
                            "✓ deploy finished: staging.example",
                        ]
                    else:
                        agent.lines.append("> enter")
                elif key == "esc":
                    agent.status = "idle"
                    agent.lines.append("esc — cancelled by user")
                elif key == "ctrl+c":
                    agent.status = "idle"
                    agent.lines.append("^C — interrupted")
                else:
                    return CommandResult.error("invalid_key", f"unsupported key {key}")
                return CommandResult.ok(
                    {
                        "id": "cli:agent:send-keys",
                        "result": {"agent": agent.info()},
                    }
                )
            return CommandResult.error("command_not_allowed", subcommand)

    async def healthcheck(self) -> tuple[bool, str]:
        return True, "mock"

    async def close(self) -> None:
        return None

    # ------------------------------------------------------- test utilities
    def add_output(self, target: str, text: str) -> None:
        """Append a line to a mock agent from a test."""
        agent = self._resolve(target)
        if agent is None:
            raise KeyError(target)
        agent.lines.append(text)

    def snapshot(self) -> dict[str, Any]:
        return {
            "reads": self.read_count,
            "prompts": self.prompt_count,
            "keys": self.key_count,
            "agents": {a.name or a.pane_id: a.status for a in self._agents.values()},
            "at": time.time(),
        }


def create_transport(settings: Settings) -> Any:
    if settings.relay_mode == "mock":
        return MockHerdrTransport(settings)
    return SSHHerdrTransport(settings)
