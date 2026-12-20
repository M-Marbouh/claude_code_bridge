from __future__ import annotations

import json
import os
from pathlib import Path

import provider_log_reader as resolver
from claude_comm import ClaudeLogReader
from codex_comm import CodexLogReader


def _record(project: str, session: str, work_dir: Path, **providers: dict) -> dict:
    return {
        "ccb_project_id": project,
        "ccb_session_id": session,
        "work_dir": str(work_dir),
        "providers": providers,
    }


def test_strict_reader_is_exact_tab_bound_and_read_only(tmp_path: Path, monkeypatch) -> None:
    codex_log = tmp_path / "tab-a-codex.jsonl"
    codex_log.write_text("{}\n", encoding="utf-8")
    record = _record(
        "project-a",
        "tab-a",
        tmp_path,
        codex={"codex_session_path": str(codex_log), "codex_session_id": "codex-tab-a"},
    )
    monkeypatch.setattr(
        resolver,
        "load_registry_by_project_id",
        lambda *_args: (_ for _ in ()).throw(AssertionError("strict lookup must not fall back by project")),
    )
    monkeypatch.setattr(
        resolver,
        "upsert_registry",
        lambda *_args: (_ for _ in ()).throw(AssertionError("strict lookup must be read-only")),
    )

    reader = resolver.provider_log_reader(
        "codex",
        tmp_path,
        "project-a",
        strict_tab=True,
        ccb_session_id="tab-a",
        registry_record=record,
        update_registry=True,
    )

    assert isinstance(reader, CodexLogReader)
    assert reader.current_log_path() == codex_log.resolve()
    assert reader._session_id_filter == "codex-tab-a"
    assert reader._allow_stale_switch is False
    assert (
        resolver.provider_log_reader(
            "codex",
            tmp_path,
            "project-a",
            strict_tab=True,
            ccb_session_id="tab-b",
            registry_record=record,
        )
        is None
    )


def test_strict_claude_reader_is_pinned_to_recorded_log(tmp_path: Path) -> None:
    claude_log = tmp_path / "tab-a-claude.jsonl"
    claude_log.write_text("{}\n", encoding="utf-8")
    record = _record(
        "project-a",
        "tab-a",
        tmp_path,
        claude={"claude_session_path": str(claude_log)},
    )

    reader = resolver.provider_log_reader(
        "claude",
        tmp_path,
        "project-a",
        strict_tab=True,
        ccb_session_id="tab-a",
        registry_record=record,
    )

    assert isinstance(reader, ClaudeLogReader)
    assert reader._latest_session() == claude_log
    assert reader._allow_session_switch is False


def test_legacy_codex_resolution_preserves_env_and_top_level_session_filter(
    tmp_path: Path, monkeypatch
) -> None:
    codex_log = tmp_path / "legacy-codex.jsonl"
    codex_log.write_text("{}\n", encoding="utf-8")
    record = _record(
        "project-a",
        "tab-a",
        tmp_path,
        codex={"codex_session_path": str(codex_log), "codex_session_id": "nested-new"},
    )
    record["codex_session_id"] = "top-level-legacy"
    monkeypatch.setenv("CODEX_SESSION_ID", "tab-a")
    monkeypatch.setattr(resolver, "load_registry_by_session_id", lambda session: record if session == "tab-a" else None)
    monkeypatch.setattr(
        resolver,
        "load_registry_by_project_id",
        lambda *_args: (_ for _ in ()).throw(AssertionError("env resolution should win")),
    )

    reader = resolver.provider_log_reader("codex", tmp_path, "project-a")

    assert isinstance(reader, CodexLogReader)
    assert reader.current_log_path() == codex_log.resolve()
    assert reader._session_id_filter == "top-level-legacy"


