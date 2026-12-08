from __future__ import annotations

import json
import sqlite3
from pathlib import Path


def _init_opencode_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE message (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL,
                data TEXT NOT NULL
            );
            CREATE TABLE part (
                id TEXT PRIMARY KEY,
                message_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL,
                data TEXT NOT NULL
            );
            """
        )


def test_opencode_log_reader_reads_messages_and_parts_from_sqlite(tmp_path: Path) -> None:
    from opencode_comm import OpenCodeLogReader

    root = tmp_path / "storage"
    root.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "opencode.db"
    _init_opencode_db(db_path)

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO message (id, session_id, time_created, time_updated, data) VALUES (?, ?, ?, ?, ?)",
            (
                "msg_sqlite",
                "ses_sqlite",
                1700000000123,
                1700000000999,
                json.dumps({"role": "assistant"}, ensure_ascii=True),
            ),
        )
        conn.execute(
            "INSERT INTO part (id, message_id, session_id, time_created, time_updated, data) VALUES (?, ?, ?, ?, ?, ?)",
            (
                "prt_sqlite",
                "msg_sqlite",
                "ses_sqlite",
                1700000000222,
                1700000000888,
                json.dumps({"type": "text", "text": "hello from sqlite"}, ensure_ascii=True),
            ),
        )
        conn.commit()

    reader = OpenCodeLogReader(root=root, project_id="proj-test")
    messages = reader._read_messages("ses_sqlite")
    assert len(messages) == 1
    assert messages[0].get("id") == "msg_sqlite"
    assert messages[0].get("sessionID") == "ses_sqlite"
    assert messages[0].get("role") == "assistant"
    assert (messages[0].get("time") or {}).get("created") == 1700000000123

    parts = reader._read_parts("msg_sqlite")
    assert len(parts) == 1
    assert parts[0].get("id") == "prt_sqlite"
    assert parts[0].get("messageID") == "msg_sqlite"
    assert parts[0].get("sessionID") == "ses_sqlite"
    assert parts[0].get("text") == "hello from sqlite"
    assert (parts[0].get("time") or {}).get("start") == 1700000000222


def test_opencode_log_reader_falls_back_to_json_when_sqlite_has_no_matching_rows(tmp_path: Path) -> None:
    from opencode_comm import OpenCodeLogReader

    root = tmp_path / "storage"
    message_dir = root / "message" / "ses_file"
    part_dir = root / "part" / "msg_file"
    message_dir.mkdir(parents=True, exist_ok=True)
    part_dir.mkdir(parents=True, exist_ok=True)

    (message_dir / "msg_file.json").write_text(
        json.dumps(
            {
                "id": "msg_file",
                "sessionID": "ses_file",
                "role": "assistant",
                "time": {"created": 1700000100000, "completed": 1700000100010},
            },
            ensure_ascii=True,
        ),
        encoding="utf-8",
    )
    (part_dir / "prt_file.json").write_text(
        json.dumps(
            {
                "id": "prt_file",
                "messageID": "msg_file",
                "type": "text",
                "text": "hello from json",
                "time": {"start": 1700000100001},
            },
            ensure_ascii=True,
        ),
        encoding="utf-8",
    )

    db_path = tmp_path / "opencode.db"
    _init_opencode_db(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO message (id, session_id, time_created, time_updated, data) VALUES (?, ?, ?, ?, ?)",
            ("msg_other", "ses_other", 1, 2, json.dumps({"role": "assistant"}, ensure_ascii=True)),
        )
        conn.execute(
            "INSERT INTO part (id, message_id, session_id, time_created, time_updated, data) VALUES (?, ?, ?, ?, ?, ?)",
            ("prt_other", "msg_other", "ses_other", 1, 2, json.dumps({"type": "text", "text": "other"}, ensure_ascii=True)),
        )
        conn.commit()

    reader = OpenCodeLogReader(root=root, project_id="proj-test")
    messages = reader._read_messages("ses_file")
    assert len(messages) == 1
    assert messages[0].get("id") == "msg_file"
    assert messages[0].get("sessionID") == "ses_file"

    parts = reader._read_parts("msg_file")
    assert len(parts) == 1
    assert parts[0].get("id") == "prt_file"
    assert parts[0].get("messageID") == "msg_file"
    assert parts[0].get("text") == "hello from json"


def _init_opencode_db_v2(path: Path) -> None:
    """OpenCode >= 2.4.6 schema (migration line 20261203211648): session_v2 /
    session_message / session_part, per upstream packages/core/src/session/sql.ts."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE session_v2 (
                id TEXT PRIMARY KEY,
                directory TEXT NOT NULL,
                time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL
            );
            CREATE TABLE session_message (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                type TEXT NOT NULL,
                seq INTEGER NOT NULL,
                time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL,
                data TEXT NOT NULL
            );
            CREATE TABLE session_part (
                message_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                ordinal INTEGER NOT NULL,
                type TEXT NOT NULL,
                call_id TEXT,
                time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL,
                data TEXT NOT NULL,
                PRIMARY KEY (message_id, ordinal)
            );
            """
        )


_V2_USER_DATA = {
    "text": "please fix the reader",
    "time": {"created": 1700000000100},
}

# Assistant encoded blob minus `type`/`id` (upstream stores those as columns);
# content parts are also projected into session_part rows.
_V2_ASSISTANT_DATA = {
    "agent": "build",
    "model": {"id": "claude-sonnet-4-5", "providerID": "anthropic"},
    "content": [
        {"type": "reasoning", "text": "checking the schema first"},
        {"type": "text", "text": "CCB_DONE: done reply"},
    ],
    "time": {
        "created": 1700000000200,
        "firstToken": 1700000000210,
        "streamed": 1700000000290,
        "completed": 1700000000300,
    },
}


def _populate_v2_rows(conn: sqlite3.Connection, work_dir: Path) -> None:
    conn.execute(
        "INSERT INTO session_v2 (id, directory, time_created, time_updated) VALUES (?, ?, ?, ?)",
        ("ses_v2", str(work_dir), 1700000000000, 1700000000500),
    )
    conn.execute(
        "INSERT INTO session_message (id, session_id, type, seq, time_created, time_updated, data) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "msg_v2_user",
            "ses_v2",
            "user",
            1,
            1700000000100,
            1700000000100,
            json.dumps(_V2_USER_DATA, ensure_ascii=True),
        ),
    )
    conn.execute(
        "INSERT INTO session_message (id, session_id, type, seq, time_created, time_updated, data) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "msg_v2_asst",
            "ses_v2",
            "assistant",
            2,
            1700000000200,
            1700000000300,
            json.dumps(_V2_ASSISTANT_DATA, ensure_ascii=True),
        ),
    )
    conn.execute(
        "INSERT INTO session_part (message_id, session_id, ordinal, type, call_id, time_created, time_updated, data) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "msg_v2_asst",
            "ses_v2",
            0,
            "reasoning",
            None,
            1700000000210,
            1700000000220,
            json.dumps({"type": "reasoning", "text": "checking the schema first"}, ensure_ascii=True),
        ),
    )
    conn.execute(
        "INSERT INTO session_part (message_id, session_id, ordinal, type, call_id, time_created, time_updated, data) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "msg_v2_asst",
            "ses_v2",
            1,
            "text",
            None,
            1700000000280,
            1700000000300,
            json.dumps({"type": "text", "text": "CCB_DONE: done reply"}, ensure_ascii=True),
        ),
    )
    conn.commit()


def test_opencode_log_reader_reads_v2_schema(tmp_path: Path) -> None:
    from opencode_comm import OpenCodeLogReader

    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    root = tmp_path / "storage"
    root.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "opencode.db"
    _init_opencode_db_v2(db_path)
    with sqlite3.connect(db_path) as conn:
        _populate_v2_rows(conn, work_dir)

    reader = OpenCodeLogReader(root=root, work_dir=work_dir, project_id="proj-test")

    session = reader._get_latest_session_from_db()
    assert session is not None
    assert (session.get("payload") or {}).get("id") == "ses_v2"

    messages = reader._read_messages("ses_v2")
    assert len(messages) == 2
    assistant = [m for m in messages if m.get("role") == "assistant"]
    assert len(assistant) == 1
    assert assistant[0].get("id") == "msg_v2_asst"
    assert (assistant[0].get("time") or {}).get("completed") == 1700000000300

    parts = reader._read_parts("msg_v2_asst")
    assert len(parts) == 2
    # Inline content (session_message.data.content) is preferred over the
    # session_part projection; ids are synthesized from the content index.
    assert parts[0].get("id") == "msg_v2_asst:0"
    assert parts[0].get("messageID") == "msg_v2_asst"
    assert parts[0].get("sessionID") == "ses_v2"
    assert reader._extract_text(parts) == "CCB_DONE: done reply"

    state = reader.capture_state()
    assert state.get("session_id") == "ses_v2"
    assert state.get("assistant_count") == 1
    assert state.get("last_assistant_id") == "msg_v2_asst"
    assert state.get("last_assistant_has_done") is True


def test_opencode_log_reader_reads_v1_session_table(tmp_path: Path) -> None:
    from opencode_comm import OpenCodeLogReader

    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    root = tmp_path / "storage"
    root.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "opencode.db"
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE session (
                id TEXT PRIMARY KEY,
                directory TEXT NOT NULL,
                time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL
            );
            """
        )
        conn.execute(
            "INSERT INTO session (id, directory, time_created, time_updated) VALUES (?, ?, ?, ?)",
            ("ses_v1", str(work_dir), 1700000000000, 1700000000999),
        )
        conn.commit()

    reader = OpenCodeLogReader(root=root, work_dir=work_dir, project_id="proj-test")
    session = reader._get_latest_session_from_db()
    assert session is not None
    assert (session.get("payload") or {}).get("id") == "ses_v1"


