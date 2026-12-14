"""Web Push notifications for herdr-relay.

Two halves that do not depend on each other at runtime:

* :class:`PushService` owns the VAPID keypair, the stored subscriptions and the
  delivery of one JSON payload to every registered device.  A push service that
  answers 404/410 means the browser dropped that subscription (app deleted,
  permission revoked), so the row is removed instead of retried forever.
* :class:`NotificationWatcher` (with :class:`Notifier`) is the background half.
  Every ``NOTIFY_POLL_INTERVAL`` seconds it runs the same lightweight
  ``herdr agent list`` the phone triggers and compares the statuses with the
  previous tick.  It pushes only when an agent *changes* state — into
  ``blocked`` (an agent waits for an answer) or from ``working`` to
  ``done``/``idle`` (the job finished).  ``read`` is never called: the line in
  the notification body is the output the last poll already stored.

VAPID keys come from ``VAPID_PRIVATE_KEY`` when it is set; otherwise one pair is
generated once into ``data/vapid.json`` beside the SQLite cache, so a fresh
Raspberry Pi install can turn notifications on without any key work.  A relay
whose push dependencies or keys are broken still serves the chat: push is
disabled with a reason instead of failing startup.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from .config import Settings
from .db import Database
from .herdr import clean_terminal_text

log = logging.getLogger("herdr_relay.push")

try:  # a relay without the wheel still boots; only notifications go dark
    from py_vapid import Vapid
    from pywebpush import webpush_async

    PUSH_AVAILABLE = True
    PUSH_IMPORT_ERROR = ""
except Exception as exc:  # pragma: no cover - covered by the 503 test
    Vapid = None  # type: ignore[assignment]
    webpush_async = None  # type: ignore[assignment]
    PUSH_AVAILABLE = False
    PUSH_IMPORT_ERROR = f"{type(exc).__name__}: {exc}"

#: Used when VAPID_SUBJECT is empty; push services only require a contact.
DEFAULT_VAPID_SUBJECT = "mailto:herdr-relay@localhost"
#: An endpoint is a long HTTPS URL; anything longer is not one.
ENDPOINT_MAX = 2048
#: Characters kept from the last output line for the notification body.
SUMMARY_CHARS = 110
#: Seconds one push POST may take before it counts as failed.
PUSH_TIMEOUT_S = 10.0
#: How long the push service may hold the message for an offline phone.
PUSH_TTL_S = 3600

_P256DH_RE = re.compile(r"^[A-Za-z0-9_-]{16,256}={0,2}$")
_AUTH_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}={0,2}$")
_FENCE_RE = re.compile(r"^```.*$")
_RULE_RE = re.compile(r"^:?-{3,}:?$|^\|?[\s:|-]{5,}$")

#: Title suffix per notification kind.
_TITLES = {"blocked": "승인 필요", "done": "작업 완료"}
_FALLBACK_BODY = {
    "blocked": "승인 또는 취소를 기다리고 있어요.",
    "done": "작업이 끝났어요.",
}


class PushError(RuntimeError):
    """Push could not be prepared (missing dependency, unusable keys)."""


class PushUnavailable(PushError):
    """The push library is not installed, or push was disabled by config."""


# --------------------------------------------------------------- VAPID keys


@dataclass(frozen=True)
class VapidKeys:
    """One VAPID identity: the public point for the browser, the PEM for us."""

    public_key: str
    private_key: str

    def vapid(self) -> Any:
        if Vapid is None:  # pragma: no cover - guarded by PUSH_AVAILABLE
            raise PushUnavailable("py-vapid is not installed")
        return Vapid.from_pem(self.private_key.encode("utf-8"))


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    padded = text + "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def public_key_of(private_pem: bytes) -> str:
    """The applicationServerKey the browser subscribes with (uncompressed P-256)."""
    if Vapid is None:  # pragma: no cover
        raise PushUnavailable("py-vapid is not installed")
    point = Vapid.from_pem(private_pem).public_key.public_bytes(
        Encoding.X962, PublicFormat.UncompressedPoint
    )
    return _b64url(point)


def private_pem(value: str) -> bytes:
    """Normalise VAPID_PRIVATE_KEY: a PEM block, base64 DER or a raw scalar."""
    if Vapid is None:  # pragma: no cover
        raise PushUnavailable("py-vapid is not installed")
    text = (value or "").strip().replace("\\n", "\n")
    if not text:
        raise PushError("VAPID private key is empty")
    if "BEGIN" in text:
        return Vapid.from_pem(text.encode("utf-8")).private_pem()
    normalized = text.replace("+", "-").replace("/", "_").rstrip("=")
    return Vapid.from_string(normalized).private_pem()


def _generate_keys() -> VapidKeys:
    vapid = Vapid()
    vapid.generate_keys()
    pem = bytes(vapid.private_pem())
    return VapidKeys(public_key=public_key_of(pem), private_key=pem.decode("utf-8"))


def _read_key_file(path: Path) -> VapidKeys:
    data = json.loads(path.read_text(encoding="utf-8"))
    private = str(data.get("private_key") or "")
    if not private:
        raise PushError(f"{path} has no private_key")
    pem = private_pem(private)
    public = str(data.get("public_key") or "") or public_key_of(pem)
    return VapidKeys(public_key=public, private_key=pem.decode("utf-8"))


def _write_key_file(path: Path, keys: VapidKeys) -> None:
    """Write the keypair owner-only, atomically, so a crash cannot truncate it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {
            "private_key": keys.private_key,
            "public_key": keys.public_key,
            "created_at": time.time(),
        },
        indent=2,
    )
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.replace(str(tmp), str(path))
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def load_vapid_keys(settings: Settings) -> VapidKeys:
    """Environment keys first, then ``data/vapid.json``, then generate one pair."""
    if not PUSH_AVAILABLE:
        raise PushUnavailable(f"Web Push dependency missing: {PUSH_IMPORT_ERROR}")
    configured_private = (settings.vapid_private_key or "").strip()
    configured_public = (settings.vapid_public_key or "").strip().rstrip("=")
    if configured_private:
        pem = private_pem(configured_private)
        derived = public_key_of(pem)
        if configured_public and configured_public != derived.rstrip("="):
            raise PushError(
                "VAPID_PUBLIC_KEY does not belong to VAPID_PRIVATE_KEY; "
                "clear both to let the relay generate a pair, or fix the pair"
            )
        return VapidKeys(public_key=derived, private_key=pem.decode("utf-8"))

    path = settings.vapid_key_path
    if path.exists():
        keys = _read_key_file(path)
        if configured_public and configured_public != keys.public_key.rstrip("="):
            raise PushError(
                f"VAPID_PUBLIC_KEY does not match the keypair in {path}; "
                "delete that file to generate a new pair"
            )
        return keys

    if configured_public:
        raise PushError(
            "VAPID_PUBLIC_KEY is set without VAPID_PRIVATE_KEY; the relay cannot "
            "sign a notification with a public key alone"
        )
    keys = _generate_keys()
    try:
        _write_key_file(path, keys)
        log.info("push: generated a VAPID keypair at %s", path)
    except OSError as exc:  # read-only data dir: keep the pair for this run
        log.warning("push: could not persist VAPID keys to %s: %s", path, exc)
    return keys