def test_legacy_claude_resolution_keeps_freshness_and_registry_upsert(
    tmp_path: Path, monkeypatch
) -> None:
    registry_log = tmp_path / "registry.jsonl"
    session_log = tmp_path / "session.jsonl"
    registry_log.write_text("{}\n", encoding="utf-8")
    session_log.write_text("{}\n", encoding="utf-8")
    os.utime(registry_log, (10, 10))
    os.utime(session_log, (20, 20))
    session_file = tmp_path / ".claude-session"
    session_file.write_text(
        json.dumps({"claude_session_path": str(session_log), "claude_session_id": "claude-new"}),
        encoding="utf-8",
    )
    record = _record(
        "project-a",
        "tab-a",
        tmp_path,
        claude={"claude_session_path": str(registry_log)},
    )
    updates: list[dict] = []
    monkeypatch.setenv("CCB_SESSION_ID", "tab-a")
    monkeypatch.setattr(resolver, "load_registry_by_session_id", lambda session: record if session == "tab-a" else None)
    monkeypatch.setattr(resolver, "upsert_registry", lambda updated: updates.append(updated.copy()))

    reader = resolver.provider_log_reader(
        "claude",
        tmp_path,
        "project-a",
        explicit_session_file=session_file,
        update_registry=True,
    )

    assert isinstance(reader, ClaudeLogReader)
    assert reader._preferred_session == session_log
    assert reader._allow_session_switch is True
    assert record["providers"]["claude"]["claude_session_path"] == str(session_log)
    assert len(updates) == 1


def test_request_anchor_reconciliation_requires_a_user_anchor(tmp_path: Path) -> None:
    req_id = "20260729-210000-000-1"
    codex_log = tmp_path / "codex.jsonl"
    codex_log.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": f"Quoted CCB_REQ_ID: {req_id}",
                                }
                            ],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "event_msg",
                        "payload": {
                            "type": "user_message",
                            "message": f"CCB_REQ_ID: {req_id}\nDelivered",
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    assert resolver.provider_request_anchor_seen(
        "codex",
        tmp_path,
        "project-a",
        req_id,
        log_path=codex_log,
    )
    assert not resolver.provider_request_anchor_seen(
        "codex",
        tmp_path,
        "project-a",
        "different-task",
        log_path=codex_log,
    )


def test_claude_request_anchor_reconciliation_reads_explicit_log(
    tmp_path: Path,
) -> None:
    req_id = "20260729-210000-000-2"
    claude_log = tmp_path / "claude.jsonl"
    claude_log.write_text(
        json.dumps(
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": f"CCB_REQ_ID: {req_id}\nDelivered",
                        }
                    ],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    assert resolver.provider_request_anchor_seen(
        "claude",
        tmp_path,
        "project-a",
        req_id,
        log_path=claude_log,
    )


# ---------------------------------------------------------------------------
# B1: one delivery-only matcher, wrapped text and Claude queued rows
# ---------------------------------------------------------------------------


REQ_B1 = "20261130-095857-728-348221"


def _claude_notice_text(req_id: str = REQ_B1, marker: str = "[CCB_TASK_COMPLETED]") -> str:
    return f"CCB_REQ_ID: {req_id}\n\n{marker}\nProvider: Codex\nStatus: Completed\n"


def _wrapped(text: str, tag_id: str = "2bd4") -> str:
    return f'<pasted_content id="{tag_id}">\n{text}'


def test_delivery_row_matches_claude_sources_and_wrappers() -> None:
    direct = {"type": "user", "message": {"role": "user", "content": _claude_notice_text()}}
    text_block = {
        "type": "user",
        "message": {"role": "user", "content": [{"type": "text", "text": _claude_notice_text()}]},
    }
    wrapped_user = {
        "type": "user",
        "message": {"role": "user", "content": "\n\n" + _wrapped(_claude_notice_text())},
    }
    attachment = {
        "type": "attachment",
        "isSidechain": False,
        "attachment": {
            "type": "queued_command",
            "prompt": _wrapped(_claude_notice_text()),
            "commandMode": "prompt",
        },
    }
    queued = {
        "type": "queue-operation",
        "operation": "enqueue",
        "content": _wrapped(_claude_notice_text()),
    }
    for entry in (direct, text_block, wrapped_user, attachment, queued):
        assert resolver.delivery_row_matches("claude", entry, REQ_B1), entry
        assert resolver.delivery_row_matches(
            "claude", entry, REQ_B1, completion_marker="[CCB_TASK_COMPLETED]"
        ), entry
        assert not resolver.delivery_row_matches(
            "claude", entry, REQ_B1, completion_marker="[CCB_TASK_FAILED]"
        )


def test_delivery_row_matches_codex_keeps_todays_unwrapped_rule() -> None:
    direct = {"type": "event_msg", "payload": {"type": "user_message", "message": f"CCB_REQ_ID: {REQ_B1}\n\nbody"}}
    wrapped = {"type": "event_msg", "payload": {"type": "user_message", "message": _wrapped(f"CCB_REQ_ID: {REQ_B1}\n\nbody")}}
    assert resolver.delivery_row_matches("codex", direct, REQ_B1)
    assert not resolver.delivery_row_matches("codex", wrapped, REQ_B1)


def test_delivery_row_matches_negative_rows() -> None:
    good = _claude_notice_text()
    bad_rows = [
        # malformed opening tag
        {"type": "user", "message": {"role": "user", "content": "<pasted_content id=2bd4>\n" + good}},
        # two wrappers
        {"type": "user", "message": {"role": "user", "content": '<pasted_content id="a">\n<pasted_content id="b">\n' + good}},
        # ID quoted deeper inside the wrapper
        {"type": "user", "message": {"role": "user", "content": _wrapped("> quoted first\n" + good)}},
        # wrong ID
        {"type": "user", "message": {"role": "user", "content": _claude_notice_text("20261130-095857-728-999999")}},
        # ID that is a prefix of the real ID
        {"type": "user", "message": {"role": "user", "content": _claude_notice_text("20261130-095857")}},
        # tool_result never matches
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "t", "content": good}],
            },
        },
        # sidechain row
        {"type": "user", "isSidechain": True, "message": {"role": "user", "content": good}},
        # compact summary row
        {"type": "user", "isCompactSummary": True, "message": {"role": "user", "content": good}},
        # text block plus tool_result still must not accept the tool_result text
        {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "content": good}]}},
        # attachment prompt must be queued_command type
        {"type": "attachment", "attachment": {"type": "other", "prompt": good}},
        # queue-operation must be enqueue
        {"type": "queue-operation", "operation": "dequeue", "content": good},
    ]
    for entry in bad_rows:
        assert not resolver.delivery_row_matches("claude", entry, REQ_B1), entry


