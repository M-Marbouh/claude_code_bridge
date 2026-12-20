# This repo puts lib/ on sys.path at runtime (test/conftest.py) and ships no pyright
# configuration, so the workspace-rooted analyzer cannot see these flat imports.
# pyright: reportMissingImports=false
from __future__ import annotations

import json
import os
import sys
import threading
import time
from itertools import count
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

from askd.adapters.base import ProviderRequest, QueuedTask
from askd.adapters.pi import PiAdapter
from pi_comm import PiState

FIXTURES = Path(__file__).parent / "fixtures" / "pi"


@pytest.fixture(autouse=True)
def _no_pre_send_retry_wait(monkeypatch):
    """Keep tests fast; retry tests set the wait they exercise explicitly."""
    monkeypatch.setattr("askd.adapters.pi.PRE_SEND_RETRY_WAIT_S", 0.0)
    monkeypatch.setattr("askd.adapters.pi.time.sleep", lambda _seconds: None)


def _scripted_clock(values, *, step: float = 0.05):
    """Fake `time.monotonic`: the scripted values, then a steadily rising clock.

    These tests simulate Pi's wait loops with a scripted clock. A finite
    iterator gave the flow EXACTLY as many ticks as it happened to need, so any
    other reader of the shared `time.monotonic` (another helper, a test that
    leaks a patch, new production code) consumed a tick and the test died with
    `StopIteration` -- and a frozen clock would instead spin a deadline loop
    forever. Past the script the clock keeps advancing, so a wait always ends.
    """
    ticks = iter(float(value) for value in values)
    last = float(values[-1]) if values else 0.0
    extra = {"n": 0}

    def clock() -> float:
        try:
            return next(ticks)
        except StopIteration:
            extra["n"] += 1
            return last + step * extra["n"]

    return clock


# Pi's own readiness report, as CCB's Pi extension publishes it. These tests script the report in
# place of the old screen captures: the signal is swapped, each test's decision logic is not.
READY = PiState("ready")
BUSY = PiState("busy", "Pi is working on a request")
DRAFT = PiState("draft", "Pi has unsent text in its editor")
PROMPT = PiState("prompt", "Pi is waiting for a decision in its pane")
ABSENT = PiState("absent", "CCB's Pi extension is not reporting; restart CCB")


def _script_states(monkeypatch, script) -> None:
    """Answer readiness from a script instead of Pi's state file.

    Each read consumes one entry and the last entry repeats; a callable entry is called per read
    (for tests whose state depends on their own clock). `_confirm_pi_ready` mirrors the production
    rule: a ready first read needs a second, also-ready read.
    """

    import askd.adapters.pi as adapter_module

    pending = list(script) or [READY]

    def take() -> PiState:
        item = pending.pop(0) if len(pending) > 1 else pending[0]
        return item() if callable(item) else item

    def _read(*_args, **_kwargs) -> PiState:
        return take()

    def _confirm(*_args, **_kwargs) -> PiState:
        first = take()
        return first if first.status != "ready" else take()

    monkeypatch.setattr(adapter_module, "_read_pi_state", _read)
    monkeypatch.setattr(adapter_module, "_confirm_pi_ready", _confirm)


class FakeBackend:
    sent: list[tuple[str, str]]

    def __init__(self):
        self.sent = []

    def is_alive(self, _pane) -> bool:
        return True

    def pane_liveness(self, _pane) -> str:
        return "alive"

    def find_pane_by_title_marker(self, _marker, _cwd):
        return "%12"

    def send_text(self, pane, text):
        self.sent.append((pane, text))


def _task(work_dir: Path, req_id: str, *, has_actionable_waiting=None, cancel_event=None, timeout_s: float = -1) -> QueuedTask:
    request = ProviderRequest(
        client_id="test", work_dir=str(work_dir), timeout_s=timeout_s, quiet=True,
        message="do it", caller="claude",
    )
    return QueuedTask(
        request=request, created_ms=0, req_id=req_id, done_event=threading.Event(),
        has_actionable_waiting=has_actionable_waiting, cancel_event=cancel_event,
    )


def _binding(tmp_path: Path, session_dir: Path, session_id: str) -> dict:
    return {
        "active": True, "work_dir": str(tmp_path), "start_dir": str(tmp_path),
        "session_id": "launch-1", "pi_session_id": session_id,
        "pi_session_dir": str(session_dir), "pane_id": "%12", "pane_title_marker": "Pi-marker",
    }


def _write_anchor_session(session_dir: Path, work_dir: Path, session_id: str, req_id: str) -> Path:
    path = session_dir / f"2026-11-05T00-04-35-019Z_{session_id}.jsonl"
    rows = [
        {"type": "session", "id": session_id, "cwd": str(work_dir), "version": 3},
        {"type": "message", "id": "user", "parentId": None, "message": {"role": "user", "content": [{"type": "text", "text": f"CCB_REQ_ID: {req_id}\n\nrequest"}]}},
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def _write_completed_session(session_dir: Path, work_dir: Path, session_id: str, req_id: str) -> Path:
    path = _write_anchor_session(session_dir, work_dir, session_id, req_id)
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    rows.append({
        "type": "message", "id": "assistant", "parentId": "user",
        "message": {"role": "assistant", "content": [{"type": "text", "text": f"Recovered reply\nCCB_DONE: {req_id}"}], "stopReason": "stop"},
    })
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def _adapter_with_real_binding(monkeypatch, tmp_path: Path, session_dir: Path, binding: dict, backend: FakeBackend):
    binding_path = tmp_path / ".pi-session"
    binding_path.write_text(json.dumps(binding, indent=2) + "\n", encoding="utf-8")
    binding_path.chmod(0o640)
    monkeypatch.setattr("askd.adapters.pi._load_destination", lambda _req: (binding_path, binding, ""))
    monkeypatch.setattr("askd.adapters.pi._check_pane", lambda *_args: (backend, ""))
    adapter = PiAdapter()
    monkeypatch.setattr(adapter, "_finish", lambda _task, result, **_kwargs: result)
    return adapter, binding_path


def test_existing_anchor_refuses_with_zero_sends(monkeypatch, tmp_path: Path):
    header = json.loads((FIXTURES / "s8_pair_b.jsonl").read_text().splitlines()[0])
    session_id = header["id"]
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    target = session_dir / f"2026-11-04T00-00-00.000Z_{session_id}.jsonl"
    content = (FIXTURES / "s8_pair_b.jsonl").read_text(encoding="utf-8").replace("<SCRATCH>/work", str(tmp_path), 1)
    target.write_text(content, encoding="utf-8")
    binding = _binding(tmp_path, session_dir, session_id)
    backend = FakeBackend()
    monkeypatch.setattr("askd.adapters.pi._load_destination", lambda _req: (tmp_path / ".pi-session", binding, ""))
    monkeypatch.setattr("askd.adapters.pi._check_pane", lambda *_args: (backend, ""))
    monkeypatch.setattr("askd.adapters.pi.get_backend_for_session", lambda _data: backend)
    adapter = PiAdapter()
    monkeypatch.setattr(adapter, "_finish", lambda _task, result, **_kwargs: result)

    result = adapter.handle_task(_task(tmp_path, "s8-b"))
    assert result.exit_code == 1
    assert "anchor already exists" in result.reply
    assert backend.sent == []


def test_an_open_prompt_refuses_before_send(monkeypatch, tmp_path: Path):
    session_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    binding = _binding(tmp_path, session_dir, session_id)
    backend = FakeBackend()
    _script_states(monkeypatch, [PROMPT])
    monkeypatch.setattr("askd.adapters.pi._load_destination", lambda _req: (tmp_path / ".pi-session", binding, ""))
    monkeypatch.setattr("askd.adapters.pi._check_pane", lambda *_args: (backend, ""))
    adapter = PiAdapter()
    monkeypatch.setattr(adapter, "_finish", lambda _task, result, **_kwargs: result)

    result = adapter.handle_task(_task(tmp_path, "prompt-test"))
    assert result.exit_code == 1
    assert "waiting for a decision" in result.reply
    assert "state: prompt" in result.reply
    assert backend.sent == []


def test_parked_abort_deadline_expires(monkeypatch, tmp_path: Path):
    session_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    session_path = session_dir / f"2026-11-04T00-00-00.000Z_{session_id}.jsonl"
    binding = _binding(tmp_path, session_dir, session_id)
    backend = FakeBackend()

    def send(pane, text):
        backend.sent.append((pane, text))
        user_text = text
        rows = [
            {"type": "session", "id": session_id, "cwd": str(tmp_path), "version": 3},
            {"type": "message", "id": "user1", "parentId": None, "message": {"role": "user", "content": [{"type": "text", "text": user_text}]}},
            {"type": "message", "id": "abort1", "parentId": "user1", "message": {"role": "assistant", "content": [], "stopReason": "error", "errorMessage": "This operation was aborted"}},
        ]
        session_path.write_text("".join(json.dumps(row) + "\n" for row in rows))

    backend.send_text = send
    _script_states(monkeypatch, [READY])
    monkeypatch.setattr("askd.adapters.pi._load_destination", lambda _req: (tmp_path / ".pi-session", binding, ""))
    monkeypatch.setattr("askd.adapters.pi._check_pane", lambda *_args: (backend, ""))
    monkeypatch.setattr("askd.adapters.pi.time.monotonic", _scripted_clock([0.0, 0.0, 1.0, 62.0]))
    monkeypatch.setattr("askd.adapters.pi.time.sleep", lambda _seconds: None)
    adapter = PiAdapter()
    monkeypatch.setattr(adapter, "_finish", lambda _task, result, **_kwargs: result)

    result = adapter.handle_task(_task(tmp_path, "parked-req"))
    assert result.exit_code == 2
    assert "continuation deadline expired" in result.reply
    assert len(backend.sent) == 1


def test_parked_abort_releases_queue_when_actionable_work_waits(monkeypatch, tmp_path: Path):
    session_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    session_path = session_dir / f"2026-11-04T00-00-00.000Z_{session_id}.jsonl"
    binding = _binding(tmp_path, session_dir, session_id)
    backend = FakeBackend()

    def send(pane, text):
        backend.sent.append((pane, text))
        rows = [
            {"type": "session", "id": session_id, "cwd": str(tmp_path), "version": 3},
            {"type": "message", "id": "user1", "parentId": None, "message": {"role": "user", "content": [{"type": "text", "text": text}]}},
            {"type": "message", "id": "abort1", "parentId": "user1", "message": {"role": "assistant", "content": [], "stopReason": "error", "errorMessage": "This operation was aborted"}},
        ]
        session_path.write_text("".join(json.dumps(row) + "\n" for row in rows))

    backend.send_text = send
    _script_states(monkeypatch, [READY])
    monkeypatch.setattr("askd.adapters.pi._load_destination", lambda _req: (tmp_path / ".pi-session", binding, ""))
    monkeypatch.setattr("askd.adapters.pi._check_pane", lambda *_args: (backend, ""))
    ticks = count(0, 1)
    monkeypatch.setattr("askd.adapters.pi.time.monotonic", lambda: float(next(ticks)))
    monkeypatch.setattr("askd.adapters.pi.time.sleep", lambda _seconds: None)
    callback_calls = []
    adapter = PiAdapter()
    monkeypatch.setattr(adapter, "_finish", lambda _task, result, **_kwargs: result)

    result = adapter.handle_task(_task(tmp_path, "queued-behind-abort", has_actionable_waiting=lambda: callback_calls.append(True) or True))
    assert callback_calls
    assert result.exit_code == 2
    assert "released for queued work" in result.reply
    assert len(backend.sent) == 1


def _parked_session_after_send(backend, tmp_path: Path, session_path: Path, session_id: str, park_row: dict):
    """A send handler that writes the CCB anchor plus the REAL stop row that ends the turn."""

    def send(pane, text):
        backend.sent.append((pane, text))
        rows = [
            {"type": "session", "id": session_id, "cwd": str(tmp_path), "version": 3},
            {"type": "message", "id": "user1", "parentId": None, "message": {"role": "user", "content": [{"type": "text", "text": text}]}},
            {**json.loads(json.dumps(park_row)), "parentId": "user1"},
        ]
        session_path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    return send


def _real_stop_row(fixture: str) -> dict:
    rows = [json.loads(line) for line in (FIXTURES / fixture).read_text(encoding="utf-8").splitlines()]
    return next(
        row for row in reversed(rows)
        if row.get("type") == "message" and row["message"].get("role") == "assistant"
    )


def test_parked_real_aborted_row_deadline_expires(monkeypatch, tmp_path: Path):
    session_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    session_path = session_dir / f"2026-11-04T00-00-00.000Z_{session_id}.jsonl"
    binding = _binding(tmp_path, session_dir, session_id)
    backend = FakeBackend()
    backend.send_text = _parked_session_after_send(
        backend, tmp_path, session_path, session_id, _real_stop_row("s12_aborted.jsonl")
    )
    _script_states(monkeypatch, [READY])
    monkeypatch.setattr("askd.adapters.pi._load_destination", lambda _req: (tmp_path / ".pi-session", binding, ""))
    monkeypatch.setattr("askd.adapters.pi._check_pane", lambda *_args: (backend, ""))
    monkeypatch.setattr("askd.adapters.pi.time.monotonic", _scripted_clock([0.0, 0.0, 1.0, 62.0]))
    monkeypatch.setattr("askd.adapters.pi.time.sleep", lambda _seconds: None)
    adapter = PiAdapter()
    monkeypatch.setattr(adapter, "_finish", lambda _task, result, **_kwargs: result)

    result = adapter.handle_task(_task(tmp_path, "parked-real-abort"))
    assert result.exit_code == 2
    assert "continuation deadline expired" in result.reply
    assert len(backend.sent) == 1


def test_parked_real_aborted_row_releases_queue_when_actionable_work_waits(monkeypatch, tmp_path: Path):
    session_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    session_path = session_dir / f"2026-11-04T00-00-00.000Z_{session_id}.jsonl"
    binding = _binding(tmp_path, session_dir, session_id)
    backend = FakeBackend()
    backend.send_text = _parked_session_after_send(
        backend, tmp_path, session_path, session_id, _real_stop_row("s12_aborted.jsonl")
    )
    _script_states(monkeypatch, [READY])
    monkeypatch.setattr("askd.adapters.pi._load_destination", lambda _req: (tmp_path / ".pi-session", binding, ""))
    monkeypatch.setattr("askd.adapters.pi._check_pane", lambda *_args: (backend, ""))
    ticks = count(0, 1)
    monkeypatch.setattr("askd.adapters.pi.time.monotonic", lambda: float(next(ticks)))
    monkeypatch.setattr("askd.adapters.pi.time.sleep", lambda _seconds: None)
    callback_calls = []
    adapter = PiAdapter()
    monkeypatch.setattr(adapter, "_finish", lambda _task, result, **_kwargs: result)

    result = adapter.handle_task(_task(tmp_path, "queued-behind-real-abort", has_actionable_waiting=lambda: callback_calls.append(True) or True))
    assert callback_calls
    assert result.exit_code == 2
    assert "released for queued work" in result.reply
    assert len(backend.sent) == 1


def test_parked_real_length_row_deadline_expires(monkeypatch, tmp_path: Path):
    session_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    session_path = session_dir / f"2026-11-04T00-00-00.000Z_{session_id}.jsonl"
    binding = _binding(tmp_path, session_dir, session_id)
    backend = FakeBackend()
    backend.send_text = _parked_session_after_send(
        backend, tmp_path, session_path, session_id, _real_stop_row("s13_length.jsonl")
    )
    _script_states(monkeypatch, [READY])
    monkeypatch.setattr("askd.adapters.pi._load_destination", lambda _req: (tmp_path / ".pi-session", binding, ""))
    monkeypatch.setattr("askd.adapters.pi._check_pane", lambda *_args: (backend, ""))
    monkeypatch.setattr("askd.adapters.pi.time.monotonic", _scripted_clock([0.0, 0.0, 1.0, 62.0]))
    monkeypatch.setattr("askd.adapters.pi.time.sleep", lambda _seconds: None)
    adapter = PiAdapter()
    monkeypatch.setattr(adapter, "_finish", lambda _task, result, **_kwargs: result)

    result = adapter.handle_task(_task(tmp_path, "parked-real-length"))
    assert result.exit_code == 2
    assert "continuation deadline expired" in result.reply
    assert len(backend.sent) == 1


def test_parked_real_length_row_releases_queue_when_actionable_work_waits(monkeypatch, tmp_path: Path):
    session_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    session_path = session_dir / f"2026-11-04T00-00-00.000Z_{session_id}.jsonl"
    binding = _binding(tmp_path, session_dir, session_id)
    backend = FakeBackend()
    backend.send_text = _parked_session_after_send(
        backend, tmp_path, session_path, session_id, _real_stop_row("s13_length.jsonl")
    )
    _script_states(monkeypatch, [READY])
    monkeypatch.setattr("askd.adapters.pi._load_destination", lambda _req: (tmp_path / ".pi-session", binding, ""))
    monkeypatch.setattr("askd.adapters.pi._check_pane", lambda *_args: (backend, ""))
    ticks = count(0, 1)
    monkeypatch.setattr("askd.adapters.pi.time.monotonic", lambda: float(next(ticks)))
    monkeypatch.setattr("askd.adapters.pi.time.sleep", lambda _seconds: None)
    callback_calls = []
    adapter = PiAdapter()
    monkeypatch.setattr(adapter, "_finish", lambda _task, result, **_kwargs: result)

    result = adapter.handle_task(_task(tmp_path, "queued-behind-real-length", has_actionable_waiting=lambda: callback_calls.append(True) or True))
    assert callback_calls
    assert result.exit_code == 2
    assert "released for queued work" in result.reply
    assert len(backend.sent) == 1


class _PostSendScript:
    """Pi's readiness report and transcript, scripted from the first POST-send poll.

    A parked request is decided at exactly two points: the queue release and the PARK_TIMEOUT_S
    expiry. Both consult Pi's own report first, so a test must say what Pi's pane reports AT THOSE
    READS and what its transcript holds when the poll begins. `state` is asked per read (so a test
    states a rule, not a read count); `timeline` schedules callbacks on a poll's clock read -- which
    happens BEFORE that poll reads the transcript; and an optional `on_confirm` callback runs
    DURING the confirmation itself, i.e. after Pi's verdict was formed and before the decision
    point re-reads the transcript.

    Everything before the paste still sees a READY pane and a frozen clock: the pre-send gate and
    the in-lock re-confirm ask the same questions, and only the parked loop is being exercised.
    """

    #: How far an unscripted poll may advance the clock; a wait must end, never hang.
    STEP_S = 1.0

    def __init__(self, monkeypatch, backend, state, timeline=(), on_confirm=None):
        import askd.adapters.pi as adapter_module

        self.now = 0.0
        self.reads = 0
        self.confirms = 0
        self._state = state
        self._timeline = list(timeline)
        self._on_confirm = on_confirm

        def take_read(*_args, **_kwargs) -> PiState:
            if not backend.sent:
                return READY
            self.reads += 1
            return self._state()

        def take_confirm(*args, **_kwargs) -> PiState:
            if not backend.sent:
                return READY
            self.confirms += 1
            verdict = self._state()
            if self._on_confirm is not None:
                self._on_confirm(verdict)
            return verdict

        def clock() -> float:
            if not backend.sent:
                return 0.0
            if self._timeline:
                value, callback = self._timeline.pop(0)
                self.now = float(value)
                if callback is not None:
                    callback()
            else:
                self.now += self.STEP_S
            return self.now

        monkeypatch.setattr(adapter_module, "_read_pi_state", take_read)
        monkeypatch.setattr(adapter_module, "_confirm_pi_ready", take_confirm)
        monkeypatch.setattr(adapter_module.time, "monotonic", clock)


def _continuation(session_path: Path, req_id: str, park_row_id: str):
    """What Pi writes when a parked turn is resumed: the operator's raw row, then the labelled stop."""

    def append() -> None:
        with session_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "type": "message", "id": "continue1", "parentId": park_row_id,
                "message": {"role": "user", "content": [{"type": "text", "text": "continue"}]},
            }) + "\n")
            handle.write(json.dumps({
                "type": "message", "id": "done1", "parentId": "continue1",
                "message": {
                    "role": "assistant", "stopReason": "stop",
                    "content": [{"type": "text", "text": f"finished after the output limit\nCCB_DONE: {req_id}"}],
                },
            }) + "\n")

    return append