# ------------------------------------------------------------ notification


def summarize(text: str, limit: int = SUMMARY_CHARS) -> str:
    """The last readable line of terminal output, as a notification body."""
    cleaned = clean_terminal_text(text or "")
    for raw in reversed(cleaned.splitlines()):
        line = raw.strip()
        if not line or _FENCE_RE.match(line) or _RULE_RE.match(line):
            continue
        line = re.sub(r"^#{1,6}\s+", "", line)
        line = re.sub(r"^[>|]\s?", "", line)
        line = re.sub(r"^[-*+]\s+", "", line)
        line = re.sub(r"^\d{1,3}[.)]\s+", "", line)
        line = re.sub(r"\*\*([^*]+)\*\*", r"\1", line)
        line = re.sub(r"`([^`]+)`", r"\1", line)
        line = re.sub(r"\|", " ", line)
        line = re.sub(r"\s+", " ", line).strip()
        if not line:
            continue
        return line if len(line) <= limit else line[: limit - 1] + "…"
    return ""


def agent_label(agent: Mapping[str, Any]) -> str:
    for key in ("display_name", "name", "title", "pane_id", "id"):
        value = str(agent.get(key) or "").strip()
        if value:
            return value
    return "에이전트"


def notification_payload(agent: Mapping[str, Any], kind: str, body: str = "") -> dict[str, Any]:
    """The JSON one device receives for a status change.

    ``tag`` is per agent, so a newer state replaces the older banner of the same
    room in Notification Center instead of stacking up; ``renotify`` keeps the
    replacement audible.  ``agentId`` is what a tap opens.
    """
    agent_id = str(agent.get("id") or "")
    server = str(agent.get("server") or "").strip()
    title = f"{agent_label(agent)} · {_TITLES.get(kind, '상태 변경')}"
    if server:
        title = f"[{server}] {title}"
    return {
        "title": title,
        "body": (body or "").strip() or _FALLBACK_BODY.get(kind, "상태가 바뀌었어요."),
        "tag": f"herdr:{agent_id}",
        "renotify": True,
        "agentId": agent_id,
        "server": server,
        "status": str(agent.get("status") or ""),
        "ts": int(time.time()),
        "url": "/frontend/?agent=" + quote(agent_id),
    }


