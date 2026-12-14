"""Configuration and the immutable command allowlist for herdr-relay.

Every command that leaves this process is assembled here.  Nothing else in the
code base may build a remote command string.  The relay can only ever run the
four read/write operations below against the `herdr` CLI; there is no code path
that executes a caller-supplied shell command.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, Sequence

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]
FRONTEND_DIR = REPO_ROOT / "frontend"

#: The complete set of `herdr agent` subcommands this relay may execute.
#: Kept immutable on purpose: adding a subcommand is a code change, not config.
ALLOWED_SUBCOMMANDS: frozenset[str] = frozenset({"list", "read", "prompt", "send-keys"})

#: Logical UI actions mapped to the terminal keys herdr validates.
KEY_ACTIONS: dict[str, str] = {
    "approve": "enter",
    "cancel": "esc",
    "stop": "ctrl+c",
}
ALLOWED_KEYS: frozenset[str] = frozenset(KEY_ACTIONS.values())

#: herdr agent names: [a-z][a-z0-9_-]{0,31}; or a pane id such as w1:p2.
AGENT_TARGET_RE = re.compile(r"^(?:[a-z][a-z0-9_-]{0,31}|w[0-9]+:p[0-9]+)$")
#: The herdr binary may be a bare name or an absolute/relative path, never a shell fragment.
HERDR_BIN_RE = re.compile(r"^[A-Za-z0-9_./+-]+$")

#: A server label reaches the phone and the log, so it stays a plain name.
SERVER_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
#: A host name or IP literal that ssh can take; never a shell fragment.
SSH_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,252}$")

#: Two scripted machines in mock mode, so server grouping is visible in the UI.
DEFAULT_MOCK_SERVERS = "gpu-node-01,gpu-node-02"


@dataclass(frozen=True)
class ServerSpec:
    """One server the relay may reach: a label for humans, a host for ssh."""

    label: str
    host: str
    port: int = 22
    user: str = ""


def parse_ssh_hosts(
    value: str, default_port: int = 22, default_user: str = ""
) -> list[ServerSpec]:
    """Parse ``SSH_HOSTS``: comma-separated ``label=host[:port]`` entries.

    A bare ``host`` is accepted and reproduces the old single-server
    ``SSH_HOST`` behaviour; the label then defaults to the host.  Labels are
    validated because they are shown in the UI, and hosts because they reach
    ssh: neither may carry shell or URL syntax.
    """
    servers: list[ServerSpec] = []
    labels: set[str] = set()
    for raw in str(value or "").split(","):
        entry = raw.strip()
        if not entry:
            continue
        label, sep, host = entry.partition("=")
        if not sep:
            label, host = "", label
        label, host = label.strip(), host.strip()
        port = int(default_port)
        if host.count(":") == 1:  # host:port; IPv6 literals keep their colons
            host, _, port_text = host.partition(":")
            host = host.strip()
            port_text = port_text.strip()
            if not port_text.isdigit():
                raise ValueError(f"SSH_HOSTS entry has a non-numeric port: {entry!r}")
            port = int(port_text)
        if not label:
            label = host
        if not SERVER_LABEL_RE.fullmatch(label):
            raise ValueError(f"SSH_HOSTS label is not a plain name: {label!r}")
        if not SSH_HOST_RE.fullmatch(host):
            raise ValueError(f"SSH_HOSTS host is not a plain host name: {host!r}")
        if not 0 < port < 65536:
            raise ValueError(f"SSH_HOSTS port is out of range: {port}")
        if label in labels:
            raise ValueError(f"duplicate SSH_HOSTS label: {label!r}")
        labels.add(label)
        servers.append(ServerSpec(label=label, host=host, port=port, user=default_user))
    return servers


def parse_mock_servers(value: str) -> list[str]:
    """Parse ``MOCK_SERVERS``: comma-separated server labels for RELAY_MODE=mock."""
    labels: list[str] = []
    for part in str(value or "").split(","):
        label = part.strip()
        if not label:
            continue
        if not SERVER_LABEL_RE.fullmatch(label):
            raise ValueError(f"MOCK_SERVERS label is not a plain name: {label!r}")
        if label in labels:
            raise ValueError(f"duplicate MOCK_SERVERS label: {label!r}")
        labels.append(label)
    return labels or list(DEFAULT_MOCK_SERVERS.split(","))


class CommandNotAllowed(ValueError):
    """Raised when a caller asks for anything outside the allowlist."""


def quote_argv(tokens: Sequence[str]) -> str:
    """Join tokens into one shell command with every token individually quoted."""
    return " ".join(shlex.quote(str(token)) for token in tokens)


def validate_target(target: str) -> str:
    if not isinstance(target, str) or not AGENT_TARGET_RE.fullmatch(target):
        raise CommandNotAllowed(f"invalid agent target: {target!r}")
    return target


def validate_key(key: str) -> str:
    normalized = (key or "").strip().lower()
    if normalized in KEY_ACTIONS:
        normalized = KEY_ACTIONS[normalized]
    if normalized == "ctrl-c":
        normalized = "ctrl+c"
    if normalized == "escape":
        normalized = "esc"
    if normalized not in ALLOWED_KEYS:
        raise CommandNotAllowed(f"key not allowed: {key!r}")
    return normalized


def build_remote_command(
    herdr_bin: str, subcommand: str, args: Sequence[str]
) -> str:
    """Build the only string this relay can hand to a remote shell.

    The subcommand is checked against the immutable allowlist and every token is
    passed through :func:`shlex.quote`, so an argument such as ``$(id)`` or
    ``; rm -rf ~`` stays a single literal argv element on the far side.
    """
    if subcommand not in ALLOWED_SUBCOMMANDS:
        raise CommandNotAllowed(f"subcommand not allowed: {subcommand!r}")
    if subcommand != "list":
        if not args:
            raise CommandNotAllowed(f"{subcommand} requires an agent target")
        validate_target(args[0])
    if not HERDR_BIN_RE.fullmatch(herdr_bin or "") or ".." in Path(herdr_bin).parts:
        raise CommandNotAllowed(f"invalid herdr binary: {herdr_bin!r}")
    for arg in args:
        if not isinstance(arg, str):
            raise CommandNotAllowed("command arguments must be strings")
        if "\x00" in arg or "\n" in arg and subcommand in {"list", "send-keys"}:
            raise CommandNotAllowed("control characters in command arguments")
    return quote_argv([herdr_bin, "agent", subcommand, *args])


class Settings(BaseSettings):
    """Environment-driven settings.  See `.env.example` for every variable."""

    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- modes -----------------------------------------------------------
    relay_mode: Literal["ssh", "mock"] = "mock"
    relay_token: str = ""  # optional shared secret when exposed through a tunnel

    # --- HTTP ------------------------------------------------------------
    host: str = "127.0.0.1"
    port: int = 8787
    log_level: str = "info"

    # --- KVPN (used by infra scripts, documented here for completeness) ---
    kvpn_host: str = "kvpn.kaist.ac.kr"
    kvpn_user: str = ""
    lab_subnets: str = ""

    # --- SSH into the lab server(s) --------------------------------------
    # SSH_HOST is the single-server form; SSH_HOSTS adds more:
    #   SSH_HOSTS=gpu-node-01=10.10.1.5,gpu-node-02=10.10.1.6:2222
    # When SSH_HOSTS is set it wins; SSH_HOST alone keeps working unchanged.
    ssh_host: str = ""
    ssh_hosts: str = ""
    ssh_port: int = 22
    ssh_user: str = ""
    ssh_key_path: str = ""
    ssh_known_hosts: str = ""  # path; empty disables host-key checking (dev only)
    ssh_connect_timeout_s: float = 15.0
    command_timeout_s: float = 25.0

    # --- mock mode -------------------------------------------------------
    # Scripted machines the fake herdr runs on (RELAY_MODE=mock).
    mock_servers: str = DEFAULT_MOCK_SERVERS

    # --- herdr -----------------------------------------------------------
    herdr_bin: str = "herdr"
    herdr_read_lines: int = 200

    # --- local storage and polling ---------------------------------------
    sqlite_path: str = "data/herdr-relay.db"
    poll_interval_ms: int = 1200
    list_refresh_ms: int = 5000
    history_limit: int = 300
    max_prompt_chars: int = 8000

    # --- Web Push notifications ------------------------------------------
    # Seconds between two background `herdr agent list` calls. 300 keeps the
    # server load negligible; 0 turns the watcher off (nothing is pushed).
    notify_poll_interval: int = 300
    # Optional fixed VAPID identity. Left empty, a pair is generated once into
    # data/vapid.json beside the SQLite cache.
    vapid_public_key: str = ""
    vapid_private_key: str = ""
    # Contact the push service may use: a mailto: or https: URL.
    vapid_subject: str = ""

    @field_validator("herdr_bin")
    @classmethod
    def _validate_herdr_bin(cls, value: str) -> str:
        if not HERDR_BIN_RE.fullmatch(value or "") or ".." in Path(value).parts:
            raise ValueError("HERDR_BIN must be a plain binary name or path")
        return value

    @field_validator("notify_poll_interval", mode="before")
    @classmethod
    def _validate_notify_interval(cls, value: Any) -> int:
        text = str(value).strip() if value is not None else ""
        if text == "":
            return 300
        try:
            seconds = int(text)
        except ValueError as exc:
            raise ValueError("NOTIFY_POLL_INTERVAL must be a whole number of seconds") from exc
        if seconds < 0:
            raise ValueError("NOTIFY_POLL_INTERVAL must be 0 or more seconds")
        return seconds

    @field_validator("relay_mode", mode="before")
    @classmethod
    def _normalize_mode(cls, value: str) -> str:
        return str(value or "mock").strip().lower()

    @model_validator(mode="after")
    def _validate_server_config(self) -> Settings:
        # Both parsers raise ValueError, which pydantic turns into a startup
        # failure — better than reaching ssh with a malformed host.
        parse_ssh_hosts(self.ssh_hosts, self.ssh_port, self.ssh_user)
        parse_mock_servers(self.mock_servers)
        return self

    @property
    def db_path(self) -> Path:
        path = Path(self.sqlite_path)
        if not path.is_absolute():
            path = REPO_ROOT / path
        return path

    @property
    def vapid_key_path(self) -> Path:
        """Where an auto-generated VAPID keypair lives (beside the cache)."""
        return self.db_path.parent / "vapid.json"

    @property
    def notify_enabled(self) -> bool:
        return int(self.notify_poll_interval) > 0

    @property
    def servers(self) -> list[ServerSpec]:
        """Every SSH server, newest config first, falling back to SSH_HOST."""
        parsed = parse_ssh_hosts(self.ssh_hosts, self.ssh_port, self.ssh_user)
        if parsed:
            return parsed
        host = (self.ssh_host or "").strip()
        if not host:
            return []
        return [
            ServerSpec(
                label=host,
                host=host,
                port=int(self.ssh_port),
                user=self.ssh_user or "",
            )
        ]

    @property
    def server_labels(self) -> list[str]:
        return [spec.label for spec in self.servers]

    @property
    def multi_server(self) -> bool:
        return len(self.servers) > 1

    @property
    def mock_server_labels(self) -> list[str]:
        return parse_mock_servers(self.mock_servers)

    @property
    def subnets(self) -> list[str]:
        return [part.strip() for part in self.lab_subnets.split(",") if part.strip()]

    @property
    def auth_required(self) -> bool:
        return bool(self.relay_token.strip())

    def remote_command(self, subcommand: str, args: Sequence[str]) -> str:
        return build_remote_command(self.herdr_bin, subcommand, args)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    get_settings.cache_clear()
