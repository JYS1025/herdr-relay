"""Multi-server grouping: config parsing, ids, routing and cache safety."""

from __future__ import annotations

import asyncio

import pytest
from app.config import (
    DEFAULT_MOCK_SERVERS,
    ServerSpec,
    Settings,
    parse_mock_servers,
    parse_ssh_hosts,
)
from app.db import Database
from app.herdr import HerdrAgent, HerdrClient
from app.main import create_app
from app.ssh_client import CommandResult, MockHerdrTransport
from conftest import make_settings
from fastapi.testclient import TestClient


def run(coro):
    return asyncio.run(coro)


def multi_app(tmp_path):
    return create_app(make_settings(tmp_path, mock_servers="gpu-node-01,gpu-node-02"))


# --------------------------------------------------------------- SSH_HOSTS


def test_ssh_hosts_parses_labels_hosts_and_ports():
    servers = parse_ssh_hosts(
        "gpu-node-01=10.10.1.5, gpu-node-02=10.10.1.6:2222", default_user="lab"
    )
    assert servers == [
        ServerSpec(label="gpu-node-01", host="10.10.1.5", port=22, user="lab"),
        ServerSpec(label="gpu-node-02", host="10.10.1.6", port=2222, user="lab"),
    ]


def test_a_bare_host_is_accepted_and_labels_itself():
    assert parse_ssh_hosts("lab.example.edu", 22, "") == [
        ServerSpec(label="lab.example.edu", host="lab.example.edu", port=22)
    ]
    assert parse_ssh_hosts("") == []


def test_ssh_hosts_falls_back_to_the_old_single_host():
    single = Settings(_env_file=None, ssh_host="lab.example.edu", ssh_port=2200)
    assert single.servers == [
        ServerSpec(label="lab.example.edu", host="lab.example.edu", port=2200)
    ]
    assert single.multi_server is False
    assert single.server_labels == ["lab.example.edu"]

    both = Settings(
        _env_file=None,
        ssh_host="old.example",
        ssh_hosts="gpu-node-01=10.10.1.5,gpu-node-02=10.10.1.6",
    )
    assert both.server_labels == ["gpu-node-01", "gpu-node-02"]
    assert both.multi_server is True


@pytest.mark.parametrize(
    "value",
    [
        "gpu node=10.10.1.5",  # label with a space
        "gpu/node=10.10.1.5",  # label with a slash
        "gpu-node-01=10.10.1.5; rm -rf /",  # shell fragment in the host
        "gpu-node-01=$(id)",  # shell expansion in the host
        "gpu-node-01=10.10.1.5:notaport",
        "gpu-node-01=10.10.1.5:70000",
        "a=10.10.1.5,a=10.10.1.6",  # duplicate labels
    ],
)
def test_malformed_server_config_is_rejected_at_startup(value):
    with pytest.raises(ValueError):
        Settings(_env_file=None, ssh_hosts=value)


def test_mock_servers_default_is_two_machines_and_labels_are_validated():
    assert parse_mock_servers(DEFAULT_MOCK_SERVERS) == ["gpu-node-01", "gpu-node-02"]
    assert Settings(_env_file=None).mock_server_labels == ["gpu-node-01", "gpu-node-02"]
    with pytest.raises(ValueError):
        Settings(_env_file=None, mock_servers="gpu node-01")
    with pytest.raises(ValueError):
        Settings(_env_file=None, mock_servers="a,a")


# ------------------------------------------------------ mock fan-out and ids


def test_mock_mode_lists_agents_on_two_servers_with_distinct_ids(tmp_path):
    app = multi_app(tmp_path)
    with TestClient(app) as client:
        body = client.get("/api/agents").json()
    agents = body["agents"]
    assert body["servers"] == ["gpu-node-01", "gpu-node-02"]
    assert {agent["server"] for agent in agents} == {"gpu-node-01", "gpu-node-02"}
    ids = [agent["id"] for agent in agents]
    assert len(ids) == len(set(ids))
    # ids carry the server once more than one machine is watched
    assert "gpu-node-01:reviewer" in ids
    assert "gpu-node-02:trainer" in ids
    # the pane-id agent keeps its pane id after the prefix
    assert "gpu-node-02:w2:p1" in ids


