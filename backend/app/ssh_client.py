"""Transports that execute allowlisted `herdr agent` commands.

`MultiSSHHerdrTransport` keeps one persistent asyncssh session **per configured
server**, serialises commands on each session, health-checks them and
reconnects on failure; every call names the server it is for.  A single
`SSH_HOST` maps to a one-entry pool, which is how the relay still behaves when
only one machine is configured.

`MockHerdrTransport` reproduces the same JSON envelopes — across two scripted
machines — so the whole app and the PWA can run on a laptop or in CI with no lab
server at all.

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

from .config import DEFAULT_MOCK_SERVERS, ServerSpec, Settings, parse_mock_servers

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
    """One persistent SSH connection to one host, reconnected and health-checked."""

    name = "ssh"

    def __init__(self, settings: Settings, server: ServerSpec | None = None):
        self.settings = settings
        self.server = server
        self._conn: Any = None
        self._lock = asyncio.Lock()

    @property
    def label(self) -> str:
        return self.server.label if self.server else (self.settings.ssh_host or "server")

    @property
    def host(self) -> str:
        return self.server.host if self.server else self.settings.ssh_host

    @property
    def port(self) -> int:
        return self.server.port if self.server else int(self.settings.ssh_port)

    @property
    def user(self) -> str:
        if self.server and self.server.user:
            return self.server.user
        return self.settings.ssh_user

    async def _connect(self) -> Any:
        import asyncssh

        if not self.host:
            raise TransportError("SSH_HOST is not configured")
        kwargs: dict[str, Any] = {
            "host": self.host,
            "port": int(self.port),
            "username": self.user or None,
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
        log.info("ssh: connecting to %s (%s:%s)", self.label, self.host, self.port)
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
        server: str | None = None,
    ) -> CommandResult:
        """Run one allowlisted command on this transport's own host.

        ``server`` is accepted for a uniform transport API; this class is bound
        to a single host, so it cannot be misrouted.
        """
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
                    log.warning(
                        "ssh: %s command failed (attempt %s): %s", self.label, attempt, exc
                    )
                    await self._drop()
            raise TransportError(
                f"herdr command failed over SSH on {self.label}: {last_error}"
            )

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


class MultiSSHHerdrTransport:
    """An SSH session pool, one session per configured server."""

    name = "ssh"

    def __init__(self, settings: Settings):
        self.settings = settings
        self._pool: dict[str, SSHHerdrTransport] = {}
        self._lock = asyncio.Lock()

    def server_labels(self) -> list[str]:
        labels = self.settings.server_labels
        if not labels:
            raise TransportError("SSH_HOST or SSH_HOSTS is not configured")
        return labels

    def _spec(self, label: str | None) -> ServerSpec:
        specs = {spec.label: spec for spec in self.settings.servers}
        if not specs:
            raise TransportError("SSH_HOST or SSH_HOSTS is not configured")
        key = label or next(iter(specs))
        spec = specs.get(key)
        if spec is None:
            raise TransportError(f"unknown server: {key!r}")
        return spec

    async def _transport(self, label: str | None) -> SSHHerdrTransport:
        spec = self._spec(label)
        async with self._lock:
            transport = self._pool.get(spec.label)
            if transport is None:
                transport = SSHHerdrTransport(self.settings, spec)
                self._pool[spec.label] = transport
            return transport

    async def run(
        self,
        subcommand: str,
        args: Sequence[str],
        timeout: float | None = None,
        server: str | None = None,
    ) -> CommandResult:
        transport = await self._transport(server)
        return await transport.run(subcommand, args, timeout=timeout)

    async def healthcheck(self) -> tuple[bool, str]:
        if not self.settings.servers:
            return False, "SSH_HOST or SSH_HOSTS is not configured"
        ok_all = True
        details: list[str] = []
        for spec in self.settings.servers:
            transport = await self._transport(spec.label)
            ok, detail = await transport.healthcheck()
            ok_all = ok_all and ok
            details.append(f"{spec.label}: {detail}")
        return ok_all, "; ".join(details)

    async def close(self) -> None:
        async with self._lock:
            pool = list(self._pool.values())
            self._pool = {}
        for transport in pool:
            await transport.close()


@dataclass
class _MockAgent:
    pane_id: str
    kind: str
    status: str
    title: str
    cwd: str
    name: str | None = None
    server: str = ""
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
            "server": self.server,
            "workspace_id": self.pane_id.split(":")[0],
            "tab_id": self.pane_id.split(":")[0] + ":t1",
            "focused": self.pane_id == "w1:p1",
            "interactive_ready": self.status in {"idle", "done"},
        }


def _mock_agents(labels: list[str]) -> list[_MockAgent]:
    """Two machines: node one runs the API crew, node two the training jobs.

    With a single label everything lands on that one machine, which is how the
    relay behaves when only one server is configured.
    """
    primary = labels[0]
    secondary = labels[1] if len(labels) > 1 else labels[0]
    return [
        _MockAgent(
            server=primary,
            pane_id="w1:p1",
            name="reviewer",
            kind="claude",
            status="working",
            title="Review auth middleware",
            cwd="/home/lab/projects/api",
            lines=[
                "$ claude",
                "✻ Reviewing middleware",
                "  - session refresh path",
                "  - token rotation on 401",
                "  - tests: 3 failing",
            ],
            queue=[
                "  ↳ session.ts",
                "  ↳ auth.test.ts (412 lines)",
                "✓ tests pass: 18/18",
            ],
        ),
        _MockAgent(
            server=primary,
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
        _MockAgent(
            server=primary,
            pane_id="w1:p3",
            name="docs",
            kind="gemini",
            status="done",
            title="API reference pass",
            cwd="/home/lab/projects/api/docs",
            # Markdown, a table and a fenced block: the chat renderer's fixture.
            lines=[
                "$ gemini",
                "✓ docs/api.md updated (12 sections)",
                "",
                "## API reference · v2",
                "",
                "| 엔드포인트 | 메서드 | 상태 |",
                "| --- | --- | --- |",
                "| /agents | GET | 완료 |",
                "| /agents/{id}/prompt | POST | 완료 |",
                "| /agents/{id}/keys | POST | 검토 중 |",
                "",
                "### 인증 미들웨어",
                "",
                "```python",
                'async def require_token(request, x_relay_token=""):',
                '    header = x_relay_token or request.headers.get("authorization", "")',
                '    if header.lower().startswith("bearer "):',
                "        header = header[7:]",
                "    if not secrets.compare_digest(settings.relay_token, header):",
                "        raise HTTPException(status_code=401)",
                "```",
                "",
                "- 세션 갱신 경로 정리",
                "- 401에서 토큰 회전",
                "> 남은 작업: cross-link 검증",
            ],
        ),
        _MockAgent(
            server=secondary,
            pane_id="w1:p1",
            name="trainer",
            kind="codex",
            status="working",
            title="Sweep 12 · cifar10",
            cwd="/home/lab/jobs/sweep",
            lines=[
                "$ codex",
                "▶ sweep 12/40 · lr=3e-4 · bs=128",
                "  epoch 3 · loss 0.412 · acc 0.891",
            ],
            queue=[
                "  epoch 4 · loss 0.398 · acc 0.904",
                "✓ run 12 finished · best 0.913",
            ],
        ),
        _MockAgent(
            server=secondary,
            pane_id="w1:p2",
            name="eval",
            kind="claude",
            status="blocked",
            title="Promote run 12?",
            cwd="/home/lab/jobs/sweep",
            lines=[
                "$ claude",
                "Benchmarks: 41/44 pass · 3 regressions",
                "",
                "Promote run 12 to prod? (y/N)",
            ],
        ),
        _MockAgent(
            server=secondary,
            pane_id="w2:p1",
            name=None,
            kind="copilot",
            status="idle",
            title="Scratch shell",
            cwd="/home/lab",
            lines=["$ copilot", "Ready."],
        ),
    ]


class MockHerdrTransport:
    """A deterministic in-memory Herdr for local development and tests.

    Reads advance a scripted output queue, so a working agent produces one new
    chat message per poll and then settles to `done` — the same rhythm the real
    relay sees over SSH.  ``MOCK_SERVERS`` decides how many machines exist.
    """

    name = "mock"

    def __init__(self, settings: Settings | None = None):
        self.settings = settings
        self._lock = asyncio.Lock()
        self.read_count = 0
        self.prompt_count = 0
        self.key_count = 0
        self.calls: list[dict[str, Any]] = []
        labels = parse_mock_servers(settings.mock_servers) if settings else list(
            DEFAULT_MOCK_SERVERS.split(",")
        )
        self.server_names = labels
        agents = _mock_agents(labels)
        self._agents: dict[str, _MockAgent] = {
            f"{agent.server}:{agent.name or agent.pane_id}": agent for agent in agents
        }

    # ------------------------------------------------------------- internals
    def server_labels(self) -> list[str]:
        return list(self.server_names)

    def _resolve(self, target: str, server: str | None = None) -> _MockAgent | None:
        matches = [
            agent
            for agent in self._agents.values()
            if agent.name == target or agent.pane_id == target
        ]
        if server:
            matches = [agent for agent in matches if agent.server == server]
        return matches[0] if len(matches) == 1 else None

    def _list_payload(self, server: str | None = None) -> dict[str, Any]:
        agents = [
            agent.info()
            for agent in self._agents.values()
            if server is None or agent.server == server
        ]
        return {"id": "cli:agent:list", "result": {"agents": agents}}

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
        server: str | None = None,
    ) -> CommandResult:
        async with self._lock:
            self.calls.append(
                {"subcommand": subcommand, "args": list(args), "server": server}
            )
            if subcommand == "list":
                return CommandResult.ok(self._list_payload(server))
            if subcommand == "read":
                self.read_count += 1
                agent = self._resolve(args[0] if args else "", server)
                if agent is None:
                    return CommandResult.error("agent_not_found", "no such agent")
                return CommandResult.ok(self._read_payload(agent))
            if subcommand == "prompt":
                self.prompt_count += 1
                if len(args) < 2:
                    return CommandResult.error("invalid_params", "prompt text missing")
                agent = self._resolve(args[0], server)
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
                agent = self._resolve(args[0], server)
                if agent is None:
                    return CommandResult.error("agent_not_found", "no such agent")
                key = args[1]
                if key == "enter":
                    if agent.status == "blocked":
                        agent.lines.append("✓ approved")
                        agent.status = "working"
                        agent.queue = [
                            "  continuing: deploy staging",
                            "  uploading build (18 MB)…",
                            "✓ deploy finished: staging.example",
                        ]
                    else:
                        agent.lines.append("› enter")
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
        return True, "mock · " + ", ".join(self.server_names)

    async def close(self) -> None:
        return None

    # ------------------------------------------------------- test utilities
    def add_output(self, target: str, text: str, server: str | None = None) -> None:
        """Append a line to a mock agent from a test."""
        agent = self._resolve(target, server)
        if agent is None:
            raise KeyError(target)
        agent.lines.append(text)

    def snapshot(self) -> dict[str, Any]:
        return {
            "reads": self.read_count,
            "prompts": self.prompt_count,
            "keys": self.key_count,
            "agents": {
                f"{agent.server}:{agent.name or agent.pane_id}": agent.status
                for agent in self._agents.values()
            },
            "at": time.time(),
        }


def create_transport(settings: Settings) -> Any:
    if settings.relay_mode == "mock":
        return MockHerdrTransport(settings)
    return MultiSSHHerdrTransport(settings)