def test_a_parked_length_turn_pi_is_still_working_completes_instead_of_releasing(monkeypatch, tmp_path: Path):
    session_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    session_path = session_dir / f"2026-11-04T00-00-00.000Z_{session_id}.jsonl"
    binding = _binding(tmp_path, session_dir, session_id)
    backend = FakeBackend()
    backend.send_text = _parked_session_after_send(
        backend, tmp_path, session_path, session_id, _real_stop_row("s13_length.jsonl")
    )
    req_id = "parked-length-continues"
    # Pi stays BUSY for several polls while queued work waits -- the `length` turn's steering /
    # follow-up drain can still start another turn, so the queue must NOT be released. The
    # continuation then lands on the branch and Pi reports READY: the request completes.
    landed = {"done": False}
    append = _continuation(session_path, req_id, "length1")

    def continuation() -> None:
        append()
        landed["done"] = True

    script = _PostSendScript(
        monkeypatch, backend,
        state=lambda: READY if landed["done"] else BUSY,
        timeline=[(0.5, None), (1.0, None), (29.0, None), (31.0, continuation)],
    )
    monkeypatch.setattr("askd.adapters.pi._load_destination", lambda _req: (tmp_path / ".pi-session", binding, ""))
    monkeypatch.setattr("askd.adapters.pi._check_pane", lambda *_args: (backend, ""))
    monkeypatch.setattr("askd.adapters.pi.time.sleep", lambda _seconds: None)
    callback_calls = []
    adapter = PiAdapter()
    monkeypatch.setattr(adapter, "_finish", lambda _task, result, **_kwargs: result)

    result = adapter.handle_task(_task(
        tmp_path, req_id, has_actionable_waiting=lambda: callback_calls.append(True) or True,
    ))
    assert callback_calls
    assert result.exit_code == 0
    assert result.status == "completed"
    # The reply is the continuation's own text, so the park was resumed, never released.
    assert result.reply == "finished after the output limit"
    assert script.reads > 1
    assert len(backend.sent) == 1


def test_a_parked_abort_expires_only_after_a_full_window_from_the_last_busy_poll(monkeypatch, tmp_path: Path):
    session_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    session_path = session_dir / f"2026-11-04T00-00-00.000Z_{session_id}.jsonl"
    binding = _binding(tmp_path, session_dir, session_id)
    backend = FakeBackend()
    backend.send_text = _parked_session_after_send(
        backend, tmp_path, session_path, session_id, _real_stop_row("s12_aborted.jsonl")
    )
    # Pi stays busy from the park until 150 s, across more than two PARK_TIMEOUT_S windows. Every
    # window that elapses while Pi is busy restarts instead of expiring; the request expires only at
    # the first poll that is a full window after the last busy restart AND sees Pi idle (210 s).
    # Unpatched code expires at the first elapsed window (<= 121 s) while Pi is still busy.
    busy = {"value": True}

    def idle() -> None:
        busy["value"] = False

    script = _PostSendScript(
        monkeypatch, backend,
        state=lambda: BUSY if busy["value"] else READY,
        timeline=[(1.0, None), (31.0, None), (61.0, None), (91.0, None), (121.0, None), (150.0, idle), (210.0, None)],
    )
    monkeypatch.setattr("askd.adapters.pi._load_destination", lambda _req: (tmp_path / ".pi-session", binding, ""))
    monkeypatch.setattr("askd.adapters.pi._check_pane", lambda *_args: (backend, ""))
    monkeypatch.setattr("askd.adapters.pi.time.sleep", lambda _seconds: None)
    adapter = PiAdapter()
    monkeypatch.setattr(adapter, "_finish", lambda _task, result, **_kwargs: result)

    result = adapter.handle_task(_task(tmp_path, "parked-real-abort-busy"))
    assert result.exit_code == 2
    assert "continuation deadline expired" in result.reply
    # The expiry is the 210 s poll, never one inside the busy stretch.
    assert script.now == 210.0
    assert len(backend.sent) == 1


def _parked_task_and_adapter(monkeypatch, tmp_path: Path, fixture: str, req_id: str):
    """A real parked row on the session branch, with every destination check stubbed."""

    session_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    session_path = session_dir / f"2026-11-04T00-00-00.000Z_{session_id}.jsonl"
    binding = _binding(tmp_path, session_dir, session_id)
    backend = FakeBackend()
    backend.send_text = _parked_session_after_send(
        backend, tmp_path, session_path, session_id, _real_stop_row(fixture)
    )
    monkeypatch.setattr("askd.adapters.pi._load_destination", lambda _req: (tmp_path / ".pi-session", binding, ""))
    monkeypatch.setattr("askd.adapters.pi._check_pane", lambda *_args: (backend, ""))
    monkeypatch.setattr("askd.adapters.pi.time.sleep", lambda _seconds: None)
    adapter = PiAdapter()
    monkeypatch.setattr(adapter, "_finish", lambda _task, result, **_kwargs: result)
    return session_path, backend, adapter


def test_a_parked_length_turn_lands_a_completion_during_the_release_confirmation(monkeypatch, tmp_path: Path):
    req_id = "parked-length-lands-at-release"
    session_path, backend, adapter = _parked_task_and_adapter(monkeypatch, tmp_path, "s13_length.jsonl", req_id)
    append = _continuation(session_path, req_id, "length1")
    # The confirmation is where Pi's verdict and the transcript are read at two different moments:
    # the continuation lands DURING it, so the release decision must re-read the transcript, find
    # the request completed, and leave it to the next poll instead of releasing queued work.
    script = _PostSendScript(
        monkeypatch, backend, state=lambda: READY,
        timeline=[(0.5, None), (1.0, None)],
        on_confirm=lambda verdict: append() if verdict.status == "ready" and script.confirms == 1 else None,
    )
    callback_calls = []
    result = adapter.handle_task(_task(
        tmp_path, req_id, has_actionable_waiting=lambda: callback_calls.append(True) or True,
    ))
    assert callback_calls
    assert result.exit_code == 0
    assert result.status == "completed"
    assert result.reply == "finished after the output limit"
    assert script.confirms == 1
    assert len(backend.sent) == 1