def test_a_single_mock_server_keeps_bare_ids(tmp_path):
    app = create_app(make_settings(tmp_path, mock_servers="gpu-node-02"))
    with TestClient(app) as client:
        agents = client.get("/api/agents").json()["agents"]
    assert {agent["server"] for agent in agents} == {"gpu-node-02"}
    assert all(not agent["id"].startswith("gpu-node-02:") for agent in agents)
    assert "reviewer" in {agent["id"] for agent in agents}


def test_commands_are_routed_to_the_agents_own_server(tmp_path):
    app = multi_app(tmp_path)
    with TestClient(app) as client:
        assert client.get("/api/agents").status_code == 200

        response = client.post(
            "/api/agents/gpu-node-02:trainer/prompt", json={"text": "stop the sweep"}
        )
        assert response.status_code == 200
        assert response.json()["agent"]["server"] == "gpu-node-02"

        approve = client.post(
            "/api/agents/gpu-node-02:eval/keys", json={"key": "approve"}
        )
        assert approve.status_code == 200
        assert approve.json()["agent"]["server"] == "gpu-node-02"

        assert client.get("/api/agents/gpu-node-01:reviewer/messages").status_code == 200

    calls = app.state.transport.calls
    routed = [call for call in calls if call["subcommand"] != "list"]
    assert routed, calls
    prompt_call = next(call for call in routed if call["subcommand"] == "prompt")
    assert prompt_call["server"] == "gpu-node-02"
    # the command carried the bare herdr name, not the relay's compound id
    assert prompt_call["args"][0] == "trainer"
    key_call = next(call for call in routed if call["subcommand"] == "send-keys")
    assert key_call["server"] == "gpu-node-02"
    assert key_call["args"][0] == "eval"
    assert all(call["server"] in {"gpu-node-01", "gpu-node-02"} for call in routed)
    assert all(":" not in call["args"][0] for call in routed)


def test_history_is_kept_apart_per_server(tmp_path):
    app = multi_app(tmp_path)
    with TestClient(app) as client:
        client.post("/api/agents/gpu-node-02:trainer/prompt", json={"text": "hello"})
        second = client.get("/api/agents/gpu-node-02:trainer/messages").json()["messages"]
        first = client.get("/api/agents/gpu-node-01:reviewer/messages").json()["messages"]
    assert next(message["content"] for message in second) == "hello"
    assert first == []


def test_prompt_to_an_unknown_compound_id_is_rejected(tmp_path):
    app = multi_app(tmp_path)
    with TestClient(app) as client:
        assert client.get("/api/agents").status_code == 200
        response = client.post(
            "/api/agents/gpu-node-09:ghost/prompt", json={"text": "hi"}
        )
    assert response.status_code == 400


# ------------------------------------------- duplicate names across servers


class TwoNodeTransport:
    """Both machines expose an agent called `reviewer`."""

    def __init__(self, fail: set[str] | None = None):
        self.calls: list[tuple[str, list[str], str | None]] = []
        self.fail = fail or set()

    def server_labels(self):
        return ["gpu-node-01", "gpu-node-02"]

    async def run(self, subcommand, args, timeout=None, server=None):
        self.calls.append((subcommand, list(args), server))
        if server in self.fail:
            return CommandResult.error("transport_error", "unreachable")
        if subcommand == "list":
            return CommandResult.ok(
                {
                    "result": {
                        "agents": [
                            {
                                "pane_id": "w1:p1",
                                "name": "reviewer",
                                "agent": "claude",
                                "agent_status": "idle",
                                "server": server,
                            }
                        ]
                    }
                }
            )
        return CommandResult.ok({"result": {"read": {"text": "ok\n"}}})

    async def close(self):
        return None


def test_same_agent_name_on_two_servers_gets_two_ids(settings):
    client = HerdrClient(TwoNodeTransport(), settings)
    listing = run(client.list_agents())
    assert [agent.id for agent in listing.agents] == [
        "gpu-node-01:reviewer",
        "gpu-node-02:reviewer",
    ]
    assert {agent.server for agent in listing.agents} == {"gpu-node-01", "gpu-node-02"}

    run(client.read("reviewer", server="gpu-node-02"))
    assert client.transport.calls[-1] == (
        "read",
        ["reviewer", "--source", "recent-unwrapped", "--lines", str(settings.herdr_read_lines)],
        "gpu-node-02",
    )


