# pyright: reportMissingImports=false
"""Brief B observation tests: Claude delivery wait (B2), exact peer observation (B3)."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pane_registry
import peer_routing
import pytest
from askd.adapters.base import PeerDestination, ProviderRequest, QueuedTask
from askd.adapters.claude import ClaudeAdapter
from ccb_protocol import REQ_ID_PREFIX
from project_id import compute_ccb_project_id


def _wrapped_notice(req_id: str) -> str:
    return f'<pasted_content id="obs1">\n{REQ_ID_PREFIX} {req_id}\n\nbody\n'


def _claude_row(req_id: str) -> dict:
    return {
        "type": "queue-operation",
        "operation": "enqueue",
        "content": _wrapped_notice(req_id),
    }


def _codex_row(req_id: str) -> dict:
    return {
        "type": "event_msg",
        "payload": {
            "type": "user_message",
            "message": f"{REQ_ID_PREFIX} {req_id}\n\nbody",
        },
    }


# ---------------------------------------------------------------------------
# B2: Claude delivery wait checks the current session file once with B1
# ---------------------------------------------------------------------------


def _claude_delivery(
    tmp_path: Path,
    monkeypatch,
    *,
    req_id: str,
    rows_after_send: list[dict],
    preexisting_rows: list[dict] | None = None,
    events: list[tuple[str, str]] | None = None,
):
    import askd.adapters.claude as claude_mod

    transcript = tmp_path / "claude-transcript.jsonl"
    transcript.write_text(
        "".join(json.dumps(row) + "\n" for row in (preexisting_rows or [])),
        encoding="utf-8",
    )
    sent: list[str] = []

    class _Session:
        work_dir = str(tmp_path)
        claude_session_path = str(transcript)
        data = {}

        def ensure_pane(self):
            return True, "pane-1"

    class _Backend:
        def send_text(self, pane_id: str, prompt: str) -> None:
            sent.append(prompt)
            with transcript.open("a", encoding="utf-8") as handle:
                for row in rows_after_send:
                    handle.write(json.dumps(row) + "\n")

        def is_alive(self, pane_id: str) -> bool:
            return True

    class _Reader:
        def __init__(self, work_dir: Path, use_sessions_index: bool = True):
            pass

        def set_preferred_session(self, path: Path) -> None:
            pass

        def capture_state(self) -> dict:
            return {"session_path": transcript, "offset": transcript.stat().st_size}

        def wait_for_events(self, state: dict, timeout: float):
            if events:
                pending = events.pop(0)
                return [pending], state
            return [], state

        def current_session_path(self):
            return transcript

    monkeypatch.setenv("CCB_LASKD_DELIVERY_ACK_TIMEOUT", "0.05")
    monkeypatch.setattr(claude_mod, "load_project_session", lambda work_dir, instance=None: _Session())
    monkeypatch.setattr(claude_mod, "get_backend_for_session", lambda data: _Backend())
    monkeypatch.setattr(claude_mod, "ClaudeLogReader", _Reader)
    monkeypatch.setattr(claude_mod, "notify_completion", lambda **kwargs: None)
    monkeypatch.setattr(claude_mod, "_write_log", lambda line: None)

    req = ProviderRequest(
        client_id="c1", work_dir=str(tmp_path), timeout_s=30.0, quiet=False,
        message="hello", caller="claude", delivery_only=True,
        suppress_completion_hook=True,
    )
    task = QueuedTask(
        request=req, created_ms=0, req_id=req_id, done_event=threading.Event()
    )
    result = ClaudeAdapter().handle_task(task)
    return result, sent


def test_b2_claude_delivery_wait_observes_queued_wrapped_row(tmp_path: Path, monkeypatch) -> None:
    result, sent = _claude_delivery(
        tmp_path, monkeypatch, req_id="req-b2-seen",
        rows_after_send=[_claude_row("req-b2-seen")],
    )
    assert result.exit_code == 0
    assert result.status == "completed"
    assert result.reply == "Peer message delivered."
    assert result.anchor_seen is True
    assert result.extra == {"confirmation": "observed"}
    assert len(sent) == 1


def test_b2_claude_delivery_wait_unconfirmed_wording_when_no_row(tmp_path: Path, monkeypatch) -> None:
    result, sent = _claude_delivery(
        tmp_path, monkeypatch, req_id="req-b2-miss", rows_after_send=[]
    )
    assert result.exit_code == 0
    assert result.status == "completed"
    assert result.reply == "Peer message typed but not confirmed; it may still arrive."
    assert result.anchor_seen is False
    assert result.extra == {"confirmation": "sent"}
    assert len(sent) == 1


def test_b2_claude_delivery_wait_ignores_preexisting_row(tmp_path: Path, monkeypatch) -> None:
    result, sent = _claude_delivery(
        tmp_path,
        monkeypatch,
        req_id="req-b2-old",
        preexisting_rows=[_claude_row("req-b2-old")],
        rows_after_send=[],
    )
    assert result.reply == "Peer message typed but not confirmed; it may still arrive."
    assert result.anchor_seen is False
    assert result.extra == {"confirmation": "sent"}
    assert len(sent) == 1


# ---------------------------------------------------------------------------
# B3: exact peer/remote sends observe only the destination-bound transcript
# ---------------------------------------------------------------------------


class _RecordingBackend:
    def __init__(self, on_send=None) -> None:
        self.sent: list[tuple[str, str]] = []
        self._on_send = on_send

    def send_text(self, pane_id: str, text: str) -> None:
        self.sent.append((pane_id, text))
        if self._on_send is not None:
            self._on_send(text)


def _peer_task(
    *,
    provider: str,
    project: Path,
    launch_id: str,
    pane_id: str = "%3",
) -> QueuedTask:
    destination = PeerDestination(
        pane_id=pane_id,
        terminal="tmux",
        work_dir=str(project),
        ccb_project_id=compute_ccb_project_id(project),
        pane_title_marker="CCB-peer-marker",
        launch_id=launch_id,
    )
    request = ProviderRequest(
        client_id="c1",
        work_dir=str(project / "sender-project"),
        timeout_s=30.0,
        quiet=True,
        message="peer body",
        caller="remote:bob",
        req_id="20261220-200000-000-100",
        delivery_only=True,
        suppress_completion_hook=True,
        peer_destination=destination,
    )
    return QueuedTask(
        request=request,
        created_ms=0,
        req_id="20261220-200000-000-100",
        done_event=threading.Event(),
    )


def _patch_peer(monkeypatch, backend):
    import delivery_policy
    import terminal

    monkeypatch.setattr(terminal, "get_backend_for_session", lambda _data: backend)
    monkeypatch.setattr(
        peer_routing,
        "revalidate_peer_destination",
        lambda _destination: peer_routing.DestinationResolution(),
    )
    monkeypatch.setattr(delivery_policy, "refusal_for_request", lambda *a, **k: "")


def _write_registry(
    monkeypatch,
    tmp_path: Path,
    *,
    provider: str,
    launch_id: str,
    project: Path,
    transcript: Path,
    session_file: Path | None,
    direct_path: bool = False,
    session_data: dict | None = None,
) -> Path:
    entry = {
        "pane_id": "%3",
        "terminal": "tmux",
        "pane_title_marker": "CCB-peer-marker",
    }
    if direct_path:
        entry[f"{provider}_session_path"] = str(transcript)
    elif session_file is not None:
        entry["session_file"] = str(session_file)
        binding = {
            "ccb_session_id": launch_id,
            "pane_id": "%3",
            "terminal": "tmux",
            "work_dir": str(project),
            "claude_session_path": str(transcript) if provider == "claude" else "",
            "codex_session_path": str(transcript) if provider == "codex" else "",
            "active": True,
        }
        if session_data:
            binding.update(session_data)
        session_file.write_text(json.dumps(binding), encoding="utf-8")
    record = {
        "ccb_session_id": launch_id,
        "ccb_project_id": compute_ccb_project_id(project),
        "work_dir": str(project),
        "terminal": "tmux",
        "updated_at": int(time.time()),
        "providers": {provider: entry},
    }
    path = pane_registry.registry_path_for_session(launch_id)
    pane_registry.upsert_registry(record)
    monkeypatch.setattr(pane_registry, "load_registry_by_session_id", lambda sid: record if sid == launch_id else None)
    return path


@pytest.mark.parametrize("provider", ["claude", "codex"])
@pytest.mark.parametrize("include_launch", [True, False], ids=["launch", "no-launch"])
def test_b3_peer_send_observes_bound_destination_transcript(
    tmp_path: Path, monkeypatch, provider: str, include_launch: bool
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    transcript = tmp_path / "bound.jsonl"
    transcript.write_text("", encoding="utf-8")
    launch_id = f"b3-{provider}-{include_launch}-{tmp_path.name}"
    session_file = project / f".{provider}-session"
    registry_path = _write_registry(
        monkeypatch, tmp_path, provider=provider, launch_id=launch_id,
        project=project, transcript=transcript, session_file=session_file,
    )
    row = _claude_row("20261220-200000-000-100") if provider == "claude" else _codex_row("20261220-200000-000-100")

    def on_send(_text: str) -> None:
        with transcript.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row) + "\n")

    backend = _RecordingBackend(on_send=on_send)
    _patch_peer(monkeypatch, backend)
    try:
        task = _peer_task(
            provider=provider,
            project=project,
            launch_id=launch_id if include_launch else "",
        )
        result = peer_routing.send_peer_message(task, provider, "peer:key")
    finally:
        registry_path.unlink(missing_ok=True)

    assert result.exit_code == 0
    assert result.status == "completed"
    assert result.reply == "Peer message delivered."
    assert result.extra == {"confirmation": "observed", "log_offset": 0}
    assert result.log_path == str(transcript)
    assert len(backend.sent) == 1


def test_b3_sibling_transcript_match_does_not_count(tmp_path: Path, monkeypatch) -> None:
    project = tmp_path / "project"
    project.mkdir()
    bound = tmp_path / "bound.jsonl"
    bound.write_text("", encoding="utf-8")
    sibling = tmp_path / "sibling-newest.jsonl"
    sibling.write_text(json.dumps(_claude_row("20261220-200000-000-100")) + "\n", encoding="utf-8")
    # make the sibling newest in the work dir
    future = time.time() + 10
    import os
    os.utime(sibling, (future, future))
    launch_id = f"b3-sibling-{tmp_path.name}"
    registry_path = _write_registry(
        monkeypatch, tmp_path, provider="claude", launch_id=launch_id,
        project=project, transcript=bound, session_file=project / ".claude-session",
    )
    backend = _RecordingBackend()
    _patch_peer(monkeypatch, backend)
    monkeypatch.setattr(peer_routing, "PEER_OBSERVE_TIMEOUT_S", 0.05)
    try:
        task = _peer_task(provider="claude", project=project, launch_id=launch_id)
        result = peer_routing.send_peer_message(task, "claude", "peer:key")
    finally:
        registry_path.unlink(missing_ok=True)

    assert result.exit_code == 0
    assert result.status == "completed"
    assert result.reply == "Peer message typed but not confirmed; it may still arrive."
    assert result.extra == {"confirmation": "sent", "log_offset": 0}
    assert len(backend.sent) == 1


def test_b3_unresolvable_binding_never_scans_work_dir(tmp_path: Path, monkeypatch) -> None:
    project = tmp_path / "project"
    project.mkdir()
    newest = project / "claude-newest.jsonl"
    newest.write_text(json.dumps(_claude_row("20261220-200000-000-100")) + "\n", encoding="utf-8")
    launch_id = f"b3-nobinding-{tmp_path.name}"
    # Registry entry has no session path/session file at all.
    record = {
        "ccb_session_id": launch_id,
        "ccb_project_id": compute_ccb_project_id(project),
        "work_dir": str(project),
        "terminal": "tmux",
        "updated_at": int(time.time()),
        "providers": {
            "claude": {
                "pane_id": "%3",
                "terminal": "tmux",
                "pane_title_marker": "CCB-peer-marker",
            }
        },
    }
    pane_registry.upsert_registry(record)
    monkeypatch.setattr(pane_registry, "load_registry_by_session_id", lambda sid: record if sid == launch_id else None)
    backend = _RecordingBackend()
    _patch_peer(monkeypatch, backend)
    monkeypatch.setattr(peer_routing, "PEER_OBSERVE_TIMEOUT_S", 0.05)
    try:
        task = _peer_task(provider="claude", project=project, launch_id=launch_id)
        result = peer_routing.send_peer_message(task, "claude", "peer:key")
    finally:
        pane_registry.registry_path_for_session(launch_id).unlink(missing_ok=True)

    assert result.extra == {"confirmation": "sent"}
    assert result.reply == "Peer message typed but not confirmed; it may still arrive."


# ---------------------------------------------------------------------------
# B4: completion hook records whether the notice arrived
# ---------------------------------------------------------------------------


def _load_hook_module(name: str):
    import importlib.util
    from importlib.machinery import SourceFileLoader

    path = Path(__file__).resolve().parents[1] / "bin" / "ccb-completion-hook"
    loader = SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _run_b4_hook(monkeypatch, hook, *, env: dict[str, str], caller: str, provider: str, req_id: str) -> None:
    for key in (
        "CCB_CALLER_PANE_ID",
        "CCB_CALLER_TERMINAL",
        "CCB_ROUTE_LAUNCH_ID",
        "CCB_CALLER_LIVE_ID",
        "CCB_CALLER_SESSION_ID",
        "CCB_CALLER_LAUNCH_ID",
        "CCB_WORK_DIR",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(hook.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(
        hook.sys,
        "argv",
        [
            "ccb-completion-hook",
            "--provider", provider,
            "--caller", caller,
            "--req-id", req_id,
            "--reply", "done",
        ],
    )


def _b4_setup(
    monkeypatch,
    hook,
    tmp_path: Path,
    *,
    req_id: str,
    with_binding: bool = True,
    session_data: dict | None = None,
):
    import task_receipts

    launch = f"b4-launch-{tmp_path.name}-{req_id}"
    transcript = tmp_path / "caller-transcript.jsonl"
    transcript.write_text("", encoding="utf-8")
    session_file = tmp_path / ".claude-session"
    binding_data = {
        "ccb_session_id": launch,
        "work_dir": str(tmp_path),
        "claude_session_path": str(transcript),
        "active": True,
        "pane_id": "%0",
        "terminal": "tmux",
    }
    if session_data:
        binding_data.update(session_data)
    session_file.write_text(json.dumps(binding_data), encoding="utf-8")
    entry = {
        "pane_id": "%0",
        "terminal": "tmux",
        "pane_title_marker": "CCB-Claude-b4",
    }
    if with_binding:
        entry["session_file"] = str(session_file)
        entry["claude_session_path"] = str(transcript)
    record = {
        "ccb_session_id": launch,
        "ccb_project_id": compute_ccb_project_id(tmp_path),
        "work_dir": str(tmp_path),
        "terminal": "tmux",
        "updated_at": int(time.time()),
        "providers": {"claude": entry},
    }
    assert pane_registry.upsert_registry(record)
    tasks_root = tmp_path / f"tasks-{req_id}"
    tasks_root.mkdir(parents=True, exist_ok=True)
    status_file = tmp_path / f"task-{req_id}.status"
    status_file.write_text("submitted\n", encoding="utf-8")
    log_file = tmp_path / f"task-{req_id}.log"
    log_file.write_text("", encoding="utf-8")
    receipt = {
        "task_id": req_id,
        "provider": "mswea",
        "caller": "claude",
        "status_file": str(status_file),
        "log_file": str(log_file),
        "work_dir": str(tmp_path),
        "keep_field": "preserved",
    }
    task_receipts.write_receipt(
        task_receipts.receipt_path("mswea", req_id, root=tasks_root), receipt
    )
    monkeypatch.setattr(task_receipts, "task_dir", lambda: tasks_root)
    registry_path = pane_registry.registry_path_for_session(launch)
    _run_b4_hook(
        monkeypatch,
        hook,
        env={
            "CCB_CALLER_PANE_ID": "%0",
            "CCB_CALLER_TERMINAL": "tmux",
            "CCB_CALLER_SESSION_ID": launch,
            "CCB_WORK_DIR": str(tmp_path),
            "CCB_COMPLETION_STATUS": "completed",
            "CCB_DONE_SEEN": "1",
        },
        caller="claude",
        provider="mswea",
        req_id=req_id,
    )
    return {
        "transcript": transcript,
        "tasks_root": tasks_root,
        "registry_path": registry_path,
        "session_file": session_file,
    }


def _read_b4_receipt(tasks_root: Path, req_id: str) -> dict:
    import task_receipts

    return json.loads(
        task_receipts.receipt_path("mswea", req_id, root=tasks_root).read_text(encoding="utf-8")
    )


def _notice_row(req_id: str, *, marker: str = "[CCB_TASK_COMPLETED]") -> dict:
    return {
        "type": "queue-operation",
        "operation": "enqueue",
        "content": (
            '<pasted_content id="b4">\n'
            f"CCB_REQ_ID: {req_id}\n\n{marker}\nProvider: mini-SWE-agent\nStatus: Completed\n"
        ),
    }


def test_b4_notice_seen_and_unconfirmed_recorded_on_receipt(
    monkeypatch, tmp_path: Path
) -> None:
    req_id = "20261220-202348-900-1"
    hook = _load_hook_module("ccb_hook_b4_seen")
    info = _b4_setup(monkeypatch, hook, tmp_path, req_id=req_id)
    sent: list[tuple[str, str]] = []

    def fake_send(pane: str, message: str):
        sent.append((pane, message))
        with info["transcript"].open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(_notice_row(req_id)) + "\n")
        return True

    monkeypatch.setattr(hook, "send_via_tmux", fake_send)
    try:
        assert hook.main() == 0
    finally:
        info["registry_path"].unlink(missing_ok=True)
    assert len(sent) == 1
    receipt = _read_b4_receipt(info["tasks_root"], req_id)
    assert receipt["completion_notice"] == "seen"
    assert receipt["completion_notice_at"]
    assert receipt["keep_field"] == "preserved"

    req_miss = "20261220-202348-900-2"
    hook2 = _load_hook_module("ccb_hook_b4_unconfirmed")
    info2 = _b4_setup(monkeypatch, hook2, tmp_path, req_id=req_miss)
    monkeypatch.setattr(hook2, "CLAUDE_NOTICE_WAIT_S", 0.05)
    monkeypatch.setattr(hook2, "send_via_tmux", lambda pane, msg: True)
    try:
        assert hook2.main() == 0
    finally:
        info2["registry_path"].unlink(missing_ok=True)
    receipt2 = _read_b4_receipt(info2["tasks_root"], req_miss)
    assert receipt2["completion_notice"] == "unconfirmed"
    assert receipt2["completion_notice_at"]


def test_b4_notice_older_than_paste_does_not_count(monkeypatch, tmp_path: Path) -> None:
    req_id = "20261220-202348-901-1"
    hook = _load_hook_module("ccb_hook_b4_old")
    info = _b4_setup(monkeypatch, hook, tmp_path, req_id=req_id)
    with info["transcript"].open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(_notice_row(req_id)) + "\n")
    monkeypatch.setattr(hook, "CLAUDE_NOTICE_WAIT_S", 0.05)
    monkeypatch.setattr(hook, "send_via_tmux", lambda pane, msg: True)
    try:
        assert hook.main() == 0
    finally:
        info["registry_path"].unlink(missing_ok=True)

    receipt = _read_b4_receipt(info["tasks_root"], req_id)
    assert receipt["completion_notice"] == "unconfirmed"


def test_b4_notice_in_sibling_transcript_does_not_count(monkeypatch, tmp_path: Path) -> None:
    req_id = "20261220-202348-902-1"
    hook = _load_hook_module("ccb_hook_b4_sibling")
    info = _b4_setup(monkeypatch, hook, tmp_path, req_id=req_id)
    sibling = tmp_path / "sibling-caller.jsonl"
    sibling.write_text("", encoding="utf-8")

    def fake_send(pane: str, message: str):
        with sibling.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(_notice_row(req_id)) + "\n")
        return True

    monkeypatch.setattr(hook, "CLAUDE_NOTICE_WAIT_S", 0.05)
    monkeypatch.setattr(hook, "send_via_tmux", fake_send)
    try:
        assert hook.main() == 0
    finally:
        info["registry_path"].unlink(missing_ok=True)

    receipt = _read_b4_receipt(info["tasks_root"], req_id)
    assert receipt["completion_notice"] == "unconfirmed"


def test_b4_no_field_when_caller_transcript_cannot_be_resolved(
    monkeypatch, tmp_path: Path
) -> None:
    req_id = "20261220-202348-903-1"
    hook = _load_hook_module("ccb_hook_b4_no_transcript")
    info = _b4_setup(monkeypatch, hook, tmp_path, req_id=req_id, with_binding=False)
    monkeypatch.setattr(hook, "send_via_tmux", lambda pane, msg: True)
    try:
        assert hook.main() == 0
    finally:
        info["registry_path"].unlink(missing_ok=True)

    receipt = _read_b4_receipt(info["tasks_root"], req_id)
    assert "completion_notice" not in receipt
    assert "completion_notice_at" not in receipt


def test_b5_claude_anchor_appends_one_seen_status_line(monkeypatch, tmp_path: Path) -> None:
    from types import SimpleNamespace

    import task_receipts

    req_id = "req-b5-claude"
    root = tmp_path / "receipts"
    root.mkdir()
    status = tmp_path / "claude-b5.status"
    status.write_text("submitted\n", encoding="utf-8")
    task_receipts.write_receipt(
        task_receipts.receipt_path("claude", req_id, root=root),
        {
            "task_id": req_id,
            "provider": "claude",
            "status_file": str(status),
            "log_file": str(tmp_path / "claude-b5.log"),
        },
    )
    monkeypatch.setattr(task_receipts, "task_dir", lambda: root)

    class _Reader:
        def __init__(self) -> None:
            self.calls = 0

        def wait_for_events(self, state: dict, timeout: float):
            self.calls += 1
            if self.calls == 1:
                return [("user", f"{REQ_ID_PREFIX} {req_id}\n\nhello")], state
            return [("assistant", f"answer\nCCB_DONE: {req_id}")], state

    class _Backend:
        def is_alive(self, pane_id: str) -> bool:
            return True

    req = ProviderRequest(
        client_id="c1",
        work_dir=str(tmp_path),
        timeout_s=5.0,
        quiet=True,
        message="hello",
        caller="claude",
        req_id=req_id,
    )
    task = QueuedTask(
        request=req, created_ms=0, req_id=req_id, done_event=threading.Event()
    )
    result = ClaudeAdapter()._wait_for_response(
        task,
        SimpleNamespace(work_dir=str(tmp_path)),
        "claude:test",
        0,
        _Reader(),
        {},
        _Backend(),
        "pane-1",
        deadline=time.time() + 5.0,
    )
    assert result.done_seen is True
    seen = [
        line
        for line in status.read_text(encoding="utf-8").splitlines()
        if line.split() and line.split()[-1] == "seen"
    ]
    assert len(seen) == 1


def test_b3_observation_exception_still_records_remote_delivered(
    tmp_path: Path, monkeypatch
) -> None:
    import remote_delivery
    from remote_journal import STATE_ACCEPTED, STATE_DELIVERED, RemoteJournal

    request_id = "20261220-200000-000-101-habc1"
    journal = RemoteJournal(tmp_path / "remote")
    journal.create(
        {
            "request_id": request_id,
            "digest": "a" * 64,
            "principal": "bob",
            "issuer_token": "tok",
            "dest_project": "example-project",
            "dest_provider": "claude",
            "dest_session": "",
            "work_dir": str(tmp_path),
            "pane_id": "%3",
            "terminal": "tmux",
            "pane_title_marker": "CCB-peer-marker",
            "ccb_project_id": compute_ccb_project_id(tmp_path),
            "intent": "notify",
            "text": "hello",
            "reply_expected": False,
            "owner_daemon": "owner-test",
            "state": STATE_ACCEPTED,
        }
    )
    project = tmp_path / "remote-project"
    project.mkdir()
    task = _peer_task(provider="claude", project=project, launch_id="remote-launch")
    task.req_id = request_id
    task.request.req_id = request_id
    task.remote_record_id = request_id
    task.remote_owner = "owner-test"
    backend = _RecordingBackend()
    _patch_peer(monkeypatch, backend)
    monkeypatch.setattr(remote_delivery, "RemoteJournal", lambda *_a, **_k: journal)
    monkeypatch.setattr(
        peer_routing,
        "_observe_peer_delivery",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("observation boom")),
    )

    result = remote_delivery.deliver_remote_task(task, "claude", "peer:key")

    assert result.status == "completed", result.reply
    assert result.reply == "Peer message typed but not confirmed; it may still arrive."
    assert result.extra == {"confirmation": "sent"}
    assert len(backend.sent) == 1
    assert journal.read(request_id)["state"] == STATE_DELIVERED


def test_b3_a_row_already_in_the_transcript_before_the_send_does_not_count(tmp_path: Path, monkeypatch) -> None:
    project = tmp_path / "project"
    project.mkdir()
    transcript = tmp_path / "bound.jsonl"
    transcript.write_text(json.dumps(_claude_row("20261220-200000-000-100")) + "\n", encoding="utf-8")
    launch_id = f"b3-preexisting-{tmp_path.name}"
    registry_path = _write_registry(
        monkeypatch, tmp_path, provider="claude", launch_id=launch_id,
        project=project, transcript=transcript, session_file=project / ".claude-session",
    )
    backend = _RecordingBackend()
    _patch_peer(monkeypatch, backend)
    monkeypatch.setattr(peer_routing, "PEER_OBSERVE_TIMEOUT_S", 0.05)
    try:
        task = _peer_task(provider="claude", project=project, launch_id=launch_id)
        result = peer_routing.send_peer_message(task, "claude", "peer:key")
    finally:
        registry_path.unlink(missing_ok=True)

    assert len(backend.sent) == 1
    assert result.extra["confirmation"] == "sent"
    assert result.extra["log_offset"] == transcript.stat().st_size


# ---------------------------------------------------------------------------
# Fix round 1: R1 remote skip, R2 identity, R3 strict evidence, R4 baseline
# ---------------------------------------------------------------------------


def _install_status_receipt(monkeypatch, tmp_path: Path, req_id: str, provider: str) -> Path:
    import task_receipts

    root = tmp_path / "receipts"
    root.mkdir(exist_ok=True)
    status = tmp_path / f"{req_id}.status"
    status.write_text("submitted\n", encoding="utf-8")
    task_receipts.write_receipt(
        task_receipts.receipt_path(provider, req_id, root=root),
        {
            "task_id": req_id,
            "provider": provider,
            "status_file": str(status),
            "log_file": str(tmp_path / f"{req_id}.log"),
        },
    )
    monkeypatch.setattr(task_receipts, "task_dir", lambda: root)
    return status


def _seen_lines(status: Path) -> list[str]:
    return [
        line
        for line in status.read_text(encoding="utf-8").splitlines()
        if line.split() and line.split()[-1] == "seen"
    ]


def test_r1_remote_task_skips_observation_and_returns_sent_immediately(
    tmp_path: Path, monkeypatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    backend = _RecordingBackend()
    _patch_peer(monkeypatch, backend)
    called: list[str] = []

    def fail_start(*_args, **_kwargs):
        called.append("start")
        raise AssertionError("remote task must not resolve/read a transcript")

    monkeypatch.setattr(peer_routing, "_observation_start", fail_start)
    monkeypatch.setattr(
        peer_routing,
        "_observe_peer_delivery",
        lambda *_a, **_k: called.append("observe") or (_ for _ in ()).throw(
            AssertionError("remote task must not observe")
        ),
    )
    task = _peer_task(provider="claude", project=project, launch_id="remote-launch")
    task.remote_record_id = "remote-record"
    begin = time.monotonic()
    result = peer_routing.send_peer_message(task, "claude", "peer:key")
    elapsed = time.monotonic() - begin

    assert result.exit_code == 0
    assert result.status == "completed"
    assert result.extra == {"confirmation": "sent"}
    assert result.log_path is None
    assert called == []
    assert elapsed < 0.5
    assert len(backend.sent) == 1


def _direct_record(
    launch_id: str,
    project: Path,
    provider: str,
    transcript: Path,
    *,
    pane_id: str = "%3",
    terminal: str = "tmux",
    live_sessions=None,
    entry_extra: dict | None = None,
):
    entry = {
        "pane_id": pane_id,
        "terminal": terminal,
        "pane_title_marker": "CCB-peer-marker",
        f"{provider}_session_path": str(transcript),
    }
    if entry_extra:
        entry.update(entry_extra)
    record = {
        "ccb_session_id": launch_id,
        "ccb_project_id": compute_ccb_project_id(project),
        "work_dir": str(project),
        "terminal": terminal,
        "updated_at": int(time.time()),
        "providers": {provider: entry},
    }
    if live_sessions is not None:
        record["live_sessions"] = live_sessions
    return record


def _write_record_file(record: dict) -> Path:
    path = pane_registry.registry_path_for_session(record["ccb_session_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def _peer_identity_sent(tmp_path: Path, monkeypatch, *, record: dict, launch_id: str):
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    transcript = tmp_path / "bound.jsonl"
    transcript.write_text("", encoding="utf-8")
    # overwrite paths in record to transcript
    entry = record["providers"]["claude"]
    entry["claude_session_path"] = str(transcript)
    backend = _RecordingBackend(
        on_send=lambda _text: transcript.write_text(
            json.dumps(_claude_row("20261220-200000-000-100")) + "\n",
            encoding="utf-8",
        )
    )
    _patch_peer(monkeypatch, backend)
    monkeypatch.setattr(pane_registry, "load_registry_by_session_id", lambda sid: record if sid == launch_id else None)
    path = _write_record_file(record)
    try:
        task = _peer_task(provider="claude", project=project, launch_id=launch_id)
        return peer_routing.send_peer_message(task, "claude", "peer:key")
    finally:
        path.unlink(missing_ok=True)


@pytest.mark.parametrize("inventory", ["invalid", "empty"], ids=["invalid", "empty"])
def test_r2_invalid_or_empty_inventory_is_not_evidence(
    tmp_path: Path, monkeypatch, inventory: str
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    launch_id = f"r2-{inventory}-{tmp_path.name}"
    transcript = tmp_path / "bound.jsonl"
    transcript.write_text("", encoding="utf-8")
    record = _direct_record(
        launch_id,
        project,
        "claude",
        transcript,
        live_sessions="not-a-list" if inventory == "invalid" else [],
    )
    result = _peer_identity_sent(tmp_path, monkeypatch, record=record, launch_id=launch_id)
    assert result.extra == {"confirmation": "sent"}
    assert result.reply == "Peer message typed but not confirmed; it may still arrive."
    assert result.log_path is None


def test_r2_two_matching_launches_are_unresolved_never_newest(tmp_path: Path, monkeypatch) -> None:
    project = tmp_path / "project"
    project.mkdir()
    launch_a = f"r2-a-{tmp_path.name}"
    launch_b = f"r2-b-{tmp_path.name}"
    transcript_a = tmp_path / "a.jsonl"
    transcript_b = tmp_path / "b.jsonl"
    transcript_a.write_text("", encoding="utf-8")
    transcript_b.write_text("", encoding="utf-8")
    rec_a = _direct_record(launch_a, project, "claude", transcript_a)
    rec_b = _direct_record(launch_b, project, "claude", transcript_b)
    rec_b["updated_at"] = rec_a["updated_at"] + 5
    path_a = _write_record_file(rec_a)
    path_b = _write_record_file(rec_b)
    backend = _RecordingBackend(
        on_send=lambda _text: (
            transcript_a.write_text(json.dumps(_claude_row("20261220-200000-000-100")) + "\n", encoding="utf-8"),
            transcript_b.write_text(json.dumps(_claude_row("20261220-200000-000-100")) + "\n", encoding="utf-8"),
        )
    )
    _patch_peer(monkeypatch, backend)
    try:
        task = _peer_task(provider="claude", project=project, launch_id="")
        result = peer_routing.send_peer_message(task, "claude", "peer:key")
    finally:
        path_a.unlink(missing_ok=True)
        path_b.unlink(missing_ok=True)
    assert result.extra == {"confirmation": "sent"}
    assert result.reply == "Peer message typed but not confirmed; it may still arrive."
    assert result.log_path is None


@pytest.mark.parametrize(
    "contradiction",
    [{"pane_id": "%99"}, {"ccb_session_id": "other-launch"}],
    ids=["pane", "launch"],
)
def test_r2_sibling_session_file_contradiction_is_unresolved(
    tmp_path: Path, monkeypatch, contradiction: dict
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    transcript = tmp_path / "bound.jsonl"
    transcript.write_text("", encoding="utf-8")
    launch_id = f"r2-contra-{tmp_path.name}"
    record = _direct_record(launch_id, project, "claude", transcript)
    session_file = project / ".claude-session"
    # Keep a valid direct path too: a contradiction must not fall back to it.
    record["providers"]["claude"]["session_file"] = str(session_file)
    session_file.write_text(
        json.dumps(
            {
                "ccb_session_id": launch_id,
                "pane_id": "%3",
                "terminal": "tmux",
                "work_dir": str(project),
                "claude_session_path": str(transcript),
                "active": True,
                **contradiction,
            }
        ),
        encoding="utf-8",
    )
    backend = _RecordingBackend(
        on_send=lambda _text: transcript.write_text(
            json.dumps(_claude_row("20261220-200000-000-100")) + "\n", encoding="utf-8"
        )
    )
    _patch_peer(monkeypatch, backend)
    monkeypatch.setattr(pane_registry, "load_registry_by_session_id", lambda sid: record if sid == launch_id else None)
    path = _write_record_file(record)
    try:
        task = _peer_task(provider="claude", project=project, launch_id=launch_id)
        result = peer_routing.send_peer_message(task, "claude", "peer:key")
    finally:
        path.unlink(missing_ok=True)
    assert result.extra == {"confirmation": "sent"}
    assert result.log_path is None


@pytest.mark.parametrize(
    ("bad_text_factory"),
    [
        lambda req_id: f"CCB_REQ_ID: {req_id}-longer\n\nbody\n",
        lambda req_id: f'"CCB_REQ_ID: {req_id}"\n\nbody\n',
    ],
    ids=["prefix", "quoted"],
)
def test_r3_prefix_and_quoted_rows_never_observed_or_seen_claude(
    tmp_path: Path, monkeypatch, bad_text_factory
) -> None:
    req_id = "req-r3-claude"
    status = _install_status_receipt(monkeypatch, tmp_path, req_id, "claude")
    text = bad_text_factory(req_id)
    result, sent = _claude_delivery(
        tmp_path, monkeypatch, req_id=req_id, rows_after_send=[], events=[("user", text)]
    )
    assert result.reply == "Peer message typed but not confirmed; it may still arrive."
    assert result.anchor_seen is False
    assert result.extra == {"confirmation": "sent"}
    assert len(sent) == 1
    assert _seen_lines(status) == []


@pytest.mark.parametrize(
    "bad_text_factory",
    [
        lambda req_id: f"CCB_REQ_ID: {req_id}-longer\n\nbody\n",
        lambda req_id: f'"CCB_REQ_ID: {req_id}"\n\nbody\n',
    ],
    ids=["prefix", "quoted"],
)
def test_r3_prefix_and_quoted_rows_never_observed_or_seen_codex(
    tmp_path: Path, monkeypatch, bad_text_factory
) -> None:
    from askd.adapters.codex import CodexAdapter

    req_id = "req-r3-codex"
    status = _install_status_receipt(monkeypatch, tmp_path, req_id, "codex")
    text = bad_text_factory(req_id)

    class _Reader:
        def __init__(self, *_a, **_k):
            self._done = False

        def wait_for_event(self, state, timeout):
            if not self._done:
                self._done = True
                return ("user", text, ""), state
            return None, state

    monkeypatch.setenv("CCB_CASKD_DELIVERY_ACK_TIMEOUT", "0.05")
    req = ProviderRequest(
        client_id="c1", work_dir=str(tmp_path), timeout_s=5.0, quiet=True,
        message="hello", caller="claude", delivery_only=True,
        suppress_completion_hook=True,
    )
    task = QueuedTask(request=req, created_ms=0, req_id=req_id, done_event=threading.Event())
    result = CodexAdapter()._wait_for_delivery(
        task, "codex:test", 0, _Reader(), {"log_path": None}, deadline=None
    )
    assert result.reply == "Peer message typed but not confirmed; it may still arrive."
    assert result.anchor_seen is False
    assert result.extra == {"confirmation": "sent"}
    assert _seen_lines(status) == []


@pytest.mark.parametrize(
    "bad_text_factory",
    [
        lambda req_id: f"CCB_REQ_ID: {req_id}-longer\n\nbody\n",
        lambda req_id: f'"CCB_REQ_ID: {req_id}"\n\nbody\n',
    ],
    ids=["prefix", "quoted"],
)
def test_r3_reply_anchoring_keeps_substring_but_seen_stays_strict_claude(
    tmp_path: Path, monkeypatch, bad_text_factory
) -> None:
    from types import SimpleNamespace

    req_id = "req-r3-claude-resp"
    status = _install_status_receipt(monkeypatch, tmp_path, req_id, "claude")
    text = bad_text_factory(req_id)

    class _Reader:
        def __init__(self) -> None:
            self.calls = 0

        def wait_for_events(self, state: dict, timeout: float):
            self.calls += 1
            if self.calls == 1:
                return [("user", text)], state
            return [("assistant", f"answer\nCCB_DONE: {req_id}")], state

    class _Backend:
        def is_alive(self, pane_id: str) -> bool:
            return True

    req = ProviderRequest(
        client_id="c1", work_dir=str(tmp_path), timeout_s=5.0, quiet=True,
        message="hello", caller="claude", req_id=req_id,
    )
    task = QueuedTask(request=req, created_ms=0, req_id=req_id, done_event=threading.Event())
    result = ClaudeAdapter()._wait_for_response(
        task, SimpleNamespace(work_dir=str(tmp_path)), "claude:test", 0,
        _Reader(), {}, _Backend(), "pane-1", deadline=time.time() + 5.0,
    )
    assert result.done_seen is True
    assert _seen_lines(status) == []


@pytest.mark.parametrize(
    "bad_text_factory",
    [
        lambda req_id: f"CCB_REQ_ID: {req_id}-longer\n\nbody\n",
        lambda req_id: f'"CCB_REQ_ID: {req_id}"\n\nbody\n',
    ],
    ids=["prefix", "quoted"],
)
def test_r3_reply_anchoring_keeps_substring_but_seen_stays_strict_codex(
    tmp_path: Path, monkeypatch, bad_text_factory
) -> None:
    from askd.adapters.codex import CodexAdapter

    req_id = "req-r3-codex-resp"
    status = _install_status_receipt(monkeypatch, tmp_path, req_id, "codex")
    text = bad_text_factory(req_id)

    class _Reader:
        def __init__(self, *_a, **_k):
            self._events = [
                ("user", text, ""),
                ("assistant", f"answer\nCCB_DONE: {req_id}", "final_answer"),
            ]

        def capture_state(self):
            return {"log_path": None}

        def current_log_path(self):
            return None

        def wait_for_event(self, state, timeout):
            if self._events:
                return self._events.pop(0), state
            return None, state

    monkeypatch.setenv("CCB_CASKD_IDLE_TIMEOUT", "0.05")
    req = ProviderRequest(
        client_id="c1", work_dir=str(tmp_path), timeout_s=5.0, quiet=True,
        message="hello", caller="claude", req_id=req_id,
    )
    task = QueuedTask(request=req, created_ms=0, req_id=req_id, done_event=threading.Event())
    # Drive only the wait loop via _drive_handle_task-like setup is heavy; use adapter directly.
    import askd.adapters.codex as codex_mod

    class _Session:
        work_dir = str(tmp_path)
        data = {}
        codex_session_path = None
        codex_session_id = None

        def ensure_pane(self):
            return True, "pane-1"

        def update_codex_log_binding(self, **kwargs):
            pass

    class _Backend:
        def send_text(self, pane_id, text):
            pass

        def is_alive(self, pane_id):
            return True

    monkeypatch.setattr(codex_mod, "load_project_session", lambda wd: _Session())
    monkeypatch.setattr(codex_mod, "get_backend_for_session", lambda data: _Backend())
    monkeypatch.setattr(codex_mod, "CodexLogReader", lambda **kw: _Reader())
    monkeypatch.setattr(codex_mod, "notify_completion", lambda **kw: None)
    monkeypatch.setattr(codex_mod, "_write_log", lambda line: None)
    result = CodexAdapter().handle_task(task)
    assert result.done_seen is True
    assert _seen_lines(status) == []


def test_r4_row_written_while_waiting_for_pane_lock_does_not_count(
    tmp_path: Path, monkeypatch
) -> None:
    from pane_lock import pane_injection_lock

    project = tmp_path / "project"
    project.mkdir()
    transcript = tmp_path / "bound.jsonl"
    transcript.write_text("", encoding="utf-8")
    launch_id = f"r4-lock-{tmp_path.name}"
    registry_path = _write_registry(
        monkeypatch, tmp_path, provider="claude", launch_id=launch_id,
        project=project, transcript=transcript, session_file=project / ".claude-session",
    )
    backend = _RecordingBackend()
    _patch_peer(monkeypatch, backend)
    monkeypatch.setattr(peer_routing, "PEER_OBSERVE_TIMEOUT_S", 0.05)

    holder_started = threading.Event()
    release = threading.Event()

    def hold() -> None:
        with pane_injection_lock(backend, "%3", 5.0):
            holder_started.set()
            release.wait(5.0)

    holder = threading.Thread(target=hold)
    holder.start()
    assert holder_started.wait(5.0)
    resolved = threading.Event()
    real_start = peer_routing._observation_start

    def starting(*args, **kwargs):
        out = real_start(*args, **kwargs)
        resolved.set()
        return out

    monkeypatch.setattr(peer_routing, "_observation_start", starting)
    task = _peer_task(provider="claude", project=project, launch_id=launch_id)
    result_box: list = []

    def run_send() -> None:
        result_box.append(peer_routing.send_peer_message(task, "claude", "peer:key"))

    sender = threading.Thread(target=run_send)
    sender.start()
    assert resolved.wait(5.0)
    # Written after resolution but while waiting for the pane lock.
    with transcript.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(_claude_row("20261220-200000-000-100")) + "\n")
    release.set()
    holder.join(5.0)
    sender.join(5.0)
    registry_path.unlink(missing_ok=True)
    assert len(result_box) == 1
    result = result_box[0]
    assert result.extra["confirmation"] == "sent"
    assert result.extra["log_offset"] == transcript.stat().st_size
    assert result.log_path == str(transcript)


def test_r4_peer_log_path_reaches_receipt_and_pend_reconciles(
    tmp_path: Path, monkeypatch
) -> None:
    import importlib.util
    from importlib.machinery import SourceFileLoader

    import task_receipts

    project = tmp_path / "project"
    project.mkdir()
    transcript = tmp_path / "bound.jsonl"
    transcript.write_text("", encoding="utf-8")
    launch_id = f"r4-path-{tmp_path.name}"
    registry_path = _write_registry(
        monkeypatch, tmp_path, provider="claude", launch_id=launch_id,
        project=project, transcript=transcript, session_file=project / ".claude-session",
    )
    backend = _RecordingBackend()
    _patch_peer(monkeypatch, backend)
    monkeypatch.setattr(peer_routing, "PEER_OBSERVE_TIMEOUT_S", 0.05)
    task = _peer_task(provider="claude", project=project, launch_id=launch_id)
    try:
        result = peer_routing.send_peer_message(task, "claude", "peer:key")
    finally:
        registry_path.unlink(missing_ok=True)
    assert result.extra == {"confirmation": "sent", "log_offset": 0}
    assert result.log_path == str(transcript)

    task_id = task.req_id
    root = tmp_path / "receipts"
    root.mkdir()
    receipt = {
        "task_id": task_id,
        "provider": "peer-claude",
        "peer_provider": "claude",
        "reply_expected": True,
        "delivery_confirmation": "sent",
        "status_file": str(tmp_path / "peer.status"),
        "log_file": str(tmp_path / "peer.log"),
    }
    task_receipts.write_receipt(
        task_receipts.receipt_path("peer-claude", task_id, root=root), receipt
    )
    monkeypatch.setattr(task_receipts, "task_dir", lambda: root)

    bridge_path = Path(__file__).resolve().parents[1] / "bin" / "ccb-bridge-ask"
    loader = SourceFileLoader("bridge_r4_test", str(bridge_path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    bridge = importlib.util.module_from_spec(spec)
    loader.exec_module(bridge)
    bridge._persist_peer_delivery(
        task_id,
        {"work_dir": str(project), "ccb_project_id": compute_ccb_project_id(project)},
        0,
        {
            "confirmation": result.extra["confirmation"],
            "log_path": result.log_path,
            "log_offset": result.extra["log_offset"],
        },
    )
    found = task_receipts.find_receipt(task_id, root=root)
    assert found is not None
    assert found[1]["peer_target_log_path"] == str(transcript)
    assert found[1]["peer_target_log_offset"] == 0

    # Late reconciliation reads that exact file.
    with transcript.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(_claude_row(task_id)) + "\n")
    pend_path = Path(__file__).resolve().parents[1] / "bin" / "pend"
    loader2 = SourceFileLoader("pend_r4_test", str(pend_path))
    spec2 = importlib.util.spec_from_loader(loader2.name, loader2)
    assert spec2 is not None
    pend = importlib.util.module_from_spec(spec2)
    loader2.exec_module(pend)
    reconciled = pend._reconcile_peer_delivery(found[1])
    assert reconciled["delivery_confirmation"] == "observed"


@pytest.mark.parametrize(
    "contradiction",
    [{"pane_id": "%99"}, {"ccb_session_id": "other-launch"}],
    ids=["pane", "launch"],
)
def test_r2_hook_sibling_session_file_contradiction_writes_no_notice_field(
    monkeypatch, tmp_path: Path, contradiction: dict
) -> None:
    req_id = "20261220-210718-900-1"
    hook = _load_hook_module(f"ccb_hook_r2_{next(iter(contradiction))}")
    info = _b4_setup(
        monkeypatch, hook, tmp_path, req_id=req_id, session_data=contradiction
    )
    monkeypatch.setattr(hook, "CLAUDE_NOTICE_WAIT_S", 0.05)

    def fake_send(pane: str, message: str):
        with info["transcript"].open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(_notice_row(req_id)) + "\n")
        return True

    monkeypatch.setattr(hook, "send_via_tmux", fake_send)
    try:
        assert hook.main() == 0
    finally:
        info["registry_path"].unlink(missing_ok=True)
    receipt = _read_b4_receipt(info["tasks_root"], req_id)
    assert "completion_notice" not in receipt
    assert "completion_notice_at" not in receipt


def test_r4_stat_failure_inside_lock_means_no_observation(
    tmp_path: Path, monkeypatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    backend = _RecordingBackend()
    _patch_peer(monkeypatch, backend)
    called: list[str] = []

    class _NoStat:
        def stat(self):
            raise OSError("stat failed inside lock")

        def __str__(self) -> str:
            return str(tmp_path / "bound.jsonl")

    monkeypatch.setattr(
        peer_routing, "_observation_start", lambda *_a, **_k: (_NoStat(), 0)
    )
    monkeypatch.setattr(
        peer_routing,
        "_observe_peer_delivery",
        lambda *_a, **_k: called.append("observe") or True,
    )
    task = _peer_task(provider="claude", project=project, launch_id="launch-stat")
    result = peer_routing.send_peer_message(task, "claude", "peer:key")

    # A resolved transcript without a baseline is recorded as "baseline unavailable" (-1),
    # so late reconciliation can tell it apart from an older receipt that lacks the field.
    assert result.extra == {"confirmation": "sent", "log_offset": -1}
    assert result.log_path == str(tmp_path / "bound.jsonl")
    assert called == []
    assert len(backend.sent) == 1


# ---------------------------------------------------------------------------
# Fix round 2: S1 launch aliases, S2 Claude rebind, S3 reconciliation boundary
# ---------------------------------------------------------------------------


def _rewrite_session_file(session_file: Path, mutate) -> None:
    data = json.loads(session_file.read_text(encoding="utf-8"))
    mutate(data)
    session_file.write_text(json.dumps(data), encoding="utf-8")


def test_s1_peer_conflicting_launch_aliases_unresolved(tmp_path: Path, monkeypatch) -> None:
    project = tmp_path / "project"
    project.mkdir()
    transcript = tmp_path / "bound.jsonl"
    transcript.write_text("", encoding="utf-8")
    launch_id = f"s1-conflict-{tmp_path.name}"
    registry_path = _write_registry(
        monkeypatch, tmp_path, provider="claude", launch_id=launch_id,
        project=project, transcript=transcript, session_file=project / ".claude-session",
        session_data={"session_id": "other-launch"},
    )
    backend = _RecordingBackend(
        on_send=lambda _text: transcript.write_text(
            json.dumps(_claude_row("20261220-200000-000-100")) + "\n", encoding="utf-8"
        )
    )
    _patch_peer(monkeypatch, backend)
    try:
        task = _peer_task(provider="claude", project=project, launch_id=launch_id)
        result = peer_routing.send_peer_message(task, "claude", "peer:key")
    finally:
        registry_path.unlink(missing_ok=True)
    assert result.extra == {"confirmation": "sent"}
    assert result.log_path is None


@pytest.mark.parametrize("keep_alias", ["ccb_session_id", "session_id"])
def test_s1_peer_one_absent_launch_alias_accepted(
    tmp_path: Path, monkeypatch, keep_alias: str
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    transcript = tmp_path / "bound.jsonl"
    transcript.write_text("", encoding="utf-8")
    launch_id = f"s1-one-{keep_alias}-{tmp_path.name}"
    session_file = project / ".claude-session"
    registry_path = _write_registry(
        monkeypatch, tmp_path, provider="claude", launch_id=launch_id,
        project=project, transcript=transcript, session_file=session_file,
    )
    drop = "session_id" if keep_alias == "ccb_session_id" else "ccb_session_id"
    _rewrite_session_file(
        session_file,
        lambda data: (
            data.update({"ccb_session_id": launch_id, "session_id": launch_id}),
            data.pop(drop, None),
        ),
    )
    backend = _RecordingBackend(
        on_send=lambda _text: transcript.write_text(
            json.dumps(_claude_row("20261220-200000-000-100")) + "\n", encoding="utf-8"
        )
    )
    _patch_peer(monkeypatch, backend)
    try:
        task = _peer_task(provider="claude", project=project, launch_id=launch_id)
        result = peer_routing.send_peer_message(task, "claude", "peer:key")
    finally:
        registry_path.unlink(missing_ok=True)
    assert result.extra == {"confirmation": "observed", "log_offset": 0}
    assert result.log_path == str(transcript)


def test_s1_hook_conflicting_launch_aliases_unresolved(
    monkeypatch, tmp_path: Path
) -> None:
    req_id = "20261220-212606-900-1"
    hook = _load_hook_module("ccb_hook_s1_conflict")
    info = _b4_setup(monkeypatch, hook, tmp_path, req_id=req_id)
    _rewrite_session_file(info["session_file"], lambda data: data.update({"session_id": "other"}))
    monkeypatch.setattr(hook, "CLAUDE_NOTICE_WAIT_S", 0.05)

    def fake_send(pane: str, message: str):
        with info["transcript"].open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(_notice_row(req_id)) + "\n")
        return True

    monkeypatch.setattr(hook, "send_via_tmux", fake_send)
    try:
        assert hook.main() == 0
    finally:
        info["registry_path"].unlink(missing_ok=True)
    receipt = _read_b4_receipt(info["tasks_root"], req_id)
    assert "completion_notice" not in receipt


@pytest.mark.parametrize("keep_alias", ["ccb_session_id", "session_id"])
def test_s1_hook_one_absent_launch_alias_accepted(
    monkeypatch, tmp_path: Path, keep_alias: str
) -> None:
    req_id = f"20261220-212606-901-{keep_alias[-1]}"
    hook = _load_hook_module(f"ccb_hook_s1_one_{keep_alias[-1]}")
    info = _b4_setup(monkeypatch, hook, tmp_path, req_id=req_id)
    drop = "session_id" if keep_alias == "ccb_session_id" else "ccb_session_id"
    launch = f"b4-launch-{tmp_path.name}-{req_id}"
    _rewrite_session_file(
        info["session_file"],
        lambda data: (
            data.update({"ccb_session_id": launch, "session_id": launch}),
            data.pop(drop, None),
        ),
    )

    def fake_send(pane: str, message: str):
        with info["transcript"].open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(_notice_row(req_id)) + "\n")
        return True

    monkeypatch.setattr(hook, "send_via_tmux", fake_send)
    try:
        assert hook.main() == 0
    finally:
        info["registry_path"].unlink(missing_ok=True)
    receipt = _read_b4_receipt(info["tasks_root"], req_id)
    assert receipt["completion_notice"] == "seen"


def test_s2_claude_delivery_rebind_keeps_presend_offset_with_default_timings(
    tmp_path: Path, monkeypatch
) -> None:
    import askd.adapters.claude as claude_mod
    from claude_comm import _extract_message as extract_claude

    req_id = "req-s2-rebind"
    transcript = tmp_path / "claude-transcript.jsonl"
    old_row = {
        "type": "user",
        "isSidechain": False,
        "message": {"role": "user", "content": _wrapped_notice(req_id)},
    }
    transcript.write_text(json.dumps(old_row) + "\n", encoding="utf-8")
    sent: list[str] = []
    reader_inits: list[dict] = []

    class _Session:
        work_dir = str(tmp_path)
        claude_session_path = str(transcript)
        data = {}

        def ensure_pane(self):
            return True, "pane-1"

    class _Backend:
        def send_text(self, pane_id: str, prompt: str) -> None:
            sent.append(prompt)

        def is_alive(self, pane_id: str) -> bool:
            return True

    class _RebindReader:
        def __init__(self, work_dir: Path, use_sessions_index: bool = True):
            reader_inits.append({"use_sessions_index": use_sessions_index})
            self.work_dir = work_dir

        def set_preferred_session(self, path: Path) -> None:
            pass

        def capture_state(self) -> dict:
            return {
                "session_path": transcript,
                "offset": transcript.stat().st_size,
                "carry": b"",
            }

        def current_session_path(self):
            return transcript

        def wait_for_events(self, state: dict, timeout: float):
            if timeout > 0:
                time.sleep(min(timeout, 0.05))
            path = Path(state.get("session_path") or transcript)
            offset = int(state.get("offset") or 0)
            try:
                with path.open("rb") as handle:
                    handle.seek(0, 2)
                    size = handle.tell()
                    if size < offset:
                        offset = 0
                    handle.seek(offset)
                    data = handle.read()
            except OSError:
                return [], state
            events: list[tuple[str, str]] = []
            for raw in data.splitlines():
                try:
                    entry = json.loads(raw.decode("utf-8", errors="ignore"))
                except Exception:
                    continue
                text = extract_claude(entry, "user")
                if text:
                    events.append(("user", text))
            new_state = dict(state, session_path=path, offset=offset + len(data), carry=b"")
            return events, new_state

    monkeypatch.delenv("CCB_LASKD_DELIVERY_ACK_TIMEOUT", raising=False)
    monkeypatch.setattr(claude_mod, "load_project_session", lambda work_dir, instance=None: _Session())
    monkeypatch.setattr(claude_mod, "get_backend_for_session", lambda data: _Backend())
    monkeypatch.setattr(claude_mod, "ClaudeLogReader", _RebindReader)
    monkeypatch.setattr(claude_mod, "notify_completion", lambda **kwargs: None)
    monkeypatch.setattr(claude_mod, "_write_log", lambda line: None)

    req = ProviderRequest(
        client_id="c1", work_dir=str(tmp_path), timeout_s=30.0, quiet=False,
        message="hello", caller="claude", delivery_only=True,
        suppress_completion_hook=True,
    )
    task = QueuedTask(request=req, created_ms=0, req_id=req_id, done_event=threading.Event())
    result = ClaudeAdapter().handle_task(task)

    assert len(reader_inits) >= 2, "the rebind branch must have run"
    assert result.reply == "Peer message typed but not confirmed; it may still arrive."
    assert result.anchor_seen is False
    assert result.extra == {"confirmation": "sent"}
    assert len(sent) == 1


@pytest.mark.parametrize("with_offset", [True, False, "unavailable"], ids=["offset", "no-offset", "baseline-unavailable"])
def test_s3_reconciliation_respects_recorded_offset_and_old_receipts(
    tmp_path: Path, monkeypatch, with_offset
) -> None:
    import importlib.util
    from importlib.machinery import SourceFileLoader
    import task_receipts

    req_id = "20261220-212606-902-1"
    project = tmp_path / "project"
    project.mkdir()
    transcript = tmp_path / "bound.jsonl"
    old_row = json.dumps(_claude_row(req_id)) + "\n"
    transcript.write_text(old_row, encoding="utf-8")
    pre_size = transcript.stat().st_size
    root = tmp_path / "receipts"
    root.mkdir()
    receipt = {
        "task_id": req_id,
        "provider": "peer-claude",
        "peer_provider": "claude",
        "reply_expected": True,
        "delivery_confirmation": "sent",
        "status_file": str(tmp_path / "peer.status"),
        "log_file": str(tmp_path / "peer.log"),
        "peer_target_work_dir": str(project),
        "peer_target_project_id": compute_ccb_project_id(project),
        "peer_target_log_path": str(transcript),
    }
    if with_offset == "unavailable":
        receipt["peer_target_log_offset"] = -1
    elif with_offset:
        receipt["peer_target_log_offset"] = pre_size
    task_receipts.write_receipt(
        task_receipts.receipt_path("peer-claude", req_id, root=root), receipt
    )
    monkeypatch.setattr(task_receipts, "task_dir", lambda: root)
    pend_path = Path(__file__).resolve().parents[1] / "bin" / "pend"
    loader = SourceFileLoader("pend_s3_offset_test", str(pend_path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    pend = importlib.util.module_from_spec(spec)
    loader.exec_module(pend)

    if with_offset == "unavailable":
        # No baseline could be taken at send time: no row, old or new, may upgrade.
        with transcript.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(_claude_row(req_id)) + "\n")
        assert pend._reconcile_peer_delivery(dict(receipt))["delivery_confirmation"] == "sent"
    elif with_offset:
        # The old row is before the recorded boundary, so it must not upgrade.
        assert pend._reconcile_peer_delivery(dict(receipt))["delivery_confirmation"] == "sent"
        with transcript.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(_claude_row(req_id)) + "\n")
        upgraded = pend._reconcile_peer_delivery(dict(receipt))
        assert upgraded["delivery_confirmation"] == "observed"
    else:
        # Older receipt with no offset scans the whole recorded file.
        upgraded = pend._reconcile_peer_delivery(dict(receipt))
        assert upgraded["delivery_confirmation"] == "observed"


def test_s3_reconciliation_missing_recorded_file_never_falls_back(
    tmp_path: Path, monkeypatch
) -> None:
    import importlib.util
    from importlib.machinery import SourceFileLoader
    import provider_log_reader
    import task_receipts

    req_id = "20261220-212606-903-1"
    project = tmp_path / "project"
    project.mkdir()
    sibling = project / "claude-latest.jsonl"
    sibling.write_text(json.dumps(_claude_row(req_id)) + "\n", encoding="utf-8")
    root = tmp_path / "receipts"
    root.mkdir()
    receipt = {
        "task_id": req_id,
        "provider": "peer-claude",
        "peer_provider": "claude",
        "reply_expected": True,
        "delivery_confirmation": "sent",
        "status_file": str(tmp_path / "peer.status"),
        "log_file": str(tmp_path / "peer.log"),
        "peer_target_work_dir": str(project),
        "peer_target_project_id": compute_ccb_project_id(project),
        "peer_target_log_path": str(tmp_path / "gone.jsonl"),
        "peer_target_log_offset": 0,
    }
    task_receipts.write_receipt(
        task_receipts.receipt_path("peer-claude", req_id, root=root), receipt
    )
    monkeypatch.setattr(task_receipts, "task_dir", lambda: root)
    monkeypatch.setattr(
        provider_log_reader,
        "provider_log_reader",
        lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("must not fall back to project-wide discovery")
        ),
    )
    pend_path = Path(__file__).resolve().parents[1] / "bin" / "pend"
    loader = SourceFileLoader("pend_s3_missing_test", str(pend_path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    pend = importlib.util.module_from_spec(spec)
    loader.exec_module(pend)
    result = pend._reconcile_peer_delivery(dict(receipt))
    assert result["delivery_confirmation"] == "sent"


def test_s2_claude_final_fallback_reads_a_rotated_transcript_from_its_start(
    tmp_path: Path, monkeypatch
) -> None:
    import askd.adapters.claude as claude_mod

    req_id = "req-s2-rotated"
    original = tmp_path / "original.jsonl"
    original.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "x" * 4000}}) + "\n", encoding="utf-8")
    rotated = tmp_path / "rotated.jsonl"
    rotated.write_text(json.dumps(_claude_row(req_id)) + "\n", encoding="utf-8")
    assert rotated.stat().st_size < original.stat().st_size
    sent: list[str] = []

    class _Session:
        work_dir = str(tmp_path)
        claude_session_path = str(original)
        data = {}

        def ensure_pane(self):
            return True, "pane-1"

    class _Backend:
        def send_text(self, pane_id: str, prompt: str) -> None:
            sent.append(prompt)

        def is_alive(self, pane_id: str) -> bool:
            return True

    class _RotatingReader:
        def __init__(self, work_dir: Path, use_sessions_index: bool = True):
            self.work_dir = work_dir

        def set_preferred_session(self, path: Path) -> None:
            pass

        def capture_state(self) -> dict:
            return {"session_path": original, "offset": original.stat().st_size, "carry": b""}

        def current_session_path(self):
            return rotated

        def wait_for_events(self, state: dict, timeout: float):
            if timeout > 0:
                time.sleep(min(timeout, 0.02))
            return [], state

    monkeypatch.setenv("CCB_LASKD_DELIVERY_ACK_TIMEOUT", "0.2")
    monkeypatch.setattr(claude_mod, "load_project_session", lambda work_dir, instance=None: _Session())
    monkeypatch.setattr(claude_mod, "get_backend_for_session", lambda data: _Backend())
    monkeypatch.setattr(claude_mod, "ClaudeLogReader", _RotatingReader)
    monkeypatch.setattr(claude_mod, "notify_completion", lambda **kwargs: None)
    monkeypatch.setattr(claude_mod, "_write_log", lambda line: None)

    req = ProviderRequest(
        client_id="c1", work_dir=str(tmp_path), timeout_s=30.0, quiet=False,
        message="hello", caller="claude", delivery_only=True,
        suppress_completion_hook=True,
    )
    task = QueuedTask(request=req, created_ms=0, req_id=req_id, done_event=threading.Event())
    result = ClaudeAdapter().handle_task(task)

    assert len(sent) == 1
    assert result.extra == {"confirmation": "observed"}
    assert result.reply == "Peer message delivered."
