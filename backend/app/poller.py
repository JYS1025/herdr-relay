"""On-demand polling and WebSocket fan-out.

The lab server is only touched while a phone has a WebSocket open:
`agent list` at a light interval, and `agent read` only for the room(s) being
viewed.  With no clients connected the loop sleeps and issues no SSH commands.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from .config import Settings
from .db import Database
from .herdr import HerdrClient, HerdrError

log = logging.getLogger("herdr_relay.poller")


class LiveHub:
    """Tracks open WebSockets per agent room and for the agent list."""

    def __init__(self) -> None:
        self._rooms: dict[str, set[Any]] = {}
        self._list_sockets: set[Any] = set()
        self._lock = asyncio.Lock()

    async def join_room(self, agent_id: str, ws: Any) -> None:
        async with self._lock:
            self._rooms.setdefault(agent_id, set()).add(ws)

    async def leave_room(self, agent_id: str, ws: Any) -> None:
        async with self._lock:
            sockets = self._rooms.get(agent_id)
            if not sockets:
                return
            sockets.discard(ws)
            if not sockets:
                self._rooms.pop(agent_id, None)

    async def join_list(self, ws: Any) -> None:
        async with self._lock:
            self._list_sockets.add(ws)

    async def leave_list(self, ws: Any) -> None:
        async with self._lock:
            self._list_sockets.discard(ws)

    def room_ids(self) -> list[str]:
        return list(self._rooms)

    def room_clients(self, agent_id: str) -> int:
        return len(self._rooms.get(agent_id, ()))

    def has_list_subscribers(self) -> bool:
        return bool(self._list_sockets)

    def has_clients(self) -> bool:
        return bool(self._rooms or self._list_sockets)

    def stats(self) -> dict[str, Any]:
        return {
            "rooms": {agent_id: len(sockets) for agent_id, sockets in self._rooms.items()},
            "list_clients": len(self._list_sockets),
        }

    async def broadcast_room(self, agent_id: str, payload: dict[str, Any]) -> None:
        async with self._lock:
            sockets = list(self._rooms.get(agent_id, ()))
        dead = []
        for ws in sockets:
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        if dead:
            async with self._lock:
                room = self._rooms.get(agent_id)
                if room:
                    for ws in dead:
                        room.discard(ws)
                    if not room:
                        self._rooms.pop(agent_id, None)

    async def broadcast_list(self, payload: dict[str, Any]) -> None:
        async with self._lock:
            sockets = list(self._list_sockets)
        dead = []
        for ws in sockets:
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        if dead:
            async with self._lock:
                for ws in dead:
                    self._list_sockets.discard(ws)


class Poller:
    def __init__(
        self,
        settings: Settings,
        client: HerdrClient,
        db: Database,
        hub: LiveHub,
    ) -> None:
        self.settings = settings
        self.client = client
        self.db = db
        self.hub = hub
        self.poll_count = 0
        self.list_count = 0
        self.last_poll_at: float | None = None
        self.last_error: str | None = None
        self.server_status: dict[str, bool] = {}
        self._last_list_at = 0.0
        self._statuses: dict[str, str] = {}
        self._task: asyncio.Task[None] | None = None

    # ------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="herdr-relay-poller")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def _run(self) -> None:
        interval = max(self.settings.poll_interval_ms, 20) / 1000
        while True:
            try:
                if self.hub.has_clients():
                    await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # keep the loop alive across SSH hiccups
                self.last_error = f"{type(exc).__name__}: {exc}"
                log.warning("poll loop error: %s", self.last_error)
            await asyncio.sleep(interval)

    # ------------------------------------------------------------------ work
    async def tick(self) -> None:
        now = time.time()
        rooms = self.hub.room_ids()
        list_interval = max(self.settings.list_refresh_ms, 200) / 1000

        if not rooms:
            if self.hub.has_list_subscribers() and now - self._last_list_at >= list_interval:
                await self.refresh_agents()
            return

        if (
            not self._statuses
            or now - self._last_list_at >= list_interval
        ):
            await self.refresh_agents()

        for agent_id in rooms:
            await self.poll_agent(agent_id)

        self.poll_count += 1
        self.last_poll_at = time.time()

    async def refresh_agents(self) -> list[dict[str, Any]]:
        try:
            listing = await self.client.list_agents()
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            raise
        agents = listing.agents
        _changed, removed = self.db.upsert_agents(agents, servers_ok=listing.servers_ok)
        self.list_count += 1
        self._last_list_at = time.time()
        self.last_error = None
        self.server_status = {
            label: label in listing.servers_ok for label in listing.servers
        }

        status_changed = []
        for agent in agents:
            previous = self._statuses.get(agent.id)
            self._statuses[agent.id] = agent.status
            if previous is not None and previous != agent.status:
                status_changed.append(agent.to_dict())

        snapshot = self.db.list_agents()
        if (status_changed or removed) and self.hub.has_list_subscribers():
            await self.hub.broadcast_list({"type": "agents", "agents": snapshot})
        for agent in status_changed:
            await self.hub.broadcast_room(agent["id"], {"type": "agent", "agent": agent})
        return snapshot

    async def poll_agent(self, agent_id: str, refresh_list: bool = False) -> list[dict[str, Any]]:
        """Read one viewed room once, store the delta, and push it to clients."""
        if refresh_list:
            await self.refresh_agents()
        route = self.db.agent_route(agent_id)
        server, target = route if route else (None, agent_id)
        try:
            text = await self.client.read(target, server=server)
        except HerdrError as exc:
            self.last_error = f"{exc.code}: {exc.message}"
            agent = self.db.get_agent(agent_id)
            if agent:
                await self.hub.broadcast_room(
                    agent_id,
                    {"type": "error", "agent_id": agent_id, "error": exc.to_dict()},
                )
            return []

        messages = self.db.ingest_output(agent_id, text)
        self.last_poll_at = time.time()
        self.last_error = None
        agent = self.db.get_agent(agent_id)
        if messages:
            await self.hub.broadcast_room(
                agent_id,
                {
                    "type": "message",
                    "agent_id": agent_id,
                    "agent": agent,
                    "messages": messages,
                },
            )
            # Keep the conversation-list snippet moving while the user is in a room.
            if self.hub.has_list_subscribers():
                await self.hub.broadcast_list(
                    {"type": "agents", "agents": self.db.list_agents()}
                )
        return messages

    def stats(self) -> dict[str, Any]:
        return {
            "poll_interval_ms": self.settings.poll_interval_ms,
            "list_refresh_ms": self.settings.list_refresh_ms,
            "poll_count": self.poll_count,
            "list_count": self.list_count,
            "last_poll_at": self.last_poll_at,
            "last_error": self.last_error,
            "servers": dict(self.server_status),
            "hub": self.hub.stats(),
        }
