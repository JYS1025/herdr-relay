"""SQLite WAL storage and incremental (delta) history."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.db import Database
from app.herdr import split_chunks


def test_journal_mode_is_wal(tmp_path):
    db = Database(tmp_path / "relay.db")
    try:
        assert db.journal_mode == "wal"
        db.add_message("reviewer", "user", "prompt", "hello")
        assert Path(str(db.path) + "-wal").exists()
    finally:
        db.close()


@pytest.mark.parametrize(
    "previous,current,expected",
    [
        ("", "a\nb\n", "a\nb\n"),
        ("a\nb\n", "a\nb\n", ""),
        ("a\nb\n", "a\nb\nc\n", "c\n"),
        # rolling window: the top was dropped, nothing new
        ("a\nb\nc\n", "b\nc\n", ""),
        # rolling window trim plus new output
        ("a\nb\nc\n", "b\nc\nd\n", "d\n"),
        # old text is still inside the new read after a trim
        ("b\nc\n", "a\nb\nc\nd\n", "d\n"),
        # no overlap at all: treat the whole read as new
        ("x\ny\n", "1\n2\n", "1\n2\n"),
        # the window shrank (agent screen cleared): nothing new to append
        ("a\nb\nc\n", "b\n", ""),
        # same text with CRLF normalisation
        ("a\r\nb\r\n", "a\nb\n", ""),
    ],
)
def test_diff_append(previous, current, expected):
    from app.herdr import diff_append

    assert diff_append(previous, current) == expected


def test_ingest_is_incremental_and_never_duplicates(tmp_path):
    db = Database(tmp_path / "relay.db")
    try:
        first = db.ingest_output("reviewer", "line 1\nline 2\n")
        assert len(first) == 1
        assert first[0]["content"] == "line 1\nline 2"

        # the same terminal read arrives again on the next poll
        assert db.ingest_output("reviewer", "line 1\nline 2\n") == []
        assert db.count_messages("reviewer") == 1

        # window trimmed at the top, one new line appended
        added = db.ingest_output("reviewer", "line 2\nline 3\n")
        assert len(added) == 1
        assert added[0]["content"] == "line 3"
        assert db.count_messages("reviewer") == 2

        contents = [m["content"] for m in db.messages("reviewer")]
        assert contents == ["line 1\nline 2", "line 3"]
    finally:
        db.close()


def test_dedupe_key_blocks_a_replayed_chunk(tmp_path):
    db = Database(tmp_path / "relay.db")
    try:
        first = db.add_message("a", "agent", "output", "same text", dedupe_key="k1")
        second = db.add_message("a", "agent", "output", "same text", dedupe_key="k1")
        assert first is not None
        assert second is None
        assert db.count_messages("a") == 1
    finally:
        db.close()


def test_history_is_ordered_and_paged(tmp_path):
    db = Database(tmp_path / "relay.db")
    try:
        for index in range(25):
            db.add_message("a", "user", "prompt", f"msg-{index:02d}")
        rows = db.messages("a", limit=10)
        assert [r["content"] for r in rows] == [f"msg-{index:02d}" for index in range(15, 25)]
        assert db.has_more("a", rows[0]["id"]) is True

        older = db.messages("a", limit=10, before_id=rows[0]["id"])
        assert [r["content"] for r in older] == [f"msg-{index:02d}" for index in range(5, 15)]
        assert db.has_more("a", older[0]["id"]) is True

        oldest = db.messages("a", limit=10, before_id=older[0]["id"])
        assert [r["content"] for r in oldest] == [f"msg-{index:02d}" for index in range(0, 5)]
        assert db.has_more("a", oldest[0]["id"]) is False
    finally:
        db.close()


def test_agents_are_upserted_and_status_changes_reported(settings):
    from app.herdr import HerdrAgent

    db = Database(settings.db_path)
    try:
        agent = HerdrAgent(id="reviewer", pane_id="w1:p1", status="working", name="reviewer")
        changed, removed = db.upsert_agents([agent])
        assert len(changed) == 1
        assert removed == []
        assert db.get_agent("reviewer")["status"] == "working"

        assert db.upsert_agents([agent]) == ([], [])
        assert db.set_agent_status("reviewer", "blocked", "blocked") is True
        assert db.get_agent("reviewer")["status"] == "blocked"
        assert db.set_agent_status("reviewer", "blocked", "blocked") is False
        assert db.list_agents()[0]["display_name"] == "reviewer"
    finally:
        db.close()


def test_a_renamed_or_closed_agent_is_pruned(settings):
    from app.herdr import HerdrAgent

    db = Database(settings.db_path)
    try:
        db.upsert_agents(
            [
                HerdrAgent(id="old-name", pane_id="w1:p1", status="idle", name="old-name"),
                HerdrAgent(id="keep", pane_id="w1:p2", status="working", name="keep"),
            ]
        )
        changed, removed = db.upsert_agents(
            [HerdrAgent(id="new-name", pane_id="w1:p1", status="idle", name="new-name")]
        )
        assert removed == ["keep", "old-name"]
        assert {agent["id"] for agent in db.list_agents()} == {"new-name"}
        assert "new-name" in {agent["id"] for agent in changed}

        # an empty result must not wipe the cache
        assert db.upsert_agents([]) == ([], [])
        assert len(db.list_agents()) == 1
    finally:
        db.close()


def test_approval_events_are_stored_as_messages(tmp_path):
    db = Database(tmp_path / "relay.db")
    try:
        message = db.record_approval("builder", "approve", "enter")
        assert message["role"] == "system"
        assert message["kind"] == "approval"
        assert "Approve" in message["content"]
        assert db.messages("builder")[0]["content"] == "Approve (Enter)"
    finally:
        db.close()


def test_history_survives_a_restart(tmp_path):
    path = tmp_path / "relay.db"
    db = Database(path)
    db.add_message("a", "user", "prompt", "before restart")
    db.ingest_output("a", "agent says hi\n")
    db.close()

    reopened = Database(path)
    try:
        assert [m["content"] for m in reopened.messages("a")] == [
            "before restart",
            "agent says hi",
        ]
        # last_text is persisted, so the same read after a restart adds nothing
        assert reopened.ingest_output("a", "agent says hi\n") == []
    finally:
        reopened.close()


def test_long_output_is_split_into_readable_chunks():
    text = "\n".join(f"line {index:03d}" for index in range(500)) + "\n"
    chunks = split_chunks(text, limit=500)
    assert len(chunks) > 1
    assert all(len(chunk) <= 500 for chunk in chunks)
    assert "\n".join(chunks) == text.rstrip()
