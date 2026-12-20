"""
Tests for phase-based Codex reply assembly.

Codex writes every assistant message to its rollout log twice (an
event_msg/agent_message twin plus a response_item/message record). Interim
progress is tagged phase=="commentary" and the final report phase=="final_answer".
The reply Claude receives must contain ONLY the final report -- no commentary,
no duplicate lines -- while older logs without phase metadata keep working.
"""
from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace
from pathlib import Path

import caskd_session
import codex_comm
from askd.adapters import codex as codex_adapter
from askd.adapters.base import ProviderRequest, QueuedTask, ResolvedRoute
from ccb_protocol import DONE_PREFIX, REQ_ID_PREFIX, make_req_id
from codex_comm import CodexLogReader, CodexTurnContext, read_latest_turn_context
from live_sessions import LiveSession, Resolution


# --------------------------------------------------------------------------
# _extract_event phase tagging
# --------------------------------------------------------------------------

def _resp_message(text: str, phase: str | None) -> dict:
    payload = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}
    if phase is not None:
        payload["phase"] = phase
    return {"type": "response_item", "payload": payload}


def _event_agent_message(text: str) -> dict:
    return {"type": "event_msg", "payload": {"type": "agent_message", "message": text}}


def _user_message(text: str) -> dict:
    return {"type": "event_msg", "payload": {"type": "user_message", "message": text}}


def test_extract_event_tags_final_answer() -> None:
    role, text, phase = CodexLogReader._extract_event(_resp_message("the report", "final_answer"))
    assert role == "assistant"
    assert text == "the report"
    assert phase == "final_answer"


def test_extract_event_tags_commentary() -> None:
    _, _, phase = CodexLogReader._extract_event(_resp_message("working on it", "commentary"))
    assert phase == "commentary"


def test_extract_event_event_twin_is_event_phase() -> None:
    # The agent_message twin carries no phase -> labelled "event" so it is
    # excluded from the final-answer selection (this is what kills the dup).
    role, text, phase = CodexLogReader._extract_event(_event_agent_message("the report"))
    assert role == "assistant"
    assert phase == "event"


def test_extract_event_response_item_without_phase_is_event() -> None:
    _, _, phase = CodexLogReader._extract_event(_resp_message("legacy text", None))
    assert phase == "event"


def test_extract_event_user_has_empty_phase() -> None:
    role, _, phase = CodexLogReader._extract_event(_user_message("a question"))
    assert role == "user"
    assert phase == ""


def test_extracts_turn_lifecycle_events_without_changing_message_contract() -> None:
    started = {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn-a",
        "turn_attribution": {"turn_id": "turn-a", "turn_trigger": "user", "parent_turn_id": None}}}
    complete = {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn-a",
        "root_turn_id": "root-a"}}
    aborted = {"type": "event_msg", "payload": {"type": "turn_aborted", "turn_id": "turn-a",
        "reason": "interrupted"}}
    assert CodexLogReader._extract_event(started) == ("turn", "turn-a", "task_started")
    assert CodexLogReader._extract_event(complete) == ("turn", "turn-a", "task_complete")
    assert CodexLogReader._extract_event(aborted) == ("turn", "turn-a", "turn_aborted")
    assert CodexLogReader._extract_event({"type": "event_msg", "payload": {
        "type": "task_complete", "root_turn_id": "root-a"}}) is None


# --------------------------------------------------------------------------
# _assemble_reply
# --------------------------------------------------------------------------

def test_assemble_reply_returns_final_only() -> None:
    req_id = "20260603-101010-000-1-1"
    terminal_reply = f"Implemented the fix.\nFiles: a.ts\nCCB_DONE: {req_id}"
    combined = "\n".join([
        "I'm checking blast radius first.",
        "tsc passed, running tests.",
        terminal_reply,
    ])
    reply = codex_adapter._assemble_reply(terminal_reply, "Earlier final.", combined, req_id)
    assert reply == "Implemented the fix.\nFiles: a.ts"
    assert "checking blast radius" not in reply
    assert "Earlier final" not in reply
    assert "CCB_DONE" not in reply


def test_assemble_reply_uses_latest_final_for_degraded_completion() -> None:
    req_id = "20260603-101010-000-1-2"
    combined = "Earlier final.\nLatest final."
    reply = codex_adapter._assemble_reply(None, "Latest final.", combined, req_id)
    assert reply == "Latest final."


def test_assemble_reply_legacy_fallback_when_no_phase() -> None:
    # Old Codex: no final_answer captured -> fall back to full anchor->DONE span.
    req_id = "20260603-101010-000-1-3"
    combined = f"Legacy single message reply.\nCCB_DONE: {req_id}"
    reply = codex_adapter._assemble_reply(None, None, combined, req_id)
    assert reply == "Legacy single message reply."


# --------------------------------------------------------------------------
# Adapter end-to-end: handle_task drives phase filtering + DONE detection
# --------------------------------------------------------------------------

class _FakeBackend:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def send_text(self, pane_id, text) -> None:
        self.sent.append(text)

    def is_alive(self, pane_id) -> bool:
        return True


class _FakeSession:
    def __init__(self, work_dir: Path) -> None:
        self.work_dir = str(work_dir)
        self.data = {}
        self.codex_session_path = None
        self.codex_session_id = None
        self.bindings: list[dict] = []

    def ensure_pane(self):
        return True, "pane-1"

    def update_codex_log_binding(self, **kwargs) -> None:
        self.bindings.append(kwargs)


class _ScriptedReader:
    """Yields a fixed sequence of (role, text, phase) events, one per call."""

    def __init__(self, events: list[tuple[str, str, str]], log_path: Path | None = None) -> None:
        self._events = list(events)
        self._log_path = log_path

    def capture_state(self) -> dict:
        return {"log_path": self._log_path, "offset": 0}

    def wait_for_event(self, state, timeout):
        if self._events:
            return self._events.pop(0), state
        return None, state

    def current_log_path(self):
        return None


class _TimedReader(_ScriptedReader):
    def __init__(self, events, log_path=None, delays=None, event_paths=None):
        super().__init__(events, log_path)
        self._delays = list(delays or [])
        self._event_paths = list(event_paths or [])
        self._index = 0

    def wait_for_event(self, state, timeout):
        if not self._events:
            time.sleep(timeout)
            return None, state
        delay = self._delays[self._index] if self._index < len(self._delays) else 0.0
        if delay > timeout:
            time.sleep(timeout)
            return None, state
        if delay:
            time.sleep(delay)
        event = self._events.pop(0)
        if self._index < len(self._event_paths):
            state = dict(state, log_path=self._event_paths[self._index])
        self._index += 1
        return event, state

    def try_get_event(self, state):
        if not self._events:
            return None, state
        self._index += 1
        return self._events.pop(0), state


def _drive_handle_task(
    monkeypatch,
    tmp_path: Path,
    req_id: str,
    events: list[tuple[str, str, str]],
    *,
    show_tier: bool = False,
    include_anchor: bool = True,
    timeout_s: float = 5.0,
    log_path: Path | None = None,
    session_obj: _FakeSession | None = None,
    suppress_completion_hook: bool = False,
    notifications: list[dict] | None = None,
    caller_work_dir: str = "",
    timeout_explicit: bool = True,
    reader_delays: list[float] | None = None,
    event_log_paths: list[Path | None] | None = None,
    idle_timeout_s: float | None = None,
    max_wait_s: float | None = None,
    reader_factory=None,
    has_actionable_waiting=None,
    cancel_event=None,
    mark_cancelled: bool = False,
):
    # Prepend the user anchor so anchor_seen flips before assistant events.
    scripted = list(events)
    if include_anchor:
        scripted = [("user", f"{REQ_ID_PREFIX} {req_id}", "")] + scripted

    session = session_obj or _FakeSession(tmp_path)
    monkeypatch.setattr(codex_adapter, "load_project_session", lambda wd: session)
    monkeypatch.setattr(codex_adapter, "get_backend_for_session", lambda data: _FakeBackend())
    factory = reader_factory or (
        lambda **kw: _TimedReader(scripted, log_path=log_path, delays=reader_delays, event_paths=event_log_paths)
    )
    monkeypatch.setattr(codex_adapter, "CodexLogReader", factory)
    monkeypatch.setattr(
        codex_adapter,
        "notify_completion",
        lambda **kw: notifications.append(kw) if notifications is not None else None,
    )
    monkeypatch.setattr(codex_adapter, "_write_log", lambda line: None)

    req = ProviderRequest(
        client_id="c", work_dir=str(tmp_path), timeout_s=timeout_s, quiet=True,
        timeout_explicit=timeout_explicit,
        idle_timeout_s=idle_timeout_s,
        max_wait_s=max_wait_s,
        message="do the thing", caller="claude", req_id=req_id,
        show_tier=show_tier,
        suppress_completion_hook=suppress_completion_hook,
        caller_work_dir=caller_work_dir,
    )
    task = QueuedTask(
        request=req, created_ms=0, req_id=req_id, done_event=threading.Event(),
        cancel_event=cancel_event, cancelled=mark_cancelled,
    )
    task.has_actionable_waiting = has_actionable_waiting

    adapter = codex_adapter.CodexAdapter()
    return adapter.handle_task(task)


def test_matching_task_complete_releases_unmarked_final_and_marker_wins(monkeypatch, tmp_path: Path) -> None:
    req_id = make_req_id()
    final = "Final report."
    terminal = [("turn", "turn-own", "task_started"),
                ("user", f"{REQ_ID_PREFIX} {req_id}", ""),
                ("assistant", final, "final_answer"),
                ("turn", "turn-own", "task_complete")]
    result = _drive_handle_task(monkeypatch, tmp_path, req_id, terminal, include_anchor=False,
                                timeout_explicit=False, idle_timeout_s=5, max_wait_s=10)
    assert result.exit_code == 2
    assert result.done_seen is False
    assert result.reply.startswith(final)
    assert "turn ended without CCB_DONE" in result.reply

    marked = [("turn", "turn-own", "task_started"),
              ("user", f"{REQ_ID_PREFIX} {req_id}", ""),
              ("assistant", f"{final}\nCCB_DONE: {req_id}", "final_answer"),
              ("turn", "turn-own", "task_complete")]
    result = _drive_handle_task(monkeypatch, tmp_path, req_id, marked, include_anchor=False,
                                timeout_explicit=False, idle_timeout_s=5, max_wait_s=10)
    assert result.done_seen is True
    assert result.exit_code == 0


def test_stale_turn_complete_does_not_release_anchored_turn(monkeypatch, tmp_path: Path) -> None:
    req_id = make_req_id()
    events = [("turn", "turn-own", "task_started"),
              ("user", f"{REQ_ID_PREFIX} {req_id}", ""),
              ("turn", "turn-stale", "task_complete"),
              ("assistant", "Still working", "commentary")]
    result = _drive_handle_task(monkeypatch, tmp_path, req_id, events, include_anchor=False, timeout_s=0.05,
                                timeout_explicit=False, idle_timeout_s=5, max_wait_s=10)
    assert result.exit_code == 2
    assert "turn ended without CCB_DONE" not in result.reply


