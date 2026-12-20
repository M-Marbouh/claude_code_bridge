# This repo puts lib/ on sys.path at runtime (test/conftest.py) and ships no pyright
# configuration, so the workspace-rooted analyzer cannot see these flat imports.
# pyright: reportMissingImports=false
from __future__ import annotations

import contextlib
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

from pi_comm import PiState
from project_id import compute_ccb_project_id

PANE = "%77"
MARKER = "Pi-autonew-marker"
SESSION_ID = "2c8ab895-d0ab-49c6-86c1-0f7ff9fb6e8e"

# Pi's own readiness report, as CCB's Pi extension publishes it. These tests script the report in
# place of the old screen captures: the signal is swapped, each test's decision is not.
READY = PiState("ready")
BUSY = PiState("busy", "Pi is working on a request")
DRAFT = PiState("draft", "Pi has unsent text in its editor")
PROMPT = PiState("prompt", "Pi is waiting for a decision in its pane")
ABSENT = PiState("absent", "CCB's Pi extension is not reporting; restart CCB")


def _autonew():
    path = Path(__file__).resolve().parents[1] / "bin" / "autonew"
    loader = importlib.machinery.SourceFileLoader("autonew_under_test", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class FakePiBackend:
    """Pane backend whose Pi readiness reports come from a script (repeats the last state)."""

    def __init__(self, states: list[PiState] | None = None):
        self.states = list(states or [READY])
        self.sent: list[tuple[str, str]] = []
        self.marker_pane = PANE
        self.markers = {MARKER: PANE, "Codex-marker": "%90", "Record-marker": "%15"}
        self.alive_panes = {PANE, "%90"}
        self.pane_text: str | None = None
        self.pane_pid_value = ""

    def is_alive(self, pane: str) -> bool:
        return pane in self.alive_panes

    def pane_pid(self, _pane: str) -> str:
        return self.pane_pid_value

    def get_text(self, _pane: str) -> str | None:
        return self.pane_text

    def find_pane_by_title_marker(self, marker: str, _cwd: str) -> str:
        if marker == MARKER:
            return self.marker_pane
        return self.markers.get(marker, "")

    def next_state(self) -> PiState:
        if not self.states:
            raise RuntimeError("no state scripted")
        return self.states.pop(0) if len(self.states) > 1 else self.states[0]

    def send_text(self, pane: str, text: str) -> None:
        self.sent.append((pane, text))


def _project(
    tmp_path: Path, *, binding: dict | None = None, write_session: bool = True, launch: bool = True,
) -> Path:
    project = tmp_path / "project"
    (project / ".ccb").mkdir(parents=True)
    session_dir = project / "sessions"
    session_dir.mkdir()
    if write_session:
        header = {"type": "session", "id": SESSION_ID, "cwd": str(project), "version": 3}
        (session_dir / f"2026-11-06T18-00-00.000Z_{SESSION_ID}.jsonl").write_text(json.dumps(header) + "\n")
    data = binding if binding is not None else {
        "active": True, "terminal": "tmux", "work_dir": str(project), "start_dir": str(project),
        "session_id": "launch-1", "pi_session_id": SESSION_ID, "pi_session_dir": str(session_dir),
        "pane_id": PANE, "pane_title_marker": MARKER,
    }
    (project / ".ccb" / ".pi-session").write_text(json.dumps(data), encoding="utf-8")
    if launch:
        # The one live Pi session this project publishes, matching the default binding.
        _write_launch(Path.home(), "launch-1", project, panes=(PANE,))
    return project


def _use_backend(monkeypatch: pytest.MonkeyPatch, backend: FakePiBackend) -> None:
    # pi_comm imports the backend factory lazily, pane_registry binds it at import time.
    monkeypatch.setattr("terminal.get_backend_for_session", lambda _data: backend)
    monkeypatch.setattr("pane_registry.get_backend_for_session", lambda _data: backend)

    def _state(*_args, **_kwargs) -> PiState:
        return backend.next_state()

    def _confirm(*_args, **_kwargs) -> PiState:
        # Mirrors the production rule: a ready first read needs a second, also-ready read.
        first = backend.next_state()
        return first if first.status != "ready" else backend.next_state()

    monkeypatch.setattr("pi_comm.read_pi_state", _state)
    monkeypatch.setattr("pi_comm.confirm_pi_ready", _confirm)


def _unused_pid() -> int:
    """A pid number no task on this host can hold, so the launcher derived from it is dead.

    Linux allocates pids only in 1..pid_max, so `pid_max + 1` can never name a process: the
    deterministic form of the plan's `ai-1794770389-999999` fixture. Without /proc the
    launcher check degrades to bare-pid liveness, and a value past any real pid is dead there
    too.
    """
    try:
        pid_max = int(Path("/proc/sys/kernel/pid_max").read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        pid_max = 999_999
    return pid_max + 1


def _live_launch_id() -> str:
    """A launch id naming THIS test process, so its launcher is provably alive.

    The epoch is the process's own start time, not `time.time()`: `launcher_alive` compares the
    launch-id epoch with the pid's creation time inside a 60 s window, and a long full-suite run
    can put process start minutes behind the wall clock. Deriving the epoch from the process
    makes the True verdict deterministic instead of a race with the clock.
    """
    from launcher_identity import process_start_epoch

    started = process_start_epoch(os.getpid())
    epoch = int(started) if started is not None else int(time.time())
    return f"ai-{epoch}-{os.getpid()}"


def _launch_record(launch_id: str) -> dict:
    path = Path.home() / ".ccb" / "run" / f"ccb-session-{launch_id}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _owner_verdict(launch_id: str):
    """The launcher verdict the gate reads for this fixture: True / False / None."""
    from pane_registry import _registry_owner_alive

    return _registry_owner_alive(_launch_record(launch_id))


def _write_broken_inventory(home: Path, launch_id: str, project: Path) -> None:
    registry = home / ".ccb" / "run"
    registry.mkdir(parents=True, exist_ok=True)
    (registry / f"ccb-session-{launch_id}.json").write_text(json.dumps({
        "ccb_session_id": launch_id, "ccb_project_id": compute_ccb_project_id(project),
        "work_dir": str(project), "updated_at": int(time.time()), "terminal": "tmux",
        "live_sessions": "not-a-list",
    }), encoding="utf-8")


def _write_launch(
    home: Path, launch_id: str, project: Path, *, panes: tuple[str, ...], inventory: bool = True,
    updated_at: int | None = None, terminal: str = "tmux", marker: str = MARKER,
    markers: tuple[str, ...] | None = None,
) -> None:
    registry = home / ".ccb" / "run"
    registry.mkdir(parents=True, exist_ok=True)
    project_id = compute_ccb_project_id(project)
    record = {
        "ccb_session_id": launch_id, "ccb_project_id": project_id, "work_dir": str(project),
        "updated_at": int(time.time()) if updated_at is None else updated_at, "terminal": terminal,
    }
    entry_markers = markers or tuple(marker for _ in panes)
    if inventory:
        record["live_sessions"] = [
            {
                "live_id": f"{launch_id}-pi-{index}", "provider": "pi", "launch_id": launch_id,
                "pane_id": pane, "terminal": terminal, "pane_title_marker": entry_markers[index],
                "work_dir": str(project),
                "ccb_project_id": project_id, "active": True,
            }
            for index, pane in enumerate(panes)
        ]
        record["providers"] = {"pi": {"pane_id": panes[0] if panes else "", "pane_title_marker": entry_markers[0] if entry_markers else marker}}
    else:
        record["providers"] = {
            "codex": {"pane_id": "%90", "pane_title_marker": "Codex-marker"},
            "pi": {"pane_id": panes[0], "pane_title_marker": marker},
        }
    (registry / f"ccb-session-{launch_id}.json").write_text(json.dumps(record), encoding="utf-8")


def _run(monkeypatch: pytest.MonkeyPatch, capsys, project: Path, provider: str = "pi") -> tuple[int, str, str]:
    _autonew()
    monkeypatch.chdir(project)
    code = _autonew().main(["autonew", provider])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_pi_is_a_supported_provider_with_slash_new(capsys) -> None:
    autonew = _autonew()
    assert autonew.PROVIDER_COMMANDS["pi"] == "/new"
    assert autonew.main(["autonew", "--help"]) == 0
    err = capsys.readouterr().err
    assert "gemini, codex, opencode, claude, pi" in err


def test_idle_pi_sends_new_once_and_leaves_the_binding_untouched(monkeypatch, capsys, tmp_path: Path) -> None:
    project = _project(tmp_path)
    backend = FakePiBackend([READY])
    _use_backend(monkeypatch, backend)
    binding = project / ".ccb" / ".pi-session"
    before = hashlib.sha256(binding.read_bytes()).hexdigest()

    code, out, err = _run(monkeypatch, capsys, project)

    assert code == 0
    assert backend.sent == [(PANE, "/new")]
    assert "Sent /new to pi" in out
    assert err == ""
    assert hashlib.sha256(binding.read_bytes()).hexdigest() == before


@pytest.mark.parametrize("state", [BUSY, PROMPT, DRAFT], ids=lambda s: s.status)
def test_non_ready_pi_refuses_with_zero_sends(monkeypatch, capsys, tmp_path: Path, state: PiState) -> None:
    project = _project(tmp_path)
    backend = FakePiBackend([state])
    _use_backend(monkeypatch, backend)

    code, out, err = _run(monkeypatch, capsys, project)

    assert code == 1
    assert backend.sent == []
    assert out == ""
    assert f"Pi pane is {state.status}" in err
    assert "refusing to send /new" in err
    assert len([line for line in err.splitlines() if line.strip()]) == 1


@pytest.mark.parametrize("second_read", [BUSY, PROMPT, DRAFT], ids=lambda s: s.status)
def test_a_second_read_that_is_not_ready_refuses(monkeypatch, capsys, tmp_path: Path, second_read: PiState) -> None:
    project = _project(tmp_path)
    backend = FakePiBackend([READY, second_read])
    _use_backend(monkeypatch, backend)

    code, out, err = _run(monkeypatch, capsys, project)

    assert code == 1
    assert backend.sent == []
    assert "refusing to send /new" in err


def test_a_missing_extension_report_refuses_with_zero_sends(monkeypatch, capsys, tmp_path: Path) -> None:
    project = _project(tmp_path)
    backend = FakePiBackend([ABSENT])
    _use_backend(monkeypatch, backend)

    code, out, err = _run(monkeypatch, capsys, project)

    assert code == 1
    assert backend.sent == []
    assert "Pi pane is absent: CCB's Pi extension is not reporting; restart CCB" in err
    assert "refusing to send /new" in err


def test_two_live_pi_sessions_in_one_launch_refuse(monkeypatch, capsys, tmp_path: Path) -> None:
    project = _project(tmp_path, launch=False)
    _write_launch(Path.home(), "launch-a", project, panes=(PANE, "%78"), markers=(MARKER, "Record-marker-1"))
    backend = FakePiBackend([READY])
    backend.markers["Record-marker-1"] = "%78"
    backend.alive_panes = {PANE, "%78"}
    _use_backend(monkeypatch, backend)

    code, out, err = _run(monkeypatch, capsys, project)

    assert code == 1
    assert backend.sent == []
    assert "2 live Pi sessions for this project" in err


def test_two_launches_for_the_project_refuse(monkeypatch, capsys, tmp_path: Path) -> None:
    project = _project(tmp_path, launch=False)
    _write_launch(Path.home(), "launch-a", project, panes=(PANE,))
    _write_launch(Path.home(), "launch-b", project, panes=("%79",), marker="Record-marker-1")
    backend = FakePiBackend([READY])
    backend.markers["Record-marker-1"] = "%79"
    backend.alive_panes = {PANE, "%79"}
    _use_backend(monkeypatch, backend)

    code, out, err = _run(monkeypatch, capsys, project)

    assert code == 1
    assert backend.sent == []
    assert "2 live Pi sessions for this project" in err


def test_broken_pi_inventory_refuses(monkeypatch, capsys, tmp_path: Path) -> None:
    project = _project(tmp_path, launch=False)
    registry = Path.home() / ".ccb" / "run"
    registry.mkdir(parents=True, exist_ok=True)
    (registry / "ccb-session-launch-broken.json").write_text(json.dumps({
        "ccb_session_id": "launch-broken", "ccb_project_id": compute_ccb_project_id(project),
        "work_dir": str(project), "updated_at": int(time.time()), "terminal": "tmux",
        "live_sessions": "not-a-list",
    }))
    backend = FakePiBackend([READY])
    _use_backend(monkeypatch, backend)

    code, out, err = _run(monkeypatch, capsys, project)

    assert code == 1
    assert backend.sent == []
    assert "broken Pi inventory" in err


@pytest.mark.parametrize("case", ["inactive", "incomplete-binding", "marker-mismatch", "missing-binding"])
def test_unverifiable_destination_refuses(monkeypatch, capsys, tmp_path: Path, case: str) -> None:
    binding = {
        "active": True, "terminal": "tmux", "work_dir": str(tmp_path), "start_dir": str(tmp_path),
        "session_id": "launch-1", "pi_session_id": SESSION_ID,
        "pi_session_dir": str(tmp_path / "project" / "sessions"), "pane_id": PANE,
        "pane_title_marker": MARKER,
    }
    if case == "inactive":
        binding["active"] = False
    elif case == "incomplete-binding":
        binding.pop("pi_session_id")
        binding.pop("pi_session_dir")
    project = _project(tmp_path, binding=binding)
    backend = FakePiBackend([READY])
    if case == "marker-mismatch":
        backend.marker_pane = "%99"
    _use_backend(monkeypatch, backend)
    if case == "missing-binding":
        (project / ".ccb" / ".pi-session").unlink()

    code, out, err = _run(monkeypatch, capsys, project)

    assert code == 1
    assert backend.sent == []
    assert "[ERROR] pi: " in err


def test_codex_without_rollout_binding_sends_new(monkeypatch, capsys, tmp_path: Path) -> None:
    """Replaces test_codex_path_is_unchanged_and_still_sends_blindly knowingly.

    Codex now checks its bound rollout for a running turn, but an unknown binding
    (no rollout) is still the old blind-send path.
    """
    project = _project(tmp_path)
    _write_launch(Path.home(), "launch-a", project, panes=(PANE,), inventory=False)
    backend = FakePiBackend([BUSY])
    _use_backend(monkeypatch, backend)
    module = _autonew()
    monkeypatch.chdir(project)

    code = module.main(["autonew", "codex"])
    captured = capsys.readouterr()

    assert code == 0
    assert backend.sent == [("%90", "/new")]
    assert "Sent /new to codex" in captured.out


def _codex_rows(task_started: bool = True, turn_aborted: bool = True) -> list[dict]:
    rows = []
    if task_started:
        rows.append({
            "timestamp": "2026-12-20T19:38:44.862Z",
            "ordinal": 1,
            "type": "event_msg",
            "payload": {
                "type": "task_started",
                "turn_attribution": {
                    "turn_id": "01a294f6-b0fa-7be3-a55f-591d7e1419af",
                    "turn_trigger": "user",
                    "parent_turn_id": None,
                    "initiating_agent_path": None,
                    "root_turn_id": "01a294f6-b0fa-7be3-a55f-591d7e1419af",
                },
                "turn_id": "01a294f6-b0fa-7be3-a55f-591d7e1419af",
                "root_turn_id": "01a294f6-b0fa-7be3-a55f-591d7e1419af",
            },
        })
    if turn_aborted:
        rows.append({
            "timestamp": "2026-12-20T19:38:48.995Z",
            "ordinal": 18,
            "type": "event_msg",
            "payload": {
                "type": "turn_aborted",
                "root_turn_id": "01a294f6-b0fa-7be3-a55f-591d7e1419af",
                "turn_id": "01a294f6-b0fa-7be3-a55f-591d7e1419af",
                "reason": "interrupted",
                "started_at": 1797795524,
                "completed_at": 1797795528,
                "duration_ms": 4133,
            },
        })
    return rows


def _write_codex_rollout(tmp_path: Path, rows: list[dict]) -> Path:
    path = tmp_path / "rollout.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def _bind_codex_rollout(project: Path, launch_id: str, rollout: Path, *, via_session_file: bool = True) -> None:
    registry = Path.home() / ".ccb" / "run" / f"ccb-session-{launch_id}.json"
    record = json.loads(registry.read_text(encoding="utf-8"))
    entry = record["providers"]["codex"]
    if via_session_file:
        session_file = project / ".ccb" / ".codex-session"
        session_file.write_text(
            json.dumps({"codex_session_path": str(rollout), "active": True}),
            encoding="utf-8",
        )
        entry["session_file"] = str(session_file)
    else:
        entry["codex_session_path"] = str(rollout)
    registry.write_text(json.dumps(record), encoding="utf-8")


def _run_codex(monkeypatch, capsys, project: Path, backend: FakePiBackend, *, module=None):
    _use_backend(monkeypatch, backend)
    module = module or _autonew()
    monkeypatch.setattr(module, "get_backend_for_session", lambda _data: backend)
    monkeypatch.chdir(project)
    code = module.main(["autonew", "codex"])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_codex_busy_refuses_without_typing(monkeypatch, capsys, tmp_path: Path) -> None:
    project = _project(tmp_path)
    rollout = _write_codex_rollout(tmp_path, _codex_rows(turn_aborted=False))
    _write_launch(Path.home(), "launch-a", project, panes=(PANE,), inventory=False)
    _bind_codex_rollout(project, "launch-a", rollout, via_session_file=True)
    backend = FakePiBackend([BUSY])
    backend.pane_pid_value = "1318465"
    module = _autonew()
    monkeypatch.setattr(module, "process_start_epoch", lambda _pid: 0.0, raising=False)

    code, out, err = _run_codex(monkeypatch, capsys, project, backend, module=module)

    assert code == 1, err
    assert backend.sent == []
    assert out == ""
    assert "Codex is working" in err


def test_codex_turn_aborted_allows_reset(monkeypatch, capsys, tmp_path: Path) -> None:
    project = _project(tmp_path)
    rollout = _write_codex_rollout(tmp_path, _codex_rows(turn_aborted=True))
    _write_launch(Path.home(), "launch-a", project, panes=(PANE,), inventory=False)
    _bind_codex_rollout(project, "launch-a", rollout, via_session_file=True)
    backend = FakePiBackend([READY])
    backend.pane_pid_value = "1318465"
    module = _autonew()
    monkeypatch.setattr(module, "process_start_epoch", lambda _pid: 0.0, raising=False)

    code, out, err = _run_codex(monkeypatch, capsys, project, backend, module=module)

    assert code == 0, err
    assert backend.sent == [("%90", "/new")]
    assert "Sent /new to codex" in out


def test_codex_stale_task_started_older_than_pane_process_is_ignored(monkeypatch, capsys, tmp_path: Path) -> None:
    project = _project(tmp_path)
    rollout = _write_codex_rollout(tmp_path, _codex_rows(turn_aborted=False))
    _write_launch(Path.home(), "launch-a", project, panes=(PANE,), inventory=False)
    _bind_codex_rollout(project, "launch-a", rollout, via_session_file=False)
    backend = FakePiBackend([READY])
    backend.pane_pid_value = "1318465"
    module = _autonew()
    # The pane process started after the recorded task_started timestamp.
    monkeypatch.setattr(module, "process_start_epoch", lambda _pid: 1900000000.0, raising=False)

    code, out, err = _run_codex(monkeypatch, capsys, project, backend, module=module)

    assert code == 0, err
    assert backend.sent == [("%90", "/new")]


def test_codex_empty_rollout_is_unknown_and_sends(monkeypatch, capsys, tmp_path: Path) -> None:
    project = _project(tmp_path)
    rollout = _write_codex_rollout(tmp_path, [])
    _write_launch(Path.home(), "launch-a", project, panes=(PANE,), inventory=False)
    _bind_codex_rollout(project, "launch-a", rollout, via_session_file=True)
    backend = FakePiBackend([READY])
    module = _autonew()

    code, out, err = _run_codex(monkeypatch, capsys, project, backend, module=module)

    assert code == 0, err
    assert backend.sent == [("%90", "/new")]


def test_codex_refusal_line_appearing_after_send_is_reported(monkeypatch, capsys, tmp_path: Path) -> None:
    project = _project(tmp_path)
    _write_launch(Path.home(), "launch-a", project, panes=(PANE,), inventory=False)
    refusal = "\u25a0 '/new' is disabled while a task is in progress.\n"

    class _RefusingBackend(FakePiBackend):
        def get_text(self, _pane: str) -> str | None:
            return refusal if self.sent else "ready\n"

    backend = _RefusingBackend([READY])
    module = _autonew()
    module.CODEX_REFUSAL_WAIT_S = 0.2

    code, out, err = _run_codex(monkeypatch, capsys, project, backend, module=module)

    assert code == 1
    assert backend.sent == [("%90", "/new")]
    assert "Codex refused /new: a task is in progress" in err
    assert "Sent /new" not in out


def test_codex_pre_existing_refusal_line_not_counted_as_new(monkeypatch, capsys, tmp_path: Path) -> None:
    project = _project(tmp_path)
    _write_launch(Path.home(), "launch-a", project, panes=(PANE,), inventory=False)
    refusal = "\u25a0 '/new' is disabled while a task is in progress.\n"

    class _StaleLineBackend(FakePiBackend):
        def get_text(self, _pane: str) -> str | None:
            return refusal

    backend = _StaleLineBackend([READY])
    module = _autonew()
    module.CODEX_REFUSAL_WAIT_S = 0.01

    code, out, err = _run_codex(monkeypatch, capsys, project, backend, module=module)

    assert code == 0
    assert "Sent /new to codex" in out


def test_codex_busy_check_and_send_hold_the_injection_lock(monkeypatch, capsys, tmp_path: Path) -> None:
    import pane_lock

    project = _project(tmp_path)
    rollout = _write_codex_rollout(tmp_path, _codex_rows(turn_aborted=False))
    _write_launch(Path.home(), "launch-a", project, panes=(PANE,), inventory=False)
    _bind_codex_rollout(project, "launch-a", rollout, via_session_file=True)
    backend = FakePiBackend([READY])
    backend.pane_pid_value = "1318465"
    module = _autonew()
    monkeypatch.setattr(module, "process_start_epoch", lambda _pid: 0.0, raising=False)
    entered: list[str] = []

    @contextlib.contextmanager
    def _spy_lock(_backend, pane_id, _timeout):
        entered.append(pane_id)
        yield

    monkeypatch.setattr(pane_lock, "pane_injection_lock", _spy_lock)

    code, out, err = _run_codex(monkeypatch, capsys, project, backend, module=module)

    assert code == 1
    assert entered == ["%90"]
    assert backend.sent == []


def test_codex_record_changed_inside_lock_refuses(monkeypatch, capsys, tmp_path: Path) -> None:
    project = _project(tmp_path)
    _write_launch(Path.home(), "launch-a", project, panes=(PANE,), inventory=False)
    backend = FakePiBackend([READY])
    _use_backend(monkeypatch, backend)
    module = _autonew()
    monkeypatch.chdir(project)
    registry = Path.home() / ".ccb" / "run" / "ccb-session-launch-a.json"
    original = json.loads(registry.read_text(encoding="utf-8"))
    changed = json.loads(json.dumps(original))
    changed["ccb_session_id"] = "launch-b"
    calls = {"n": 0}

    def _load(_project_id, _provider):
        calls["n"] += 1
        return original if calls["n"] == 1 else changed

    monkeypatch.setattr(module, "load_registry_by_project_id", _load)

    code = module.main(["autonew", "codex"])
    captured = capsys.readouterr()

    assert code == 1
    assert backend.sent == []
    assert "changed" in captured.err or "no longer available" in captured.err


def test_no_live_pi_session_refuses(monkeypatch, capsys, tmp_path: Path) -> None:
    project = _project(tmp_path, launch=False)
    backend = FakePiBackend([READY])
    _use_backend(monkeypatch, backend)

    code, out, err = _run(monkeypatch, capsys, project)

    assert code == 1
    assert backend.sent == []
    assert "no live Pi session for this project" in err


def test_empty_inventory_refuses(monkeypatch, capsys, tmp_path: Path) -> None:
    project = _project(tmp_path, launch=False)
    _write_launch(Path.home(), "launch-1", project, panes=())
    backend = FakePiBackend([READY])
    _use_backend(monkeypatch, backend)

    code, out, err = _run(monkeypatch, capsys, project)

    assert code == 1
    assert backend.sent == []
    assert "no live Pi session for this project" in err


def test_counted_session_on_another_pane_than_the_binding_refuses(monkeypatch, capsys, tmp_path: Path) -> None:
    binding = {
        "active": True, "terminal": "tmux", "work_dir": str(tmp_path), "start_dir": str(tmp_path),
        "session_id": "launch-1", "pi_session_id": SESSION_ID,
        "pi_session_dir": str(tmp_path / "project" / "sessions"), "pane_id": "%99",
        "pane_title_marker": MARKER,
    }
    project = _project(tmp_path, binding=binding, launch=False)
    _write_launch(Path.home(), "launch-1", project, panes=("%15",), marker="Record-marker")
    backend = FakePiBackend([READY])
    backend.marker_pane = "%99"
    backend.alive_panes = {PANE, "%99", "%15"}
    _use_backend(monkeypatch, backend)

    code, out, err = _run(monkeypatch, capsys, project)

    assert code == 1
    assert backend.sent == []
    assert "live pane %15 is not binding pane %99" in err


def test_record_from_a_different_launch_refuses(monkeypatch, capsys, tmp_path: Path) -> None:
    project = _project(tmp_path, launch=False)
    _write_launch(Path.home(), "launch-2", project, panes=(PANE,))
    backend = FakePiBackend([READY])
    _use_backend(monkeypatch, backend)

    code, out, err = _run(monkeypatch, capsys, project)

    assert code == 1
    assert backend.sent == []
    assert "is not binding launch launch-1" in err


def test_record_from_a_different_terminal_backend_refuses(monkeypatch, capsys, tmp_path: Path) -> None:
    project = _project(tmp_path, launch=False)
    _write_launch(Path.home(), "launch-1", project, panes=(PANE,), terminal="wezterm")
    backend = FakePiBackend([READY])
    _use_backend(monkeypatch, backend)

    code, out, err = _run(monkeypatch, capsys, project)

    assert code == 1
    assert backend.sent == []
    assert "is not binding terminal tmux" in err


def test_stale_record_is_not_counted(monkeypatch, capsys, tmp_path: Path) -> None:
    project = _project(tmp_path, launch=False)
    _write_launch(Path.home(), "launch-1", project, panes=(PANE,), updated_at=int(time.time()) - 30 * 24 * 60 * 60)
    backend = FakePiBackend([READY])
    _use_backend(monkeypatch, backend)

    code, out, err = _run(monkeypatch, capsys, project)

    assert code == 1
    assert backend.sent == []
    assert "no live Pi session for this project" in err


def test_dead_pane_record_is_not_counted(monkeypatch, capsys, tmp_path: Path) -> None:
    # The ratifier's repro: two dead records used to count as two live sessions.
    project = _project(tmp_path, launch=False)
    _write_launch(Path.home(), "launch-a", project, panes=("%15",))
    _write_launch(Path.home(), "launch-b", project, panes=("%16",))
    backend = FakePiBackend([READY])
    backend.alive_panes = {PANE}
    _use_backend(monkeypatch, backend)

    code, out, err = _run(monkeypatch, capsys, project)

    assert code == 1
    assert backend.sent == []
    assert "no live Pi session for this project" in err
    assert "2 live Pi sessions" not in err


@pytest.mark.parametrize("decoy", ["stale", "dead-pane"])
def test_one_live_session_survives_an_unqualified_record(monkeypatch, capsys, tmp_path: Path, decoy: str) -> None:
    project = _project(tmp_path)
    dead_pane = "%16"
    _write_launch(
        Path.home(), "launch-decoy", project, panes=(dead_pane if decoy == "dead-pane" else PANE,),
        updated_at=int(time.time()) - 30 * 24 * 60 * 60 if decoy == "stale" else None,
    )
    backend = FakePiBackend([READY])
    _use_backend(monkeypatch, backend)

    code, out, err = _run(monkeypatch, capsys, project)

    assert code == 0
    assert backend.sent == [(PANE, "/new")]
    assert err == ""


def test_dead_launches_on_a_reused_pane_are_not_counted(monkeypatch, tmp_path: Path) -> None:
    """2026-11-18: the tmux server restarted, so old records now hold the live pane's id.

    Both record shapes are covered — an inventory record and a legacy providers-map record —
    and each fixture's launcher verdict is asserted, so the count cannot pass by accident.
    """
    from pi_comm import live_pi_sessions

    dead_pid = _unused_pid()
    inventory_stale = f"ai-1794770389-{dead_pid}"
    legacy_stale = f"ai-1794827454-{dead_pid}"
    survivor = _live_launch_id()
    project = _project(tmp_path, launch=False)
    _write_launch(Path.home(), inventory_stale, project, panes=(PANE,))
    _write_launch(Path.home(), legacy_stale, project, panes=(PANE,), inventory=False)
    _write_launch(Path.home(), survivor, project, panes=(PANE,))
    backend = FakePiBackend([READY])
    _use_backend(monkeypatch, backend)

    assert _owner_verdict(inventory_stale) is False
    assert _owner_verdict(legacy_stale) is False
    assert _owner_verdict(survivor) is True

    sessions, error = live_pi_sessions(compute_ccb_project_id(project))

    assert error == ""
    assert [(s.launch_id, s.pane_id, s.terminal) for s in sessions] == [(survivor, PANE, "tmux")]


def test_a_record_without_launch_identity_is_still_counted(monkeypatch, tmp_path: Path) -> None:
    """A record whose launcher pid cannot be derived keeps today's behaviour (verdict None)."""
    from pi_comm import live_pi_sessions

    project = _project(tmp_path)
    backend = FakePiBackend([READY])
    _use_backend(monkeypatch, backend)

    assert _owner_verdict("launch-1") is None

    sessions, error = live_pi_sessions(compute_ccb_project_id(project))

    assert error == ""
    assert [(s.launch_id, s.pane_id, s.terminal) for s in sessions] == [("launch-1", PANE, "tmux")]


def test_a_record_whose_launcher_still_runs_is_counted(monkeypatch, tmp_path: Path) -> None:
    """The gate only excludes proven-dead launchers, never a live one."""
    from pi_comm import live_pi_sessions

    survivor = _live_launch_id()
    project = _project(tmp_path, launch=False)
    _write_launch(Path.home(), survivor, project, panes=(PANE,))
    backend = FakePiBackend([READY])
    _use_backend(monkeypatch, backend)

    assert _owner_verdict(survivor) is True

    sessions, error = live_pi_sessions(compute_ccb_project_id(project))

    assert error == ""
    assert [(s.launch_id, s.pane_id) for s in sessions] == [(survivor, PANE)]


@pytest.mark.parametrize("launcher", ["dead", "unknown"], ids=["dead-launcher", "unknown-owner"])
def test_broken_inventory_blocks_only_when_its_launcher_may_be_live(
    monkeypatch, capsys, tmp_path: Path, launcher: str,
) -> None:
    """The owner gate runs before the inventory check: a dead launch cannot refuse on it."""
    from pi_comm import live_pi_sessions

    project = _project(tmp_path, launch=False)
    launch_id = f"ai-1795036347-{_unused_pid()}" if launcher == "dead" else "launch-broken"
    _write_broken_inventory(Path.home(), launch_id, project)
    backend = FakePiBackend([READY])
    _use_backend(monkeypatch, backend)

    sessions, error = live_pi_sessions(compute_ccb_project_id(project))
    code, out, err = _run(monkeypatch, capsys, project)

    assert code == 1
    assert backend.sent == []
    if launcher == "dead":
        assert _owner_verdict(launch_id) is False
        assert (sessions, error) == ((), "")
        assert "broken Pi inventory" not in err
        assert "no live Pi session for this project" in err
    else:
        assert _owner_verdict(launch_id) is None
        assert "broken Pi inventory" in error
        assert "broken Pi inventory" in err


def test_autonew_pi_sends_once_although_dead_launches_share_the_live_pane(
    monkeypatch, capsys, tmp_path: Path,
) -> None:
    """The production flip (amendment 7), with the binding on the SURVIVING launch.

    Pre-fix, this test fails exactly as the incident did: `live_pi_sessions` reports 3 sessions
    and autonew sends nothing with "3 live Pi sessions for this project". Post-fix it sends once
    to the surviving pane.
    """
    from pi_comm import live_pi_sessions

    dead_pid = _unused_pid()
    survivor = _live_launch_id()
    binding = {
        "active": True, "terminal": "tmux", "work_dir": str(tmp_path / "project"),
        "start_dir": str(tmp_path / "project"), "session_id": survivor,
        "pi_session_id": SESSION_ID, "pi_session_dir": str(tmp_path / "project" / "sessions"),
        "pane_id": PANE, "pane_title_marker": MARKER,
    }
    project = _project(tmp_path, binding=binding, launch=False)
    _write_launch(Path.home(), f"ai-1794770389-{dead_pid}", project, panes=(PANE,))
    _write_launch(Path.home(), f"ai-1794827454-{dead_pid}", project, panes=(PANE,))
    _write_launch(Path.home(), survivor, project, panes=(PANE,))
    backend = FakePiBackend([READY])
    _use_backend(monkeypatch, backend)

    assert _owner_verdict(f"ai-1794770389-{dead_pid}") is False
    assert _owner_verdict(f"ai-1794827454-{dead_pid}") is False
    assert _owner_verdict(survivor) is True

    sessions, error = live_pi_sessions(compute_ccb_project_id(project))

    assert error == ""
    assert [(s.launch_id, s.pane_id) for s in sessions] == [(survivor, PANE)]

    code, out, err = _run(monkeypatch, capsys, project)

    assert "3 live Pi sessions for this project" not in err
    assert code == 0
    assert backend.sent == [(PANE, "/new")]
    assert err == ""


def test_live_pi_sessions_reports_only_qualified_entries(monkeypatch, tmp_path: Path) -> None:
    from pi_comm import live_pi_sessions

    project = _project(tmp_path)
    _write_launch(Path.home(), "launch-stale", project, panes=(PANE,), updated_at=int(time.time()) - 30 * 24 * 60 * 60)
    _write_launch(Path.home(), "launch-dead", project, panes=("%16",))
    backend = FakePiBackend([READY])
    backend.alive_panes = {PANE}
    _use_backend(monkeypatch, backend)

    sessions, error = live_pi_sessions(compute_ccb_project_id(project))

    assert error == ""
    assert [(s.launch_id, s.pane_id, s.terminal) for s in sessions] == [("launch-1", PANE, "tmux")]


@pytest.mark.parametrize("args", [["pi", "--help"], ["codex", "-h"], ["--help", "pi"]])
def test_help_anywhere_prints_usage_and_sends_nothing(monkeypatch, capsys, tmp_path: Path, args) -> None:
    project = _project(tmp_path)
    _write_launch(Path.home(), "launch-a", project, panes=(PANE,), inventory=False)
    backend = FakePiBackend([READY])
    _use_backend(monkeypatch, backend)
    monkeypatch.chdir(project)

    code = _autonew().main(["autonew", *args])

    assert code == 0
    assert backend.sent == []
    assert "Usage: autonew <provider>" in capsys.readouterr().err


@pytest.mark.parametrize("provider", ["pi", "codex"])
def test_extra_arguments_refuse_and_send_nothing(monkeypatch, capsys, tmp_path: Path, provider: str) -> None:
    project = _project(tmp_path)
    _write_launch(Path.home(), "launch-a", project, panes=(PANE,), inventory=False)
    backend = FakePiBackend([READY])
    _use_backend(monkeypatch, backend)
    monkeypatch.chdir(project)

    code = _autonew().main(["autonew", provider, "now"])

    assert code == 1
    assert backend.sent == []
    assert "Unexpected arguments: now" in capsys.readouterr().err