def test_a_failing_server_keeps_its_cache_and_the_other_list_still_works(settings):
    transport = TwoNodeTransport(fail={"gpu-node-02"})
    client = HerdrClient(transport, settings)
    listing = run(client.list_agents())
    assert listing.servers_ok == {"gpu-node-01"}
    assert [agent.id for agent in listing.agents] == ["gpu-node-01:reviewer"]

    db = Database(settings.db_path)
    try:
        # a stale room from the silent server survives the partial snapshot
        db.upsert_agents(
            [
                HerdrAgent(
                    id="gpu-node-02:worker",
                    pane_id="w1:p4",
                    status="working",
                    name="worker",
                    server="gpu-node-02",
                )
            ]
        )
        db.upsert_agents(listing.agents, servers_ok=listing.servers_ok)
        ids = {agent["id"] for agent in db.list_agents()}
        assert ids == {"gpu-node-01:reviewer", "gpu-node-02:worker"}

        # once that server answers again, its closed room is pruned normally
        db.upsert_agents(listing.agents, servers_ok={"gpu-node-01", "gpu-node-02"})
        assert {agent["id"] for agent in db.list_agents()} == {"gpu-node-01:reviewer"}
    finally:
        db.close()


def test_every_server_failing_is_an_error_not_an_empty_list(settings):
    from app.herdr import HerdrError

    client = HerdrClient(TwoNodeTransport(fail={"gpu-node-01", "gpu-node-02"}), settings)
    with pytest.raises(HerdrError):
        run(client.list_agents())


# --------------------------------------------------------------- cache/route


def test_route_prefers_the_herdr_name_over_the_relay_id(settings):
    db = Database(settings.db_path)
    try:
        db.upsert_agents(
            [
                HerdrAgent(
                    id="gpu-node-01:reviewer",
                    pane_id="w1:p1",
                    status="working",
                    name="reviewer",
                    server="gpu-node-01",
                ),
                HerdrAgent(
                    id="gpu-node-02:w2:p1",
                    pane_id="w2:p1",
                    status="idle",
                    server="gpu-node-02",
                ),
            ]
        )
        assert db.agent_route("gpu-node-01:reviewer") == ("gpu-node-01", "reviewer")
        assert db.agent_route("gpu-node-02:w2:p1") == ("gpu-node-02", "w2:p1")
        assert db.agent_route("ghost") is None
        assert db.server_names() == ["gpu-node-01", "gpu-node-02"]
    finally:
        db.close()


def test_an_old_single_server_cache_is_migrated_in_place(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE agents (
            id TEXT PRIMARY KEY, name TEXT, display_name TEXT NOT NULL,
            pane_id TEXT NOT NULL, status TEXT NOT NULL, raw_status TEXT,
            kind TEXT, title TEXT, cwd TEXT, workspace_id TEXT, tab_id TEXT,
            focused INTEGER NOT NULL DEFAULT 0,
            interactive_ready INTEGER NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL
        );
        INSERT INTO agents (id, name, display_name, pane_id, status, updated_at)
        VALUES ('reviewer', 'reviewer', 'reviewer', 'w1:p1', 'working', 1.0);
        """
    )
    conn.commit()
    conn.close()

    db = Database(path)
    try:
        agent = db.get_agent("reviewer")
        assert agent["server"] == ""  # unknown until the next snapshot
        assert agent["status"] == "working"
        assert db.agent_route("reviewer") == ("", "reviewer")
    finally:
        db.close()


# ----------------------------------------------------- markdown mock fixture


def test_mock_docs_agent_carries_a_table_and_a_code_block(tmp_path):
    settings = make_settings(tmp_path)
    transport = MockHerdrTransport(settings)
    listing = run(HerdrClient(transport, settings).list_agents())
    docs = next(agent for agent in listing.agents if agent.id == "docs")
    text = run(HerdrClient(transport, settings).read(docs.target, server=docs.server))
    assert "| 엔드포인트 | 메서드 | 상태 |" in text
    assert "| --- | --- | --- |" in text
    assert "```python" in text
    assert "### 인증 미들웨어" in text