def test_opencode_log_reader_survives_live_schema_swap(tmp_path: Path) -> None:
    """OpenCode can upgrade and migrate its DB while the reader (askd) keeps
    running. The cached table set must not pin it to the dropped old tables."""
    from opencode_comm import OpenCodeLogReader

    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    root = tmp_path / "storage"
    root.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "opencode.db"
    _init_opencode_db(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO message (id, session_id, time_created, time_updated, data) VALUES (?, ?, ?, ?, ?)",
            ("msg_old", "ses_old", 1, 2, json.dumps({"role": "assistant"}, ensure_ascii=True)),
        )
        conn.commit()

    reader = OpenCodeLogReader(root=root, work_dir=work_dir, project_id="proj-test")
    assert reader._read_messages("ses_old")[0].get("id") == "msg_old"

    # OpenCode "upgrades": v2 tables appear, old tables are dropped.
    with sqlite3.connect(db_path) as conn:
        _init_opencode_db_v2(db_path)
        _populate_v2_rows(conn, work_dir)
        conn.executescript("DROP TABLE message; DROP TABLE part;")
        conn.commit()

    messages = reader._read_messages("ses_v2")
    assert [m.get("id") for m in messages] == ["msg_v2_user", "msg_v2_asst"]
    assert reader._read_messages("ses_old") == []
    session = reader._get_latest_session_from_db()
    assert session is not None
    assert (session.get("payload") or {}).get("id") == "ses_v2"