def parse_subscription(endpoint: Any, keys: Any) -> tuple[str, str, str]:
    """Validate what a browser hands us before it reaches SQLite.

    The endpoint is a push-service URL (HTTPS only) and the two keys are the
    base64url Web Push key material; everything else is rejected so a stray
    request cannot fill the table with junk.
    """
    endpoint_text = str(endpoint or "").strip()
    if not endpoint_text:
        raise ValueError("endpoint is required")
    if len(endpoint_text) > ENDPOINT_MAX:
        raise ValueError(f"endpoint is longer than {ENDPOINT_MAX} characters")
    parsed = urlparse(endpoint_text)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError("endpoint must be an https URL")
    if not isinstance(keys, Mapping):
        raise ValueError("keys must be an object with p256dh and auth")  # noqa: TRY004
    p256dh = str(keys.get("p256dh") or "").strip()
    auth = str(keys.get("auth") or "").strip()
    if not _P256DH_RE.match(p256dh):
        raise ValueError("keys.p256dh is not a base64url public key")
    if not _AUTH_RE.match(auth):
        raise ValueError("keys.auth is not a base64url secret")
    return endpoint_text, p256dh, auth


#: ``async (subscription_info, data) -> None``; raises on a failed delivery.
Sender = Callable[[dict[str, Any], str], Awaitable[None]]