def test_a_parked_length_turn_lands_a_completion_during_the_expiry_confirmation(monkeypatch, tmp_path: Path):
    req_id = "parked-length-lands-at-expiry"
    session_path, backend, adapter = _parked_task_and_adapter(monkeypatch, tmp_path, "s13_length.jsonl", req_id)
    append = _continuation(session_path, req_id, "length1")
    # No queued work, so the only decision left is the 60 s window: the continuation lands while the
    # expiry confirmation is reading Pi, and the window must then leave the completion to the poll
    # that follows instead of reporting an expired continuation.
    script = _PostSendScript(
        monkeypatch, backend, state=lambda: READY,
        timeline=[(0.5, None), (61.0, None)],
        on_confirm=lambda verdict: append() if verdict.status == "ready" and script.confirms == 1 else None,
    )
    result = adapter.handle_task(_task(tmp_path, req_id))
    assert script.confirms == 1
    assert result.exit_code == 0
    assert result.status == "completed"
    assert result.reply == "finished after the output limit"
    assert len(backend.sent) == 1


def test_a_parked_abort_with_an_unsent_operator_draft_still_expires(monkeypatch, tmp_path: Path):
    req_id = "parked-abort-draft"
    _session_path, backend, adapter = _parked_task_and_adapter(monkeypatch, tmp_path, "s12_aborted.jsonl", req_id)
    # An operator draft in Pi's editor is NOT Pi working on the request: the park window must still
    # end the request after one PARK_TIMEOUT_S instead of holding the queue to the idle timeout.
    script = _PostSendScript(
        monkeypatch, backend, state=lambda: DRAFT,
        timeline=[(0.5, None), (1.0, None), (30.0, None), (61.0, None)],
    )
    result = adapter.handle_task(_task(tmp_path, req_id))
    assert result.exit_code == 2
    assert "continuation deadline expired" in result.reply
    # The exit is the first poll at or after park + PARK_TIMEOUT_S, not a later idle window.
    assert script.now == 61.0
    assert len(backend.sent) == 1


def test_a_parked_abort_with_an_unsent_operator_draft_releases_queued_work(monkeypatch, tmp_path: Path):
    req_id = "parked-abort-draft-queued"
    _session_path, backend, adapter = _parked_task_and_adapter(monkeypatch, tmp_path, "s12_aborted.jsonl", req_id)
    # Same draft, but queued work waits: an idle Pi with a draft releases at once, as it always has.
    script = _PostSendScript(
        monkeypatch, backend, state=lambda: DRAFT,
        timeline=[(0.5, None), (1.0, None)],
    )
    callback_calls = []
    result = adapter.handle_task(_task(
        tmp_path, req_id, has_actionable_waiting=lambda: callback_calls.append(True) or True,
    ))
    assert callback_calls
    assert result.exit_code == 2
    assert "released for queued work" in result.reply
    assert script.now == 1.0
    assert len(backend.sent) == 1


def test_raw_continuation_clears_parked_deadline(monkeypatch, tmp_path: Path):
    session_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    session_path = session_dir / f"2026-11-04T00-00-00.000Z_{session_id}.jsonl"
    binding = _binding(tmp_path, session_dir, session_id)
    backend = FakeBackend()
    alive_calls = 0

    def send(pane, text):
        backend.sent.append((pane, text))
        rows = [
            {"type": "session", "id": session_id, "cwd": str(tmp_path), "version": 3},
            {"type": "message", "id": "user1", "parentId": None, "message": {"role": "user", "content": [{"type": "text", "text": text}]}},
            {"type": "message", "id": "abort1", "parentId": "user1", "message": {"role": "assistant", "content": [], "stopReason": "error", "errorMessage": "This operation was aborted"}},
        ]
        session_path.write_text("".join(json.dumps(row) + "\n" for row in rows))

    def pane_liveness(_pane):
        nonlocal alive_calls
        alive_calls += 1
        if alive_calls == 2:
            with session_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({
                    "type": "message", "id": "continue1", "parentId": "abort1",
                    "message": {"role": "user", "content": [{"type": "text", "text": "continue"}]},
                }) + "\n")
        return "alive"

    backend.send_text = send
    backend.pane_liveness = pane_liveness
    monkeypatch.setenv("CCB_CASKD_PANE_CHECK_INTERVAL", "0")
    _script_states(monkeypatch, [READY])
    monkeypatch.setattr("askd.adapters.pi._load_destination", lambda _req: (tmp_path / ".pi-session", binding, ""))
    monkeypatch.setattr("askd.adapters.pi._check_pane", lambda *_args: (backend, ""))
    monkeypatch.setattr("askd.adapters.pi.time.monotonic", count(0.0, 1.0).__next__)
    monkeypatch.setattr("askd.adapters.pi.time.sleep", lambda _seconds: None)
    adapter = PiAdapter()
    monkeypatch.setattr(adapter, "_finish", lambda _task, result, **_kwargs: result)

    # The raw continuation clears the parked deadline, so the request only ends at its own
    # (later) deadline instead of the 60 s parked window.
    result = adapter.handle_task(_task(tmp_path, "resumed-request", timeout_s=70))
    assert result.status == "incomplete"
    assert result.reply == "Pi request timed out before a terminal CCB_DONE was observed."
    assert "continuation deadline expired" not in result.reply


def test_missing_anchor_fails_fast_and_does_not_resend(monkeypatch, tmp_path: Path):
    session_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    binding = _binding(tmp_path, session_dir, session_id)
    backend = FakeBackend()
    _script_states(monkeypatch, [READY])
    monkeypatch.setattr("askd.adapters.pi._load_destination", lambda _req: (tmp_path / ".pi-session", binding, ""))
    monkeypatch.setattr("askd.adapters.pi._check_pane", lambda *_args: (backend, ""))
    ticks = iter([0.0, 0.0, 0.1, 13.0])
    monkeypatch.setattr("askd.adapters.pi.time.monotonic", ticks.__next__)
    monkeypatch.setattr("askd.adapters.pi.time.sleep", lambda _seconds: None)
    adapter = PiAdapter()
    monkeypatch.setattr(adapter, "_finish", lambda _task, result, **_kwargs: result)

    result = adapter.handle_task(_task(tmp_path, "never-accepted"))
    assert result.exit_code == 1
    assert result.reply == "Pi did not accept the request (input not received)."
    assert backend.sent and len(backend.sent) == 1


def test_completed_reply_strips_trailing_done_marker(monkeypatch, tmp_path: Path):
    source = FIXTURES / "s8_pair_b.jsonl"
    session_id = json.loads(source.read_text(encoding="utf-8").splitlines()[0])["id"]
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    target = session_dir / f"2026-11-04T00-00-00.000Z_{session_id}.jsonl"
    req_id = "pi-reply-test"
    binding = _binding(tmp_path, session_dir, session_id)
    backend = FakeBackend()

    def accept(pane, text):
        backend.sent.append((pane, text))
        content = source.read_text(encoding="utf-8").replace("<SCRATCH>/work", str(tmp_path), 1).replace("s8-b", req_id)
        target.write_text(content, encoding="utf-8")

    backend.send_text = accept
    # Readiness holds for the send; the follow-up reads find no reporting extension, which must
    # not stop the transcript from delivering the completion. Four ready reads cover the gate's
    # wait and the in-lock confirmation that precedes every send (A4).
    _script_states(monkeypatch, [READY, READY, READY, READY, ABSENT])
    monkeypatch.setattr("askd.adapters.pi._load_destination", lambda _req: (tmp_path / ".pi-session", binding, ""))
    monkeypatch.setattr("askd.adapters.pi._check_pane", lambda *_args: (backend, ""))
    monkeypatch.setattr("askd.adapters.pi.time.monotonic", count(0.1, 0.01).__next__)
    monkeypatch.setattr("askd.adapters.pi.time.sleep", lambda _seconds: None)
    adapter = PiAdapter()
    monkeypatch.setattr(adapter, "_finish", lambda _task, result, **_kwargs: result)

    result = adapter.handle_task(_task(tmp_path, req_id))
    assert result.exit_code == 0
    assert "CCB_DONE:" not in result.reply
    assert result.reply.strip() == "PANEB"


def _refuse_with_state(monkeypatch, tmp_path: Path, state: PiState, req_id: str):
    session_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    binding = _binding(tmp_path, session_dir, session_id)
    backend = FakeBackend()
    _script_states(monkeypatch, [state])
    adapter, _binding_path = _adapter_with_real_binding(monkeypatch, tmp_path, session_dir, binding, backend)
    return adapter.handle_task(_task(tmp_path, req_id)), backend


def test_an_open_prompt_refuses_with_zero_sends(monkeypatch, tmp_path: Path):
    result, backend = _refuse_with_state(monkeypatch, tmp_path, PROMPT, "prompt-open")
    assert result.exit_code == 1
    assert "waiting for a decision" in result.reply
    assert "state: prompt" in result.reply
    assert backend.sent == []


def test_a_draft_refuses_with_zero_sends(monkeypatch, tmp_path: Path):
    result, backend = _refuse_with_state(monkeypatch, tmp_path, DRAFT, "draft-in-editor")
    assert result.exit_code == 1
    assert "unsent text in its editor" in result.reply
    assert "state: draft" in result.reply
    assert backend.sent == []


def _real_state_binding(monkeypatch, tmp_path: Path, **state_overrides) -> tuple[PiAdapter, FakeBackend, dict]:
    """A binding whose readiness is read from a REAL state file (no scripted states)."""
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    runtime = tmp_path / "rt"
    runtime.mkdir(mode=0o700)
    state_file = runtime / "pi-state.json"
    binding = _binding(tmp_path, session_dir, "8a18f4e0-1b8f-4d3b-8588-c741a703bc75")
    binding.update({"pi_state_file": str(state_file), "runtime_dir": str(runtime), "pi_launch_token": "canary-token"})
    snapshot = {
        "v": 1, "launch_token": "canary-token", "runtime_instance_id": f"{os.getpid()}-instance",
        "pid": os.getpid(), "mode": "tui", "has_ui": True, "idle": True, "editor_empty": True,
        "prompt_open": False, "seq": 3, "updated_at": int(time.time() * 1000),
    }
    snapshot.update(state_overrides)
    state_file.write_text(json.dumps(snapshot), encoding="utf-8")
    backend = FakeBackend()
    adapter, _binding_path = _adapter_with_real_binding(monkeypatch, tmp_path, session_dir, binding, backend)
    return adapter, backend, snapshot


@pytest.mark.parametrize("overrides", [
    {"prompt_open": None},
    {"prompt_open": "false"},
    {"runtime_instance_id": ""},
    {"runtime_instance_id": 7},
    {"idle": None},
    {"pid": "1"},
    {"seq": -1},
    {"updated_at": "now"},
], ids=lambda overrides: "-".join(f"{key}={value!r}" for key, value in overrides.items()))
def test_a_malformed_snapshot_refuses_before_any_send(monkeypatch, tmp_path: Path, overrides: dict):
    # The values are validated, not just the keys: a null flag or an empty identity is not a report,
    # and the adapter must refuse it exactly like a missing extension.
    adapter, backend, _snapshot = _real_state_binding(monkeypatch, tmp_path, **overrides)

    result = adapter.handle_task(_task(tmp_path, "malformed-state"))

    assert result.exit_code == 1
    assert "readiness could not be verified" in result.reply
    assert "state: absent" in result.reply and "restart CCB" in result.reply
    assert backend.sent == []


def test_no_reporting_extension_refuses_without_sending(monkeypatch, tmp_path: Path):
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    binding = _binding(tmp_path, session_dir, "8a18f4e0-1b8f-4d3b-8588-c741a703bc75")
    backend = FakeBackend()
    _script_states(monkeypatch, [ABSENT])
    adapter, _binding_path = _adapter_with_real_binding(monkeypatch, tmp_path, session_dir, binding, backend)

    result = adapter.handle_task(_task(tmp_path, "state-absent-before-send"))
    assert result.exit_code == 1 and "readiness could not be verified" in result.reply
    assert "restart CCB" in result.reply
    assert backend.sent == []


@pytest.mark.parametrize("second_read", [PROMPT, DRAFT, ABSENT], ids=lambda s: s.status)
def test_confirmation_refuses_a_second_read_that_is_not_ready(monkeypatch, tmp_path: Path, second_read: PiState):
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    binding = _binding(tmp_path, session_dir, "8a18f4e0-1b8f-4d3b-8588-c741a703bc75")
    backend = FakeBackend()
    _script_states(monkeypatch, [READY, second_read])
    adapter, _binding_path = _adapter_with_real_binding(monkeypatch, tmp_path, session_dir, binding, backend)
    monkeypatch.setattr("askd.adapters.pi.time.sleep", lambda _seconds: None)

    result = adapter.handle_task(_task(tmp_path, f"unstable-{second_read.status}"))
    assert result.exit_code == 1
    assert backend.sent == []