def test_unknown_anchor_turn_id_uses_idle_fallback(monkeypatch, tmp_path: Path) -> None:
    req_id = make_req_id()
    transcript = tmp_path / "bound.jsonl"
    transcript.touch()
    monkeypatch.setenv("CCB_CODEX_IDLE_TIMEOUT_S", "0.06")
    monkeypatch.setenv("CCB_CODEX_MAX_WAIT_S", "1")
    result = _drive_handle_task(
        monkeypatch, tmp_path, req_id,
        [("turn", "turn-own", "task_complete"),
         ("turn", "turn-next", "task_started"),
         ("assistant", "Later turn final.", "final_answer"),
         ("turn", "turn-next", "task_complete")],
        timeout_explicit=False, idle_timeout_s=0.06, max_wait_s=1,
        log_path=transcript,
    )
    assert result.exit_code == 2
    assert "idle timeout" in result.reply
    assert "turn ended without CCB_DONE" not in result.reply


def test_known_anchor_turn_id_releases_on_its_first_task_complete(monkeypatch, tmp_path: Path) -> None:
    req_id = make_req_id()
    transcript = tmp_path / "bound.jsonl"
    transcript.touch()
    result = _drive_handle_task(
        monkeypatch, tmp_path, req_id,
        [("turn", "turn-own", "task_started"),
         ("user", f"{REQ_ID_PREFIX} {req_id}", ""),
         ("assistant", "First turn final.", "final_answer"),
         ("turn", "turn-own", "task_complete")],
        include_anchor=False, timeout_explicit=False, idle_timeout_s=1, max_wait_s=2,
        log_path=transcript,
    )
    assert result.exit_code == 2
    assert "First turn final." in result.reply
    assert "turn ended without CCB_DONE" in result.reply


def test_abort_releases_for_actionable_queued_work(monkeypatch, tmp_path: Path) -> None:
    req_id = make_req_id()
    transcript = tmp_path / "bound.jsonl"
    transcript.touch()
    events = [("turn", "turn-own", "task_started"),
              ("user", f"{REQ_ID_PREFIX} {req_id}", ""),
              ("assistant", "Partial text", "commentary"),
              ("turn", "turn-own", "turn_aborted")]
    result = _drive_handle_task(monkeypatch, tmp_path, req_id, events, include_anchor=False,
                                timeout_explicit=False, idle_timeout_s=5, max_wait_s=10,
                                log_path=transcript, has_actionable_waiting=lambda: True)
    assert result.exit_code == 2
    assert result.done_seen is False
    assert "turn was interrupted" in result.reply


def test_abort_continuation_with_marker_completes_once(monkeypatch, tmp_path: Path) -> None:
    req_id = make_req_id()
    transcript = tmp_path / "bound.jsonl"
    transcript.touch()
    notifications: list[dict] = []
    events = [("turn", "turn-own", "task_started"),
              ("user", f"{REQ_ID_PREFIX} {req_id}", ""),
              ("assistant", "Partial text", "commentary"),
              ("turn", "turn-own", "turn_aborted"),
              ("turn", "turn-next", "task_started"),
              ("assistant", f"Continued.\nCCB_DONE: {req_id}", "final_answer")]
    result = _drive_handle_task(monkeypatch, tmp_path, req_id, events, include_anchor=False,
                                timeout_explicit=False, idle_timeout_s=5, max_wait_s=10,
                                notifications=notifications, log_path=transcript)
    assert result.exit_code == 0
    assert result.done_seen is True
    assert len(notifications) == 1


def test_abort_drain_consumes_continuation_and_marker_without_releasing_parked(monkeypatch, tmp_path: Path) -> None:
    req_id = make_req_id()
    transcript = tmp_path / "bound.jsonl"
    transcript.touch()
    marker = f"Finished original\nCCB_DONE: {req_id}"

    class _BatchReader(_ScriptedReader):
        def __init__(self):
            super().__init__([("turn", "turn-own", "task_started"),
                              ("user", f"{REQ_ID_PREFIX} {req_id}", ""),
                              ("assistant", "Partial", "commentary"),
                              ("turn", "turn-own", "turn_aborted")], transcript)
            self.batch = []

        def wait_for_event(self, state, timeout):
            event = self._events.pop(0) if self._events else None
            if event and event[2] == "turn_aborted":
                self.batch = [("turn", "turn-next", "task_started"),
                              ("user", "Continue", ""),
                              ("assistant", "Continued work", "commentary"),
                              ("assistant", marker, "final_answer")]
            return event, state

        def try_get_event(self, state):
            return (self.batch.pop(0), state) if self.batch else (None, state)

    reader = _BatchReader()
    result = _drive_handle_task(monkeypatch, tmp_path, req_id, [], include_anchor=False,
                                timeout_explicit=False, idle_timeout_s=1, max_wait_s=2,
                                log_path=transcript, reader_factory=lambda **kw: reader,
                                has_actionable_waiting=lambda: True)
    assert result.done_seen is True
    assert result.reply == "Finished original"
    assert reader.batch == []


def test_abort_drain_clearing_parked_state_does_not_release_continuation(monkeypatch, tmp_path: Path) -> None:
    req_id = make_req_id()
    transcript = tmp_path / "bound.jsonl"
    transcript.touch()

    class _BatchReader(_ScriptedReader):
        def __init__(self):
            super().__init__([("turn", "turn-own", "task_started"),
                              ("user", f"{REQ_ID_PREFIX} {req_id}", ""),
                              ("assistant", "Partial", "commentary"),
                              ("turn", "turn-own", "turn_aborted")], transcript)
            self.batch = []

        def wait_for_event(self, state, timeout):
            event = self._events.pop(0) if self._events else None
            if event and event[2] == "turn_aborted":
                self.batch = [("turn", "turn-next", "task_started"),
                              ("user", "Continue", ""),
                              ("assistant", "Continued work in progress", "commentary")]
            return event, state

        def try_get_event(self, state):
            return (self.batch.pop(0), state) if self.batch else (None, state)

    reader = _BatchReader()
    result = _drive_handle_task(monkeypatch, tmp_path, req_id, [], include_anchor=False,
                                timeout_explicit=False, idle_timeout_s=0.06, max_wait_s=1,
                                log_path=transcript, reader_factory=lambda **kw: reader,
                                has_actionable_waiting=lambda: True)
    assert result.exit_code == 2
    assert "interrupted; released for queued work" not in result.reply
    assert "idle timeout" in result.reply


def test_completion_drain_stops_before_followup_and_preserves_anchored_final(monkeypatch, tmp_path: Path) -> None:
    req_id = make_req_id()
    transcript = tmp_path / "bound.jsonl"

    class _BatchReader(_ScriptedReader):
        def __init__(self):
            super().__init__([("turn", "turn-own", "task_started"),
                              ("user", f"{REQ_ID_PREFIX} {req_id}", ""),
                              ("assistant", "ORIGINAL REPORT", "final_answer"),
                              ("turn", "turn-own", "task_complete")], transcript)
            self.batch = []

        def wait_for_event(self, state, timeout):
            event = self._events.pop(0) if self._events else None
            if event and event[2] == "task_complete":
                self.batch = [("turn", "turn-next", "task_started"),
                              ("user", "Unrelated follow-up", ""),
                              ("assistant", "UNRELATED ANSWER", "final_answer"),
                              ("turn", "turn-next", "task_complete")]
            return event, state

        def try_get_event(self, state):
            return (self.batch.pop(0), state) if self.batch else (None, state)

    reader = _BatchReader()
    result = _drive_handle_task(monkeypatch, tmp_path, req_id, [], include_anchor=False,
                                timeout_explicit=False, idle_timeout_s=1, max_wait_s=2,
                                log_path=transcript, reader_factory=lambda **kw: reader)
    assert result.exit_code == 2
    assert "ORIGINAL REPORT" in result.reply
    assert "UNRELATED ANSWER" not in result.reply
    assert len(reader.batch) == 4


def test_completion_drain_stops_before_repair_marker(monkeypatch, tmp_path: Path) -> None:
    req_id = make_req_id()
    transcript = tmp_path / "bound.jsonl"

    class _BatchReader(_ScriptedReader):
        def __init__(self):
            super().__init__([("turn", "turn-own", "task_started"),
                              ("user", f"{REQ_ID_PREFIX} {req_id}", ""),
                              ("assistant", "ORIGINAL REPORT", "final_answer"),
                              ("turn", "turn-own", "task_complete")], transcript)
            self.batch = []

        def wait_for_event(self, state, timeout):
            event = self._events.pop(0) if self._events else None
            if event and event[2] == "task_complete":
                self.batch = [("turn", "turn-next", "task_started"),
                              ("user", "Please add marker", ""),
                              ("assistant", f"Repair\nCCB_DONE: {req_id}", "final_answer")]
            return event, state

        def try_get_event(self, state):
            return (self.batch.pop(0), state) if self.batch else (None, state)

    reader = _BatchReader()
    result = _drive_handle_task(monkeypatch, tmp_path, req_id, [], include_anchor=False,
                                timeout_explicit=False, idle_timeout_s=1, max_wait_s=2,
                                log_path=transcript, reader_factory=lambda **kw: reader)
    assert result.exit_code == 2
    assert result.done_seen is False
    assert "ORIGINAL REPORT" in result.reply
    assert "Repair" not in result.reply
    assert len(reader.batch) == 3


def test_marker_before_batched_task_complete_finishes_without_incomplete_note(monkeypatch, tmp_path: Path) -> None:
    req_id = make_req_id()
    transcript = tmp_path / "bound.jsonl"

    class _BatchReader(_ScriptedReader):
        def __init__(self):
            super().__init__([("turn", "turn-own", "task_started"),
                              ("user", f"{REQ_ID_PREFIX} {req_id}", ""),
                              ("assistant", f"Finished\nCCB_DONE: {req_id}", "final_answer")], transcript)
            self.batch = [("turn", "turn-own", "task_complete")]

        def try_get_event(self, state):
            return (self.batch.pop(0), state) if self.batch else (None, state)

    reader = _BatchReader()
    result = _drive_handle_task(monkeypatch, tmp_path, req_id, [], include_anchor=False,
                                timeout_explicit=False, idle_timeout_s=1, max_wait_s=2,
                                log_path=transcript, reader_factory=lambda **kw: reader)
    assert result.exit_code == 0
    assert result.done_seen is True
    assert "turn ended without CCB_DONE" not in result.reply
    assert len(reader.batch) == 1


