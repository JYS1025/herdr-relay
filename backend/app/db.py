"""SQLite (WAL) local cache: agent snapshots and incremental message history.

The phone reads history from this database, never from the lab server, so a
chat opens instantly and survives a dropped SSH/KVPN session.  Agent output is
stored as deltas: each poll appends only what is new compared with the previous
terminal read, and an identical read inserts nothing.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Tuple

from .herdr import HerdrAgent, diff_append, split_chunks

SCHEMA_VERSION = 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
    id TEXT PRIMARY KEY,
    name TEXT,
    display_name TEXT NOT NULL,
    pane_id TEXT NOT NULL,
    server TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    raw_status TEXT,
    kind TEXT,
    title TEXT,
    cwd TEXT,
    workspace_id TEXT,
    tab_id TEXT,
    focused INTEGER NOT NULL DEFAULT 0,
    interactive_ready INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id TEXT NOT NULL,
    role TEXT NOT NULL,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at REAL NOT NULL,
    dedupe_key TEXT UNIQUE
);

CREATE INDEX IF NOT EXISTS messages_agent_id_idx ON messages (agent_id, id);

CREATE TABLE IF NOT EXISTS agent_state (
    agent_id TEXT PRIMARY KEY,
    last_text TEXT NOT NULL DEFAULT '',
    seq INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id TEXT,
    kind TEXT NOT NULL,
    detail TEXT,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS push_subscriptions (
    endpoint TEXT PRIMARY KEY,
    p256dh TEXT NOT NULL,
    auth TEXT NOT NULL,
    created_at REAL NOT NULL
);
"""


def _row_to_message(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "agent_id": row["agent_id"],
        "role": row["role"],
        "kind": row["kind"],
        "content": row["content"],
        "created_at": row["created_at"],
    }


def _row_to_agent(row: sqlite3.Row, preview: bool = False) -> dict[str, Any]:
    agent = {
        "id": row["id"],
        "name": row["name"],
        "display_name": row["display_name"],
        "pane_id": row["pane_id"],
        "server": row["server"] or "",
        "status": row["status"],
        "raw_status": row["raw_status"],
        "kind": row["kind"],
        "title": row["title"],
        "cwd": row["cwd"],
        "workspace_id": row["workspace_id"],
        "tab_id": row["tab_id"],
        "focused": bool(row["focused"]),
        "interactive_ready": bool(row["interactive_ready"]),
        "updated_at": row["updated_at"],
    }
    if preview:
        keys = row.keys()
        agent["preview_text"] = row["preview_text"] if "preview_text" in keys else None
        agent["preview_role"] = row["preview_role"] if "preview_role" in keys else None
        agent["preview_at"] = row["preview_at"] if "preview_at" in keys else None
    return agent