def test_resumed_session_anchor_is_tracked_without_rewriting_binding(monkeypatch, tmp_path: Path):
    source = FIXTURES / "s11_resumed_session.jsonl"
    rows = [json.loads(line) for line in source.read_text(encoding="utf-8").splitlines()]
    req_id = "20261105-011341-925-1992986"
    start_dir = tmp_path / "subdir"
    start_dir.mkdir()
    rows[0]["cwd"] = str(start_dir)
    anchor_index = next(
        index for index, row in enumerate(rows)
        if row.get("type") == "message" and req_id in row.get("message", {}).get("content", [{}])[0].get("text", "")
    )
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    target = session_dir / "2026-11-05T00-04-35-019Z_0483f4f5-72d3-476b-9bfa-25df0e3118be.jsonl"
    target.write_text("".join(json.dumps(row) + "\n" for row in rows[:anchor_index]), encoding="utf-8")
    fresh_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    binding = _binding(tmp_path, session_dir, fresh_id)
    binding["start_dir"] = str(start_dir)
    backend = FakeBackend()

    def accept(pane, text):
        backend.sent.append((pane, text))
        with target.open("a", encoding="utf-8") as handle:
            handle.write("".join(json.dumps(row) + "\n" for row in rows[anchor_index:]))

    backend.send_text = accept
    _script_states(monkeypatch, [READY])
    adapter, binding_path = _adapter_with_real_binding(monkeypatch, tmp_path, session_dir, binding, backend)
    original_binding = binding_path.read_bytes()
    monkeypatch.setattr("askd.adapters.pi.time.monotonic", _scripted_clock([0.0, 0.0, 0.1, 0.2]))
    monkeypatch.setattr("askd.adapters.pi.time.sleep", lambda _seconds: None)

    result = adapter.handle_task(_task(tmp_path, req_id))
    assert result.exit_code == 0 and result.status == "completed"
    assert "CCB_DONE:" not in result.reply
    assert binding_path.read_bytes() == original_binding


def test_bound_session_from_subdirectory_launch_is_still_a_candidate(monkeypatch, tmp_path: Path):
    work_dir = tmp_path / "project"
    start_dir = work_dir / "subdir"
    session_dir = tmp_path / "sessions"
    start_dir.mkdir(parents=True)
    session_dir.mkdir()
    session_id = "6d9e8a0e-3653-4f6f-9869-1e143d73134a"
    req_id = "subdir-bound"
    session_path = session_dir / f"2026-11-05T00-04-35-019Z_{session_id}.jsonl"
    session_path.write_text(json.dumps({"type": "session", "id": session_id, "cwd": str(start_dir), "version": 3}) + "\n", encoding="utf-8")
    binding = _binding(work_dir, session_dir, session_id)
    binding["start_dir"] = str(start_dir)
    backend = FakeBackend()

    def accept(pane, text):
        backend.sent.append((pane, text))
        rows = [
            {"type": "message", "id": "user", "parentId": None, "message": {"role": "user", "content": [{"type": "text", "text": f"CCB_REQ_ID: {req_id}\nrequest"}]}},
            {"type": "message", "id": "assistant", "parentId": "user", "message": {"role": "assistant", "content": [{"type": "text", "text": f"Subdirectory reply\nCCB_DONE: {req_id}"}], "stopReason": "stop"}},
        ]
        with session_path.open("a", encoding="utf-8") as handle:
            handle.write("".join(json.dumps(row) + "\n" for row in rows))

    backend.send_text = accept
    _script_states(monkeypatch, [READY])
    adapter, _binding_path = _adapter_with_real_binding(monkeypatch, work_dir, session_dir, binding, backend)
    monkeypatch.setattr("askd.adapters.pi.time.monotonic", count(0.1, 0.01).__next__)
    monkeypatch.setattr("askd.adapters.pi.time.sleep", lambda _seconds: None)

    result = adapter.handle_task(_task(work_dir, req_id))
    assert result.exit_code == 0 and result.reply.strip() == "Subdirectory reply"


def test_unchanged_candidate_session_is_parsed_once_across_polls(monkeypatch, tmp_path: Path):
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    candidate_path = _write_anchor_session(session_dir, tmp_path, "6d9e8a0e-3653-4f6f-9869-1e143d73134a", "other-request")
    candidate_path.write_text(json.dumps({"type": "session", "id": "6d9e8a0e-3653-4f6f-9869-1e143d73134a", "cwd": str(tmp_path), "version": 3}) + "\n", encoding="utf-8")
    binding = _binding(tmp_path, session_dir, "8a18f4e0-1b8f-4d3b-8588-c741a703bc75")
    backend = FakeBackend()
    adapter, _binding_path = _adapter_with_real_binding(monkeypatch, tmp_path, session_dir, binding, backend)
    import pi_comm

    original_load = pi_comm._load_session_path
    parses = []

    def count_parse(path, session_id):
        if path == candidate_path:
            parses.append(path)
        return original_load(path, session_id)

    monkeypatch.setattr(pi_comm, "_load_session_path", count_parse)
    _script_states(monkeypatch, [
        READY,
        READY,
        READY,
        READY,
        ABSENT, ABSENT,
        READY,
        READY,
        READY,
    ])
    monkeypatch.setattr("askd.adapters.pi.ANCHOR_TIMEOUT_S", 0.01)
    monkeypatch.setattr("askd.adapters.pi.time.monotonic", _scripted_clock([0.0, 0.0, 0.02, 0.03, 0.04]))
    monkeypatch.setattr("askd.adapters.pi.time.sleep", lambda _seconds: None)

    result = adapter.handle_task(_task(tmp_path, "never-found"))
    assert result.reply == "Pi did not accept the request (input not received)."
    assert len(parses) == 1


def test_dialog_after_anchor_deadline_fails_with_dialog_message(monkeypatch, tmp_path: Path):
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    binding = _binding(tmp_path, session_dir, "8a18f4e0-1b8f-4d3b-8588-c741a703bc75")
    backend = FakeBackend()
    _script_states(monkeypatch, [
        READY,
        READY,
        READY,
        READY,
        PROMPT,
    ])
    adapter, _binding_path = _adapter_with_real_binding(monkeypatch, tmp_path, session_dir, binding, backend)
    monkeypatch.setattr("askd.adapters.pi.ANCHOR_TIMEOUT_S", 0.01)
    monkeypatch.setattr("askd.adapters.pi.time.monotonic", _scripted_clock([0.0, 0.0, 0.02]))
    monkeypatch.setattr("askd.adapters.pi.time.sleep", lambda _seconds: None)

    result = adapter.handle_task(_task(tmp_path, "dialog-no-anchor"))
    assert result.exit_code == 1 and not result.done_seen
    assert result.reply == "Pi did not accept the request (Pi is showing a dialog)."


def test_nonbound_existing_anchor_refuses_without_sending(monkeypatch, tmp_path: Path):
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    bound_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    _write_anchor_session(session_dir, tmp_path, "6d9e8a0e-3653-4f6f-9869-1e143d73134a", "duplicate")
    binding = _binding(tmp_path, session_dir, bound_id)
    backend = FakeBackend()
    adapter, _ = _adapter_with_real_binding(monkeypatch, tmp_path, session_dir, binding, backend)

    result = adapter.handle_task(_task(tmp_path, "duplicate"))
    assert result.exit_code == 1 and "anchor already exists" in result.reply
    assert backend.sent == []


def test_multiple_nonbound_anchors_are_ambiguous_without_rebinding(monkeypatch, tmp_path: Path):
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    bound_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    _write_anchor_session(session_dir, tmp_path, "6d9e8a0e-3653-4f6f-9869-1e143d73134a", "duplicate")
    _write_anchor_session(session_dir, tmp_path, "63f65251-7c83-4301-a171-c0c797927f83", "duplicate")
    binding = _binding(tmp_path, session_dir, bound_id)
    backend = FakeBackend()
    adapter, binding_path = _adapter_with_real_binding(monkeypatch, tmp_path, session_dir, binding, backend)

    result = adapter.handle_task(_task(tmp_path, "duplicate"))
    assert result.exit_code == 2 and result.status == "incomplete" and "ambiguous" in result.reply
    assert backend.sent == []
    assert json.loads(binding_path.read_text(encoding="utf-8"))["pi_session_id"] == bound_id


@pytest.mark.parametrize("invalid", ["foreign_cwd", "header_id"])
def test_invalid_or_foreign_candidate_is_ignored(monkeypatch, tmp_path: Path, invalid: str):
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    bound_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    candidate_id = "6d9e8a0e-3653-4f6f-9869-1e143d73134a"
    candidate = _write_anchor_session(session_dir, tmp_path, candidate_id, "ignored")
    if invalid == "foreign_cwd":
        content = candidate.read_text(encoding="utf-8").replace(str(tmp_path), str(tmp_path / "elsewhere"), 1)
        candidate.write_text(content, encoding="utf-8")
    else:
        content = candidate.read_text(encoding="utf-8").replace(candidate_id, bound_id, 1)
        candidate.write_text(content, encoding="utf-8")
    binding = _binding(tmp_path, session_dir, bound_id)
    backend = FakeBackend()
    adapter, binding_path = _adapter_with_real_binding(monkeypatch, tmp_path, session_dir, binding, backend)
    _script_states(monkeypatch, [READY])
    monkeypatch.setattr("askd.adapters.pi.ANCHOR_TIMEOUT_S", 0.01)
    monkeypatch.setattr("askd.adapters.pi.time.monotonic", _scripted_clock([0.0, 0.0, 0.1]))
    monkeypatch.setattr("askd.adapters.pi.time.sleep", lambda _seconds: None)

    result = adapter.handle_task(_task(tmp_path, "ignored"))
    assert result.reply == "Pi did not accept the request (input not received)."
    assert json.loads(binding_path.read_text(encoding="utf-8"))["pi_session_id"] == bound_id


def test_busy_then_idle_without_anchor_reports_unlocated_activity(monkeypatch, tmp_path: Path):
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    binding = _binding(tmp_path, session_dir, "8a18f4e0-1b8f-4d3b-8588-c741a703bc75")
    backend = FakeBackend()
    _script_states(monkeypatch, [
        READY,
        READY,
        READY,
        READY,
        BUSY,
        READY,
        READY,
        READY,
    ])
    adapter, _ = _adapter_with_real_binding(monkeypatch, tmp_path, session_dir, binding, backend)
    monkeypatch.setattr("askd.adapters.pi.ANCHOR_TIMEOUT_S", 0.01)
    monkeypatch.setattr("askd.adapters.pi.time.monotonic", _scripted_clock([0.0, 0.0, 0.02, 0.03]))
    monkeypatch.setattr("askd.adapters.pi.time.sleep", lambda _seconds: None)

    result = adapter.handle_task(_task(tmp_path, "activity-without-anchor"))
    assert result.exit_code == 1 and not result.done_seen
    assert result.reply == "Pi showed activity, but CCB could not locate this request in its session folder."


def test_unknown_state_after_anchor_deadline_allows_late_completion(monkeypatch, tmp_path: Path):
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    binding = _binding(tmp_path, session_dir, "8a18f4e0-1b8f-4d3b-8588-c741a703bc75")
    backend = FakeBackend()
    _script_states(monkeypatch, [READY, READY, READY, READY, ABSENT, ABSENT])
    adapter, _ = _adapter_with_real_binding(monkeypatch, tmp_path, session_dir, binding, backend)
    original_find = __import__("pi_comm").load_candidate_sessions
    calls = count()

    def late_candidate(directory, work_dir, **kwargs):
        if next(calls) == 2:
            _write_completed_session(directory, work_dir, "6d9e8a0e-3653-4f6f-9869-1e143d73134a", "late-anchor")
        return original_find(directory, work_dir, **kwargs)

    monkeypatch.setattr("askd.adapters.pi.load_candidate_sessions", late_candidate)
    monkeypatch.setattr("askd.adapters.pi.ANCHOR_TIMEOUT_S", 0.01)
    monkeypatch.setattr("askd.adapters.pi.time.monotonic", _scripted_clock([0.0, 0.0, 0.02, 0.03, 0.04]))
    monkeypatch.setattr("askd.adapters.pi.time.sleep", lambda _seconds: None)

    result = adapter.handle_task(_task(tmp_path, "late-anchor"))
    assert result.exit_code == 0 and result.reply.strip() == "Recovered reply"


def test_completion_landing_during_deadline_confirmation_is_delivered(monkeypatch, tmp_path: Path):
    source = FIXTURES / "s8_pair_b.jsonl"
    session_id = json.loads(source.read_text(encoding="utf-8").splitlines()[0])["id"]
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    target = session_dir / f"2026-11-04T00-00-00.000Z_{session_id}.jsonl"
    req_id = "pi-late-confirm"
    binding = _binding(tmp_path, session_dir, session_id)
    backend = FakeBackend()
    _script_states(monkeypatch, [READY])

    import askd.adapters.pi as adapter_module

    confirms = {"calls": 0}

    def confirm(*_args, **_kwargs) -> PiState:
        confirms["calls"] += 1
        # The anchored completion is persisted while the deadline readiness check confirms. The
        # third confirmation is that one: the gate's wait, the in-lock one that precedes the send
        # (A4), then the anchor-deadline re-check after the paste.
        if confirms["calls"] == 3 and backend.sent and not target.exists():
            content = source.read_text(encoding="utf-8").replace("<SCRATCH>/work", str(tmp_path), 1).replace("s8-b", req_id)
            target.write_text(content, encoding="utf-8")
        return READY

    monkeypatch.setattr(adapter_module, "_confirm_pi_ready", confirm)
    monkeypatch.setattr("askd.adapters.pi._load_destination", lambda _req: (tmp_path / ".pi-session", binding, ""))
    monkeypatch.setattr("askd.adapters.pi._check_pane", lambda *_args: (backend, ""))
    monkeypatch.setattr("askd.adapters.pi.time.monotonic", count(0.1, 1.0).__next__)
    monkeypatch.setattr("askd.adapters.pi.time.sleep", lambda _seconds: None)
    adapter = PiAdapter()
    monkeypatch.setattr(adapter, "_finish", lambda _task, result, **_kwargs: result)

    result = adapter.handle_task(_task(tmp_path, req_id, timeout_s=60))
    assert result.exit_code == 0
    assert result.status == "completed"
    assert confirms["calls"] == 3
    assert len(backend.sent) == 1


