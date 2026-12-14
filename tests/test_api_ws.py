"""End-to-end API and WebSocket tests against RELAY_MODE=mock."""

from __future__ import annotations

import time

from fastapi.testclient import TestClient

from app.main import create_app

from conftest import make_settings


def test_health_reports_mode_db_and_allowlist(client):
    response = client.get("/api/health")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["mode"] == "mock"
    assert body["db"]["journal_mode"] == "wal"
    assert body["allowlist"] == ["list", "prompt", "read", "send-keys"]
    assert body["poller"]["poll_count"] == 0


def test_health_probe_uses_the_transport(client):
    response = client.get("/api/health?probe=true")
    assert response.status_code == 200
    probe = response.json()["probe"]
    assert probe["ok"] is True
    assert probe["detail"].startswith("mock")
    assert "gpu-node-01" in probe["detail"]


def test_agent_list_has_badges_for_all_states(client):
    response = client.get("/api/agents")
    assert response.status_code == 200
    agents = {agent["id"]: agent for agent in response.json()["agents"]}
    # agents started by hand have no name, so they are addressed by pane id
    assert set(agents) == {"reviewer", "builder", "docs", "trainer", "eval", "w2:p1"}
    assert agents["reviewer"]["status"] == "working"
    assert agents["builder"]["status"] == "blocked"
    assert agents["docs"]["status"] == "done"
    assert agents["eval"]["status"] == "blocked"
    assert agents["w2:p1"]["status"] == "idle"
    assert agents["w2:p1"]["display_name"] == "Scratch shell"
    assert agents["builder"]["display_name"] == "builder"
    # blocked first for the "needs you" list
    assert response.json()["agents"][0]["id"] == "builder"
    assert agents["reviewer"]["kind"] == "claude"
    # one server configured: ids stay bare names and the server is still known
    assert response.json()["servers"] == ["gpu-node-01"]
    assert {agent["server"] for agent in agents.values()} == {"gpu-node-01"}
    assert all(not agent_id.startswith("gpu-node-01:") for agent_id in agents)


def test_history_starts_empty_and_returns_agent(client):
    response = client.get("/api/agents/reviewer/messages")
    assert response.status_code == 200
    body = response.json()
    assert body["messages"] == []
    assert body["has_more"] is False


def test_prompt_is_submitted_stored_and_polled(client):
    response = client.post("/api/agents/reviewer/prompt", json={"text": "check the diff"})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["message"]["role"] == "user"
    assert body["message"]["content"] == "check the diff"
    assert body["agent"]["status"] == "working"

    history = client.get("/api/agents/reviewer/messages").json()["messages"]
    assert history[0]["content"] == "check the diff"
    assert history[0]["role"] == "user"
    # the mocked agent produced a first output chunk during the post-prompt poll
    assert any(message["role"] == "agent" for message in history)


def test_prompt_to_blocked_agent_is_rejected_with_409(client):
    response = client.post("/api/agents/builder/prompt", json={"text": "go ahead"})
    assert response.status_code == 409
    assert response.json()["error"] == "agent_blocked"
    # nothing was stored as if it had been sent
    assert client.get("/api/agents/builder/messages").json()["messages"] == []


def test_empty_prompt_and_unknown_target_are_rejected(client):
    assert client.post("/api/agents/reviewer/prompt", json={"text": "   "}).status_code == 400
    assert (
        client.post("/api/agents/not%20a%20target/prompt", json={"text": "hi"}).status_code
        == 400
    )


def test_approve_key_unblocks_the_agent(client):
    response = client.post("/api/agents/builder/keys", json={"key": "approve"})
    assert response.status_code == 200
    body = response.json()
    assert body["key"] == "enter"
    assert body["action"] == "approve"
    assert body["message"]["content"] == "Approve (Enter)"
    assert body["agent"]["status"] == "working"

    history = client.get("/api/agents/builder/messages").json()["messages"]
    assert history[0]["kind"] == "approval"


def test_cancel_and_stop_keys(client):
    cancel = client.post("/api/agents/builder/keys", json={"key": "cancel"})
    assert cancel.status_code == 200
    assert cancel.json()["key"] == "esc"
    assert cancel.json()["message"]["content"] == "Cancel (Esc)"

    stop = client.post("/api/agents/reviewer/keys", json={"key": "stop"})
    assert stop.status_code == 200
    assert stop.json()["key"] == "ctrl+c"
    assert stop.json()["agent"]["status"] == "idle"


