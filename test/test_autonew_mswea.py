# This repo puts lib/ on sys.path at runtime (test/conftest.py).
# pyright: reportMissingImports=false
"""P1: the runner lifetime lock and `autonew mswea` (conversation refresh)."""
from __future__ import annotations

import fcntl
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import mswea_comm
import mswea_reset
import peer_routing
import pytest
import terminal
from live_sessions import LiveSession
from mswea_runner import acquire_runner_lock
from project_id import compute_ccb_project_id

REPO_ROOT = Path(__file__).resolve().parents[1]
LIB = REPO_ROOT / "lib"
SESSION_ID = "sess-refresh-1"

MINI_AVAILABLE = importlib.util.find_spec("minisweagent") is not None


def _autonew():
    path = REPO_ROOT / "bin" / "autonew"
    loader = importlib.machinery.SourceFileLoader("autonew_mswea_under_test", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _project(tmp_path: Path, monkeypatch, *, state: bool = True, session_id: str = SESSION_ID):
    home = Path.home()
    project = tmp_path / "project"
    (project / ".ccb").mkdir(parents=True)
    work_dir = str(project.resolve())
    data = {
        "session_id": session_id,
        "ccb_project_id": compute_ccb_project_id(project),
        "work_dir": work_dir,
        "work_dir_norm": work_dir,
        "pane_id": "%42",
        "pane_title_marker": "Mswea-marker",
        "terminal": "tmux",
        "active": True,
    }
    (project / ".ccb" / ".mswea-session").write_text(json.dumps(data), encoding="utf-8")
    session_dir = home / ".ccb" / "mswea" / session_id
    session_dir.mkdir(parents=True)
    os.chmod(session_dir, 0o700)
    if state:
        (session_dir / "state.json").write_text('{"messages": []}', encoding="utf-8")
    return project, session_dir, data


def _live(data: dict) -> dict:
    return {
        "pane_id": data["pane_id"],
        "pane_title_marker": data["pane_title_marker"],
        "session_file": str(Path(data["work_dir"]) / ".ccb" / ".mswea-session"),
        "terminal": data["terminal"],
        "work_dir": data["work_dir"],
        # G1: ccb writes the same value into session_id and ccb_session_id.
        "launch_id": data["session_id"],
    }


def _reset(project: Path, live: list[dict], *, verify=None):
    return mswea_reset.reset_conversation(
        project,
        sessions_fn=lambda _project_id: live,
        verify_pane_fn=verify or (lambda _session, _root: ""),
    )


# ---------------------------------------------------------------------------
# runner.lock (A1)
# ---------------------------------------------------------------------------


def test_runner_lock_is_exclusive(tmp_path: Path) -> None:
    session = tmp_path / "session"
    session.mkdir()
    fd = acquire_runner_lock(session)
    assert isinstance(fd, int)
    try:
        assert acquire_runner_lock(session) is None
    finally:
        os.close(fd)
    second = acquire_runner_lock(session)
    assert isinstance(second, int)
    os.close(second)


def test_a_backgrounded_child_does_not_keep_the_runner_lock(tmp_path: Path) -> None:
    session = tmp_path / "session"
    session.mkdir()
    fd = acquire_runner_lock(session)
    assert isinstance(fd, int)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
    try:
        deadline = time.time() + 5
        open_fds: list[str] = []
        while time.time() < deadline:
            try:
                open_fds = [
                    os.readlink(entry)
                    for entry in (Path(f"/proc/{child.pid}/fd")).iterdir()
                ]
                break
            except OSError:
                time.sleep(0.05)
        assert open_fds, "child fds could not be read"
        assert not any(entry.endswith("runner.lock") for entry in open_fds)
        # A third party still cannot take the lock while the runner holds it.
        assert acquire_runner_lock(session) is None
    finally:
        child.terminate()
        child.wait(timeout=5)
        os.close(fd)


@pytest.mark.skipif(not MINI_AVAILABLE, reason="minisweagent is not installed")
def test_a_second_runner_reports_session_busy_and_does_nothing(tmp_path: Path) -> None:
    session = tmp_path / "session"
    session.mkdir()
    state = session / "state.json"
    state.write_text('{"messages": []}', encoding="utf-8")
    fd = acquire_runner_lock(session)
    assert isinstance(fd, int)
    payload = {
        "task": "say hello",
        "session_id": SESSION_ID,
        "state_path": str(state),
        "cwd": str(tmp_path),
        "view_log": str(session / "view.log"),
        "mini_config": ["mini.yaml", "model.model_name=openai/test-model"],
        "environment": {"environment_class": "local", "cwd": str(tmp_path)},
        "agent": {"step_limit": 2, "wall_time_s": 30},
        "model_retries": 1,
    }
    try:
        proc = subprocess.run(
            [sys.executable, str(LIB / "mswea_runner.py")],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    finally:
        os.close(fd)
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert len(lines) == 1
    assert json.loads(lines[0])["exit_status"] == "SessionBusy"
    assert state.read_text(encoding="utf-8") == '{"messages": []}'
    assert not (session / "view.log").exists()


# ---------------------------------------------------------------------------
# autonew mswea: resolution and the move-aside
# ---------------------------------------------------------------------------


def test_idle_session_is_moved_aside_and_the_view_log_records_it(tmp_path, monkeypatch) -> None:
    project, session, data = _project(tmp_path, monkeypatch)
    ok, message = _reset(project, [_live(data)])
    assert ok is True, message
    assert not (session / "state.json").exists()
    superseded = list(session.glob("state.json.superseded-*"))
    assert len(superseded) == 1
    assert superseded[0].stat().st_mode & 0o777 == 0o600
    log = (mswea_comm.session_view_log(SESSION_ID)).read_text(encoding="utf-8")
    assert "[reset] conversation cleared by autonew" in log


def test_the_generation_sidecar_is_removed_first(tmp_path, monkeypatch) -> None:
    project, session, data = _project(tmp_path, monkeypatch)
    (session / "state.generation").write_text("live\n", encoding="utf-8")
    ok, _message = _reset(project, [_live(data)])
    assert ok is True
    assert not (session / "state.generation").exists()


def test_no_state_is_success_and_changes_nothing(tmp_path, monkeypatch) -> None:
    project, session, data = _project(tmp_path, monkeypatch, state=False)
    ok, message = _reset(project, [_live(data)])
    assert ok is True
    assert "nothing to clear" in message
    assert not list(session.glob("state.json.superseded-*"))


def test_zero_live_sessions_refuse(tmp_path, monkeypatch) -> None:
    project, session, _data = _project(tmp_path, monkeypatch)
    ok, message = _reset(project, [])
    assert ok is False
    assert "no live mswea session" in message
    assert (session / "state.json").exists()


def test_several_live_sessions_refuse(tmp_path, monkeypatch) -> None:
    project, session, data = _project(tmp_path, monkeypatch)
    ok, message = _reset(project, [_live(data), dict(_live(data), pane_id="%43")])
    assert ok is False
    assert "refusing to pick one" in message
    assert (session / "state.json").exists()


def test_a_held_run_lock_refuses_without_changing_state(tmp_path, monkeypatch) -> None:
    project, session, data = _project(tmp_path, monkeypatch)
    fd = os.open(session / "run.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        ok, message = _reset(project, [_live(data)])
    finally:
        os.close(fd)
    assert ok is False
    assert message == mswea_reset.BUSY_MESSAGE
    assert (session / "state.json").exists()


def test_a_held_runner_lock_refuses_without_changing_state(tmp_path, monkeypatch) -> None:
    project, session, data = _project(tmp_path, monkeypatch)
    fd = acquire_runner_lock(session)
    assert isinstance(fd, int)
    try:
        ok, message = _reset(project, [_live(data)])
    finally:
        os.close(fd)
    assert ok is False
    assert message == mswea_reset.BUSY_MESSAGE
    assert (session / "state.json").exists()


def test_a_live_run_intent_refuses(tmp_path, monkeypatch) -> None:
    project, session, data = _project(tmp_path, monkeypatch)
    ticks = mswea_comm._proc_start_ticks(os.getpid())
    assert ticks is not None
    (session / "run-intent.json").write_text(
        json.dumps(
            {
                "req_id": "req-1",
                "session_id": SESSION_ID,
                "engine_id": "engine-1",
                "executable": "docker",
                "DOCKER_HOST": "",
                "DOCKER_CONTEXT": "",
                "runner_pid": os.getpid(),
                "runner_start_ticks": ticks,
            }
        ),
        encoding="utf-8",
    )
    ok, message = _reset(project, [_live(data)])
    assert ok is False
    assert message == mswea_reset.BUSY_MESSAGE
    assert (session / "state.json").exists()


def test_an_unreadable_run_intent_refuses(tmp_path, monkeypatch) -> None:
    project, session, data = _project(tmp_path, monkeypatch)
    (session / "run-intent.json").write_text("{not json", encoding="utf-8")
    ok, message = _reset(project, [_live(data)])
    assert ok is False
    assert "unreadable" in message
    assert (session / "state.json").exists()


def test_g1_a_different_launch_id_refuses_and_changes_nothing(
    tmp_path, monkeypatch
) -> None:
    project, session, data = _project(tmp_path, monkeypatch)
    live = dict(_live(data), launch_id="another-launch")
    ok, message = _reset(project, [live])
    assert ok is False
    assert "launch id" in message
    assert (session / "state.json").exists()


def test_g1_matching_launch_id_clears(tmp_path, monkeypatch) -> None:
    project, session, data = _project(tmp_path, monkeypatch)
    session_file = project / ".ccb" / ".mswea-session"
    session_file.write_text(
        json.dumps(dict(data, ccb_session_id=data["session_id"])), encoding="utf-8"
    )
    ok, message = _reset(project, [_live(data)])
    assert ok is True, message
    assert not (session / "state.json").exists()


def test_g1_a_different_ccb_session_id_under_the_locks_refuses(
    tmp_path, monkeypatch
) -> None:
    project, session, data = _project(tmp_path, monkeypatch)
    real_acquire = mswea_reset._Locks.acquire

    def acquire(self):
        result = real_acquire(self)
        (project / ".ccb" / ".mswea-session").write_text(
            json.dumps(dict(data, ccb_session_id="another-launch")), encoding="utf-8"
        )
        return result

    monkeypatch.setattr(mswea_reset._Locks, "acquire", acquire)
    ok, message = _reset(project, [_live(data)])
    assert ok is False
    assert "changed while resolving" in message
    assert (session / "state.json").exists()


def test_a_pane_that_does_not_verify_refuses(tmp_path, monkeypatch) -> None:
    project, session, data = _project(tmp_path, monkeypatch)
    ok, message = _reset(
        project, [_live(data)], verify=lambda _session, _root: "mswea viewer pane is not active"
    )
    assert ok is False
    assert "not active" in message
    assert (session / "state.json").exists()


def test_a_registry_pane_disagreeing_with_the_session_file_refuses(tmp_path, monkeypatch) -> None:
    project, session, data = _project(tmp_path, monkeypatch)
    ok, message = _reset(project, [dict(_live(data), pane_id="%99")])
    assert ok is False
    assert "disagree" in message
    assert (session / "state.json").exists()


def test_a_relaunch_between_resolution_and_locking_refuses(tmp_path, monkeypatch) -> None:
    project, session, data = _project(tmp_path, monkeypatch)
    real_acquire = mswea_reset._Locks.acquire

    def acquire(self):
        result = real_acquire(self)
        other = dict(data, session_id="sess-refresh-2")
        (project / ".ccb" / ".mswea-session").write_text(json.dumps(other), encoding="utf-8")
        return result

    monkeypatch.setattr(mswea_reset._Locks, "acquire", acquire)
    ok, message = _reset(project, [_live(data)])
    assert ok is False
    assert "changed while resolving" in message
    assert (session / "state.json").exists()


# ---------------------------------------------------------------------------
# bin/autonew wiring
# ---------------------------------------------------------------------------


def test_autonew_mswea_clears_and_reports(tmp_path, monkeypatch) -> None:
    project, session, data = _project(tmp_path, monkeypatch)
    monkeypatch.setattr(mswea_reset, "live_mswea_sessions", lambda _project_id: [_live(data)])
    monkeypatch.setattr(mswea_reset, "verify_session_pane", lambda _session, _root: "")
    monkeypatch.chdir(project)
    module = _autonew()
    assert module.main(["autonew", "mswea"]) == 0
    assert not (session / "state.json").exists()


def test_autonew_mswea_refuses_on_a_busy_session(tmp_path, monkeypatch, capsys) -> None:
    project, session, data = _project(tmp_path, monkeypatch)
    monkeypatch.setattr(mswea_reset, "live_mswea_sessions", lambda _project_id: [_live(data)])
    monkeypatch.setattr(mswea_reset, "verify_session_pane", lambda _session, _root: "")
    fd = os.open(session / "run.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    monkeypatch.chdir(project)
    try:
        module = _autonew()
        assert module.main(["autonew", "mswea"]) == 1
    finally:
        os.close(fd)
    assert mswea_reset.BUSY_MESSAGE in capsys.readouterr().err
    assert (session / "state.json").exists()


class _G3Backend:
    def __init__(self, *, alive: bool = True, pane: str = "%42") -> None:
        self.alive = alive
        self.pane = pane

    def is_alive(self, _pane: str) -> bool:
        return self.alive

    def find_pane_by_title_marker(self, _marker: str, _cwd: str) -> str:
        return self.pane


def _g3_patch(monkeypatch, tmp_path, entries, *, backend=None, viewer=True):
    pairs = [
        (
            {
                "ccb_session_id": entry.launch_id,
                "terminal": entry.terminal,
                "work_dir": entry.work_dir,
            },
            entry,
        )
        for entry in entries
    ]
    monkeypatch.setattr(
        peer_routing,
        "_live_entries_for_project",
        lambda _project_id, _provider: (pairs, True),
    )
    monkeypatch.setattr(
        terminal,
        "get_backend_for_session",
        lambda _record: backend or _G3Backend(),
    )
    monkeypatch.setattr(mswea_reset, "viewer_alive", lambda _dir: viewer)
    monkeypatch.setattr(
        mswea_reset, "session_runtime_dir", lambda sid: tmp_path / "runtime" / str(sid)
    )


def _g3_entry(tmp_path: Path, **overrides) -> LiveSession:
    data = {
        "live_id": "live-1",
        "provider": "mswea",
        "launch_id": SESSION_ID,
        "pane_id": "%42",
        "terminal": "tmux",
        "pane_title_marker": "Mswea-marker",
        "work_dir": str(tmp_path / "project"),
        "active": True,
        "session_file": str(tmp_path / "project" / ".ccb" / ".mswea-session"),
    }
    data.update(overrides)
    return LiveSession(**data)


def test_g3_the_inventory_entry_is_the_live_session_truth(
    tmp_path, monkeypatch
) -> None:
    entry = _g3_entry(tmp_path)
    _g3_patch(monkeypatch, tmp_path, [entry])
    sessions = mswea_reset.live_mswea_sessions("proj-1")
    assert len(sessions) == 1
    assert sessions[0]["launch_id"] == SESSION_ID
    assert sessions[0]["pane_id"] == "%42"
    assert sessions[0]["session_file"].endswith(".mswea-session")


def test_g3_an_inactive_inventory_entry_is_not_live(tmp_path, monkeypatch) -> None:
    entry = _g3_entry(tmp_path, active=False)
    _g3_patch(monkeypatch, tmp_path, [entry])
    assert mswea_reset.live_mswea_sessions("proj-1") == []


def test_g3_a_pane_without_the_viewer_process_is_not_live(
    tmp_path, monkeypatch
) -> None:
    entry = _g3_entry(tmp_path)
    _g3_patch(monkeypatch, tmp_path, [entry], viewer=False)
    assert mswea_reset.live_mswea_sessions("proj-1") == []


def test_g3_a_dead_or_replaced_pane_is_not_live(tmp_path, monkeypatch) -> None:
    entry = _g3_entry(tmp_path)
    _g3_patch(monkeypatch, tmp_path, [entry], backend=_G3Backend(alive=False))
    assert mswea_reset.live_mswea_sessions("proj-1") == []
    _g3_patch(monkeypatch, tmp_path, [entry], backend=_G3Backend(pane="%99"))
    assert mswea_reset.live_mswea_sessions("proj-1") == []


def test_g3_a_broken_inventory_refuses(tmp_path, monkeypatch) -> None:
    def broken(_project_id, _provider):
        raise peer_routing.InvalidInventoryError("inventory is broken")

    monkeypatch.setattr(peer_routing, "_live_entries_for_project", broken)
    project = tmp_path / "project"
    project.mkdir()
    with pytest.raises(mswea_reset.LiveInventoryError):
        mswea_reset.live_mswea_sessions("proj-1")
    ok, message = mswea_reset.reset_conversation(project)
    assert ok is False
    assert "refusing to clear" in message


def test_g5_the_runner_lock_is_skipped_without_fcntl(tmp_path, monkeypatch) -> None:
    from mswea_runner import acquire_runner_lock

    monkeypatch.setitem(sys.modules, "fcntl", None)
    assert acquire_runner_lock(tmp_path) == -1


def test_h2_a_probe_open_error_is_unknown_not_free(tmp_path, monkeypatch) -> None:
    session = tmp_path / "session"
    session.mkdir()
    real_open = os.open

    def deny_runner_lock(path, *args, **kwargs):
        if str(path).endswith("runner.lock"):
            raise PermissionError("injected probe failure")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(mswea_comm.os, "open", deny_runner_lock)
    assert mswea_comm.runner_lock_status(session) == "unknown"
    assert mswea_comm.runner_lock_held(session) is True


def test_h5_without_fcntl_the_reset_is_a_one_line_error(
    tmp_path, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(mswea_reset, "fcntl", None)
    ok, message = mswea_reset.reset_conversation(tmp_path)
    assert ok is False
    assert message == "mswea refresh is not supported on this platform"

    monkeypatch.chdir(tmp_path)
    module = _autonew()
    assert module.main(["autonew", "mswea"]) == 1
    captured = capsys.readouterr()
    assert "mswea refresh is not supported on this platform" in captured.err
    assert "Traceback" not in captured.err


def test_h5_control_with_fcntl_the_unsupported_message_is_not_used(
    tmp_path,
) -> None:
    ok, message = mswea_reset.reset_conversation(tmp_path)
    assert ok is False
    assert message != "mswea refresh is not supported on this platform"


def test_the_pi_branch_still_types_new() -> None:
    module = _autonew()
    assert module.PROVIDER_COMMANDS["pi"] == "/new"
    assert module.PROVIDER_COMMANDS["gemini"] == "/clear"