def test_stale_log_switch_clears_unanchored_pending_turn(monkeypatch, tmp_path: Path) -> None:
    req_id = make_req_id()
    old_log, new_log = tmp_path / "old.jsonl", tmp_path / "new.jsonl"
    old_log.touch()
    new_log.touch()

    class _SwitchReader(_ScriptedReader):
        def __init__(self, events, log):
            super().__init__(events, log)

    readers = [_SwitchReader([("turn", "stale-turn", "task_started"), None], old_log),
               _SwitchReader([("user", f"{REQ_ID_PREFIX} {req_id}", ""),
                              ("turn", "stale-turn", "task_complete")], new_log)]

    def factory(**kwargs):
        return readers.pop(0)

    monkeypatch.setenv("CCB_CASKD_STALE_LOG_GRACE_SECONDS", "0")
    monkeypatch.setenv("CCB_CASKD_STALE_LOG_CHECK_INTERVAL", "0")
    monkeypatch.setenv("CCB_CODEX_STALE_LOG_SECONDS", "0")
    monkeypatch.setenv("CCB_CODEX_IDLE_TIMEOUT_S", "0.05")
    monkeypatch.setattr(codex_adapter, "_scan_latest_candidate_log", lambda *_a, **_kw: new_log)
    monkeypatch.setattr(codex_adapter, "_is_log_stale", lambda *_a, **_kw: True)
    monkeypatch.setattr(codex_adapter, "_state_at_req_anchor", lambda path, _rid: {"log_path": path, "offset": 0})
    result = _drive_handle_task(monkeypatch, tmp_path, req_id, [], include_anchor=False,
                                timeout_explicit=False, idle_timeout_s=0.05, max_wait_s=1,
                                reader_factory=factory)
    assert result.exit_code == 2
    assert "idle timeout" in result.reply
    assert "turn ended without CCB_DONE" not in result.reply


def test_abort_without_queue_waits_for_idle_timeout(monkeypatch, tmp_path: Path) -> None:
    req_id = make_req_id()
    transcript = tmp_path / "bound.jsonl"
    transcript.touch()
    events = [("turn", "turn-own", "task_started"),
              ("assistant", "Partial text", "commentary"),
              ("turn", "turn-own", "turn_aborted")]
    started = time.monotonic()
    result = _drive_handle_task(monkeypatch, tmp_path, req_id, events,
                                timeout_explicit=False, idle_timeout_s=0.08, max_wait_s=2,
                                log_path=transcript, has_actionable_waiting=lambda: False)
    elapsed = time.monotonic() - started
    assert result.exit_code == 2
    assert elapsed >= 0.07
    assert "transcript idle timeout" in result.reply


def test_codex_log_binding_skips_descendant_rollout(monkeypatch, tmp_path: Path) -> None:
    log = tmp_path / "rollout.jsonl"
    session_meta = {"type": "session_meta", "payload": {"cwd": str(tmp_path),
        "source": {"subagent": {"other": "guardian"}}}}
    log.write_text(json.dumps(session_meta) + "\n", encoding="utf-8")
    session = _FakeSession(tmp_path)
    binding_path = tmp_path / ".codex-session"
    binding_path.touch()
    monkeypatch.setattr(codex_comm, "find_project_session_file", lambda *_: binding_path)
    monkeypatch.setattr(caskd_session, "load_project_session", lambda *_: session)

    codex_comm._handle_codex_log_event(log)
    assert session.bindings == []

    session_meta["payload"].pop("source")
    log.write_text(json.dumps(session_meta) + "\n", encoding="utf-8")
    codex_comm._handle_codex_log_event(log)
    assert session.bindings == [{"log_path": str(log), "session_id": None}]


def test_handle_task_persists_proven_result_before_any_notification(
    monkeypatch, tmp_path: Path
) -> None:
    """Task 2 (round-1 claim rejected on review): Codex calls
    `notify_completion` before returning its result, so "a notification
    failure cannot prevent a later save" is NOT sufficient -- the adapter
    must persist the proven result to disk FIRST, server-side, before
    notification is even attempted. Verified here against the REAL
    `handle_task`, not a reimplementation: `persist_proven_result` is
    tracked to prove no notification has happened yet at the moment it
    runs, and exactly one notification follows it."""
    req_id = make_req_id()
    final = f"Implemented the fix.\nCCB_DONE: {req_id}"
    notifications: list[dict] = []
    persisted_before_notify: list[bool] = []

    def _tracking_persist(*_args, **_kwargs):
        persisted_before_notify.append(len(notifications) == 0)

    monkeypatch.setattr(codex_adapter, "persist_proven_result", _tracking_persist)

    _drive_handle_task(
        monkeypatch,
        tmp_path,
        req_id,
        [("assistant", final, "final_answer")],
        notifications=notifications,
    )

    assert persisted_before_notify == [True]
    assert len(notifications) == 1


def test_handle_task_real_ordering_event_twin_done_first(monkeypatch, tmp_path: Path) -> None:
    # Models the ACTUAL Codex rollout ordering: each message is logged as an
    # event twin then the canonical response_item. The final answer's event
    # twin carries CCB_DONE and arrives BEFORE the phase=="final_answer" record,
    # so the loop breaks on the twin. The DONE-bearing message must still be
    # captured as the final report (regression guard for the twin-ordering bug).
    req_id = make_req_id()
    final = f"Implemented the fix.\nFiles: a.ts\nCCB_DONE: {req_id}"
    result = _drive_handle_task(monkeypatch, tmp_path, req_id, [
        ("assistant", "I'm checking blast radius first.", "commentary"),
        ("assistant", "I'm checking blast radius first.", "event"),   # twin
        ("assistant", "tsc passed, running the suite.", "commentary"),
        ("assistant", "tsc passed, running the suite.", "event"),     # twin
        ("assistant", final, "event"),                                # final twin (has DONE) FIRST
        ("assistant", final, "final_answer"),                         # canonical (never reached)
    ])

    assert result.done_seen is True
    assert result.reply == "Implemented the fix.\nFiles: a.ts"
    assert "blast radius" not in result.reply
    assert "tsc passed" not in result.reply
    assert "CCB_DONE" not in result.reply


def test_handle_task_final_answer_carries_done(monkeypatch, tmp_path: Path) -> None:
    # Variant where the canonical phase=="final_answer" is the DONE-bearing
    # message (no preceding event twin with DONE).
    req_id = make_req_id()
    result = _drive_handle_task(monkeypatch, tmp_path, req_id, [
        ("assistant", "Working on it.", "commentary"),
        ("assistant", f"Implemented the fix.\nFiles: a.ts\nCCB_DONE: {req_id}", "final_answer"),
    ])

    assert result.done_seen is True
    assert result.reply == "Implemented the fix.\nFiles: a.ts"
    assert "Working on it" not in result.reply


def test_handle_task_replayed_finals_return_only_done_bearing_final(
    monkeypatch, tmp_path: Path
) -> None:
    req_id = make_req_id()
    result = _drive_handle_task(monkeypatch, tmp_path, req_id, [
        ("assistant", "Historical report that must not be delivered.", "final_answer"),
        ("assistant", "Historical report that must not be delivered.", "final_answer"),
        ("assistant", "Final complete report.\nCCB_DONE: " + req_id, "event"),
    ])

    assert result.done_seen is True
    assert result.reply == "Final complete report."
    assert "Historical report" not in result.reply


def test_handle_task_can_suppress_completion_hook(monkeypatch, tmp_path: Path) -> None:
    req_id = make_req_id()
    notifications: list[dict] = []

    result = _drive_handle_task(
        monkeypatch,
        tmp_path,
        req_id,
        [("assistant", f"Acknowledged.\nCCB_DONE: {req_id}", "final_answer")],
        suppress_completion_hook=True,
        notifications=notifications,
    )

    assert result.done_seen is True
    assert notifications == []


def test_handle_task_suppresses_notification_when_result_could_not_be_saved(
    monkeypatch, tmp_path: Path
) -> None:
    """Item 5: `persist_proven_result` swallowing write failures and the
    adapter notifying anyway is exactly the failure save-before-notify
    exists to prevent. Force the save to report FAILED (a receipt WAS
    expected) and prove notification is suppressed -- NO TERMINAL SEND
    (via `notify_completion`) occurs, even though the task itself still
    completed successfully and its result is still returned to the
    caller."""
    req_id = make_req_id()
    final = f"Implemented the fix.\nCCB_DONE: {req_id}"
    notifications: list[dict] = []
    monkeypatch.setattr(
        codex_adapter, "persist_proven_result", lambda *a, **k: "failed"
    )

    result = _drive_handle_task(
        monkeypatch,
        tmp_path,
        req_id,
        [("assistant", final, "final_answer")],
        notifications=notifications,
    )

    assert result.done_seen is True
    assert result.reply == "Implemented the fix."
    # NO TERMINAL SEND OCCURRED: notify_completion was never reached.
    assert notifications == []


def test_handle_task_notifies_normally_when_no_receipt_was_expected(
    monkeypatch, tmp_path: Path
) -> None:
    """The other half of Item 5: NO_RECEIPT (a foreground/notify-only call
    with nothing to save to) must NOT be treated as a failure -- it must
    not suppress notification."""
    req_id = make_req_id()
    final = f"Implemented the fix.\nCCB_DONE: {req_id}"
    notifications: list[dict] = []
    monkeypatch.setattr(
        codex_adapter, "persist_proven_result", lambda *a, **k: "no_receipt"
    )

    result = _drive_handle_task(
        monkeypatch,
        tmp_path,
        req_id,
        [("assistant", final, "final_answer")],
        notifications=notifications,
    )

    assert result.done_seen is True
    assert len(notifications) == 1


def test_handle_task_delivery_only_stops_at_anchor_without_capturing_reply(
    monkeypatch, tmp_path: Path
) -> None:
    req_id = make_req_id()
    session = _FakeSession(tmp_path)
    backend = _FakeBackend()
    reader = _ScriptedReader(
        [
            ("user", f"{REQ_ID_PREFIX} {req_id}", ""),
            ("assistant", "This later local output must not be captured.", "final_answer"),
        ]
    )
    notifications: list[dict] = []

    monkeypatch.setattr(codex_adapter, "load_project_session", lambda wd: session)
    monkeypatch.setattr(codex_adapter, "get_backend_for_session", lambda data: backend)
    monkeypatch.setattr(codex_adapter, "CodexLogReader", lambda **kw: reader)
    monkeypatch.setattr(codex_adapter, "notify_completion", lambda **kw: notifications.append(kw))
    monkeypatch.setattr(codex_adapter, "_write_log", lambda line: None)

    req = ProviderRequest(
        client_id="c",
        work_dir=str(tmp_path),
        timeout_s=5.0,
        quiet=True,
        message="peer request\n\nCCB_REPLY_TARGET: /tmp/sender",
        caller="claude",
        req_id=req_id,
        delivery_only=True,
        suppress_completion_hook=False,
    )
    task = QueuedTask(request=req, created_ms=0, req_id=req_id, done_event=threading.Event())

    result = codex_adapter.CodexAdapter().handle_task(task)

    assert result.exit_code == 0
    assert result.reply == "Peer message delivered."
    assert result.anchor_seen is True
    assert result.done_seen is False
    assert result.extra == {"confirmation": "observed"}
    assert notifications == []
    assert reader._events == [("assistant", "This later local output must not be captured.", "final_answer")]
    assert f"{REQ_ID_PREFIX} {req_id}" in backend.sent[0]
    assert DONE_PREFIX not in backend.sent[0]
    assert "send it explicitly with ask --peer" in backend.sent[0]


