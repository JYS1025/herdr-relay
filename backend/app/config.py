"""Configuration and the immutable command allowlist for herdr-relay.

Every command that leaves this process is assembled here.  Nothing else in the
code base may build a remote command string.  The relay can only ever run the
four read/write operations below against the `herdr` CLI; there is no code path
that executes a caller-supplied shell command.
"""

from __future__ import annotations

import re
import shlex
from functools import lru_cache
from pathlib import Path
from typing import Literal, Sequence

from pydantic import field_validator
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

    # --- SSH into the lab server -----------------------------------------
    ssh_host: str = ""
    ssh_port: int = 22
    ssh_user: str = ""
    ssh_key_path: str = ""
    ssh_known_hosts: str = ""  # path; empty disables host-key checking (dev only)
    ssh_connect_timeout_s: float = 15.0
    command_timeout_s: float = 25.0

    # --- herdr -----------------------------------------------------------
    herdr_bin: str = "herdr"
    herdr_read_lines: int = 200

    # --- local storage and polling ---------------------------------------
    sqlite_path: str = "data/herdr-relay.db"
    poll_interval_ms: int = 1200
    list_refresh_ms: int = 5000
    history_limit: int = 300
    max_prompt_chars: int = 8000

    @field_validator("herdr_bin")
    @classmethod
    def _validate_herdr_bin(cls, value: str) -> str:
        if not HERDR_BIN_RE.fullmatch(value or "") or ".." in Path(value).parts:
            raise ValueError("HERDR_BIN must be a plain binary name or path")
        return value

    @field_validator("relay_mode", mode="before")
    @classmethod
    def _normalize_mode(cls, value: str) -> str:
        return str(value or "mock").strip().lower()

    @property
    def db_path(self) -> Path:
        path = Path(self.sqlite_path)
        if not path.is_absolute():
            path = REPO_ROOT / path
        return path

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