def test_opencode_log_reader_finds_db_created_after_first_poll(tmp_path: Path) -> None:
    """A reader that polled before the DB existed must not stay blind to it."""
    from opencode_comm import OpenCodeLogReader

    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    root = tmp_path / "storage"
    root.mkdir(parents=True, exist_ok=True)

    reader = OpenCodeLogReader(root=root, work_dir=work_dir, project_id="proj-test")
    assert reader._get_latest_session_from_db() is None

    db_path = tmp_path / "opencode.db"
    _init_opencode_db(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE session (
                id TEXT PRIMARY KEY,
                directory TEXT NOT NULL,
                time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL
            );
            """
        )
        conn.execute(
            "INSERT INTO session (id, directory, time_created, time_updated) VALUES (?, ?, ?, ?)",
            ("ses_late", str(work_dir), 1, 2),
        )
        conn.commit()

    session = reader._get_latest_session_from_db()
    assert session is not None
    assert (session.get("payload") or {}).get("id") == "ses_late"


def test_opencode_log_reader_reads_mixed_generation_session_tables(tmp_path: Path) -> None:
    """A DB can hold sessions split across both table generations; a v2 row
    for another directory must not hide our legacy session row."""
    from opencode_comm import OpenCodeLogReader

    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    other_dir = tmp_path / "other"
    other_dir.mkdir(parents=True, exist_ok=True)
    root = tmp_path / "storage"
    root.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "opencode.db"
    _init_opencode_db_v2(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE session (
                id TEXT PRIMARY KEY,
                directory TEXT NOT NULL,
                time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL
            );
            """
        )
        # v2 session belongs to another project; our session only exists in v1.
        conn.execute(
            "INSERT INTO session_v2 (id, directory, time_created, time_updated) VALUES (?, ?, ?, ?)",
            ("ses_other_v2", str(other_dir), 1, 900),
        )
        conn.execute(
            "INSERT INTO session (id, directory, time_created, time_updated) VALUES (?, ?, ?, ?)",
            ("ses_ours_v1", str(work_dir), 1, 100),
        )
        conn.commit()

    reader = OpenCodeLogReader(root=root, work_dir=work_dir, project_id="proj-test")
    session = reader._get_latest_session_from_db()
    assert session is not None
    assert (session.get("payload") or {}).get("id") == "ses_ours_v1"

    # With a v2 session for our directory too, the newer generation wins.
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO session_v2 (id, directory, time_created, time_updated) VALUES (?, ?, ?, ?)",
            ("ses_ours_v2", str(work_dir), 1, 200),
        )
        conn.commit()
    session = reader._get_latest_session_from_db()
    assert session is not None
    assert (session.get("payload") or {}).get("id") == "ses_ours_v2"