def test_disallowed_key_is_rejected_without_a_command(client, transport):
    before = transport.snapshot()["keys"]
    response = client.post("/api/agents/reviewer/keys", json={"key": "rm -rf /"})
    assert response.status_code == 400
    assert response.json()["error"] == "command_not_allowed"
    assert transport.snapshot()["keys"] == before


def test_websocket_agent_list_sends_a_snapshot(client):
    with client.websocket_connect("/ws/agents") as ws:
        first = ws.receive_json()
        assert first["type"] == "agents"
        ids = {agent["id"] for agent in first["agents"]}
        assert ids == {"reviewer", "builder", "docs", "trainer", "eval", "w2:p1"}


def test_websocket_room_sends_history_then_live_output(client):
    with client.websocket_connect("/ws/agents/reviewer") as ws:
        history = ws.receive_json()
        assert history["type"] == "history"
        assert history["messages"] == []
        assert history["agent"]["id"] == "reviewer"

        live = ws.receive_json()
        assert live["type"] == "message"
        assert live["messages"][0]["role"] == "agent"
        assert live["messages"][0]["id"] > 0


def test_websocket_room_pushes_prompts_and_answers(client):
    with client.websocket_connect("/ws/agents/reviewer") as ws:
        assert ws.receive_json()["type"] == "history"
        # initial on-demand read
        assert ws.receive_json()["type"] == "message"

        response = client.post(
            "/api/agents/reviewer/prompt", json={"text": "run the tests"}
        )
        assert response.status_code == 200

        frames = [ws.receive_json(), ws.receive_json()]
        roles = [
            message["role"]
            for frame in frames
            if frame["type"] == "message"
            for message in frame["messages"]
        ]
        assert "user" in roles
        assert "agent" in roles


def test_ping_pong_keepalive(client):
    with client.websocket_connect("/ws/agents") as ws:
        assert ws.receive_json()["type"] == "agents"
        ws.send_text("ping")
        assert ws.receive_json()["type"] == "pong"


def test_frontend_assets_are_served(client):
    index = client.get("/frontend/")
    assert index.status_code == 200
    assert "HERDR" in index.text

    for path in (
        "/frontend/app.js",
        "/frontend/styles.css",
        "/manifest.json",
        "/sw.js",
        "/icon.svg",
        "/apple-touch-icon.png",
        "/icon-180.png",
        "/icon-192.png",
        "/icon-512.png",
    ):
        assert client.get(path).status_code == 200, path

    for path in ("/apple-touch-icon.png", "/icon-192.png", "/icon-512.png"):
        response = client.get(path)
        assert response.headers["content-type"] == "image/png", path
        assert response.content[:8] == b"\x89PNG\r\n\x1a\n", path

    assert client.get("/icon-256.png").status_code == 404

    redirect = client.get("/", follow_redirects=False)
    assert redirect.status_code == 307
    assert redirect.headers["location"] == "/frontend/"


def test_no_ssh_work_without_a_connected_client(app):
    with TestClient(app):
        time.sleep(0.35)
        assert app.state.poller.poll_count == 0
        assert app.state.poller.list_count == 0
        assert app.state.transport.snapshot()["reads"] == 0


def test_room_polling_starts_on_connect_and_stops_on_close(app):
    with TestClient(app) as client:
        with client.websocket_connect("/ws/agents/reviewer") as ws:
            assert ws.receive_json()["type"] == "history"
            assert ws.receive_json()["type"] == "message"
            time.sleep(0.2)
            assert app.state.poller.poll_count >= 1
            assert app.state.transport.snapshot()["reads"] >= 1
        time.sleep(0.15)
        counted = app.state.poller.poll_count
        time.sleep(0.25)
        # after the last client leaves, the loop stops issuing reads
        assert app.state.poller.poll_count == counted


def test_relay_token_protects_api_and_websocket(tmp_path):
    settings = make_settings(tmp_path, relay_token="s3cret")
    app = create_app(settings)
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 401
        assert client.get("/api/health", headers={"X-Relay-Token": "wrong"}).status_code == 401
        ok = client.get("/api/health", headers={"X-Relay-Token": "s3cret"})
        assert ok.status_code == 200
        assert client.get("/api/health?token=s3cret").status_code == 200

        with client.websocket_connect("/ws/agents?token=s3cret") as ws:
            assert ws.receive_json()["type"] == "agents"


def test_unknown_agent_history_is_empty_not_an_error(client):
    response = client.get("/api/agents/ghost/messages")
    assert response.status_code == 200
    assert response.json()["messages"] == []


def test_bad_limit_is_validated(client):
    assert client.get("/api/agents/reviewer/messages?limit=0").status_code == 422
    assert client.get("/api/agents/reviewer/messages?limit=5000").status_code == 422