class Database:
    """Thread-safe wrapper around one SQLite connection in WAL mode."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.path), check_same_thread=False, timeout=30.0
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(SCHEMA)
            self._migrate()
            self._conn.execute(
                "INSERT INTO meta (key, value) VALUES ('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(SCHEMA_VERSION),),
            )
            self._conn.commit()

    def _migrate(self) -> None:
        """Bring a schema-1 cache from a single-server install forward in place."""
        columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(agents)").fetchall()
        }
        if "server" not in columns:
            self._conn.execute(
                "ALTER TABLE agents ADD COLUMN server TEXT NOT NULL DEFAULT ''"
            )

    # ------------------------------------------------------------------ setup
    @property
    def journal_mode(self) -> str:
        with self._lock:
            row = self._conn.execute("PRAGMA journal_mode").fetchone()
        return str(row[0]).lower() if row else ""

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ----------------------------------------------------------------- agents
    def upsert_agents(
        self,
        agents: Iterable[HerdrAgent],
        now: float | None = None,
        servers_ok: set[str] | None = None,
    ) -> Tuple[list[dict[str, Any]], list[str]]:
        """Store a snapshot; return (changed agents, removed agent ids).

        A non-empty snapshot is authoritative **for the servers that answered**:
        agents that are no longer in `herdr agent list` on those servers (closed
        pane, renamed agent) are removed so the phone does not keep stale rooms.
        A server that failed to answer keeps its cached rooms (``servers_ok``),
        and an empty snapshot never wipes the cache.
        """
        now = time.time() if now is None else now
        changed: list[dict[str, Any]] = []
        incoming = list(agents)
        with self._lock:
            for agent in incoming:
                existing = self._conn.execute(
                    "SELECT status, display_name, title FROM agents WHERE id = ?",
                    (agent.id,),
                ).fetchone()
                self._conn.execute(
                    """
                    INSERT INTO agents (id, name, display_name, pane_id, server, status,
                        raw_status, kind, title, cwd, workspace_id, tab_id,
                        focused, interactive_ready, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        name = excluded.name,
                        display_name = excluded.display_name,
                        pane_id = excluded.pane_id,
                        server = excluded.server,
                        status = excluded.status,
                        raw_status = excluded.raw_status,
                        kind = excluded.kind,
                        title = excluded.title,
                        cwd = excluded.cwd,
                        workspace_id = excluded.workspace_id,
                        tab_id = excluded.tab_id,
                        focused = excluded.focused,
                        interactive_ready = excluded.interactive_ready,
                        updated_at = excluded.updated_at
                    """,
                    (
                        agent.id,
                        agent.name,
                        agent.display_name,
                        agent.pane_id,
                        agent.server,
                        agent.status,
                        agent.raw_status,
                        agent.kind,
                        agent.title,
                        agent.cwd,
                        agent.workspace_id,
                        agent.tab_id,
                        int(agent.focused),
                        int(agent.interactive_ready),
                        now,
                    ),
                )
                if (
                    existing is None
                    or existing["status"] != agent.status
                    or existing["display_name"] != agent.display_name
                    or existing["title"] != agent.title
                ):
                    changed.append(agent.to_dict())

            removed: list[str] = []
            if incoming:
                keep = {agent.id for agent in incoming}
                for row in self._conn.execute("SELECT id, server FROM agents").fetchall():
                    if row["id"] in keep:
                        continue
                    if servers_ok is not None and (row["server"] or "") not in servers_ok:
                        continue  # that server did not answer; keep its cache
                    removed.append(row["id"])
                removed.sort()
                for agent_id in removed:
                    self._conn.execute("DELETE FROM agents WHERE id = ?", (agent_id,))
            self._conn.commit()
        return changed, removed

    def list_agents(self) -> list[dict[str, Any]]:
        """Agents ordered worst-status-first, each with its latest message preview.

        The preview is what a conversation list shows under the name: the last
        line of terminal output, the last prompt, or an approval event.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT a.*, m.content AS preview_text, m.role AS preview_role, "
                "m.created_at AS preview_at FROM agents a "
                "LEFT JOIN messages m ON m.id = ("
                "SELECT id FROM messages WHERE agent_id = a.id ORDER BY id DESC LIMIT 1) "
                "ORDER BY CASE a.status "
                "WHEN 'blocked' THEN 0 WHEN 'working' THEN 1 WHEN 'done' THEN 2 ELSE 3 END, "
                "a.updated_at DESC, a.display_name"
            ).fetchall()
        return [_row_to_agent(row, preview=True) for row in rows]

    def get_agent(self, agent_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM agents WHERE id = ?", (agent_id,)
            ).fetchone()
        return _row_to_agent(row) if row else None

    def agent_route(self, agent_id: str) -> tuple[str, str] | None:
        """(server, herdr target) for one cached agent id, or None if unknown.

        The target is the herdr name or pane id — never the relay's own id,
        which carries a server prefix once more than one server is watched.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT server, name, pane_id FROM agents WHERE id = ?", (agent_id,)
            ).fetchone()
        if row is None:
            return None
        return ((row["server"] or ""), (row["name"] or row["pane_id"] or agent_id))

    def server_names(self) -> list[str]:
        """Distinct server labels currently in the cache, for the API/UI."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT server FROM agents WHERE server != '' ORDER BY server"
            ).fetchall()
        return [str(row[0]) for row in rows]

    def set_agent_status(
        self, agent_id: str, status: str, raw_status: str, now: float | None = None
    ) -> bool:
        now = time.time() if now is None else now
        with self._lock:
            cur = self._conn.execute(
                "UPDATE agents SET status = ?, raw_status = ?, updated_at = ? "
                "WHERE id = ? AND status != ?",
                (status, raw_status, now, agent_id, status),
            )
            self._conn.commit()
            return cur.rowcount > 0

    # --------------------------------------------------------------- messages
    def add_message(
        self,
        agent_id: str,
        role: str,
        kind: str,
        content: str,
        now: float | None = None,
        dedupe_key: str | None = None,
    ) -> dict[str, Any] | None:
        now = time.time() if now is None else now
        if role not in {"user", "agent", "system"}:
            raise ValueError(f"invalid message role: {role!r}")
        if not content or not content.strip():
            return None
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO messages
                    (agent_id, role, kind, content, created_at, dedupe_key)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (agent_id, role, kind, content, now, dedupe_key),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                return None
            row = self._conn.execute(
                "SELECT * FROM messages WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
        return _row_to_message(row) if row else None

    def ingest_output(
        self, agent_id: str, text: str, now: float | None = None
    ) -> list[dict[str, Any]]:
        """Append only the new tail of a terminal read; returns inserted messages."""
        now = time.time() if now is None else now
        with self._lock:
            row = self._conn.execute(
                "SELECT last_text, seq FROM agent_state WHERE agent_id = ?",
                (agent_id,),
            ).fetchone()
            previous = row["last_text"] if row else ""
            seq = (row["seq"] if row else 0)
            delta = diff_append(previous, text)
            if not delta.strip():
                return []
            seq += 1
            self._conn.execute(
                """
                INSERT INTO agent_state (agent_id, last_text, seq, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(agent_id) DO UPDATE SET
                    last_text = excluded.last_text,
                    seq = excluded.seq,
                    updated_at = excluded.updated_at
                """,
                (agent_id, text, seq, now),
            )
            inserted: list[dict[str, Any]] = []
            for index, chunk in enumerate(split_chunks(delta)):
                digest = hashlib.sha1(chunk.encode("utf-8", "replace")).hexdigest()[:16]
                cur = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO messages
                        (agent_id, role, kind, content, created_at, dedupe_key)
                    VALUES (?, 'agent', 'output', ?, ?, ?)
                    """,
                    (agent_id, chunk, now, f"{agent_id}:d{seq}:{index}:{digest}"),
                )
                if cur.rowcount:
                    inserted.append(
                        {
                            "id": cur.lastrowid,
                            "agent_id": agent_id,
                            "role": "agent",
                            "kind": "output",
                            "content": chunk,
                            "created_at": now,
                        }
                    )
            self._conn.commit()
        return inserted

    def messages(
        self,
        agent_id: str,
        limit: int = 200,
        before_id: int | None = None,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 1000))
        with self._lock:
            if before_id:
                rows = self._conn.execute(
                    """
                    SELECT * FROM (
                        SELECT * FROM messages
                        WHERE agent_id = ? AND id < ?
                        ORDER BY id DESC LIMIT ?
                    ) ORDER BY id ASC
                    """,
                    (agent_id, int(before_id), limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM (
                        SELECT * FROM messages
                        WHERE agent_id = ?
                        ORDER BY id DESC LIMIT ?
                    ) ORDER BY id ASC
                    """,
                    (agent_id, limit),
                ).fetchall()
        return [_row_to_message(row) for row in rows]

    def has_more(self, agent_id: str, before_id: int) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM messages WHERE agent_id = ? AND id < ? LIMIT 1",
                (agent_id, int(before_id)),
            ).fetchone()
        return row is not None

    def count_messages(self, agent_id: str | None = None) -> int:
        with self._lock:
            if agent_id is None:
                row = self._conn.execute("SELECT COUNT(*) FROM messages").fetchone()
            else:
                row = self._conn.execute(
                    "SELECT COUNT(*) FROM messages WHERE agent_id = ?", (agent_id,)
                ).fetchone()
        return int(row[0]) if row else 0

    def last_agent_output(self, agent_id: str) -> str | None:
        """The newest agent output for a room, for a notification body.

        Notifications are built from what a poll already stored: the watcher
        must never issue a `read` just to fill in a body line.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT content FROM messages WHERE agent_id = ? AND role = 'agent' "
                "ORDER BY id DESC LIMIT 1",
                (agent_id,),
            ).fetchone()
        return str(row["content"]) if row else None

    # ----------------------------------------------------------------- events
    def record_event(
        self, agent_id: str | None, kind: str, detail: Any, now: float | None = None
    ) -> None:
        now = time.time() if now is None else now
        payload = detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                "INSERT INTO events (agent_id, kind, detail, created_at) "
                "VALUES (?, ?, ?, ?)",
                (agent_id, kind, payload, now),
            )
            self._conn.commit()

    def record_approval(
        self, agent_id: str, action: str, key: str, now: float | None = None
    ) -> dict[str, Any] | None:
        label = {"approve": "Approve (Enter)", "cancel": "Cancel (Esc)", "stop": "Stop (Ctrl+C)"}.get(
            action, f"Key sent: {key}"
        )
        message = self.add_message(
            agent_id,
            role="system",
            kind="approval",
            content=label,
            now=now,
        )
        self.record_event(agent_id, "approval", {"action": action, "key": key}, now=now)
        return message

    # ------------------------------------------------------- push subscriptions
    def add_push_subscription(
        self,
        endpoint: str,
        p256dh: str,
        auth: str,
        now: float | None = None,
    ) -> bool:
        """Store a browser subscription; True when the endpoint is new.

        The same phone re-subscribes with the same endpoint after a permission
        toggle, so an existing row is refreshed in place (its ``created_at``
        stays, which keeps the row's age honest).
        """
        now = time.time() if now is None else now
        with self._lock:
            existing = self._conn.execute(
                "SELECT 1 FROM push_subscriptions WHERE endpoint = ?", (endpoint,)
            ).fetchone()
            self._conn.execute(
                """
                INSERT INTO push_subscriptions (endpoint, p256dh, auth, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(endpoint) DO UPDATE SET
                    p256dh = excluded.p256dh,
                    auth = excluded.auth
                """,
                (endpoint, p256dh, auth, now),
            )
            self._conn.commit()
        return existing is None

    def remove_push_subscription(self, endpoint: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,)
            )
            self._conn.commit()
            return cur.rowcount > 0

    def push_subscriptions(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT endpoint, p256dh, auth, created_at FROM push_subscriptions "
                "ORDER BY created_at"
            ).fetchall()
        return [
            {
                "endpoint": row["endpoint"],
                "p256dh": row["p256dh"],
                "auth": row["auth"],
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def count_push_subscriptions(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM push_subscriptions"
            ).fetchone()
        return int(row[0]) if row else 0

    # ------------------------------------------------------------------ stats
    def stats(self) -> dict[str, Any]:
        with self._lock:
            agents = self._conn.execute("SELECT COUNT(*) FROM agents").fetchone()[0]
            messages = self._conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            subscriptions = self._conn.execute(
                "SELECT COUNT(*) FROM push_subscriptions"
            ).fetchone()[0]
        return {
            "agents": int(agents),
            "messages": int(messages),
            "subscriptions": int(subscriptions),
            "journal_mode": self.journal_mode,
        }