class PushService:
    """VAPID identity, stored subscriptions and delivery to every device."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        keys: VapidKeys | None = None,
        sender: Sender | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.available = False
        self.error = ""
        self.keys: VapidKeys | None = None
        self.sent_count = 0
        self.failed_count = 0
        self.removed_count = 0
        self.last_error: str | None = None
        self._vapid: Any = None
        self._sender: Sender | None = sender
        try:
            self.keys = keys or load_vapid_keys(settings)
            self._vapid = self.keys.vapid()
            self.available = True
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            log.warning("push disabled: %s", self.error)

    # ------------------------------------------------------------- identity
    @property
    def public_key(self) -> str:
        return self.keys.public_key if self.keys else ""

    @property
    def subject(self) -> str:
        return (self.settings.vapid_subject or "").strip() or DEFAULT_VAPID_SUBJECT

    # ---------------------------------------------------------- subscriptions
    def subscribe(
        self, endpoint: str, p256dh: str, auth: str, now: float | None = None
    ) -> bool:
        """Store (or refresh) one subscription; True when it is new."""
        return self.db.add_push_subscription(endpoint, p256dh, auth, now=now)

    def unsubscribe(self, endpoint: str) -> bool:
        return self.db.remove_push_subscription(endpoint)

    def subscriptions(self) -> list[dict[str, Any]]:
        return self.db.push_subscriptions()

    def count(self) -> int:
        return self.db.count_push_subscriptions()

    # -------------------------------------------------------------- delivery
    async def _default_sender(self, info: dict[str, Any], data: str) -> None:
        if webpush_async is None:  # pragma: no cover - guarded by available
            raise PushUnavailable("pywebpush is not installed")
        # pywebpush mutates the claims dict (aud per endpoint, exp), so each
        # send gets its own copy.
        await webpush_async(
            subscription_info=info,
            data=data,
            vapid_private_key=self._vapid,
            vapid_claims={"sub": self.subject},
            ttl=PUSH_TTL_S,
            timeout=PUSH_TIMEOUT_S,
        )

    async def send(self, subscription: Mapping[str, Any], payload: Mapping[str, Any]) -> str:
        """Deliver one payload; return ``sent``, ``expired`` or ``failed``."""
        if not self.available:
            return "failed"
        endpoint = str(subscription.get("endpoint") or "")
        info = {
            "endpoint": endpoint,
            "keys": {
                "p256dh": str(subscription.get("p256dh") or ""),
                "auth": str(subscription.get("auth") or ""),
            },
        }
        data = json.dumps(dict(payload), ensure_ascii=False)
        sender = self._sender or self._default_sender
        try:
            await sender(info, data)
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            if status in (404, 410):
                # The device is gone: stop wasting a POST on it every tick.
                self.unsubscribe(endpoint)
                self.removed_count += 1
                log.info("push: removed expired subscription (status %s)", status)
                return "expired"
            self.failed_count += 1
            self.last_error = f"{type(exc).__name__}: {exc}"
            log.warning("push: delivery failed: %s", self.last_error)
            return "failed"
        self.sent_count += 1
        return "sent"

    async def send_all(self, payload: Mapping[str, Any]) -> dict[str, int]:
        """Send one payload to every device; report sent/failed/removed counts."""
        subscriptions = self.subscriptions()
        sent = failed = removed = 0
        for subscription in subscriptions:
            result = await self.send(subscription, payload)
            if result == "sent":
                sent += 1
            elif result == "expired":
                removed += 1
            else:
                failed += 1
        return {
            "total": len(subscriptions),
            "sent": sent,
            "failed": failed,
            "removed": removed,
        }

    def stats(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "error": self.error,
            "public_key": self.public_key,
            "subject": self.subject,
            "subscriptions": self.count(),
            "sent": self.sent_count,
            "failed": self.failed_count,
            "removed": self.removed_count,
            "last_error": self.last_error,
        }


# ------------------------------------------------------ background watcher


def transition_kind(previous: str, current: str) -> str | None:
    """Which notification a status change deserves, if any."""
    if current == "blocked" and previous != "blocked":
        return "blocked"
    if previous == "working" and current in {"done", "idle"}:
        return "done"
    return None


class Notifier:
    """Turns status snapshots into notifications, one per real transition."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        push: PushService,
        hub: Any | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.push = push
        self.hub = hub
        self.sent = 0
        self.failed = 0
        self.last_sent_at: float | None = None
        self.last_error: str | None = None
        self._statuses: dict[str, str] = {}
        self._servers: dict[str, str] = {}
        self.primed = False

    # ---------------------------------------------------------------- state
    def known(self, agent_id: str) -> str | None:
        return self._statuses.get(agent_id)

    def _remember(self, agents: Mapping[str, Mapping[str, Any]], servers_ok: set[str] | None) -> None:
        for agent_id in list(self._statuses):
            if agent_id in agents:
                continue
            # A server that did not answer is not a closed room: keep its state
            # so its agents do not all look new (and silent) when it returns.
            if servers_ok is not None and self._servers.get(agent_id, "") not in servers_ok:
                continue
            self._statuses.pop(agent_id, None)
            self._servers.pop(agent_id, None)
        for agent_id, agent in agents.items():
            self._statuses[agent_id] = str(agent.get("status") or "idle")
            self._servers[agent_id] = str(agent.get("server") or "")

    # ---------------------------------------------------------------- work
    async def observe(
        self,
        agents: Sequence[Mapping[str, Any]],
        notify: bool = True,
        servers_ok: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Compare a snapshot with the previous tick and push real transitions.

        The first snapshot only primes the baseline: a relay that starts while
        an agent is blocked must not alert about a state the user may already
        know.  Returns the notifications actually delivered.
        """
        snapshot = {str(agent.get("id") or ""): agent for agent in agents}
        snapshot.pop("", None)

        candidates: list[tuple[dict[str, Any], str]] = []
        for agent_id, agent in snapshot.items():
            previous = self._statuses.get(agent_id)
            if previous is None:
                continue
            current = str(agent.get("status") or "idle")
            kind = transition_kind(previous, current)
            if kind:
                candidates.append((dict(agent), kind))

        self._remember(snapshot, servers_ok)
        self.primed = True

        if not notify or not candidates:
            return []
        if not self.push.available:
            return []
        if self.push.count() == 0:
            return []

        delivered: list[dict[str, Any]] = []
        for agent, kind in candidates:
            agent_id = str(agent.get("id") or "")
            if self.hub is not None and self.hub.room_clients(agent_id):
                # The user is looking at this conversation right now.
                continue
            body = summarize(self.db.last_agent_output(agent_id) or "")
            payload = notification_payload(agent, kind, body)
            result = await self.push.send_all(payload)
            self.sent += result["sent"]
            self.failed += result["failed"]
            if result["sent"]:
                self.last_sent_at = time.time()
                delivered.append(payload)
            if self.failed:
                self.last_error = self.push.last_error
        return delivered

    def stats(self) -> dict[str, Any]:
        return {
            "known": len(self._statuses),
            "primed": self.primed,
            "sent": self.sent,
            "failed": self.failed,
            "last_sent_at": self.last_sent_at,
            "last_error": self.last_error,
        }


class NotificationWatcher:
    """The timer that runs ``herdr agent list`` and feeds :class:`Notifier`."""

    def __init__(self, settings: Settings, poller: Any, notifier: Notifier) -> None:
        self.settings = settings
        self.poller = poller
        self.notifier = notifier
        self.ticks = 0
        self.last_tick_at: float | None = None
        self.last_error: str | None = None
        self._task: asyncio.Task[None] | None = None

    @property
    def interval(self) -> int:
        try:
            value = int(self.settings.notify_poll_interval)
        except (TypeError, ValueError):  # settings validates; belt and braces
            return 0
        return max(0, value)

    @property
    def enabled(self) -> bool:
        return self.interval > 0

    # ------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        if not self.enabled or self._task is not None:
            return
        self._task = asyncio.create_task(self._run(), name="herdr-relay-notifier")
        log.info("notifications: watching agent status every %ss", self.interval)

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
        # Prime immediately: the first tick after an interval would otherwise
        # swallow every change that happened in between as "baseline".
        try:
            await self.tick(notify=False)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            log.warning("notification baseline failed: %s", self.last_error)
        while True:
            await asyncio.sleep(self.interval)
            try:
                await self.tick(notify=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # keep the loop alive across SSH hiccups
                self.last_error = f"{type(exc).__name__}: {exc}"
                log.warning("notification tick failed: %s", self.last_error)

    # ------------------------------------------------------------------ work
    async def tick(self, notify: bool = True) -> list[dict[str, Any]]:
        """One `list` sweep: refresh the cache, then notify on transitions."""
        if not self.enabled:
            return []
        await self.poller.refresh_agents()
        ok = {label for label, healthy in self.poller.server_status.items() if healthy}
        agents = self.poller.db.list_agents()
        delivered = await self.notifier.observe(agents, notify=notify, servers_ok=ok or None)
        self.ticks += 1
        self.last_tick_at = time.time()
        self.last_error = None
        return delivered

    def stats(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "interval_s": self.interval,
            "ticks": self.ticks,
            "last_tick_at": self.last_tick_at,
            "last_error": self.last_error,
            "subscriptions": self.notifier.push.count(),
            "push": self.notifier.push.stats(),
            "notifier": self.notifier.stats(),
        }