def test_a_busy_report_is_waited_for_never_injected(monkeypatch, tmp_path: Path):
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    binding = _binding(tmp_path, session_dir, "8a18f4e0-1b8f-4d3b-8588-c741a703bc75")
    backend = FakeBackend()
    _script_states(monkeypatch, [BUSY])
    monkeypatch.setattr("askd.adapters.pi._load_destination", lambda _req: (tmp_path / ".pi-session", binding, ""))
    monkeypatch.setattr("askd.adapters.pi._check_pane", lambda *_args: (backend, ""))
    monkeypatch.setattr("askd.adapters.pi.time.monotonic", count(0.0, 1.0).__next__)
    monkeypatch.setattr("askd.adapters.pi.time.sleep", lambda _seconds: None)
    adapter = PiAdapter()
    monkeypatch.setattr(adapter, "_finish", lambda _task, result, **_kwargs: result)

    # A busy report is waited for, never refused into a send: it times out unsent.
    result = adapter.handle_task(_task(tmp_path, "busy-frame", timeout_s=2))
    assert result.exit_code == 2 and result.status == "incomplete"
    assert backend.sent == []


class _Clock:
    """Monotonic clock driven by a tick list; the current tick is visible to screens."""

    def __init__(self, monkeypatch, ticks: list[float]):
        self.now = 0.0
        self._ticks = iter(ticks)
        monkeypatch.setattr("askd.adapters.pi.time.monotonic", self)
        monkeypatch.setattr("askd.adapters.pi.time.sleep", lambda _seconds: None)

    def __call__(self) -> float:
        self.now = next(self._ticks)
        return self.now


def _session_header(session_id: str, work_dir: Path) -> dict:
    return {"type": "session", "id": session_id, "cwd": str(work_dir), "version": 3}


def _anchor_row(req_id: str) -> dict:
    return {"type": "message", "id": "user1", "parentId": None, "message": {"role": "user", "content": [{"type": "text", "text": f"CCB_REQ_ID: {req_id}\nrequest"}]}}


def _error_session_row(row_id: str, parent: str | None) -> dict:
    return {"type": "message", "id": row_id, "parentId": parent, "message": {"role": "assistant", "content": [{"type": "thinking", "thinking": "t"}], "stopReason": "error", "errorMessage": "terminated"}}


def _retry_edit_row(row_id: str, parent: str, target: str) -> dict:
    return {"type": "context_edit", "id": row_id, "parentId": parent, "targetId": target, "replacement": None}


def _done_session_row(row_id: str, parent: str, req_id: str) -> dict:
    return {"type": "message", "id": row_id, "parentId": parent, "message": {"role": "assistant", "content": [{"type": "text", "text": f"answer\nCCB_DONE: {req_id}"}], "stopReason": "stop"}}


def _write_session(path: Path, work_dir: Path, session_id: str, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(row) + "\n" for row in [_session_header(session_id, work_dir), *rows]))


def _adapt_with_session(monkeypatch, tmp_path: Path, session_id: str, session_path: Path, backend: FakeBackend, first_rows: list[dict]):
    binding = _binding(tmp_path, session_path.parent, session_id)

    def send(pane, text):
        backend.sent.append((pane, text))
        _write_session(session_path, tmp_path, session_id, first_rows)

    backend.send_text = send
    # The pane's readiness report is a fixture here: these tests exercise reply tracking.
    _script_states(monkeypatch, [READY])
    monkeypatch.setattr("askd.adapters.pi._load_destination", lambda _req: (tmp_path / ".pi-session", binding, ""))
    monkeypatch.setattr("askd.adapters.pi._check_pane", lambda *_args: (backend, ""))
    adapter = PiAdapter()
    monkeypatch.setattr(adapter, "_finish", lambda _task, result, **_kwargs: result)
    return adapter


def test_retrying_turn_delivers_the_later_reply(monkeypatch, tmp_path: Path):
    session_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    session_path = session_dir / f"2026-11-06T18-00-00.000Z_{session_id}.jsonl"
    req_id = "retry-then-done"
    backend = FakeBackend()
    adapter = _adapt_with_session(
        monkeypatch, tmp_path, session_id, session_path, backend,
        [_anchor_row(req_id), _error_session_row("err1", "user1"), _retry_edit_row("edit1", "err1", "err1")],
    )
    alive = {"calls": 0}

    def pane_liveness(_pane):
        alive["calls"] += 1
        if alive["calls"] == 2:
            _write_session(session_path, tmp_path, session_id, [
                _anchor_row(req_id), _error_session_row("err1", "user1"), _retry_edit_row("edit1", "err1", "err1"),
                _done_session_row("final1", "edit1", req_id),
            ])
        return "alive"

    backend.pane_liveness = pane_liveness
    monkeypatch.setenv("CCB_CASKD_PANE_CHECK_INTERVAL", "0")
    _Clock(monkeypatch, [0.0, 0.0, 0.0, 0.5])

    result = adapter.handle_task(_task(tmp_path, req_id))
    assert result.exit_code == 0
    assert result.reply.strip() == "answer"
    assert len(backend.sent) == 1


def test_retrying_turn_stops_after_confirmed_idle_retry_window(monkeypatch, tmp_path: Path):
    session_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    session_path = session_dir / f"2026-11-06T18-00-00.000Z_{session_id}.jsonl"
    req_id = "retry-cancelled"
    backend = FakeBackend()
    adapter = _adapt_with_session(
        monkeypatch, tmp_path, session_id, session_path, backend,
        [_anchor_row(req_id), _error_session_row("err1", "user1"), _retry_edit_row("edit1", "err1", "err1")],
    )
    clock = _Clock(monkeypatch, [0.0, 0.0, 0.0, 29.9, 30.1])

    result = adapter.handle_task(_task(tmp_path, req_id))
    assert result.exit_code == 2
    assert result.reply == "Pi retry stopped before a reply"
    assert result.status == "incomplete"
    # Survived 29.9 s of idle and ended at 30.1 s, well before the parked 60 s deadline.
    assert clock.now == 30.1
    assert len(backend.sent) == 1


def test_retrying_idle_window_resets_on_activity(monkeypatch, tmp_path: Path):
    session_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    session_path = session_dir / f"2026-11-06T18-00-00.000Z_{session_id}.jsonl"
    req_id = "retry-restarted-clock"
    backend = FakeBackend()
    adapter = _adapt_with_session(
        monkeypatch, tmp_path, session_id, session_path, backend,
        [_anchor_row(req_id), _error_session_row("err1", "user1"), _retry_edit_row("edit1", "err1", "err1")],
    )
    clock = _Clock(monkeypatch, [0.0, 0.0, 0.0, 29.9, 30.0, 59.9, 90.1, 120.2])
    _script_states(monkeypatch, [lambda: BUSY if 30.0 <= clock.now < 60.0 else READY])

    result = adapter.handle_task(_task(tmp_path, req_id))
    assert result.exit_code == 2
    assert result.reply == "Pi retry stopped before a reply"
    # 30.1 s of idle only counted after the last non-idle read at 59.9, not from t=0.
    assert clock.now >= 90.1


def test_errored_turn_becomes_incomplete_after_grace(monkeypatch, tmp_path: Path):
    session_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    session_path = session_dir / f"2026-11-06T18-00-00.000Z_{session_id}.jsonl"
    req_id = "error-no-edit"
    backend = FakeBackend()
    adapter = _adapt_with_session(
        monkeypatch, tmp_path, session_id, session_path, backend,
        [_anchor_row(req_id), _error_session_row("err1", "user1")],
    )
    clock = _Clock(monkeypatch, [0.0, 0.0, 0.0, 9.9, 10.1])

    result = adapter.handle_task(_task(tmp_path, req_id))
    assert result.exit_code == 2
    assert result.reply == "Pi turn failed: terminated"
    assert result.status == "incomplete"
    # Ended only after the 10 s grace (still running at 9.9 s).
    assert clock.now == 10.1


def test_retry_edit_within_grace_keeps_waiting_and_completes(monkeypatch, tmp_path: Path):
    session_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    session_path = session_dir / f"2026-11-06T18-00-00.000Z_{session_id}.jsonl"
    req_id = "late-edit"
    backend = FakeBackend()
    adapter = _adapt_with_session(
        monkeypatch, tmp_path, session_id, session_path, backend,
        [_anchor_row(req_id), _error_session_row("err1", "user1")],
    )
    alive = {"calls": 0}

    def pane_liveness(_pane):
        alive["calls"] += 1
        if alive["calls"] == 2:
            _write_session(session_path, tmp_path, session_id, [
                _anchor_row(req_id), _error_session_row("err1", "user1"), _retry_edit_row("edit1", "err1", "err1"),
                _done_session_row("final1", "edit1", req_id),
            ])
        return "alive"

    backend.pane_liveness = pane_liveness
    monkeypatch.setenv("CCB_CASKD_PANE_CHECK_INTERVAL", "0")
    _Clock(monkeypatch, [0.0, 0.0, 0.0, 9.0])

    result = adapter.handle_task(_task(tmp_path, req_id))
    assert result.exit_code == 0
    assert result.reply.strip() == "answer"


def test_errored_grace_restarts_for_a_later_failed_retry(monkeypatch, tmp_path: Path):
    session_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    session_path = session_dir / f"2026-11-06T18-00-00.000Z_{session_id}.jsonl"
    req_id = "two-failures"
    backend = FakeBackend()
    adapter = _adapt_with_session(
        monkeypatch, tmp_path, session_id, session_path, backend,
        [_anchor_row(req_id), _error_session_row("err1", "user1")],
    )
    alive = {"calls": 0}

    def pane_liveness(_pane):
        alive["calls"] += 1
        if alive["calls"] == 2:
            _write_session(session_path, tmp_path, session_id, [
                _anchor_row(req_id), _error_session_row("err1", "user1"), _retry_edit_row("edit1", "err1", "err1"),
                _error_session_row("err2", "edit1"),
            ])
        return "alive"

    backend.pane_liveness = pane_liveness
    monkeypatch.setenv("CCB_CASKD_PANE_CHECK_INTERVAL", "0")
    clock = _Clock(monkeypatch, [0.0, 0.0, 0.0, 5.0, 12.0, 15.1])

    result = adapter.handle_task(_task(tmp_path, req_id))
    assert result.exit_code == 2
    assert result.reply == "Pi turn failed: terminated"
    assert result.status == "incomplete"
    # 12.0 - 0.0 is past the first grace, so the window restarted at the second failure (5.0)
    # and only expired at 15.1.
    assert clock.now == 15.1


def _custom_session_row(row_id: str, parent: str | None) -> dict:
    return {
        "type": "custom_message", "id": row_id, "parentId": parent, "timestamp": "2026-11-06T20:32:48.946Z",
        "customType": "placeholder", "content": [{"type": "text", "text": "placeholder"}], "display": True,
    }


def test_custom_message_flush_before_retry_edit_still_delivers_the_reply(monkeypatch, tmp_path: Path):
    session_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    session_path = session_dir / f"2026-11-06T18-00-00.000Z_{session_id}.jsonl"
    req_id = "flush-then-retry"
    backend = FakeBackend()
    adapter = _adapt_with_session(
        monkeypatch, tmp_path, session_id, session_path, backend,
        [_anchor_row(req_id), _error_session_row("err1", "user1")],
    )
    alive = {"calls": 0}

    def pane_liveness(_pane):
        alive["calls"] += 1
        if alive["calls"] == 2:
            _write_session(session_path, tmp_path, session_id, [
                _anchor_row(req_id), _error_session_row("err1", "user1"),
                _custom_session_row("custom1", "err1"),
            ])
        if alive["calls"] == 3:
            _write_session(session_path, tmp_path, session_id, [
                _anchor_row(req_id), _error_session_row("err1", "user1"),
                _custom_session_row("custom1", "err1"),
                _retry_edit_row("edit1", "custom1", "err1"),
                _done_session_row("final1", "edit1", req_id),
            ])
        return "alive"

    backend.pane_liveness = pane_liveness
    monkeypatch.setenv("CCB_CASKD_PANE_CHECK_INTERVAL", "0")
    _Clock(monkeypatch, [0.0, 0.0, 0.0, 1.0, 2.0])

    result = adapter.handle_task(_task(tmp_path, req_id))
    assert result.exit_code == 0
    assert result.reply.strip() == "answer"
    assert len(backend.sent) == 1


def test_errored_state_without_an_entry_id_still_expires_after_grace(monkeypatch, tmp_path: Path):
    session_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    session_path = session_dir / f"2026-11-06T18-00-00.000Z_{session_id}.jsonl"
    req_id = "error-without-id"
    backend = FakeBackend()
    identless_error = _error_session_row("ignored", "user1")
    identless_error.pop("id")
    adapter = _adapt_with_session(
        monkeypatch, tmp_path, session_id, session_path, backend,
        [_anchor_row(req_id), identless_error],
    )
    clock = _Clock(monkeypatch, [0.0, 0.0, 0.0, 10.1])

    result = adapter.handle_task(_task(tmp_path, req_id))
    assert result.exit_code == 2
    assert result.reply == "Pi turn failed: terminated"
    assert result.status == "incomplete"
    assert clock.now == 10.1


