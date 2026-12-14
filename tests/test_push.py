"""Web Push: VAPID keys, subscription API, delivery, and the status watcher.

Every test runs offline. The real push POST is replaced by a recorder; the
crypto path is still exercised once through ``pywebpush`` with ``curl=True``,
which builds (and signs/encrypts) the request without sending it.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import stat
import time

import pytest
from app.config import Settings
from app.db import Database
from app.main import create_app
from app.poller import LiveHub
from app.push import (
    DEFAULT_VAPID_SUBJECT,
    Notifier,
    PushService,
    load_vapid_keys,
    notification_payload,
    parse_subscription,
    summarize,
    transition_kind,
)
from conftest import make_settings
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi.testclient import TestClient
from pydantic import ValidationError
from pywebpush import WebPushException, webpush


def run(coro):
    return asyncio.run(coro)


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def fresh_subscription(endpoint: str = "https://push.example.com/v1/device-1") -> dict:
    """A subscription shaped like the one a browser produces."""
    private = ec.generate_private_key(ec.SECP256R1())
    point = private.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    return {
        "endpoint": endpoint,
        "keys": {"p256dh": b64url(point), "auth": b64url(os.urandom(16))},
    }


class FakeResponse:
    """The part of an aiohttp response WebPushException looks at."""

    def __init__(self, status: int):
        self.status = status
        self.status_code = status
        self.text = ""
        self.headers: dict[str, str] = {}


class Recorder:
    """Replaces the push POST; records (subscription, payload) per delivery."""

    def __init__(self, statuses: list[int | None] | None = None):
        self.calls: list[tuple[dict, dict]] = []
        self.statuses = list(statuses or [])

    async def __call__(self, info: dict, data: str) -> None:
        self.calls.append((info, json.loads(data)))
        if self.statuses:
            status = self.statuses.pop(0)
            if status:
                raise WebPushException("push failed", response=FakeResponse(status))


def agent(status: str, agent_id: str = "reviewer", server: str = "gpu-node-01", **extra) -> dict:
    return {
        "id": agent_id,
        "display_name": extra.get("display_name", agent_id),
        "status": status,
        "server": server,
        "title": extra.get("title"),
    }


def make_service(tmp_path, statuses: list[int | None] | None = None):
    settings = make_settings(tmp_path)
    db = Database(settings.db_path)
    service = PushService(settings, db)
    assert service.available, service.error
    recorder = Recorder(statuses)
    service._sender = recorder
    subscription = fresh_subscription()
    service.subscribe(
        subscription["endpoint"],
        subscription["keys"]["p256dh"],
        subscription["keys"]["auth"],
    )
    return settings, db, service, recorder


# ------------------------------------------------------------------ VAPID


def test_vapid_keys_are_generated_once_and_reused(tmp_path):
    settings = make_settings(tmp_path)
    first = load_vapid_keys(settings)
    path = settings.vapid_key_path
    assert path.exists()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    point = base64.urlsafe_b64decode(first.public_key + "=" * (-len(first.public_key) % 4))
    assert len(point) == 65 and point[0] == 4  # uncompressed P-256 point
    assert first.private_key.startswith("-----BEGIN")
    assert load_vapid_keys(settings) == first


def test_vapid_keys_from_the_environment_win_and_leave_no_file(tmp_path):
    generated = load_vapid_keys(make_settings(tmp_path / "a"))
    settings = make_settings(
        tmp_path / "b",
        vapid_private_key=generated.private_key,
        vapid_public_key=generated.public_key,
    )
    keys = load_vapid_keys(settings)
    assert keys.public_key == generated.public_key
    assert keys.private_key == generated.private_key
    assert not settings.vapid_key_path.exists()


def test_a_private_key_alone_derives_its_public_key(tmp_path):
    generated = load_vapid_keys(make_settings(tmp_path / "a"))
    keys = load_vapid_keys(make_settings(tmp_path / "b", vapid_private_key=generated.private_key))
    assert keys == generated


def test_a_private_key_may_be_base64_der(tmp_path):
    generated = load_vapid_keys(make_settings(tmp_path / "a"))
    key = serialization.load_pem_private_key(generated.private_key.encode(), password=None)
    der = key.private_bytes(
        Encoding.DER,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    keys = load_vapid_keys(make_settings(tmp_path / "b", vapid_private_key=b64url(der)))
    assert keys.public_key == generated.public_key


def test_a_mismatched_pair_disables_push_instead_of_starting_with_it(tmp_path):
    one = load_vapid_keys(make_settings(tmp_path / "a"))
    two = load_vapid_keys(make_settings(tmp_path / "b"))
    settings = make_settings(
        tmp_path / "c", vapid_private_key=one.private_key, vapid_public_key=two.public_key
    )
    db = Database(settings.db_path)
    try:
        service = PushService(settings, db)
        assert service.available is False
        assert "VAPID" in service.error
    finally:
        db.close()


def test_a_public_key_without_a_private_key_is_refused(tmp_path):
    generated = load_vapid_keys(make_settings(tmp_path / "a"))
    settings = make_settings(tmp_path / "b", vapid_public_key=generated.public_key)
    db = Database(settings.db_path)
    try:
        service = PushService(settings, db)
        assert service.available is False
        assert "VAPID_PRIVATE_KEY" in service.error
    finally:
        db.close()


def test_the_key_file_is_read_back_after_a_restart(tmp_path):
    settings = make_settings(tmp_path)
    first = load_vapid_keys(settings)
    stored = json.loads(settings.vapid_key_path.read_text())
    assert stored["public_key"] == first.public_key
    assert load_vapid_keys(make_settings(tmp_path)) == first


# --------------------------------------------------------------------- DB


def test_subscriptions_are_upserted_and_removed(tmp_path):
    _settings, db, service, _ = make_service(tmp_path)
    try:
        assert service.count() == 1
        subscription = service.subscriptions()[0]
        assert set(subscription) >= {"endpoint", "p256dh", "auth", "created_at"}
        # re-subscribing the same endpoint refreshes it instead of duplicating
        assert service.subscribe(subscription["endpoint"], "A" * 87, "B" * 22) is False
        assert service.count() == 1
        assert service.subscriptions()[0]["p256dh"] == "A" * 87
        assert service.unsubscribe(subscription["endpoint"]) is True
        assert service.unsubscribe(subscription["endpoint"]) is False
        assert service.count() == 0
    finally:
        db.close()


# ---------------------------------------------------------------- parsing


@pytest.mark.parametrize(
    "endpoint,keys",
    [
        ("", {"p256dh": "A" * 87, "auth": "B" * 22}),
        ("http://push.example.com/v1/x", {"p256dh": "A" * 87, "auth": "B" * 22}),
        ("not a url", {"p256dh": "A" * 87, "auth": "B" * 22}),
        ("https://push.example.com/v1/x", {}),
        ("https://push.example.com/v1/x", {"p256dh": "short", "auth": "B" * 22}),
        ("https://push.example.com/v1/x", {"p256dh": "A" * 87, "auth": "bad key"}),
        ("https://push.example.com/v1/x", "keys"),
    ],
)
def test_bad_subscriptions_are_rejected(endpoint, keys):
    with pytest.raises(ValueError):
        parse_subscription(endpoint, keys)


def test_a_valid_subscription_round_trips():
    subscription = fresh_subscription()
    parsed = parse_subscription(subscription["endpoint"], subscription["keys"])
    assert parsed == (
        subscription["endpoint"],
        subscription["keys"]["p256dh"],
        subscription["keys"]["auth"],
    )


# ------------------------------------------------------------------- body


def test_the_body_is_the_last_readable_line():
    text = (
        "$ codex\n"
        "Build succeeded in 42.1s\n"
        "\n"
        "| status | ok |\n"
        "| --- | --- |\n"
        "**Deploy** to staging now? (y/N)\n"
    )
    assert summarize(text) == "Deploy to staging now? (y/N)"
    assert summarize("\x1b[31mred line\x1b[0m\n") == "red line"
    long = "x" * 300
    assert len(summarize(long)) == 110 and summarize(long).endswith("…")
    assert summarize("") == ""
    assert summarize("```\n```\n") == ""


def test_the_payload_names_the_agent_its_server_and_its_state():
    payload = notification_payload(agent("blocked"), "blocked", "Deploy? (y/N)")
    assert payload["title"] == "[gpu-node-01] reviewer · 승인 필요"
    assert payload["body"] == "Deploy? (y/N)"
    assert payload["agentId"] == "reviewer"
    assert payload["tag"] == "herdr:reviewer"
    assert payload["url"] == "/frontend/?agent=reviewer"

    done = notification_payload(agent("done", display_name="학습 점검"), "done", "")
    assert done["title"] == "[gpu-node-01] 학습 점검 · 작업 완료"
    assert done["body"] == "작업이 끝났어요."

    single = notification_payload(agent("blocked", server=""), "blocked", "")
    assert single["title"] == "reviewer · 승인 필요"
    assert single["body"] == "승인 또는 취소를 기다리고 있어요."


@pytest.mark.parametrize(
    "previous,current,expected",
    [
        ("working", "blocked", "blocked"),
        ("idle", "blocked", "blocked"),
        ("done", "blocked", "blocked"),
        ("blocked", "blocked", None),
        ("working", "done", "done"),
        ("working", "idle", "done"),
        ("blocked", "working", None),
        ("blocked", "idle", None),
        ("idle", "working", None),
        ("done", "working", None),
    ],
)
def test_transition_table(previous, current, expected):
    assert transition_kind(previous, current) == expected


# ----------------------------------------------------------------- delivery


def test_delivery_records_a_send(tmp_path):
    _settings, db, service, recorder = make_service(tmp_path)
    try:
        payload = notification_payload(agent("blocked"), "blocked", "")
        result = run(service.send_all(payload))
        assert result == {"total": 1, "sent": 1, "failed": 0, "removed": 0}
        info, data = recorder.calls[0]
        assert info["endpoint"] == service.subscriptions()[0]["endpoint"]
        assert info["keys"]["p256dh"] == service.subscriptions()[0]["p256dh"]
        assert data["agentId"] == "reviewer"
        assert service.stats()["sent"] == 1
    finally:
        db.close()


@pytest.mark.parametrize("status", [404, 410])
def test_a_gone_subscription_is_removed(tmp_path, status):
    _settings, db, service, _recorder = make_service(tmp_path, statuses=[status])
    try:
        result = run(service.send_all(notification_payload(agent("blocked"), "blocked", "")))
        assert result == {"total": 1, "sent": 0, "failed": 0, "removed": 1}
        assert service.count() == 0
    finally:
        db.close()


def test_other_failures_keep_the_subscription(tmp_path):
    _settings, db, service, _recorder = make_service(tmp_path, statuses=[500])
    try:
        result = run(service.send_all(notification_payload(agent("blocked"), "blocked", "")))
        assert result == {"total": 1, "sent": 0, "failed": 1, "removed": 0}
        assert service.count() == 1
        assert "WebPushException" in service.last_error
    finally:
        db.close()


def test_the_real_crypto_path_builds_a_signed_request(tmp_path, monkeypatch):
    """pywebpush encrypts the payload and signs the VAPID JWT (no network)."""
    monkeypatch.chdir(tmp_path)  # curl mode writes the body to ./encrypted.data
    _settings, db, service, _ = make_service(tmp_path)
    try:
        subscription = fresh_subscription()
        curl = webpush(
            subscription_info={
                "endpoint": subscription["endpoint"],
                "keys": subscription["keys"],
            },
            data=json.dumps(notification_payload(agent("blocked"), "blocked", "Deploy?")),
            vapid_private_key=service._vapid,
            vapid_claims={"sub": service.subject},
            curl=True,
        )
        assert "curl" in curl
        assert "authorization: vapid t=" in curl.lower()
        assert "content-encoding: aes128gcm" in curl.lower()
        assert service.subject == DEFAULT_VAPID_SUBJECT
    finally:
        db.close()


# ---------------------------------------------------------------------- API


@pytest.fixture
def app_client(tmp_path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        yield app, client


def test_vapid_endpoint_returns_the_public_key(app_client):
    app, client = app_client
    response = client.get("/api/push/vapid-public-key")
    assert response.status_code == 200
    assert response.json() == {"public_key": app.state.push.public_key}
    assert len(response.json()["public_key"]) == 87


def test_every_push_endpoint_needs_the_relay_token(tmp_path):
    app = create_app(make_settings(tmp_path, relay_token="s3cret"))
    with TestClient(app) as client:
        subscription = fresh_subscription()
        assert client.get("/api/push/vapid-public-key").status_code == 401
        assert client.post("/api/push/subscribe", json=subscription).status_code == 401
        assert (
            client.post(
                "/api/push/unsubscribe", json={"endpoint": subscription["endpoint"]}
            ).status_code
            == 401
        )
        assert client.post("/api/push/test").status_code == 401
        ok = client.get("/api/push/vapid-public-key", headers={"X-Relay-Token": "s3cret"})
        assert ok.status_code == 200


def test_subscribe_upserts_and_unsubscribe_removes(app_client):
    app, client = app_client
    first = client.post("/api/push/subscribe", json=fresh_subscription())
    assert first.status_code == 200
    assert first.json() == {"ok": True, "created": True, "subscriptions": 1}

    again = client.post("/api/push/subscribe", json=fresh_subscription()).json()
    assert again["created"] is False and again["subscriptions"] == 1

    second = client.post(
        "/api/push/subscribe", json=fresh_subscription("https://push.example.com/v1/device-2")
    ).json()
    assert second["subscriptions"] == 2

    assert client.post(
        "/api/push/unsubscribe", json={"endpoint": fresh_subscription()["endpoint"]}
    ).json() == {"ok": True, "removed": True, "subscriptions": 1}

    remaining = app.state.db.push_subscriptions()[0]["endpoint"]
    assert remaining == "https://push.example.com/v1/device-2"
    assert client.post("/api/push/unsubscribe", json={"endpoint": remaining}).json() == {
        "ok": True,
        "removed": True,
        "subscriptions": 0,
    }
    assert client.post("/api/push/unsubscribe", json={"endpoint": remaining}).json()["removed"] is False
    assert client.post("/api/push/unsubscribe", json={"endpoint": ""}).status_code == 400


@pytest.mark.parametrize(
    "payload",
    [
        {"endpoint": "http://push.example.com/v1/x", "keys": {"p256dh": "A" * 87, "auth": "B" * 22}},
        {"endpoint": "", "keys": {"p256dh": "A" * 87, "auth": "B" * 22}},
        {"endpoint": "https://push.example.com/v1/x", "keys": {}},
        {"endpoint": "https://push.example.com/v1/x"},
    ],
)
def test_subscribe_rejects_bad_input_with_400(client, payload):
    assert client.post("/api/push/subscribe", json=payload).status_code == 400


def test_subscribe_rejects_a_non_url(client):
    response = client.post("/api/push/subscribe", json="not an object")
    assert response.status_code == 422


def test_the_test_endpoint_reports_counts_and_prunes_expired(app_client):
    app, client = app_client
    client.post("/api/push/subscribe", json=fresh_subscription())
    client.post(
        "/api/push/subscribe", json=fresh_subscription("https://push.example.com/v1/device-2")
    )
    recorder = Recorder(statuses=[None, 410])
    app.state.push._sender = recorder

    body = client.post("/api/push/test").json()
    assert body == {"ok": True, "total": 2, "sent": 1, "failed": 0, "removed": 1}
    assert app.state.push.count() == 1
    payload = recorder.calls[0][1]
    assert payload["title"] == "HERDR · 알림 테스트"
    assert payload["agentId"] is None
    assert payload["url"] == "/frontend/"
    assert "알림이 도착했습니다" in payload["body"]


def test_the_test_endpoint_without_subscriptions_is_not_an_error(app_client):
    _app, client = app_client
    body = client.post("/api/push/test").json()
    assert body == {"ok": True, "total": 0, "sent": 0, "failed": 0, "removed": 0}


def test_push_endpoints_answer_503_when_push_is_disabled(app_client):
    app, client = app_client
    app.state.push.available = False
    app.state.push.error = "ImportError: pywebpush is not installed"
    response = client.get("/api/push/vapid-public-key")
    assert response.status_code == 503
    assert "pywebpush" in response.json()["detail"]
    assert client.post("/api/push/subscribe", json=fresh_subscription()).status_code == 503
    assert client.post("/api/push/test").status_code == 503
    # turning notifications off still works, so a stale row can be cleared
    assert client.post("/api/push/unsubscribe", json={"endpoint": "https://x/y"}).status_code == 200


def test_health_reports_notification_state(app_client):
    app, client = app_client
    body = client.get("/api/health").json()["notifications"]
    assert body["enabled"] is False
    assert body["interval_s"] == 0
    assert body["push"]["available"] is True
    assert body["subscriptions"] == 0
    assert body["notifier"]["primed"] is False
    assert app.state.db.stats()["subscriptions"] == 0


# ----------------------------------------------------------------- notifier


def test_the_first_snapshot_is_silent(tmp_path):
    settings, db, service, recorder = make_service(tmp_path)
    try:
        notifier = Notifier(settings, db, service)
        assert run(notifier.observe([agent("blocked")], notify=True)) == []
        assert run(notifier.observe([agent("blocked")])) == []
        assert recorder.calls == []
        assert notifier.primed is True
    finally:
        db.close()


def test_entering_blocked_pushes_once_with_the_latest_output(tmp_path):
    settings, db, service, recorder = make_service(tmp_path)
    try:
        notifier = Notifier(settings, db, service)
        run(notifier.observe([agent("working")], notify=False))
        db.add_message("reviewer", "agent", "output", "working…\nDeploy to staging now? (y/N)")

        delivered = run(notifier.observe([agent("blocked")]))
        assert len(delivered) == 1
        assert recorder.calls[0][1]["title"] == "[gpu-node-01] reviewer · 승인 필요"
        assert recorder.calls[0][1]["body"] == "Deploy to staging now? (y/N)"

        # same state on the next tick: no duplicate
        assert run(notifier.observe([agent("blocked")])) == []
        assert len(recorder.calls) == 1

        # approved, then blocked again: that is a new transition
        run(notifier.observe([agent("working")]))
        db.add_message("reviewer", "agent", "output", "Second approval? (y/N)")
        run(notifier.observe([agent("blocked")]))
        assert len(recorder.calls) == 2
        assert recorder.calls[1][1]["body"] == "Second approval? (y/N)"
    finally:
        db.close()


@pytest.mark.parametrize("finished", ["done", "idle"])
def test_finishing_from_working_notifies(tmp_path, finished):
    settings, db, service, recorder = make_service(tmp_path)
    try:
        notifier = Notifier(settings, db, service)
        run(notifier.observe([agent("working")], notify=False))
        db.add_message("reviewer", "agent", "output", "✓ tests pass: 18/18")
        delivered = run(notifier.observe([agent(finished)]))
        assert len(delivered) == 1
        assert recorder.calls[0][1]["title"] == "[gpu-node-01] reviewer · 작업 완료"
        assert recorder.calls[0][1]["body"] == "✓ tests pass: 18/18"
        assert run(notifier.observe([agent(finished)])) == []
    finally:
        db.close()


def test_an_approved_blocked_agent_does_not_announce_completion(tmp_path):
    settings, db, service, recorder = make_service(tmp_path)
    try:
        notifier = Notifier(settings, db, service)
        run(notifier.observe([agent("blocked")], notify=False))
        run(notifier.observe([agent("working")]))
        assert recorder.calls == []
    finally:
        db.close()


def test_nothing_is_sent_when_no_device_is_subscribed(tmp_path):
    settings, db, service, recorder = make_service(tmp_path)
    try:
        service.unsubscribe(service.subscriptions()[0]["endpoint"])
        notifier = Notifier(settings, db, service)
        run(notifier.observe([agent("working")], notify=False))
        assert run(notifier.observe([agent("blocked")])) == []
        assert recorder.calls == []
    finally:
        db.close()


def test_a_room_open_on_the_phone_is_not_pushed(tmp_path):
    settings, db, service, recorder = make_service(tmp_path)
    hub = LiveHub()
    try:
        run(hub.join_room("reviewer", object()))
        notifier = Notifier(settings, db, service, hub)
        run(notifier.observe([agent("working")], notify=False))
        assert run(notifier.observe([agent("blocked")])) == []
        assert recorder.calls == []
    finally:
        db.close()


def test_a_dead_device_does_not_stop_the_next_one(tmp_path):
    """One dead device must not stop the next device from being notified."""
    settings = make_settings(tmp_path)
    db = Database(settings.db_path)
    try:
        service = PushService(settings, db)
        dead = fresh_subscription("https://push.example.com/v1/dead")
        alive = fresh_subscription("https://push.example.com/v1/alive")
        service.subscribe(dead["endpoint"], dead["keys"]["p256dh"], dead["keys"]["auth"], now=1.0)
        service.subscribe(alive["endpoint"], alive["keys"]["p256dh"], alive["keys"]["auth"], now=2.0)
        recorder = Recorder(statuses=[410, None])
        service._sender = recorder

        notifier = Notifier(settings, db, service)
        run(notifier.observe([agent("working")], notify=False))
        delivered = run(notifier.observe([agent("blocked")]))
        assert len(delivered) == 1
        assert service.count() == 1
        assert {row["endpoint"] for row in service.subscriptions()} == {alive["endpoint"]}
        assert notifier.sent == 1
        assert service.removed_count == 1
    finally:
        db.close()


# ------------------------------------------------------------------ watcher


def test_the_default_interval_is_five_minutes():
    settings = Settings(_env_file=None, relay_mode="mock")
    assert settings.notify_poll_interval == 300
    assert settings.notify_enabled is True
    assert Settings(_env_file=None, notify_poll_interval="0").notify_enabled is False


@pytest.mark.parametrize("value", ["-1", "soon"])
def test_an_invalid_interval_is_rejected_at_startup(value):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, notify_poll_interval=value)


def test_zero_turns_the_watcher_off(tmp_path):
    app = create_app(make_settings(tmp_path))  # conftest default: 0
    with TestClient(app) as client:
        time.sleep(0.15)
        assert app.state.watcher.enabled is False
        assert app.state.watcher.ticks == 0
        assert app.state.transport.calls == []
        assert client.get("/api/health").json()["notifications"]["enabled"] is False


def test_the_watcher_lists_and_never_reads(tmp_path):
    app = create_app(make_settings(tmp_path, notify_poll_interval=300))
    with TestClient(app) as client:
        client.portal.call(app.state.watcher.tick, False)
        client.portal.call(app.state.watcher.tick, True)
        calls = app.state.transport.calls
        assert calls
        assert {call["subcommand"] for call in calls} == {"list"}
        assert app.state.watcher.ticks >= 2
        assert app.state.poller.poll_count == 0  # no room polling without a client


def test_a_status_change_reaches_the_sender_once(tmp_path):
    app = create_app(make_settings(tmp_path, notify_poll_interval=300))
    recorder = Recorder()
    with TestClient(app) as client:
        app.state.push._sender = recorder
        assert client.post("/api/push/subscribe", json=fresh_subscription()).status_code == 200

        # baseline, then the agent starts waiting for an answer
        client.portal.call(app.state.watcher.tick, False)
        app.state.transport._agents["gpu-node-01:reviewer"].status = "blocked"

        delivered = client.portal.call(app.state.watcher.tick, True)
        assert len(delivered) == 1
        assert len(recorder.calls) == 1
        payload = recorder.calls[0][1]
        assert payload["agentId"] == "reviewer"
        assert payload["title"] == "[gpu-node-01] reviewer · 승인 필요"
        assert payload["status"] == "blocked"

        # the next tick sees the same state: no second banner
        client.portal.call(app.state.watcher.tick, True)
        assert len(recorder.calls) == 1

        # and finishing is announced as well
        app.state.transport._agents["gpu-node-01:reviewer"].status = "working"
        client.portal.call(app.state.watcher.tick, True)
        assert len(recorder.calls) == 1  # approved: no banner
        app.state.transport._agents["gpu-node-01:reviewer"].status = "done"
        client.portal.call(app.state.watcher.tick, True)
        assert len(recorder.calls) == 2
        assert recorder.calls[1][1]["title"] == "[gpu-node-01] reviewer · 작업 완료"
        assert app.state.watcher.stats()["ticks"] >= 4


def test_a_broken_push_never_blocks_the_watcher_or_the_chat(tmp_path):
    app = create_app(make_settings(tmp_path, notify_poll_interval=300))
    with TestClient(app) as client:
        app.state.push.available = False
        app.state.push.error = "ImportError: pywebpush is not installed"
        client.post("/api/push/subscribe", json=fresh_subscription())
        client.portal.call(app.state.watcher.tick, False)
        app.state.transport._agents["gpu-node-01:reviewer"].status = "blocked"
        assert client.portal.call(app.state.watcher.tick, True) == []
        assert app.state.watcher.last_tick_at is not None
        assert client.get("/api/agents").status_code == 200
        assert client.get("/api/health").status_code == 200


# ----------------------------------------------------------------- frontend


def test_the_frontend_ships_the_push_and_native_feel_hooks(client):
    index = client.get("/frontend/").text
    assert 'id="bellBtn"' in index
    assert 'id="ptr"' in index
    assert "interactive-widget=resizes-content" in index

    js = client.get("/frontend/app.js").text
    assert "pushManager.subscribe" in js
    assert "requestPermission" in js
    assert "visualViewport" in js
    assert "startViewTransition" in js
    assert "홈 화면에 추가" in js
    assert 'params.get("agent")' in js
    assert "open-agent" in js

    service_worker = client.get("/sw.js").text
    assert 'addEventListener("push"' in service_worker
    assert 'addEventListener("notificationclick"' in service_worker
    assert "showNotification" in service_worker
    # Cache name carries a version suffix; bumping it is how a shell update lands.
    assert re.search(r'const CACHE = "herdr-relay-v\d+"', service_worker)

    css = client.get("/frontend/styles.css").text
    assert "--kb-inset" in css
    assert "::view-transition-old(root)" in css
    assert "-webkit-user-select: none" in css
    assert "user-select: text" in css
    assert ".ptr-ring" in css