def test_handle_task_routes_completion_fallback_to_caller_work_dir(
    monkeypatch, tmp_path: Path
) -> None:
    req_id = make_req_id()
    notifications: list[dict] = []
    caller_work_dir = str(tmp_path / "sender")

    _drive_handle_task(
        monkeypatch,
        tmp_path,
        req_id,
        [("assistant", f"Done.\nCCB_DONE: {req_id}", "final_answer")],
        notifications=notifications,
        caller_work_dir=caller_work_dir,
    )

    assert notifications[0]["work_dir"] == caller_work_dir


def test_handle_task_legacy_event_only_falls_back(monkeypatch, tmp_path: Path) -> None:
    # No final_answer phase anywhere (old Codex) -> legacy accumulation reply.
    req_id = make_req_id()
    result = _drive_handle_task(monkeypatch, tmp_path, req_id, [
        ("assistant", f"Legacy reply body.\nCCB_DONE: {req_id}", "event"),
    ])

    assert result.done_seen is True
    assert result.reply == "Legacy reply body."


def test_handle_task_unbound_requires_anchor(monkeypatch, tmp_path: Path) -> None:
    req_id = make_req_id()

    result = _drive_handle_task(
        monkeypatch,
        tmp_path,
        req_id,
        [("assistant", f"Wrong pane output.\nCCB_DONE: {req_id}", "event")],
        include_anchor=False,
        timeout_s=0.05,
    )

    assert result.done_seen is False
    assert result.anchor_seen is False
    assert result.reply == ""


def test_handle_task_records_transcript_proof_at_anchor_even_on_timeout(
    monkeypatch, tmp_path: Path
) -> None:
    """Item 2: transcript identity must be recorded at the moment the
    request ANCHOR is confirmed, not from finalization state. A request
    that times out AFTER its anchor was seen (no CCB_DONE ever arrives)
    must still have proof recorded -- that proof is what lets a LATER,
    genuinely completed reply be found by recovery, even though this
    request itself ended incomplete."""
    req_id = make_req_id()
    sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    log_path = tmp_path / f"{sid}.jsonl"
    log_path.write_text("", encoding="utf-8")
    persisted: list[dict] = []
    monkeypatch.setattr(
        codex_adapter,
        "persist_proven_result",
        lambda req_id, **kwargs: persisted.append(kwargs) or "saved",
    )

    result = _drive_handle_task(
        monkeypatch,
        tmp_path,
        req_id,
        [],  # anchor only (prepended by _drive_handle_task) -- no reply ever arrives
        timeout_s=0.05,
        log_path=log_path,
    )

    assert result.anchor_seen is True
    assert result.done_seen is False
    assert len(persisted) == 1
    assert persisted[0]["transcript_path"] == str(log_path)


def test_handle_task_never_records_transcript_proof_when_unanchored(
    monkeypatch, tmp_path: Path
) -> None:
    """Item 2's other half: a request that times out WITHOUT its anchor
    ever being confirmed must NOT have any transcript proof recorded --
    the adapter never established that this transcript belongs to this
    request at all, so recording one anyway would be proof it never
    earned."""
    req_id = make_req_id()
    sid = "11111111-2222-3333-4444-555555555555"
    log_path = tmp_path / f"{sid}.jsonl"
    log_path.write_text("", encoding="utf-8")
    persisted: list[dict] = []
    monkeypatch.setattr(
        codex_adapter,
        "persist_proven_result",
        lambda req_id, **kwargs: persisted.append(kwargs) or "saved",
    )

    result = _drive_handle_task(
        monkeypatch,
        tmp_path,
        req_id,
        [("assistant", f"Wrong pane output.\nCCB_DONE: {req_id}", "event")],
        include_anchor=False,
        timeout_s=0.05,
        log_path=log_path,
    )

    assert result.anchor_seen is False
    assert result.done_seen is False
    assert len(persisted) == 1
    assert persisted[0]["transcript_path"] == ""
    assert persisted[0]["conversation_id"] == ""


def test_handle_task_anchor_confirmed_completion_repairs_binding(monkeypatch, tmp_path: Path) -> None:
    req_id = make_req_id()
    sid = "12345678-1234-1234-1234-123456789abc"
    log_path = tmp_path / f"{sid}.jsonl"
    log_path.write_text("", encoding="utf-8")
    session = _FakeSession(tmp_path)

    result = _drive_handle_task(
        monkeypatch,
        tmp_path,
        req_id,
        [("assistant", f"Done.\nCCB_DONE: {req_id}", "final_answer")],
        log_path=log_path,
        session_obj=session,
    )

    assert result.done_seen is True
    assert session.bindings == [{"log_path": str(log_path), "session_id": sid}]


def test_scan_uses_recorded_root_not_daemon_account(monkeypatch, tmp_path: Path) -> None:
    req_id = make_req_id()
    own_root = tmp_path / "pane-account" / "sessions"
    daemon_root = tmp_path / "daemon-account" / "sessions"
    for root in (own_root, daemon_root):
        root.mkdir(parents=True)
        (root / "conversation.jsonl").write_text("\n".join([
            json.dumps({"type": "session_meta", "payload": {"id": root.parent.name, "cwd": str(tmp_path)}}),
            json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": f"{REQ_ID_PREFIX} {req_id}"}}),
        ]) + "\n")
    monkeypatch.setenv("CODEX_SESSION_ROOT", str(daemon_root))
    assert codex_adapter._scan_latest_candidate_log(tmp_path, req_id=req_id, root=own_root) == own_root / "conversation.jsonl"


def test_scan_latest_candidate_requires_anchor_and_honors_exclusions(monkeypatch, tmp_path: Path) -> None:
    root = tmp_path / "codex-root"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CODEX_SESSION_ROOT", str(root))
    req_id = make_req_id()
    base_id = "aaaaaaaa-1111-1111-1111-aaaaaaaaaaaa"
    sibling_id = "bbbbbbbb-2222-2222-2222-bbbbbbbbbbbb"
    base_log = root / f"{base_id}.jsonl"
    sibling_log = root / f"{sibling_id}.jsonl"
    for path, sid in [(base_log, base_id), (sibling_log, sibling_id)]:
        path.write_text(
            "\n".join([
                json.dumps({"type": "session_meta", "payload": {"id": sid, "cwd": str(tmp_path)}}),
                json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": f"{REQ_ID_PREFIX} {req_id}"}}),
            ]) + "\n",
            encoding="utf-8",
        )
    base_log.touch()
    sibling_log.touch()

    selected = codex_adapter._scan_latest_candidate_log(
        tmp_path,
        exclude_session_ids={sibling_id},
        req_id=req_id,
    )

    assert selected == base_log

    missing = codex_adapter._scan_latest_candidate_log(
        tmp_path,
        exclude_session_ids={base_id, sibling_id},
        req_id=req_id,
    )
    assert missing is None


def test_state_at_req_anchor_replays_anchor_written_before_log_switch(tmp_path: Path) -> None:
    req_id = make_req_id()
    log_path = tmp_path / "rollout.jsonl"
    prefix = json.dumps({"type": "session_meta", "payload": {"cwd": str(tmp_path)}}) + "\n"
    anchor = json.dumps(_user_message(f"CCB_REQ_ID: {req_id}\n\nrequest")) + "\n"
    final = json.dumps(_event_agent_message(f"Finished.\nCCB_DONE: {req_id}")) + "\n"
    log_path.write_text(prefix + anchor + final, encoding="utf-8")

    state = codex_adapter._state_at_req_anchor(log_path, req_id)
    reader = CodexLogReader(log_path=log_path, work_dir=tmp_path, allow_stale_switch=False)
    event, state = reader.try_get_event(state)

    assert event == ("user", f"CCB_REQ_ID: {req_id}\n\nrequest", "")
    event, _state = reader.try_get_event(state)
    assert event == ("assistant", f"Finished.\nCCB_DONE: {req_id}", "event")