def _retrying_adapter(monkeypatch, tmp_path: Path, req_id: str, state):
    session_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir(exist_ok=True)
    binding = _binding(tmp_path, session_dir, session_id)
    backend = FakeBackend()
    _script_states(monkeypatch, [state])
    loads = []

    def load(req):
        loads.append(req)
        return tmp_path / ".pi-session", binding, ""

    monkeypatch.setattr("askd.adapters.pi._load_destination", load)
    monkeypatch.setattr("askd.adapters.pi._check_pane", lambda *_args: (backend, ""))
    adapter = PiAdapter()
    monkeypatch.setattr(adapter, "_finish", lambda _task, result, **_kwargs: result)
    return adapter, backend, loads


def test_pre_send_retry_becomes_idle_and_sends_exactly_once(monkeypatch, tmp_path: Path):
    req_id = "narrow-retry"
    idle = READY
    busy = BUSY
    screens = iter([busy, idle, idle, idle])
    adapter, backend, _loads = _retrying_adapter(
        monkeypatch, tmp_path, req_id, lambda: next(screens, idle),
    )
    session_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"

    def send(pane, text):
        backend.sent.append((pane, text))
        _write_completed_session(session_dir, tmp_path, session_id, req_id)

    backend.send_text = send
    logs: list[str] = []
    monkeypatch.setattr("askd.adapters.pi._write_log", logs.append)
    monkeypatch.setattr("askd.adapters.pi.PRE_SEND_RETRY_WAIT_S", 1.0)
    monkeypatch.setattr("askd.adapters.pi.time.monotonic", count(0.1, 0.01).__next__)

    result = adapter.handle_task(_task(tmp_path, req_id))
    assert result.exit_code == 0 and result.status == "completed"
    assert result.reply.strip() == "Recovered reply"
    assert len(backend.sent) == 1
    assert any("pre-send waiting for busy Pi" in line for line in logs)


def test_pre_send_dialog_refusal_budget_exhaustion_names_state_and_reason(monkeypatch, tmp_path: Path):
    # A dialog (unlike a busy pane) still spends the retry budget and is refused, not waited for.
    dialog = PROMPT
    adapter, backend, loads = _retrying_adapter(monkeypatch, tmp_path, "still-dialog", lambda: dialog)
    monkeypatch.setattr("askd.adapters.pi.PRE_SEND_RETRY_WAIT_S", 0.0)

    result = adapter.handle_task(_task(tmp_path, "still-dialog"))
    assert result.exit_code == 1 and result.status == "failed"
    assert "waiting for a decision in its pane" in result.reply
    assert "state: prompt" in result.reply
    # Initial attempt plus PRE_SEND_RETRY_LIMIT retries.
    assert len(loads) == 1 + 3
    assert backend.sent == []


def test_pre_send_dialog_refusal_never_widens_the_request_timeout(monkeypatch, tmp_path: Path):
    dialog = PROMPT
    adapter, backend, loads = _retrying_adapter(monkeypatch, tmp_path, "short-timeout", lambda: dialog)
    monkeypatch.setattr("askd.adapters.pi.PRE_SEND_RETRY_WAIT_S", 20.0)

    result = adapter.handle_task(_task(tmp_path, "short-timeout", timeout_s=5))
    assert result.exit_code == 1 and "state: prompt" in result.reply
    assert len(loads) == 1
    assert backend.sent == []


def test_busy_pre_send_waits_past_the_retry_limit_then_sends_exactly_once(monkeypatch, tmp_path: Path):
    # Busy waits never spend the dialog retry budget: more than PRE_SEND_RETRY_LIMIT+1 busy
    # polls still deliver once the pane goes idle (real record: request C behind a running turn).
    req_id = "busy-then-idle"
    idle = READY
    busy = BUSY
    screens = iter([busy] * 5 + [idle])
    adapter, backend, loads = _retrying_adapter(
        monkeypatch, tmp_path, req_id, lambda: next(screens, idle),
    )
    session_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"

    def send(pane, text):
        backend.sent.append((pane, text))
        _write_completed_session(session_dir, tmp_path, session_id, req_id)

    backend.send_text = send
    logs: list[str] = []
    monkeypatch.setattr("askd.adapters.pi._write_log", logs.append)
    monkeypatch.setattr("askd.adapters.pi.PRE_SEND_RETRY_WAIT_S", 1.0)
    monkeypatch.setattr("askd.adapters.pi.time.monotonic", count(0.1, 0.01).__next__)

    result = adapter.handle_task(_task(tmp_path, req_id))
    assert result.exit_code == 0 and result.status == "completed"
    assert result.reply.strip() == "Recovered reply"
    assert len(backend.sent) == 1
    assert len(loads) == 6
    assert any("pre-send waiting for busy Pi" in line for line in logs)
    # No busy wait is charged to the dialog retry budget.
    assert not any("pre-send retry" in line for line in logs)


def test_busy_pre_send_until_the_deadline_times_out_without_sending(monkeypatch, tmp_path: Path):
    busy = BUSY
    adapter, backend, _loads = _retrying_adapter(monkeypatch, tmp_path, "busy-until-deadline", lambda: busy)
    now = {"t": 0.0}
    waits: list[float] = []

    def wait(_task, seconds):
        waits.append(seconds)
        now["t"] += seconds
        return True

    monkeypatch.setattr("askd.adapters.pi.time.monotonic", lambda: now["t"])
    monkeypatch.setattr("askd.adapters.pi._wait_before_retry", wait)
    monkeypatch.setattr("askd.adapters.pi.PRE_SEND_RETRY_WAIT_S", 20.0)

    result = adapter.handle_task(_task(tmp_path, "busy-until-deadline", timeout_s=30))
    # The last poll is clamped to the budget left; nothing is injected past the deadline.
    assert waits == [20.0, 10.0]
    assert result.exit_code == 2 and result.status == "incomplete"
    assert result.reply == "Pi request timed out before a terminal CCB_DONE was observed."
    assert backend.sent == []


def test_cancel_during_a_busy_pre_send_wait_sends_nothing(monkeypatch, tmp_path: Path):
    class CancelOnSecondCheck:
        checks = 0

        def is_set(self):
            self.checks += 1
            return self.checks >= 2

    busy = BUSY
    adapter, backend, _loads = _retrying_adapter(monkeypatch, tmp_path, "cancel-in-wait", lambda: busy)
    monkeypatch.setattr("askd.adapters.pi.PRE_SEND_RETRY_WAIT_S", 1.0)

    result = adapter.handle_task(_task(tmp_path, "cancel-in-wait", cancel_event=CancelOnSecondCheck()))
    assert result.status == "cancelled"
    assert result.reply == "Pi request was not sent: CCB stopped waiting before Pi was free."
    assert backend.sent == []


def test_pre_send_retry_rereads_a_binding_that_changed_during_the_wait(monkeypatch, tmp_path: Path):
    req_id = "rebind-after-wait"
    session_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    binding = _binding(tmp_path, session_dir, session_id)
    rebound = dict(binding, pane_id="%99")
    idle = READY
    busy = BUSY
    _script_states(monkeypatch, [busy, idle])
    backend = FakeBackend()
    loads: list[int] = []
    bindings = [binding, rebound]

    def load(_req):
        loads.append(len(loads))
        return tmp_path / ".pi-session", bindings[min(len(loads) - 1, 1)], ""

    def send(pane, text):
        backend.sent.append((pane, text))
        _write_completed_session(session_dir, tmp_path, session_id, req_id)

    backend.send_text = send
    monkeypatch.setattr("askd.adapters.pi._load_destination", load)
    monkeypatch.setattr("askd.adapters.pi._check_pane", lambda *_args: (backend, ""))
    monkeypatch.setattr("askd.adapters.pi.PRE_SEND_RETRY_WAIT_S", 1.0)
    monkeypatch.setattr("askd.adapters.pi.time.monotonic", count(0.1, 0.01).__next__)
    adapter = PiAdapter()
    monkeypatch.setattr(adapter, "_finish", lambda _task, result, **_kwargs: result)

    result = adapter.handle_task(_task(tmp_path, req_id))
    assert result.exit_code == 0
    assert len(loads) == 2
    assert [pane for pane, _text in backend.sent] == ["%99"]


def test_policy_refusal_after_a_wait_sends_nothing(monkeypatch, tmp_path: Path):
    idle = READY
    busy = BUSY
    screens = iter([busy, idle, idle])
    adapter, backend, _loads = _retrying_adapter(monkeypatch, tmp_path, "policy-after-wait", lambda: next(screens, idle))
    monkeypatch.setattr("askd.adapters.pi.PRE_SEND_RETRY_WAIT_S", 1.0)
    monkeypatch.setattr(
        "delivery_policy.refusal_for_request", lambda *_args, **_kwargs: "Role policy refuses this send.",
    )

    result = adapter.handle_task(_task(tmp_path, "policy-after-wait"))
    assert result.exit_code == 1 and result.reply == "Role policy refuses this send."
    assert backend.sent == []


def test_real_narrow_idle_capture_sends_once(monkeypatch, tmp_path: Path):
    # The reported bug: a 28-col idle pane read "unknown" and was refused before any send.
    req_id = "narrow-28cols"
    session_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    binding = _binding(tmp_path, session_dir, session_id)
    backend = FakeBackend()
    _script_states(monkeypatch, [READY])

    def send(pane, text):
        backend.sent.append((pane, text))
        _write_completed_session(session_dir, tmp_path, session_id, req_id)

    backend.send_text = send
    adapter, _binding_path = _adapter_with_real_binding(monkeypatch, tmp_path, session_dir, binding, backend)
    monkeypatch.setattr("askd.adapters.pi.time.monotonic", count(0.1, 0.01).__next__)

    result = adapter.handle_task(_task(tmp_path, req_id))
    assert result.exit_code == 0 and result.status == "completed"
    assert len(backend.sent) == 1


def test_pre_send_retry_binding_that_disappears_during_the_wait_sends_nothing(monkeypatch, tmp_path: Path):
    busy = BUSY
    adapter, backend, loads = _retrying_adapter(monkeypatch, tmp_path, "binding-gone", lambda: busy)
    binding = _binding(tmp_path, tmp_path / "sessions", "8a18f4e0-1b8f-4d3b-8588-c741a703bc75")

    def load(_req):
        loads.append(1)
        if len(loads) == 1:
            return tmp_path / ".pi-session", binding, ""
        return tmp_path / ".pi-session", None, "Pi session is inactive."

    monkeypatch.setattr("askd.adapters.pi._load_destination", load)
    monkeypatch.setattr("askd.adapters.pi.PRE_SEND_RETRY_WAIT_S", 1.0)

    result = adapter.handle_task(_task(tmp_path, "binding-gone"))
    assert result.exit_code == 1 and result.reply == "Pi session is inactive."
    assert len(loads) == 2
    assert backend.sent == []


def test_pre_send_wait_that_crosses_the_deadline_is_never_injected(monkeypatch, tmp_path: Path):
    # The wait fits inside the budget when it starts, but the deadline has passed when it
    # returns; a timed-out request must still never be injected.
    busy = BUSY
    adapter, backend, _loads = _retrying_adapter(monkeypatch, tmp_path, "wait-crosses-deadline", lambda: busy)
    now = {"t": 0.0}
    waits = []

    def wait(_task, seconds):
        waits.append(seconds)
        now["t"] = 31.0
        return True

    monkeypatch.setattr("askd.adapters.pi.time.monotonic", lambda: now["t"])
    monkeypatch.setattr("askd.adapters.pi._wait_before_retry", wait)
    monkeypatch.setattr("askd.adapters.pi.PRE_SEND_RETRY_WAIT_S", 20.0)

    result = adapter.handle_task(_task(tmp_path, "wait-crosses-deadline", timeout_s=30))
    assert waits == [20.0]
    assert result.exit_code == 2
    assert result.status == "incomplete"
    assert result.reply == "Pi request timed out before a terminal CCB_DONE was observed."
    assert backend.sent == []


class _CancelFlag:
    def __init__(self):
        self.flag = False

    def is_set(self):
        return self.flag


def test_pre_send_cancel_during_the_idle_recheck_sends_nothing(monkeypatch, tmp_path: Path):
    # The cancellation lands during the readiness re-check that follows a wait, so the
    # post-wait guard passes but the post-re-check guard must still refuse.
    idle = READY
    busy = BUSY
    cancel = _CancelFlag()
    captures = {"count": 0}

    def screen():
        captures["count"] += 1
        if captures["count"] == 1:
            return busy
        cancel.flag = True
        return idle

    adapter, backend, _loads = _retrying_adapter(monkeypatch, tmp_path, "cancel-in-recheck", screen)
    monkeypatch.setattr("askd.adapters.pi.PRE_SEND_RETRY_WAIT_S", 1.0)

    result = adapter.handle_task(_task(tmp_path, "cancel-in-recheck", cancel_event=cancel))
    assert result.status == "cancelled"
    assert result.reply == "Pi request was not sent: CCB stopped waiting before Pi was free."
    assert backend.sent == []


