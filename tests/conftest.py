from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.ssh_client import MockHerdrTransport  # noqa: E402


def make_settings(tmp_path: Path, **overrides) -> Settings:
    values = dict(
        _env_file=None,
        relay_mode="mock",
        # One scripted machine keeps agent ids as bare names, exactly as a
        # single-server relay always behaved. Multi-server tests opt in.
        mock_servers="gpu-node-01",
        sqlite_path=str(tmp_path / "relay.db"),
        poll_interval_ms=30,
        list_refresh_ms=60,
        history_limit=300,
        relay_token="",
        # The background notification watcher is opt-in per test: with it on, a
        # `herdr agent list` (and a VAPID key file) would appear in every test.
        notify_poll_interval=0,
    )
    values.update(overrides)
    return Settings(**values)


@pytest.fixture
def settings(tmp_path) -> Settings:
    return make_settings(tmp_path)


@pytest.fixture
def app(settings):
    return create_app(settings)


@pytest.fixture
def client(app):
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def transport(app) -> MockHerdrTransport:
    return app.state.transport


@pytest.fixture
def db(app):
    return app.state.db