def test_opencode_log_reader_preserves_ordinal_order_with_equal_timestamps(tmp_path: Path) -> None:
    """session_part rows sharing a timestamp must stay in ordinal order; a
    string-id sort would put ordinal 10 before 9 and split the marker."""
    from opencode_comm import OpenCodeLogReader

    root = tmp_path / "storage"
    root.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "opencode.db"
    _init_opencode_db_v2(db_path)
    with sqlite3.connect(db_path) as conn:
        # No inline `content` in the message blob -> the projection path runs.
        conn.execute(
            "INSERT INTO session_message (id, session_id, type, seq, time_created, time_updated, data) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "msg_ord",
                "ses_ord",
                "assistant",
                1,
                1700000000200,
                1700000000300,
                json.dumps({"time": {"created": 1700000000200}}, ensure_ascii=True),
            ),
        )
        for ordinal, text in ((9, "CCB_"), (10, "DONE: fixed")):
            conn.execute(
                "INSERT INTO session_part (message_id, session_id, ordinal, type, call_id, time_created, time_updated, data) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "msg_ord",
                    "ses_ord",
                    ordinal,
                    "text",
                    None,
                    1700000000210,  # identical timestamps on purpose
                    1700000000210,
                    json.dumps({"type": "text", "text": text}, ensure_ascii=True),
                ),
            )
        conn.commit()

    reader = OpenCodeLogReader(root=root, project_id="proj-test")
    parts = reader._read_parts("msg_ord")
    assert [p.get("id") for p in parts] == ["msg_ord:9", "msg_ord:10"]
    assert reader._extract_text(parts) == "CCB_DONE: fixed"


def test_opencode_log_reader_prefers_inline_content_over_lagging_projection(tmp_path: Path) -> None:
    """session_message.data.content is the source of truth; a lagging or
    absent session_part projection must not hide an inline CCB_DONE."""
    from opencode_comm import OpenCodeLogReader

    root = tmp_path / "storage"
    root.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "opencode.db"
    _init_opencode_db_v2(db_path)
    content = [
        {"type": "text", "text": "first"},
        {"type": "text", "text": "second"},
        {"type": "text", "text": "CCB_DONE: late"},
    ]
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO session_message (id, session_id, type, seq, time_created, time_updated, data) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "msg_inline",
                "ses_inline",
                "assistant",
                1,
                1700000000200,
                1700000000300,
                json.dumps({"content": content, "time": {"created": 1700000000200}}, ensure_ascii=True),
            ),
        )
        # Projection lagging: only the first two parts made it to session_part.
        for ordinal, item in enumerate(content[:2]):
            conn.execute(
                "INSERT INTO session_part (message_id, session_id, ordinal, type, call_id, time_created, time_updated, data) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "msg_inline",
                    "ses_inline",
                    ordinal,
                    "text",
                    None,
                    1700000000210,
                    1700000000210,
                    json.dumps(item, ensure_ascii=True),
                ),
            )
        conn.commit()

    reader = OpenCodeLogReader(root=root, project_id="proj-test")
    parts = reader._read_parts("msg_inline")
    assert len(parts) == 3
    assert reader._extract_text(parts) == "firstsecondCCB_DONE: late"


def test_opencode_log_reader_selects_latest_assistant_by_sequence(tmp_path: Path) -> None:
    """v2 message order follows `seq`; with equal timestamps a string-id sort
    would pick the wrong assistant ("msg_a10" sorts before "msg_a9")."""
    from opencode_comm import OpenCodeLogReader

    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    root = tmp_path / "storage"
    root.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "opencode.db"
    _init_opencode_db_v2(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO session_v2 (id, directory, time_created, time_updated) VALUES (?, ?, ?, ?)",
            ("ses_seq", str(work_dir), 1, 900),
        )
        for mid, seq, text in (
            ("msg_a9", 9, "early"),
            ("msg_a10", 10, "CCB_DONE: final"),
        ):
            conn.execute(
                "INSERT INTO session_message (id, session_id, type, seq, time_created, time_updated, data) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    mid,
                    "ses_seq",
                    "assistant",
                    seq,
                    1700000000200,  # identical timestamps on purpose
                    1700000000200,
                    json.dumps(
                        {"content": [{"type": "text", "text": text}], "time": {"created": 1700000000200}},
                        ensure_ascii=True,
                    ),
                ),
            )
        conn.commit()

    reader = OpenCodeLogReader(root=root, work_dir=work_dir, project_id="proj-test")
    state = reader.capture_state()
    assert state.get("session_id") == "ses_seq"
    assert state.get("assistant_count") == 2
    assert state.get("last_assistant_id") == "msg_a10"
    assert state.get("last_assistant_has_done") is True