def test_pre_send_deadline_passing_during_the_idle_recheck_sends_nothing(monkeypatch, tmp_path: Path):
    idle = READY
    busy = BUSY
    now = {"t": 0.0}
    captures = {"count": 0}

    def screen():
        captures["count"] += 1
        if captures["count"] == 1:
            return busy
        now["t"] = 31.0
        return idle

    adapter, backend, _loads = _retrying_adapter(monkeypatch, tmp_path, "deadline-in-recheck", screen)
    monkeypatch.setattr("askd.adapters.pi.time.monotonic", lambda: now["t"])
    monkeypatch.setattr("askd.adapters.pi.PRE_SEND_RETRY_WAIT_S", 20.0)

    result = adapter.handle_task(_task(tmp_path, "deadline-in-recheck", timeout_s=30))
    assert result.exit_code == 2
    assert result.status == "incomplete"
    assert result.reply == "Pi request timed out before a terminal CCB_DONE was observed."
    assert backend.sent == []


def test_first_attempt_idle_is_not_blocked_by_the_post_wait_guard(monkeypatch, tmp_path: Path):
    # Amendment 1: the pre-send stop guard now runs on EVERY path, including the first idle
    # attempt, so an already-cancelled request is never injected at all.
    class AlwaysCancelled:
        def is_set(self):
            return True

    idle = READY
    adapter, backend, _loads = _retrying_adapter(monkeypatch, tmp_path, "first-attempt-idle", lambda: idle)

    result = adapter.handle_task(_task(tmp_path, "first-attempt-idle", cancel_event=AlwaysCancelled()))
    assert backend.sent == []
    assert result.status == "cancelled"
    assert result.reply == "Pi request was not sent: CCB stopped waiting before Pi was free."


def test_post_injection_cancel_still_delivers_the_later_completion(monkeypatch, tmp_path: Path):
    # Real record, 2026-11-09: request B was injected 52 min after submit,
    # the caller's wait expired at 11:38:21, and Pi wrote CCB_DONE at 11:40:05. A cancel that
    # means "the caller stopped waiting" must not throw that reply away.
    req_id = "20261109-103816-257-2346016"
    session_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    binding = _binding(tmp_path, session_dir, session_id)
    backend = FakeBackend()
    cancel = threading.Event()
    completed = {"written": False}

    def send(pane, text):
        backend.sent.append((pane, text))
        _write_anchor_session(session_dir, tmp_path, session_id, req_id)
        cancel.set()  # the daemon's wait expiry lands right after injection

    def sleep(_seconds):
        if backend.sent and not completed["written"]:
            completed["written"] = True
            _write_completed_session(session_dir, tmp_path, session_id, req_id)

    backend.send_text = send
    _script_states(monkeypatch, [READY])
    monkeypatch.setattr("askd.adapters.pi._load_destination", lambda _req: (tmp_path / ".pi-session", binding, ""))
    monkeypatch.setattr("askd.adapters.pi._check_pane", lambda *_args: (backend, ""))
    monkeypatch.setattr("askd.adapters.pi.time.monotonic", count(0.1, 0.5).__next__)
    monkeypatch.setattr("askd.adapters.pi.time.sleep", sleep)
    logs: list[str] = []
    monkeypatch.setattr("askd.adapters.pi._write_log", logs.append)
    adapter = PiAdapter()
    monkeypatch.setattr(adapter, "_finish", lambda _task, result, **_kwargs: result)

    result = adapter.handle_task(_task(tmp_path, req_id, timeout_s=3600.0, cancel_event=cancel))
    assert result.exit_code == 0 and result.status == "completed"
    assert result.reply.strip() == "Recovered reply"
    assert len(backend.sent) == 1
    assert any("caller stopped waiting; still tracking" in line for line in logs)


def test_post_injection_cancel_without_a_reply_ends_at_the_adapter_deadline(monkeypatch, tmp_path: Path):
    req_id = "20261109-105754-593-2384617"
    session_id = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    binding = _binding(tmp_path, session_dir, session_id)
    backend = FakeBackend()
    cancel = threading.Event()

    def send(pane, text):
        backend.sent.append((pane, text))
        _write_anchor_session(session_dir, tmp_path, session_id, req_id)
        cancel.set()

    backend.send_text = send
    _script_states(monkeypatch, [READY])
    monkeypatch.setattr("askd.adapters.pi._load_destination", lambda _req: (tmp_path / ".pi-session", binding, ""))
    monkeypatch.setattr("askd.adapters.pi._check_pane", lambda *_args: (backend, ""))
    monkeypatch.setattr("askd.adapters.pi.time.monotonic", count(0.0, 1.0).__next__)
    monkeypatch.setattr("askd.adapters.pi.time.sleep", lambda _seconds: None)
    adapter = PiAdapter()
    monkeypatch.setattr(adapter, "_finish", lambda _task, result, **_kwargs: result)

    result = adapter.handle_task(_task(tmp_path, req_id, timeout_s=10, cancel_event=cancel))
    # Never reported as "cancelled": the turn was delivered and tracked to the deadline.
    assert result.exit_code == 2 and result.status == "incomplete"
    assert result.reply == "Pi request timed out before a terminal CCB_DONE was observed."
    assert len(backend.sent) == 1


# ---------------------------------------------------------------------------
# Gap 4: one bad read must not end a working Pi request (brief A1/A3)
# ---------------------------------------------------------------------------


def _gap4_clock(monkeypatch, step: float = 0.5):
    ticks = count(0.0, step)
    monkeypatch.setattr("askd.adapters.pi.time.monotonic", lambda: float(next(ticks)))


def _gap4_busy_setup(monkeypatch, tmp_path: Path, *, fault: str = "control", interval: str = "0"):
    rid = "20261220-000000-000-1"
    sid = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    binding = _binding(tmp_path, session_dir, sid)
    backend = FakeBackend()
    state = {"poll": 0}

    def send(pane, text):
        backend.sent.append((pane, text))
        if fault == "read_error_same_metadata":
            # The file is already complete and stays byte-for-byte unchanged across polls:
            # only a cache that does NOT keep the transient error can read it again.
            _write_completed_session(session_dir, tmp_path, sid, rid)
        else:
            _write_anchor_session(session_dir, tmp_path, sid, rid)

    backend.send_text = send

    def sleep(_seconds):
        if backend.sent:
            state["poll"] += 1
            if fault != "read_error_same_metadata" and state["poll"] == 6:
                _write_completed_session(session_dir, tmp_path, sid, rid)

    monkeypatch.setattr("askd.adapters.pi.time.sleep", sleep)
    monkeypatch.setenv("CCB_CASKD_PANE_CHECK_INTERVAL", interval)
    if fault == "gone_once":
        backend.pane_liveness = lambda _pane: "gone" if state["poll"] == 3 else "alive"
        # The old bare is_alive path would fail on this poll; the new probe path must not.
        backend.is_alive = lambda _pane: state["poll"] != 3
    elif fault == "raises_once":
        def flaky_liveness(_pane):
            if state["poll"] == 3:
                raise RuntimeError("transient listing error")
            return "alive"

        def flaky_is_alive(_pane):
            if state["poll"] == 3:
                raise RuntimeError("transient is_alive error")
            return True

        backend.pane_liveness = flaky_liveness
        backend.is_alive = flaky_is_alive
    elif fault == "stat_error_once":
        import askd.adapters.pi as adapter_module
        from pi_comm import PiSessionError

        real = adapter_module.load_candidate_sessions

        def flaky_stat(*args, **kwargs):
            if state["poll"] == 3:
                raise PiSessionError("unavailable", "Cannot stat Pi session file: transient")
            return real(*args, **kwargs)

        monkeypatch.setattr(adapter_module, "load_candidate_sessions", flaky_stat)
    elif fault == "read_error_same_metadata":
        import pi_comm

        real_load = pi_comm._load_session_path
        raised = {"done": False}

        def flaky_read(path, session_id):
            if backend.sent and not raised["done"]:
                raised["done"] = True
                raise pi_comm.PiSessionError("unavailable", "Cannot read Pi session file: transient")
            return real_load(path, session_id)

        monkeypatch.setattr(pi_comm, "_load_session_path", flaky_read)

    monkeypatch.setattr("askd.adapters.pi._read_pi_state", lambda *_a, **_k: BUSY if backend.sent else READY)
    monkeypatch.setattr("askd.adapters.pi._confirm_pi_ready", lambda *_a, **_k: BUSY if backend.sent else READY)
    monkeypatch.setattr("askd.adapters.pi._load_destination", lambda _r: (tmp_path / ".pi-session", binding, ""))
    monkeypatch.setattr("askd.adapters.pi._check_pane", lambda *_a: (backend, ""))
    _gap4_clock(monkeypatch, 0.5)
    adapter = PiAdapter()
    monkeypatch.setattr(adapter, "_finish", lambda _t, r, **_k: r)
    return adapter, backend, _task(tmp_path, rid, timeout_s=3600.0)


@pytest.mark.parametrize(
    "fault",
    ["control", "gone_once", "raises_once", "stat_error_once", "read_error_same_metadata"],
)
def test_gap4_one_bad_read_does_not_end_a_working_pi_request(monkeypatch, tmp_path: Path, fault: str):
    adapter, backend, task = _gap4_busy_setup(monkeypatch, tmp_path, fault=fault)
    result = adapter.handle_task(task)
    assert result.status == "completed", result.reply
    assert result.exit_code == 0
    assert len(backend.sent) == 1


def test_gap4_persistent_gone_still_ends_as_today(monkeypatch, tmp_path: Path):
    adapter, backend, task = _gap4_busy_setup(monkeypatch, tmp_path, interval="0")
    backend.pane_liveness = lambda _pane: "gone"
    result = adapter.handle_task(task)
    assert result.status == "incomplete"
    assert result.exit_code == 2
    assert result.reply == "Pi pane died during the request."


def test_gap4_unavailable_errors_over_ten_seconds_still_fail(monkeypatch, tmp_path: Path):
    adapter, backend, task = _gap4_busy_setup(monkeypatch, tmp_path, interval="0")
    import askd.adapters.pi as adapter_module
    from pi_comm import PiSessionError

    calls = {"n": 0}

    def always_unavailable(*_args, **_kwargs):
        if backend.sent:
            calls["n"] += 1
            raise PiSessionError("unavailable", "Cannot stat Pi session file: persistent")
        return (), None, "", ()

    monkeypatch.setattr(adapter_module, "_find_request_session", always_unavailable)
    result = adapter.handle_task(task)
    assert result.status == "failed"
    assert result.exit_code == 1
    assert result.reply.startswith("Pi session unavailable:")
    # It retried for the 10 s grace instead of failing on the first transient read.
    assert calls["n"] >= 2


def test_gap4_incompatible_error_still_fails_at_once(monkeypatch, tmp_path: Path):
    adapter, backend, task = _gap4_busy_setup(monkeypatch, tmp_path, interval="0")
    import askd.adapters.pi as adapter_module
    from pi_comm import PiSessionError
    calls = {"n": 0}

    def incompatible(*_args, **_kwargs):
        calls["n"] += 1
        raise PiSessionError("incompatible", "Invalid Pi session row")

    monkeypatch.setattr(adapter_module, "_find_request_session", incompatible)
    result = adapter.handle_task(task)
    assert result.status == "failed"
    assert result.exit_code == 1
    assert result.reply == "Pi session incompatible: Invalid Pi session row"
    # Pre-send resolution also reads the session once: after the send, fail on the first poll.
    assert calls["n"] <= 2


def test_gap4_cap_still_fires_while_reads_are_failing(monkeypatch, tmp_path: Path):
    rid = "20261220-000000-000-2"
    sid = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    binding = _binding(tmp_path, session_dir, sid)
    backend = FakeBackend()

    def send(pane, text):
        backend.sent.append((pane, text))
        _write_anchor_session(session_dir, tmp_path, sid, rid)

    backend.send_text = send
    monkeypatch.setattr("askd.adapters.pi.time.sleep", lambda _seconds: None)
    monkeypatch.setenv("CCB_CASKD_PANE_CHECK_INTERVAL", "0")
    monkeypatch.setattr("askd.adapters.pi._read_pi_state", lambda *_a, **_k: BUSY if backend.sent else READY)
    monkeypatch.setattr("askd.adapters.pi._confirm_pi_ready", lambda *_a, **_k: BUSY if backend.sent else READY)
    monkeypatch.setattr("askd.adapters.pi._load_destination", lambda _r: (tmp_path / ".pi-session", binding, ""))
    monkeypatch.setattr("askd.adapters.pi._check_pane", lambda *_a: (backend, ""))
    import askd.adapters.pi as adapter_module
    from pi_comm import PiSessionError

    real = adapter_module._find_request_session
    anchored = {"seen": False}

    def mostly_unavailable(*args, **kwargs):
        if anchored["seen"]:
            raise PiSessionError("unavailable", "Cannot stat Pi session file: transient")
        out = real(*args, **kwargs)
        if out[1] is not None:
            anchored["seen"] = True
        return out

    monkeypatch.setattr(adapter_module, "_find_request_session", mostly_unavailable)
    _gap4_clock(monkeypatch, 0.05)
    adapter = PiAdapter()
    monkeypatch.setattr(adapter, "_finish", lambda _t, r, **_k: r)
    req = ProviderRequest(
        client_id="test", work_dir=str(tmp_path), timeout_s=10.0, quiet=True,
        timeout_explicit=False, idle_timeout_s=1000.0, max_wait_s=6.0,
        message="do it", caller="claude",
    )
    task = QueuedTask(request=req, created_ms=0, req_id=rid, done_event=threading.Event())
    result = adapter.handle_task(task)
    assert result.status == "incomplete", (result.reply, result.exit_code)
    assert result.exit_code == 2
    assert "CCB stopped waiting; Pi was still working when last checked." in result.reply