def test_delivery_row_requires_completion_marker_on_next_line() -> None:
    no_marker = {"type": "user", "message": {"role": "user", "content": f"CCB_REQ_ID: {REQ_B1}\n\nbody"}}
    wrong_marker = {
        "type": "user",
        "message": {"role": "user", "content": f"CCB_REQ_ID: {REQ_B1}\n\n[CCB_TASK_FAILED]\nbody"},
    }
    marker_later = {
        "type": "user",
        "message": {
            "role": "user",
            "content": f"CCB_REQ_ID: {REQ_B1}\n\nProvider: Codex\n[CCB_TASK_COMPLETED]\n",
        },
    }
    assert not resolver.delivery_row_matches(
        "claude", no_marker, REQ_B1, completion_marker="[CCB_TASK_COMPLETED]"
    )
    assert not resolver.delivery_row_matches(
        "claude", wrong_marker, REQ_B1, completion_marker="[CCB_TASK_COMPLETED]"
    )
    assert not resolver.delivery_row_matches(
        "claude", marker_later, REQ_B1, completion_marker="[CCB_TASK_COMPLETED]"
    )


def test_delivery_file_matches_ignores_rows_before_start_offset(tmp_path: Path) -> None:
    log = tmp_path / "claude.jsonl"
    old = {"type": "user", "message": {"role": "user", "content": _wrapped(_claude_notice_text())}}
    log.write_text(json.dumps(old) + "\n", encoding="utf-8")
    pre_size = log.stat().st_size
    assert resolver.delivery_file_matches("claude", log, REQ_B1)
    assert not resolver.delivery_file_matches(
        "claude", log, REQ_B1, completion_marker="[CCB_TASK_COMPLETED]", start_offset=pre_size
    )
    with log.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "type": "queue-operation",
            "operation": "enqueue",
            "content": _wrapped(_claude_notice_text()),
        }) + "\n")
    assert resolver.delivery_file_matches(
        "claude", log, REQ_B1, completion_marker="[CCB_TASK_COMPLETED]", start_offset=pre_size
    )