def test_read_latest_turn_context_reads_bound_log(tmp_path: Path) -> None:
    log_path = tmp_path / "codex.jsonl"
    log_path.write_text(
        "\n".join(
            [
                json.dumps({"type": "session_meta", "payload": {"id": "s1"}}),
                "{not-json",
                json.dumps({"type": "turn_context", "payload": {"model": "old", "effort": "low", "sandbox_policy": {"type": "read-only"}}}),
                json.dumps({"type": "turn_context", "payload": {"model": "gpt-5.4-mini", "effort": "medium", "sandbox_policy": {"type": "workspace-write"}}}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    ctx = read_latest_turn_context(log_path, session_id_filter="s1")

    assert ctx == CodexTurnContext(
        model="gpt-5.4-mini",
        effort="medium",
        sandbox="workspace-write",
        raw_sandbox_policy={"type": "workspace-write"},
    )


def test_handle_task_footer_off_by_default(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("CCB_CODEX_SHOW_TIER", raising=False)
    req_id = make_req_id()

    result = _drive_handle_task(monkeypatch, tmp_path, req_id, [
        ("assistant", f"Plain reply.\nCCB_DONE: {req_id}", "final_answer"),
    ])

    assert result.reply == "Plain reply."


def test_handle_task_footer_on_per_request_flag(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("CCB_CODEX_SHOW_TIER", raising=False)
    req_id = make_req_id()

    result = _drive_handle_task(monkeypatch, tmp_path, req_id, [
        ("assistant", f"Plain reply.\nCCB_DONE: {req_id}", "final_answer"),
    ], show_tier=True)

    assert result.reply == "Plain reply.\n[codex model=unknown effort=unknown sandbox=unknown]"


def test_handle_task_footer_on_unknown_when_context_missing(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CCB_CODEX_SHOW_TIER", "1")
    req_id = make_req_id()

    result = _drive_handle_task(monkeypatch, tmp_path, req_id, [
        ("assistant", f"Plain reply.\nCCB_DONE: {req_id}", "final_answer"),
    ])

    assert result.reply == "Plain reply.\n[codex model=unknown effort=unknown sandbox=unknown]"


def test_handle_task_footer_uses_single_provider_key(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CCB_CODEX_SHOW_TIER", "1")
    monkeypatch.setattr(
        codex_adapter,
        "read_latest_turn_context",
        lambda *a, **k: CodexTurnContext(model="gpt-5.4-mini", effort="medium", sandbox="workspace-write"),
    )
    req_id = make_req_id()

    result = _drive_handle_task(monkeypatch, tmp_path, req_id, [
        ("assistant", f"Codex reply.\nCCB_DONE: {req_id}", "final_answer"),
    ])

    assert result.reply == "Codex reply.\n[codex model=gpt-5.4-mini effort=medium sandbox=workspace-write]"


def _write_rollout(path: Path, *, sid: str, cwd: Path, req_id: str, meta_extra: dict | None = None) -> None:
    payload = {"id": sid, "cwd": str(cwd)}
    payload.update(meta_extra or {})
    path.write_text(
        "\n".join([
            json.dumps({"type": "session_meta", "payload": payload}),
            json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": f"{REQ_ID_PREFIX} {req_id}"}}),
        ]) + "\n",
        encoding="utf-8",
    )


def test_scan_latest_candidate_skips_descendant_transcript_even_when_newer(monkeypatch, tmp_path: Path) -> None:
    """A native subagent rollout quotes the parent's anchor and shares its cwd.

    Selection is mtime-ordered, so the descendant can outrank the conversation
    that actually received the request. It must lose in both orderings.
    """
    root = tmp_path / "codex-root"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CODEX_SESSION_ROOT", str(root))
    req_id = make_req_id()
    top_id = "cccccccc-3333-3333-3333-cccccccccccc"
    child_id = "dddddddd-4444-4444-4444-dddddddddddd"
    top_log = root / f"{top_id}.jsonl"
    child_log = root / f"{child_id}.jsonl"

    _write_rollout(top_log, sid=top_id, cwd=tmp_path, req_id=req_id,
                   meta_extra={"session_id": top_id, "parent_thread_id": None, "source": "cli"})
    _write_rollout(child_log, sid=child_id, cwd=tmp_path, req_id=req_id,
                   meta_extra={"session_id": top_id, "parent_thread_id": top_id,
                               "source": {"subagent": {"other": "guardian"}}})

    for newer, older in ((child_log, top_log), (top_log, child_log)):
        import os as _os
        now = _os.stat(newer).st_mtime
        _os.utime(older, (now - 60, now - 60))
        _os.utime(newer, (now, now))
        assert codex_adapter._scan_latest_candidate_log(tmp_path, req_id=req_id) == top_log

    # Sanity: the descendant is a genuine candidate apart from its lineage.
    assert codex_adapter._codex_log_work_dir_matches(child_log, tmp_path)
    assert codex_adapter._codex_log_is_descendant(child_log)
    assert not codex_adapter._codex_log_is_descendant(top_log)


def test_handle_task_rejects_helper_anchor_from_initial_reader(monkeypatch, tmp_path: Path) -> None:
    req_id = make_req_id()
    child = tmp_path / "child.jsonl"
    _write_rollout(child, sid="child", cwd=tmp_path, req_id=req_id,
                   meta_extra={"parent_thread_id": "parent", "source": {"subagent": {}}})
    session = _FakeSession(tmp_path)
    result = _drive_handle_task(
        monkeypatch, tmp_path, req_id,
        [("assistant", f"wrong helper reply\nCCB_DONE: {req_id}", "final_answer")],
        log_path=child, session_obj=session, timeout_s=0.02,
    )
    assert not result.anchor_seen
    assert not result.done_seen
    assert "wrong helper reply" not in result.reply
    assert session.bindings == []


def test_routed_pair_refuses_shared_native_conversation(monkeypatch, tmp_path: Path) -> None:
    req_id = make_req_id()
    live = LiveSession("dest", "codex", "launch", pane_id="%2", terminal="tmux",
                       session_file=str(tmp_path / "binding"), work_dir=str(tmp_path),
                       ccb_project_id="project")
    route = ResolvedRoute(live_id="dest", launch_id="launch", caller_live_id="caller",
                          pane_id="%2", terminal="tmux", session_file=live.session_file,
                          ccb_project_id="project")
    session = _FakeSession(tmp_path)
    session.codex_session_id = "conversation-owned-by-sibling"
    monkeypatch.setattr(codex_adapter, "validate_route", lambda **_: Resolution(session=live))
    monkeypatch.setattr(codex_adapter, "session_data_from_live", lambda _: {"active": True})
    monkeypatch.setattr(codex_adapter, "CodexProjectSession", lambda **_: session)
    monkeypatch.setattr(codex_adapter, "_sibling_conversation_ids",
                        lambda _: {"conversation-owned-by-sibling"})
    backend = _FakeBackend()
    monkeypatch.setattr(codex_adapter, "get_backend_for_session", lambda _: backend)
    req = ProviderRequest(client_id="c", work_dir=str(tmp_path), timeout_s=1, quiet=True,
                          message="do it", caller="codex", req_id=req_id, route=route,
                          caller_pane_id="%1", caller_terminal="tmux")
    result = codex_adapter.CodexAdapter().handle_task(
        QueuedTask(request=req, created_ms=0, req_id=req_id, done_event=threading.Event())
    )
    assert result.exit_code == 1
    assert "sibling's conversation" in result.reply
    assert backend.sent == []


def test_scan_latest_candidate_keeps_rollouts_without_lineage_metadata(monkeypatch, tmp_path: Path) -> None:
    """Older Codex builds write neither field; those rollouts stay eligible."""
    root = tmp_path / "codex-root"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CODEX_SESSION_ROOT", str(root))
    req_id = make_req_id()
    legacy_id = "eeeeeeee-5555-5555-5555-eeeeeeeeeeee"
    legacy_log = root / f"{legacy_id}.jsonl"
    _write_rollout(legacy_log, sid=legacy_id, cwd=tmp_path, req_id=req_id)

    assert not codex_adapter._codex_log_is_descendant(legacy_log)
    assert codex_adapter._scan_latest_candidate_log(tmp_path, req_id=req_id) == legacy_log


# --------------------------------------------------------------------------
# Routed requests: send-time revalidation, and reading from the routed
# session's own conversation rather than a work_dir-wide default.
# --------------------------------------------------------------------------


def test_handle_task_refuses_routed_destination_that_became_invalid(monkeypatch, tmp_path: Path) -> None:
    """Enqueue-time validation (daemon.py) is not the only checkpoint: the
    adapter must re-confirm immediately before it would send, and refuse
    outright -- never fall back to the work_dir-wide session, never send
    anything -- when the routed destination no longer checks out.
    """
    req_id = make_req_id()
    backend = _FakeBackend()
    monkeypatch.setattr(codex_adapter, "get_backend_for_session", lambda data: backend)
    monkeypatch.setattr(
        codex_adapter,
        "validate_route",
        lambda **_kw: Resolution(error="unavailable", detail="routed destination is gone"),
    )
    monkeypatch.setattr(codex_adapter, "_write_log", lambda line: None)

    req = ProviderRequest(
        client_id="c", work_dir=str(tmp_path), timeout_s=5.0, quiet=True,
        message="do it", caller="claude", req_id=req_id,
        route=ResolvedRoute(live_id="s2", launch_id="ai-1", caller_live_id="s1"),
    )
    task = QueuedTask(request=req, created_ms=0, req_id=req_id, done_event=threading.Event())

    result = codex_adapter.CodexAdapter().handle_task(task)

    assert result.exit_code == 1
    assert result.status == codex_adapter.COMPLETION_STATUS_FAILED
    assert "no longer available" in result.reply
    assert backend.sent == []


def test_handle_task_reads_reply_from_routed_sessions_own_file(monkeypatch, tmp_path: Path) -> None:
    """A routed request must bind its reply reader to the ROUTED session's
    own `codex_session_path`/`codex_session_id`, never the work_dir-wide
    `.codex-session` default -- even when that default names a real,
    different session that would otherwise happily satisfy the adapter.
    """
    req_id = make_req_id()

    routed_log_path = tmp_path / "routed.jsonl"
    routed_log_path.write_text("", encoding="utf-8")
    own_session_file = tmp_path / "codex-session-s2.json"
    own_session_file.write_text(
        json.dumps(
            {
                "pane_id": "%9",
                "codex_session_path": str(routed_log_path),
                "codex_session_id": "routed-sid",
                "work_dir": str(tmp_path),
            }
        ),
        encoding="utf-8",
    )
    live = LiveSession(
        live_id="s2",
        provider="codex",
        launch_id="ai-1",
        pane_id="%9",
        terminal="tmux",
        work_dir=str(tmp_path),
        session_file=str(own_session_file),
    )

    # The work_dir-wide default: a DIFFERENT, otherwise-healthy session. If
    # the adapter ever fell back to this, the reader would bind to it
    # instead of the routed session's own file.
    wrong_session = _FakeSession(tmp_path)
    wrong_session.codex_session_path = str(tmp_path / "wrong.jsonl")
    wrong_session.codex_session_id = "wrong-sid"
    monkeypatch.setattr(codex_adapter, "load_project_session", lambda wd: wrong_session)

    monkeypatch.setattr(codex_adapter, "validate_route", lambda **_kw: Resolution(session=live))
    monkeypatch.setattr(codex_adapter, "get_backend_for_session", lambda data: _FakeBackend())
    monkeypatch.setattr(caskd_session, "get_backend_for_session", lambda data: _FakeBackend())
    monkeypatch.setattr(codex_adapter, "notify_completion", lambda **kw: None)
    monkeypatch.setattr(codex_adapter, "_write_log", lambda line: None)

    captured_reader_kwargs: dict = {}

    def _fake_reader(**kwargs):
        captured_reader_kwargs.update(kwargs)
        scripted = [
            ("user", f"{REQ_ID_PREFIX} {req_id}", ""),
            ("assistant", f"Done.\nCCB_DONE: {req_id}", "final_answer"),
        ]
        return _ScriptedReader(scripted, log_path=kwargs.get("log_path"))

    monkeypatch.setattr(codex_adapter, "CodexLogReader", _fake_reader)

    req = ProviderRequest(
        client_id="c", work_dir=str(tmp_path), timeout_s=5.0, quiet=True,
        message="do it", caller="claude", req_id=req_id,
        route=ResolvedRoute(live_id="s2", launch_id="ai-1", caller_live_id="s1"),
    )
    task = QueuedTask(request=req, created_ms=0, req_id=req_id, done_event=threading.Event())

    result = codex_adapter.CodexAdapter().handle_task(task)

    assert result.done_seen is True
    assert result.reply == "Done."
    assert str(captured_reader_kwargs["log_path"]) == str(routed_log_path)
    assert captured_reader_kwargs["session_id_filter"] == "routed-sid"
    assert captured_reader_kwargs["work_dir"] == tmp_path


def test_handle_task_refuses_when_send_time_caller_evidence_matches_nothing(monkeypatch, tmp_path: Path) -> None:
    # Hole 2, exercised through the REAL (unmocked) validate_route against
    # a real registry record: the send-time caller re-check must fail
    # CLOSED when the request's own caller_pane_id matches no session in
    # the launch -- not silently let the send through. NO TERMINAL SEND
    # OCCURRED is the guard.
    import json as _json

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    work_dir = tmp_path / "project"
    work_dir.mkdir(parents=True)
    registry_dir = home / ".ccb" / "run"
    registry_dir.mkdir(parents=True)
    (registry_dir / "ccb-session-ai-1.json").write_text(
        _json.dumps(
            {
                "ccb_session_id": "ai-1",
                "ccb_project_id": "proj-1",
                "work_dir": str(work_dir),
                "terminal": "tmux",
                "updated_at": 9999999999,
                "providers": {"codex": {"pane_id": "%2"}},
                "live_sessions": [
                    {"live_id": "s1", "provider": "codex", "pane_id": "%2", "active": True},
                    {"live_id": "s2", "provider": "codex", "pane_id": "%3", "active": True},
                ],
            }
        ),
        encoding="utf-8",
    )

    req_id = make_req_id()
    backend = _FakeBackend()
    monkeypatch.setattr(codex_adapter, "get_backend_for_session", lambda data: backend)
    monkeypatch.setattr(codex_adapter, "_write_log", lambda line: None)

    req = ProviderRequest(
        client_id="c",
        work_dir=str(work_dir),
        timeout_s=5.0,
        quiet=True,
        message="do it",
        caller="claude",
        req_id=req_id,
        # Claims pane %999, which matches no session in the launch at all.
        caller_pane_id="%999",
        caller_terminal="tmux",
        route=ResolvedRoute(
            live_id="s2",
            launch_id="ai-1",
            pane_id="%3",
            terminal="tmux",
            session_file="",
            ccb_project_id="proj-1",
        ),
    )
    task = QueuedTask(request=req, created_ms=0, req_id=req_id, done_event=threading.Event())

    result = codex_adapter.CodexAdapter().handle_task(task)

    assert result.exit_code == 1
    assert result.status == codex_adapter.COMPLETION_STATUS_FAILED
    assert "no longer available" in result.reply
    # NO TERMINAL SEND OCCURRED.
    assert backend.sent == []


def test_handle_task_refuses_duplicate_pool_route_missing_caller_evidence(monkeypatch, tmp_path: Path) -> None:
    # Item 1, exercised through the ADAPTER SEND checkpoint with the REAL
    # (unmocked) validate_route: a duplicate-provider pool, a route whose
    # saved caller_live_id names the SIBLING (not even the destination),
    # and no fresh caller evidence on the request at all. Must refuse
    # before any terminal send.
    import json as _json

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    work_dir = tmp_path / "project"
    work_dir.mkdir(parents=True)
    registry_dir = home / ".ccb" / "run"
    registry_dir.mkdir(parents=True)
    (registry_dir / "ccb-session-ai-1.json").write_text(
        _json.dumps(
            {
                "ccb_session_id": "ai-1",
                "ccb_project_id": "proj-1",
                "work_dir": str(work_dir),
                "terminal": "tmux",
                "updated_at": 9999999999,
                "providers": {"codex": {"pane_id": "%2"}},
                "live_sessions": [
                    {"live_id": "s1", "provider": "codex", "pane_id": "%2", "active": True},
                    {"live_id": "s2", "provider": "codex", "pane_id": "%3", "active": True},
                ],
            }
        ),
        encoding="utf-8",
    )

    req_id = make_req_id()
    backend = _FakeBackend()
    monkeypatch.setattr(codex_adapter, "get_backend_for_session", lambda data: backend)
    monkeypatch.setattr(codex_adapter, "_write_log", lambda line: None)

    req = ProviderRequest(
        client_id="c",
        work_dir=str(work_dir),
        timeout_s=5.0,
        quiet=True,
        message="do it",
        caller="claude",
        req_id=req_id,
        # No caller_pane_id/caller_terminal at all on the request.
        route=ResolvedRoute(
            live_id="s2",
            launch_id="ai-1",
            caller_live_id="s1",  # saved caller == the sibling
            pane_id="%3",
            terminal="tmux",
            session_file="",
            ccb_project_id="proj-1",
        ),
    )
    task = QueuedTask(request=req, created_ms=0, req_id=req_id, done_event=threading.Event())

    result = codex_adapter.CodexAdapter().handle_task(task)

    assert result.exit_code == 1
    assert result.status == codex_adapter.COMPLETION_STATUS_FAILED
    assert "no longer available" in result.reply
    # NO TERMINAL SEND OCCURRED.
    assert backend.sent == []


def test_default_timeout_progress_mode_completes_after_timeout_with_done_and_notifies_once(
    monkeypatch, tmp_path: Path
) -> None:
    req_id = make_req_id()
    transcript = tmp_path / "rollout.jsonl"
    final = f"Finished late.\nCCB_DONE: {req_id}"
    notifications: list[dict] = []
    monkeypatch.setenv("CCB_CODEX_IDLE_TIMEOUT_S", "0.2")
    monkeypatch.setenv("CCB_CODEX_MAX_WAIT_S", "0.4")

    result = _drive_handle_task(
        monkeypatch,
        tmp_path,
        req_id,
        [("assistant", "Still working", "commentary"), ("assistant", final, "final_answer")],
        timeout_s=0.04,
        timeout_explicit=False,
        reader_delays=[0.0, 0.03, 0.03],
        log_path=transcript,
        event_log_paths=[transcript, transcript, transcript],
        notifications=notifications,
    )

    assert result.exit_code == 0
    assert result.done_seen is True
    assert result.status == codex_adapter.COMPLETION_STATUS_COMPLETED
    assert len(notifications) == 1


def test_explicit_timeout_keeps_wall_clock_deadline_during_transcript_activity(
    monkeypatch, tmp_path: Path
) -> None:
    req_id = make_req_id()
    transcript = tmp_path / "rollout.jsonl"
    monkeypatch.setenv("CCB_CODEX_IDLE_TIMEOUT_S", "0.2")
    monkeypatch.setenv("CCB_CODEX_MAX_WAIT_S", "0.4")

    result = _drive_handle_task(
        monkeypatch,
        tmp_path,
        req_id,
        [("assistant", "Still working", "commentary"), ("assistant", f"CCB_DONE: {req_id}", "final_answer")],
        timeout_s=0.04,
        timeout_explicit=True,
        reader_delays=[0.0, 0.025, 0.025],
        log_path=transcript,
        event_log_paths=[transcript, transcript, transcript],
    )

    assert result.exit_code == 2
    assert result.status == codex_adapter.COMPLETION_STATUS_INCOMPLETE
    assert result.done_seen is False


def test_explicit_timeout_ignores_unmarked_task_complete_but_marker_completes(
    monkeypatch, tmp_path: Path
) -> None:
    req_id = make_req_id()
    transcript = tmp_path / "rollout.jsonl"
    events = [("turn", "turn-own", "task_started"),
              ("assistant", "Final without marker", "final_answer"),
              ("turn", "turn-own", "task_complete")]
    started = time.monotonic()
    result = _drive_handle_task(monkeypatch, tmp_path, req_id, events, timeout_s=0.12,
                                timeout_explicit=True, log_path=transcript,
                                event_log_paths=[transcript] * 4,
                                reader_delays=[0, 0.01, 0.01, 0.01])
    assert result.exit_code == 2
    assert time.monotonic() - started >= 0.1

    marked = [("turn", "turn-own", "task_started"),
              ("assistant", f"Final.\nCCB_DONE: {req_id}", "final_answer")]
    result = _drive_handle_task(monkeypatch, tmp_path, req_id, marked, timeout_s=0.3,
                                timeout_explicit=True, log_path=transcript,
                                event_log_paths=[transcript] * 3,
                                reader_delays=[0, 0.01, 0.01])
    assert result.done_seen is True
    assert result.exit_code == 0


def test_default_timeout_silence_expires_with_idle_notice(monkeypatch, tmp_path: Path) -> None:
    req_id = make_req_id()
    transcript = tmp_path / "rollout.jsonl"
    monkeypatch.setenv("CCB_CODEX_IDLE_TIMEOUT_S", "0.04")
    monkeypatch.setenv("CCB_CODEX_MAX_WAIT_S", "0.3")

    result = _drive_handle_task(
        monkeypatch,
        tmp_path,
        req_id,
        [],
        timeout_s=0.03,
        timeout_explicit=False,
        log_path=transcript,
        event_log_paths=[transcript],
    )

    assert result.exit_code == 2
    assert result.status == codex_adapter.COMPLETION_STATUS_INCOMPLETE
    assert "idle timeout" in result.reply


def test_default_timeout_activity_cannot_extend_past_absolute_cap(monkeypatch, tmp_path: Path) -> None:
    req_id = make_req_id()
    transcript = tmp_path / "rollout.jsonl"
    monkeypatch.setenv("CCB_CODEX_IDLE_TIMEOUT_S", "0.06")
    monkeypatch.setenv("CCB_CODEX_MAX_WAIT_S", "0.08")
    events = [("assistant", f"progress {i}", "commentary") for i in range(10)]
    delays = [0.0, *([0.02] * len(events))]
    paths = [transcript] * (len(events) + 1)

    result = _drive_handle_task(
        monkeypatch,
        tmp_path,
        req_id,
        events,
        timeout_s=0.03,
        timeout_explicit=False,
        reader_delays=delays,
        log_path=transcript,
        event_log_paths=paths,
    )

    assert result.exit_code == 2
    assert result.status == codex_adapter.COMPLETION_STATUS_INCOMPLETE
    assert "maximum wait cap" in result.reply


def test_sibling_transcript_growth_does_not_reset_request_idle_timeout(monkeypatch, tmp_path: Path) -> None:
    req_id = make_req_id()
    transcript = tmp_path / "bound-rollout.jsonl"
    sibling = tmp_path / "sibling-rollout.jsonl"
    monkeypatch.setenv("CCB_CODEX_IDLE_TIMEOUT_S", "0.04")
    monkeypatch.setenv("CCB_CODEX_MAX_WAIT_S", "0.3")

    result = _drive_handle_task(
        monkeypatch,
        tmp_path,
        req_id,
        [("assistant", "sibling growth", "commentary")],
        timeout_s=0.03,
        timeout_explicit=False,
        reader_delays=[0.0, 0.025],
        log_path=transcript,
        event_log_paths=[transcript, sibling],
    )

    assert result.exit_code == 2
    assert "idle timeout" in result.reply


def test_wall_clock_jump_does_not_advance_progress_idle_or_cap(monkeypatch, tmp_path: Path) -> None:
    req_id = make_req_id()
    wall = [1000.0]
    mono = [50.0]
    notifications: list[dict] = []

    class _JumpReader(_TimedReader):
        def wait_for_event(self, state, timeout):
            event, state = super().wait_for_event(state, timeout)
            if self._index == 1:
                wall[0] += 86400
            return event, state

    reader_factory = lambda **kw: _JumpReader(
            [("user", f"{REQ_ID_PREFIX} {req_id}", ""), ("assistant", f"CCB_DONE: {req_id}", "final_answer")],
            log_path=tmp_path / "rollout.jsonl",
            delays=[0.0, 0.0],
        )
    monkeypatch.setattr(codex_adapter, "time", SimpleNamespace(time=lambda: wall[0], monotonic=lambda: mono[0]))
    monkeypatch.setenv("CCB_CODEX_IDLE_TIMEOUT_S", "0.04")
    monkeypatch.setenv("CCB_CODEX_MAX_WAIT_S", "0.08")

    result = _drive_handle_task(
        monkeypatch,
        tmp_path,
        req_id,
        [],
        include_anchor=False,
        timeout_s=0.03,
        timeout_explicit=False,
        log_path=tmp_path / "rollout.jsonl",
        notifications=notifications,
        idle_timeout_s=0.04,
        max_wait_s=0.08,
        reader_factory=reader_factory,
    )

    assert wall[0] == 87400.0
    assert mono[0] == 50.0
    assert result.done_seen is True
    assert result.exit_code == 0
    assert len(notifications) == 1


def test_idle_expiry_drain_completes_when_final_marker_is_already_readable(monkeypatch, tmp_path: Path) -> None:
    req_id = make_req_id()
    transcript = tmp_path / "rollout.jsonl"
    notifications: list[dict] = []

    class _DrainReader(_ScriptedReader):
        def __init__(self):
            super().__init__([("user", f"{REQ_ID_PREFIX} {req_id}", "")], transcript)
            self.drained = False

        def wait_for_event(self, state, timeout):
            if self._events:
                return self._events.pop(0), state
            time.sleep(timeout)
            if not self.drained:
                self.drained = True
                return None, state
            return None, state

        def try_get_event(self, state):
            if self.drained:
                self.drained = False
                return ("assistant", f"Final.\nCCB_DONE: {req_id}", "final_answer"), state
            return None, state

    monkeypatch.setenv("CCB_CODEX_IDLE_TIMEOUT_S", "0.02")
    monkeypatch.setenv("CCB_CODEX_MAX_WAIT_S", "0.2")

    result = _drive_handle_task(
        monkeypatch,
        tmp_path,
        req_id,
        [],
        include_anchor=False,
        timeout_s=0.03,
        timeout_explicit=False,
        log_path=transcript,
        notifications=notifications,
        reader_factory=lambda **kw: _DrainReader(),
    )

    assert result.done_seen is True
    assert result.exit_code == 0
    assert len(notifications) == 1


def test_idle_drain_terminal_task_complete_does_not_wait_for_second_idle_period(monkeypatch, tmp_path: Path) -> None:
    req_id = make_req_id()
    transcript = tmp_path / "rollout.jsonl"

    class _DrainReader(_ScriptedReader):
        def __init__(self):
            super().__init__([("turn", "turn-own", "task_started"),
                              ("user", f"{REQ_ID_PREFIX} {req_id}", ""),
                              ("assistant", "Final without marker", "final_answer")], transcript)
            self.drained = False

        def wait_for_event(self, state, timeout):
            if self._events:
                return self._events.pop(0), state
            time.sleep(timeout)
            return None, state

        def try_get_event(self, state):
            if not self.drained:
                self.drained = True
                return ("turn", "turn-own", "task_complete"), state
            return None, state

    monkeypatch.setenv("CCB_CODEX_IDLE_TIMEOUT_S", "0.03")
    monkeypatch.setenv("CCB_CODEX_MAX_WAIT_S", "0.3")
    started = time.monotonic()
    result = _drive_handle_task(monkeypatch, tmp_path, req_id, [], include_anchor=False,
                                timeout_s=0.2, timeout_explicit=False, log_path=transcript,
                                reader_factory=lambda **kw: _DrainReader())
    elapsed = time.monotonic() - started
    assert result.exit_code == 2
    assert "turn ended without CCB_DONE" in result.reply
    assert "idle timeout" not in result.reply
    assert elapsed < 0.1


def _append_rollout_record(path: Path, value: dict) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(value) + "\n")
        handle.flush()


def _run_real_rollout_activity(monkeypatch, tmp_path: Path, req_id: str, *, activity_on_bound: bool):
    transcript = tmp_path / "bound.jsonl"
    sibling = tmp_path / "sibling.jsonl"
    transcript.touch()
    sibling.touch()
    session = _FakeSession(tmp_path)
    session.codex_session_path = str(transcript)

    def write_rollout():
        _append_rollout_record(
            transcript,
            {"type": "event_msg", "payload": {"type": "user_message", "message": f"{REQ_ID_PREFIX} {req_id}"}},
        )
        for i in range(4):
            time.sleep(0.025)
            target = transcript if activity_on_bound else sibling
            _append_rollout_record(target, {"type": "turn_context", "payload": {"n": i}})
        time.sleep(0.025)
        if activity_on_bound:
            _append_rollout_record(
                transcript,
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "phase": "final_answer",
                        "content": [{"type": "output_text", "text": f"Final.\nCCB_DONE: {req_id}"}],
                    },
                },
            )

    class _WriterBackend(_FakeBackend):
        def send_text(self, pane_id, text):
            super().send_text(pane_id, text)
            threading.Thread(target=write_rollout, daemon=True).start()

    monkeypatch.setattr(codex_adapter, "load_project_session", lambda wd: session)
    monkeypatch.setattr(codex_adapter, "get_backend_for_session", lambda data: _WriterBackend())
    monkeypatch.setattr(codex_adapter, "notify_completion", lambda **kw: None)
    monkeypatch.setattr(codex_adapter, "_write_log", lambda line: None)
    monkeypatch.setenv("CODEX_POLL_INTERVAL", "0.01")
    monkeypatch.setenv("CCB_CODEX_IDLE_TIMEOUT_S", "0.07")
    monkeypatch.setenv("CCB_CODEX_MAX_WAIT_S", "2")

    req = ProviderRequest(
        client_id="c",
        work_dir=str(tmp_path),
        timeout_s=0.3,
        quiet=True,
        message="do the thing",
        caller="claude",
        req_id=req_id,
        timeout_explicit=False,
        idle_timeout_s=0.07,
        max_wait_s=2,
    )
    task = QueuedTask(request=req, created_ms=0, req_id=req_id, done_event=threading.Event())
    result = codex_adapter.CodexAdapter().handle_task(task)
    return result


def test_actual_reader_counts_nonmessage_records_appended_to_bound_rollout(monkeypatch, tmp_path: Path) -> None:
    result = _run_real_rollout_activity(monkeypatch, tmp_path, make_req_id(), activity_on_bound=True)
    assert result.done_seen is True
    assert result.exit_code == 0


def test_actual_reader_ignores_sibling_rollout_growth_for_idle(monkeypatch, tmp_path: Path) -> None:
    result = _run_real_rollout_activity(monkeypatch, tmp_path, make_req_id(), activity_on_bound=False)
    assert result.done_seen is False
    assert result.exit_code == 2
    assert "idle timeout" in result.reply


def test_bound_rollout_done_is_read_when_newer_sibling_is_active(monkeypatch, tmp_path: Path) -> None:
    req_id = make_req_id()
    bound = tmp_path / "bound.jsonl"
    sibling = tmp_path / "sibling.jsonl"
    cwd = str(tmp_path)
    _append_rollout_record(bound, {"type": "session_meta", "payload": {"cwd": cwd}})
    session = _FakeSession(tmp_path)
    session.codex_session_root = tmp_path
    session.data["codex_session_root"] = str(tmp_path)
    session.codex_session_path = str(bound)
    scanned_paths: list[Path | None] = []
    original_scan = CodexLogReader._scan_latest
    observed_reader_paths: list[Path] = []
    original_wait = CodexLogReader.wait_for_event

    def tracking_scan(reader):
        latest = original_scan(reader)
        scanned_paths.append(latest)
        return latest

    def tracking_wait(reader, state, timeout):
        event, next_state = original_wait(reader, state, timeout)
        if next_state.get("log_path"):
            observed_reader_paths.append(Path(next_state["log_path"]))
        return event, next_state

    monkeypatch.setattr(CodexLogReader, "_scan_latest", tracking_scan)
    monkeypatch.setattr(CodexLogReader, "wait_for_event", tracking_wait)

    def write_logs():
        _append_rollout_record(
            bound,
            {"type": "event_msg", "payload": {"type": "user_message", "message": f"{REQ_ID_PREFIX} {req_id}"}},
        )
        time.sleep(0.05)  # make the sibling newest before the reader's first rescan
        _append_rollout_record(sibling, {"type": "session_meta", "payload": {"cwd": cwd}})
        for index in range(8):
            _append_rollout_record(
                sibling,
                {"type": "event_msg", "payload": {"type": "agent_message", "message": f"Sibling still active {index}"}},
            )
            time.sleep(0.04)
        _append_rollout_record(
            bound,
            {"type": "response_item", "payload": {
                "type": "message", "role": "assistant", "phase": "final_answer",
                "content": [{"type": "output_text", "text": f"Bound final.\nCCB_DONE: {req_id}"}],
            }},
        )

    class _WriterBackend(_FakeBackend):
        def send_text(self, pane_id, text):
            super().send_text(pane_id, text)
            threading.Thread(target=write_logs, daemon=True).start()

    monkeypatch.setattr(codex_adapter, "load_project_session", lambda _wd: session)
    monkeypatch.setattr(codex_adapter, "get_backend_for_session", lambda _data: _WriterBackend())
    monkeypatch.setattr(codex_adapter, "notify_completion", lambda **_kw: None)
    monkeypatch.setattr(codex_adapter, "_write_log", lambda _line: None)
    monkeypatch.setenv("CODEX_POLL_INTERVAL", "0.01")
    monkeypatch.setenv("CCB_CODEX_IDLE_TIMEOUT_S", "0.8")
    monkeypatch.setenv("CCB_CODEX_MAX_WAIT_S", "2")

    req = ProviderRequest(
        client_id="c", work_dir=str(tmp_path), timeout_s=0.3, quiet=True,
        message="do the thing", caller="claude", req_id=req_id,
        timeout_explicit=False, idle_timeout_s=0.8, max_wait_s=2,
    )
    task = QueuedTask(request=req, created_ms=0, req_id=req_id, done_event=threading.Event())
    result = codex_adapter.CodexAdapter().handle_task(task)

    assert result.done_seen is True
    assert result.exit_code == 0
    assert sibling in scanned_paths
    assert observed_reader_paths and set(observed_reader_paths) == {bound}


def test_unfiltered_reader_discovers_new_rollout_before_anchor_and_done(monkeypatch, tmp_path: Path) -> None:
    req_id = make_req_id()
    old_log = tmp_path / "old-rollout.jsonl"
    new_log = tmp_path / "new-rollout.jsonl"
    cwd = str(tmp_path)
    _append_rollout_record(old_log, {"type": "session_meta", "payload": {"cwd": cwd}})
    session = _FakeSession(tmp_path)
    session.data["codex_session_root"] = str(tmp_path)
    session.codex_session_path = str(old_log)

    class _WriterBackend(_FakeBackend):
        def send_text(self, pane_id, text):
            super().send_text(pane_id, text)
            _append_rollout_record(new_log, {"type": "session_meta", "payload": {"cwd": cwd}})
            _append_rollout_record(
                new_log,
                {"type": "event_msg", "payload": {"type": "user_message", "message": f"{REQ_ID_PREFIX} {req_id}"}},
            )
            _append_rollout_record(
                new_log,
                {"type": "response_item", "payload": {
                    "type": "message", "role": "assistant", "phase": "final_answer",
                    "content": [{"type": "output_text", "text": f"New rollout final.\nCCB_DONE: {req_id}"}],
                }},
            )

    monkeypatch.setattr(codex_adapter, "load_project_session", lambda _wd: session)
    monkeypatch.setattr(codex_adapter, "get_backend_for_session", lambda _data: _WriterBackend())
    monkeypatch.setattr(codex_adapter, "notify_completion", lambda **_kw: None)
    monkeypatch.setattr(codex_adapter, "_write_log", lambda _line: None)
    monkeypatch.setenv("CODEX_POLL_INTERVAL", "0.01")
    monkeypatch.setenv("CCB_CODEX_STALE_LOG_SECONDS", "10")
    monkeypatch.setenv("CCB_CODEX_IDLE_TIMEOUT_S", "0.8")
    monkeypatch.setenv("CCB_CODEX_MAX_WAIT_S", "2")

    req = ProviderRequest(
        client_id="c", work_dir=str(tmp_path), timeout_s=0.3, quiet=True,
        message="do the thing", caller="claude", req_id=req_id,
        timeout_explicit=False, idle_timeout_s=0.8, max_wait_s=2,
    )
    task = QueuedTask(request=req, created_ms=0, req_id=req_id, done_event=threading.Event())
    result = codex_adapter.CodexAdapter().handle_task(task)

    assert 0 <= new_log.stat().st_mtime - old_log.stat().st_mtime < 10
    assert result.done_seen is True
    assert result.exit_code == 0


def test_explicit_preanchor_deadline_uses_monotonic_across_wall_clock_jump(monkeypatch, tmp_path: Path) -> None:
    req_id = make_req_id()
    wall = [1000.0]
    mono = [50.0]

    class _PreAnchorJumpReader(_ScriptedReader):
        def __init__(self):
            super().__init__([], tmp_path / "rollout.jsonl")
            self.waits = 0

        def wait_for_event(self, state, timeout):
            self.waits += 1
            if self.waits == 1:
                wall[0] += 86400
                return ("user", "unrelated prompt", ""), state
            mono[0] += timeout
            return None, state

    reader = _PreAnchorJumpReader()
    monkeypatch.setattr(codex_adapter, "time", SimpleNamespace(time=lambda: wall[0], monotonic=lambda: mono[0]))
    monkeypatch.setenv("CCB_CASKD_STALE_LOG_GRACE_SECONDS", "99999")
    result = _drive_handle_task(
        monkeypatch, tmp_path, req_id, [], include_anchor=False, timeout_s=0.06,
        timeout_explicit=True, reader_factory=lambda **_kw: reader,
    )

    assert wall[0] == 87400.0
    assert reader.waits >= 2
    assert mono[0] >= 50.06
    assert result.status == codex_adapter.COMPLETION_STATUS_INCOMPLETE


def test_codex_cap_appends_still_working_sentence_only_with_positive_evidence(monkeypatch, tmp_path: Path):
    req_id = make_req_id()
    transcript = tmp_path / "bound.jsonl"
    monkeypatch.setenv("CCB_CODEX_IDLE_TIMEOUT_S", "5")
    monkeypatch.setenv("CCB_CODEX_MAX_WAIT_S", "0.08")
    events = [
        ("turn", "turn-own", "task_started"),
        ("user", f"{REQ_ID_PREFIX} {req_id}", ""),
        ("assistant", "Still working", "commentary"),
    ]
    result = _drive_handle_task(
        monkeypatch, tmp_path, req_id, events, include_anchor=False,
        timeout_explicit=False, timeout_s=0.03, idle_timeout_s=5,
        max_wait_s=0.08, log_path=transcript,
        reader_delays=[0.0, 0.0, 0.02],
        event_log_paths=[transcript, transcript, transcript],
    )
    assert result.exit_code == 2
    assert result.status == codex_adapter.COMPLETION_STATUS_INCOMPLETE
    assert "maximum wait cap" in result.reply
    assert result.reply.endswith(
        "CCB stopped waiting; Codex was still working when last checked."
    )


def test_codex_cap_without_anchored_started_turn_keeps_todays_wording(monkeypatch, tmp_path: Path):
    req_id = make_req_id()
    transcript = tmp_path / "bound.jsonl"
    monkeypatch.setenv("CCB_CODEX_IDLE_TIMEOUT_S", "5")
    monkeypatch.setenv("CCB_CODEX_MAX_WAIT_S", "0.08")
    result = _drive_handle_task(
        monkeypatch, tmp_path, req_id,
        [("assistant", "Still working", "commentary")],
        timeout_explicit=False, timeout_s=0.03, idle_timeout_s=5,
        max_wait_s=0.08, log_path=transcript,
        reader_delays=[0.0, 0.02],
        event_log_paths=[transcript, transcript],
    )
    assert result.exit_code == 2
    assert "maximum wait cap" in result.reply
    assert "CCB stopped waiting" not in result.reply


def test_codex_cap_after_anchored_turn_aborted_keeps_todays_wording(monkeypatch, tmp_path: Path):
    req_id = make_req_id()
    transcript = tmp_path / "bound.jsonl"
    monkeypatch.setenv("CCB_CODEX_IDLE_TIMEOUT_S", "5")
    monkeypatch.setenv("CCB_CODEX_MAX_WAIT_S", "0.08")
    events = [
        ("turn", "turn-own", "task_started"),
        ("user", f"{REQ_ID_PREFIX} {req_id}", ""),
        ("turn", "turn-own", "turn_aborted"),
    ]
    result = _drive_handle_task(
        monkeypatch, tmp_path, req_id, events, include_anchor=False,
        timeout_explicit=False, timeout_s=0.03, idle_timeout_s=5,
        max_wait_s=0.08, log_path=transcript,
        reader_delays=[0.0, 0.0, 0.02],
        event_log_paths=[transcript, transcript, transcript],
    )
    assert result.exit_code == 2
    assert "CCB stopped waiting" not in result.reply


def test_codex_cap_with_stale_transcript_growth_keeps_todays_wording(monkeypatch, tmp_path: Path):
    req_id = make_req_id()
    transcript = tmp_path / "bound.jsonl"
    monkeypatch.setenv("CCB_CODEX_IDLE_TIMEOUT_S", "5")
    monkeypatch.setenv("CCB_CODEX_MAX_WAIT_S", "0.08")
    monkeypatch.setattr(codex_adapter, "CODEX_WORKING_EVIDENCE_S", 0.0)
    events = [
        ("turn", "turn-own", "task_started"),
        ("user", f"{REQ_ID_PREFIX} {req_id}", ""),
        ("assistant", "Still working", "commentary"),
    ]
    result = _drive_handle_task(
        monkeypatch, tmp_path, req_id, events, include_anchor=False,
        timeout_explicit=False, timeout_s=0.03, idle_timeout_s=5,
        max_wait_s=0.08, log_path=transcript,
        reader_delays=[0.0, 0.0, 0.03],
        event_log_paths=[transcript, transcript, transcript],
    )
    assert result.exit_code == 2
    assert "maximum wait cap" in result.reply
    assert "CCB stopped waiting" not in result.reply


def test_codex_reply_that_finishes_as_the_wait_is_cancelled_gets_no_still_working_sentence(monkeypatch, tmp_path: Path):
    req_id = make_req_id()
    transcript = tmp_path / "bound.jsonl"
    cancel_event = threading.Event()

    class _CancelWithDone(_TimedReader):
        def wait_for_event(self, state, timeout):
            event, state = super().wait_for_event(state, timeout)
            if event is not None and event[0] == "assistant":
                cancel_event.set()  # the daemon's expiry lands as the final answer is read
            return event, state

    def factory(**kw):
        return _CancelWithDone(
            [
                ("turn", "turn-own", "task_started"),
                ("user", f"{REQ_ID_PREFIX} {req_id}", ""),
                ("assistant", f"All done.\nCCB_DONE: {req_id}", "final_answer"),
            ],
            log_path=transcript,
            delays=[0.0, 0.0, 0.0],
            event_paths=[transcript, transcript, transcript],
        )

    result = _drive_handle_task(
        monkeypatch, tmp_path, req_id, [], include_anchor=False,
        timeout_explicit=False, timeout_s=5.0, idle_timeout_s=5,
        max_wait_s=10, log_path=transcript,
        reader_factory=factory, cancel_event=cancel_event,
    )
    assert result.done_seen is True and result.exit_code == 0
    assert "All done." in result.reply
    assert "still working" not in result.reply


def test_codex_cancel_with_empty_reply_keeps_default_text_and_appends_sentence(monkeypatch, tmp_path: Path):
    req_id = make_req_id()
    transcript = tmp_path / "bound.jsonl"
    cancel_event = threading.Event()

    class _CancelAfterAnchor(_TimedReader):
        def wait_for_event(self, state, timeout):
            event, state = super().wait_for_event(state, timeout)
            if event is not None and event[0] == "user":
                cancel_event.set()
            return event, state

    def factory(**kw):
        return _CancelAfterAnchor(
            [
                ("turn", "turn-own", "task_started"),
                ("user", f"{REQ_ID_PREFIX} {req_id}", ""),
            ],
            log_path=transcript,
            delays=[0.0, 0.0],
            event_paths=[transcript, transcript],
        )

    notifications: list[dict] = []
    result = _drive_handle_task(
        monkeypatch, tmp_path, req_id, [], include_anchor=False,
        timeout_explicit=False, timeout_s=5.0, idle_timeout_s=5,
        max_wait_s=10, log_path=transcript,
        reader_factory=factory, cancel_event=cancel_event, mark_cancelled=True,
        notifications=notifications,
    )
    assert result.exit_code == 2
    assert result.status == codex_adapter.COMPLETION_STATUS_CANCELLED
    assert result.reply == ""
    assert len(notifications) == 1
    reply = notifications[0]["reply"]
    assert reply == (
        "Task cancelled or timed out before completion. "
        "CCB stopped waiting; Codex was still working when last checked."
    )


def test_b5_codex_duplicate_anchor_rows_append_one_seen_line(monkeypatch, tmp_path: Path):
    import task_receipts

    req_id = make_req_id()
    root = tmp_path / "receipts"
    root.mkdir()
    status = tmp_path / "codex-b5.status"
    status.write_text("submitted\n", encoding="utf-8")
    task_receipts.write_receipt(
        task_receipts.receipt_path("codex", req_id, root=root),
        {
            "task_id": req_id,
            "provider": "codex",
            "status_file": str(status),
            "log_file": str(tmp_path / "codex-b5.log"),
        },
    )
    monkeypatch.setattr(task_receipts, "task_dir", lambda: root)
    result = _drive_handle_task(
        monkeypatch,
        tmp_path,
        req_id,
        [
            ("user", f"{REQ_ID_PREFIX} {req_id}", ""),
            ("assistant", f"done\nCCB_DONE: {req_id}", "final_answer"),
        ],
        timeout_s=1.0,
    )
    assert result.done_seen is True
    seen = [
        line
        for line in status.read_text(encoding="utf-8").splitlines()
        if line.split() and line.split()[-1] == "seen"
    ]
    assert len(seen) == 1