def test_pi_cap_without_a_busy_last_read_has_no_still_working_sentence(monkeypatch, tmp_path: Path):
    rid = "20261220-000000-000-3"
    sid = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    binding = _binding(tmp_path, session_dir, sid)
    backend = FakeBackend()

    def send(pane, text):
        backend.sent.append((pane, text))
        _write_anchor_session(session_dir, tmp_path, sid, rid)

    backend.send_text = send
    monkeypatch.setattr("askd.adapters.pi.time.sleep", lambda _seconds: None)
    monkeypatch.setattr("askd.adapters.pi._read_pi_state", lambda *_a, **_k: READY)
    monkeypatch.setattr("askd.adapters.pi._confirm_pi_ready", lambda *_a, **_k: READY)
    monkeypatch.setattr("askd.adapters.pi._load_destination", lambda _r: (tmp_path / ".pi-session", binding, ""))
    monkeypatch.setattr("askd.adapters.pi._check_pane", lambda *_a: (backend, ""))
    _gap4_clock(monkeypatch, 0.05)
    adapter = PiAdapter()
    monkeypatch.setattr(adapter, "_finish", lambda _t, r, **_k: r)
    req = ProviderRequest(
        client_id="test", work_dir=str(tmp_path), timeout_s=10.0, quiet=True,
        timeout_explicit=False, idle_timeout_s=1000.0, max_wait_s=6.0,
        message="do it", caller="claude",
    )
    task = QueuedTask(request=req, created_ms=0, req_id=rid, done_event=threading.Event())
    result = adapter.handle_task(task)
    assert result.status == "incomplete", (result.reply, result.exit_code)
    assert result.reply == "Pi request reached its maximum wait without a terminal CCB_DONE."


# ---------------------------------------------------------------------------
# Fix round 1: F1 (unavailable polls keep busy activity / break retry idle)
# and F3 (open dialog past anchor deadline with unavailable reads sleeps).
# ---------------------------------------------------------------------------


def test_f1_busy_pi_with_unavailable_reads_across_idle_budget_then_good_completes(monkeypatch, tmp_path: Path):
    rid = "20261220-000000-010-1"
    sid = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    binding = _binding(tmp_path, session_dir, sid)
    backend = FakeBackend()

    def send(pane, text):
        backend.sent.append((pane, text))
        _write_anchor_session(session_dir, tmp_path, sid, rid)

    backend.send_text = send
    monkeypatch.setattr("askd.adapters.pi.time.sleep", lambda _seconds: None)
    monkeypatch.setenv("CCB_CASKD_PANE_CHECK_INTERVAL", "0")
    monkeypatch.setattr("askd.adapters.pi._read_pi_state", lambda *_a, **_k: BUSY if backend.sent else READY)
    monkeypatch.setattr("askd.adapters.pi._confirm_pi_ready", lambda *_a, **_k: BUSY if backend.sent else READY)
    monkeypatch.setattr("askd.adapters.pi._load_destination", lambda _r: (tmp_path / ".pi-session", binding, ""))
    monkeypatch.setattr("askd.adapters.pi._check_pane", lambda *_a: (backend, ""))
    import askd.adapters.pi as adapter_module
    from pi_comm import PiSessionError

    real = adapter_module._find_request_session
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        if backend.sent:
            calls["n"] += 1
            if 2 <= calls["n"] <= 8:
                raise PiSessionError("unavailable", "Cannot stat Pi session file: transient")
            if calls["n"] == 9:
                _write_completed_session(session_dir, tmp_path, sid, rid)
        return real(*args, **kwargs)

    monkeypatch.setattr(adapter_module, "_find_request_session", flaky)
    _gap4_clock(monkeypatch, 0.1)
    adapter = PiAdapter()
    monkeypatch.setattr(adapter, "_finish", lambda _t, r, **_k: r)
    req = ProviderRequest(
        client_id="test", work_dir=str(tmp_path), timeout_s=10.0, quiet=True,
        timeout_explicit=False, idle_timeout_s=0.5, max_wait_s=100000.0,
        message="do it", caller="claude",
    )
    task = QueuedTask(request=req, created_ms=0, req_id=rid, done_event=threading.Event())

    result = adapter.handle_task(task)

    assert result.status == "completed", result.reply
    assert result.exit_code == 0


def test_f1_retrying_request_with_unavailable_reads_between_idle_readings_does_not_end_at_30s(
    monkeypatch, tmp_path: Path
):
    sid = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    session_path = session_dir / f"2026-11-06T18-00-00.000Z_{sid}.jsonl"
    req_id = "retry-unavailable-gap"
    backend = FakeBackend()
    adapter = _adapt_with_session(
        monkeypatch, tmp_path, sid, session_path, backend,
        [_anchor_row(req_id), _error_session_row("err1", "user1"), _retry_edit_row("edit1", "err1", "err1")],
    )
    import askd.adapters.pi as adapter_module
    from pi_comm import PiSessionError

    real = adapter_module._find_request_session
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise PiSessionError("unavailable", "Cannot stat Pi session file: transient")
        return real(*args, **kwargs)

    monkeypatch.setattr(adapter_module, "_find_request_session", flaky)
    clock = _Clock(monkeypatch, [0.0, 0.0, 0.0, 10.0, 20.0, 45.0, 51.0])

    result = adapter.handle_task(_task(tmp_path, req_id))

    assert result.exit_code == 2
    assert result.reply == "Pi retry stopped before a reply"
    assert clock.now == 51.0


def _f3_setup(monkeypatch, tmp_path: Path, *, timeout_s: float):
    rid = "20261220-000000-020-1"
    sid = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    binding = _binding(tmp_path, session_dir, sid)
    backend = FakeBackend()

    def send(pane, text):
        backend.sent.append((pane, text))

    backend.send_text = send
    monkeypatch.setattr("askd.adapters.pi.time.sleep", lambda _seconds: None)
    monkeypatch.setenv("CCB_CASKD_PANE_CHECK_INTERVAL", "0")
    monkeypatch.setattr("askd.adapters.pi._read_pi_state", lambda *_a, **_k: PROMPT if backend.sent else READY)
    monkeypatch.setattr("askd.adapters.pi._confirm_pi_ready", lambda *_a, **_k: PROMPT if backend.sent else READY)
    monkeypatch.setattr("askd.adapters.pi._load_destination", lambda _r: (tmp_path / ".pi-session", binding, ""))
    monkeypatch.setattr("askd.adapters.pi._check_pane", lambda *_a: (backend, ""))

    class _PostSendClock:
        def __init__(self) -> None:
            self.last = 0.0
            self._started = False

        def __call__(self) -> float:
            if not backend.sent:
                return 0.0
            if not self._started:
                self._started = True
                self.last = 0.0
                return 0.0
            self.last += 1.0
            return self.last

    clock = _PostSendClock()
    monkeypatch.setattr("askd.adapters.pi.time.monotonic", clock)
    import askd.adapters.pi as adapter_module
    from pi_comm import PiSessionError

    real = adapter_module._find_request_session
    stats = {"lookups_after_deadline": 0, "sleeps_after_deadline": 0, "calls": 0}

    def flaky(*args, **kwargs):
        if backend.sent:
            stats["calls"] += 1
            if stats["calls"] >= 11:
                if clock.last >= 12.0:
                    stats["lookups_after_deadline"] += 1
                raise PiSessionError("unavailable", "Cannot stat Pi session file: persistent")
        return real(*args, **kwargs)

    monkeypatch.setattr(adapter_module, "_find_request_session", flaky)

    def fake_sleep(_seconds):
        if clock.last >= 12.0:
            stats["sleeps_after_deadline"] += 1

    monkeypatch.setattr(adapter_module.time, "sleep", fake_sleep)
    adapter = PiAdapter()
    monkeypatch.setattr(adapter, "_finish", lambda _t, r, **_k: r)
    task = _task(tmp_path, rid, timeout_s=timeout_s)
    return adapter, task, stats, clock


def test_f3_unavailable_open_dialog_past_anchor_deadline_sleeps_every_poll(monkeypatch, tmp_path: Path):
    adapter, task, stats, _clock = _f3_setup(monkeypatch, tmp_path, timeout_s=-1.0)

    result = adapter.handle_task(task)

    assert result.status == "failed"
    assert result.exit_code == 1
    assert result.reply.startswith("Pi session unavailable:")
    assert stats["lookups_after_deadline"] > 1
    assert stats["sleeps_after_deadline"] >= stats["lookups_after_deadline"] - 1
    assert stats["sleeps_after_deadline"] > 0


def test_f3_unavailable_open_dialog_with_finite_deadline_shorter_than_grace(monkeypatch, tmp_path: Path):
    adapter, task, stats, _clock = _f3_setup(monkeypatch, tmp_path, timeout_s=15.0)

    result = adapter.handle_task(task)

    assert result.status == "incomplete"
    assert result.exit_code == 2
    assert result.reply == "Pi request timed out before a terminal CCB_DONE was observed."
    assert stats["sleeps_after_deadline"] >= 1


def test_f3_landing_check_unavailable_makes_no_anchor_verdict_this_poll(monkeypatch, tmp_path: Path):
    rid = "20261220-000000-021-1"
    sid = "8a18f4e0-1b8f-4d3b-8588-c741a703bc75"
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    binding = _binding(tmp_path, session_dir, sid)
    backend = FakeBackend()

    def send(pane, text):
        backend.sent.append((pane, text))

    backend.send_text = send
    sleeps = {"n": 0}
    monkeypatch.setenv("CCB_CASKD_PANE_CHECK_INTERVAL", "0")
    monkeypatch.setattr("askd.adapters.pi._read_pi_state", lambda *_a, **_k: PROMPT if backend.sent else READY)
    monkeypatch.setattr("askd.adapters.pi._confirm_pi_ready", lambda *_a, **_k: PROMPT if backend.sent else READY)
    monkeypatch.setattr("askd.adapters.pi._load_destination", lambda _r: (tmp_path / ".pi-session", binding, ""))
    monkeypatch.setattr("askd.adapters.pi._check_pane", lambda *_a: (backend, ""))

    class _PostSendClock:
        def __init__(self) -> None:
            self.last = 0.0
            self._started = False

        def __call__(self) -> float:
            if not backend.sent:
                return 0.0
            if not self._started:
                self._started = True
                self.last = 0.0
                return 0.0
            self.last += 1.0
            return self.last

    clock = _PostSendClock()
    monkeypatch.setattr("askd.adapters.pi.time.monotonic", clock)
    import askd.adapters.pi as adapter_module
    from pi_comm import PiSessionError

    real_find = adapter_module._find_request_session
    landing_calls = {"n": 0}

    def landing_with_unavailable(*args, **kwargs):
        if backend.sent and clock.last >= 12.0:
            landing_calls["n"] += 1
            # The first read at the deadline is the main poll (good/missing); the
            # landing check is the second and hits a transient unavailable error.
            if landing_calls["n"] == 2:
                raise PiSessionError("unavailable", "Cannot stat Pi session file: transient")
        return real_find(*args, **kwargs)

    monkeypatch.setattr(adapter_module, "_find_request_session", landing_with_unavailable)

    def fake_sleep(_seconds):
        if clock.last >= 12.0:
            sleeps["n"] += 1

    monkeypatch.setattr(adapter_module.time, "sleep", fake_sleep)
    adapter = PiAdapter()
    monkeypatch.setattr(adapter, "_finish", lambda _t, r, **_k: r)

    result = adapter.handle_task(_task(tmp_path, rid, timeout_s=-1.0))

    assert result.status == "failed"
    assert result.reply == "Pi did not accept the request (Pi is showing a dialog)."
    assert sleeps["n"] >= 1


# ---------------------------------------------------------------------------
# Brief B B5: first proved Pi anchor appends one seen status line
# ---------------------------------------------------------------------------


def test_b5_pi_anchor_appends_one_seen_status_line(monkeypatch, tmp_path: Path):
    adapter, _backend, task = _gap4_busy_setup(monkeypatch, tmp_path, fault="control")
    import task_receipts

    root = tmp_path / "receipts"
    root.mkdir()
    status = tmp_path / "pi-b5.status"
    status.write_text("2026-12-20T20:37:37+0000 submitted task=x\n", encoding="utf-8")
    task_receipts.write_receipt(
        task_receipts.receipt_path("pi", task.req_id, root=root),
        {
            "task_id": task.req_id,
            "provider": "pi",
            "status_file": str(status),
            "log_file": str(tmp_path / "pi-b5.log"),
        },
    )
    monkeypatch.setattr(task_receipts, "task_dir", lambda: root)

    result = adapter.handle_task(task)

    assert result.status == "completed", result.reply
    seen = [line for line in status.read_text(encoding="utf-8").splitlines() if line.split() and line.split()[-1] == "seen"]
    assert len(seen) == 1
