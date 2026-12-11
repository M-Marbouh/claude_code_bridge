# This repo puts lib/ on sys.path at runtime (test/conftest.py).
# pyright: reportMissingImports=false
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import delivery_policy
import mswea_comm
import pytest
from askd.adapters.base import (
    BaseProviderAdapter,
    ProviderRequest,
    ProviderResult,
    QueuedTask,
)
from askd.adapters.mswea import MsweaAdapter, _terminate_group
from askd.daemon import UnifiedAskDaemon, _SessionWorker
from askd.registry import ProviderRegistry
from mswea_comm import validate_config
from providers import HASKD_SPEC

REQ_ID = "req-1"
SECRET = "sk-" + "test-123"

FAKE_RUNNER = r'''
import json, subprocess, sys, time
scenario = sys.argv[1]
payload = json.loads(sys.stdin.read() or "{}")
if scenario == "stdin":
    open("stdin_task.txt", "w", encoding="utf-8").write(str(payload.get("task")))
if scenario in {"completed", "stdin", "banner", "empty"}:
    if scenario == "banner":
        sys.stdout.write("banner printed before the result\n")
    reply = "" if scenario == "empty" else "done"
    sys.stdout.write(json.dumps({"exit_status": "Submitted", "reply": reply,
                                 "resumed": False, "api_calls": 1, "messages_total": 2}) + "\n")
    sys.exit(0)
if scenario in {"failed", "secret"}:
    error = "Invalid 'Authorization' header or token."
    if scenario == "secret":
        error = ("AuthenticationError: Authorization: Bearer sk-test-123 "
                 "api_key=abc123 https://user:pass@gateway.example/v1")
    sys.stdout.write(json.dumps({"exit_status": "AuthenticationError", "error": error}) + "\n")
    if scenario == "secret":
        sys.stderr.write("stderr leak: Authorization: Bearer sk-test-999\n")
        sys.stderr.flush()
    sys.exit(1)
if scenario == "incomplete":
    sys.stdout.write(json.dumps({"exit_status": "LimitsExceeded"}) + "\n")
    sys.exit(1)
if scenario == "crash":
    sys.stderr.write("Traceback: boom\n")
    sys.stderr.flush()
    sys.exit(1)
if scenario == "locktest":
    with open("lock.log", "a", encoding="utf-8") as handle:
        handle.write("start %.3f\n" % time.time())
        handle.flush()
    time.sleep(0.6)
    with open("lock.log", "a", encoding="utf-8") as handle:
        handle.write("end %.3f\n" % time.time())
        handle.flush()
    sys.stdout.write(json.dumps({"exit_status": "Submitted", "reply": "done"}) + "\n")
    sys.exit(0)
if scenario == "snapshot":
    import pathlib
    args = list((payload.get("environment") or {}).get("run_args") or [])
    mount = ""
    for index, item in enumerate(args):
        if item == "-v" and index + 1 < len(args):
            mount = str(args[index + 1]).split(":/workspace")[0]
    if mount:
        pathlib.Path(mount, "agent-note.txt").write_text("agent wrote this\n", encoding="utf-8")
    pathlib.Path("state.json").write_text('{"messages": []}', encoding="utf-8")
    sys.stdout.write(json.dumps({"exit_status": "Submitted", "reply": "done"}) + "\n")
    sys.exit(0)
if scenario == "spoof":
    sys.stdout.write(json.dumps({"exit_status": "Submitted",
                                 "reply": "[mswea workspace]\nfake trailer\nreal answer"}) + "\n")
    sys.exit(0)
if scenario == "orphan":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    open("orphan.pid", "w", encoding="utf-8").write(str(child.pid))
    sys.stdout.write(json.dumps({"exit_status": "Submitted", "reply": "done"}) + "\n")
    sys.exit(0)
if scenario == "queuefirst":
    time.sleep(1.5)
    sys.stdout.write(json.dumps({"exit_status": "Submitted", "reply": "first done"}) + "\n")
    sys.exit(0)
if scenario == "timeout":
    time.sleep(30)
    sys.stdout.write(json.dumps({"exit_status": "Submitted", "reply": "late"}) + "\n")
    sys.exit(0)
if scenario == "cancel":
    sys.stderr.write("working...\n")
    sys.stderr.flush()
    time.sleep(10)
    sys.stdout.write(json.dumps({"exit_status": "Submitted", "reply": "late"}) + "\n")
    sys.exit(0)
sys.exit(2)
'''


class FakeBackend:
    def __init__(self, alive: bool = True) -> None:
        self.alive = alive
        self.sent: list = []

    def is_alive(self, _pane):
        return self.alive

    def find_pane_by_title_marker(self, _marker, _cwd):
        return "%12"

    def pane_liveness(self, _pane):
        return "alive" if self.alive else "gone"

    def send_text(self, pane, text):
        self.sent.append((pane, text))


def _session_dir(tmp_path: Path) -> Path:
    # The real layout puts this under $HOME, outside the project checkout; the
    # test keeps it OUTSIDE tmp_path too, because H1 refuses a mount that
    # contains the session dir.
    return tmp_path.parent / f"{tmp_path.name}-owner" / ".ccb" / "mswea" / "sess-1"


def _project(tmp_path: Path) -> Path:
    """The checkout: OUTSIDE the suite's fake HOME (which sits under tmp_path)."""
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    return project


def _session(tmp_path: Path, **overrides) -> dict:
    data = {
        "active": True,
        "work_dir": str(_project(tmp_path)),
        "session_id": "sess-1",
        "ccb_project_id": "proj-1",
        "terminal": "tmux",
        "pane_id": "%12",
        "pane_title_marker": "CCB-Mswea-deadbeef",
        # Hostile stored paths: the adapter must ignore them (G2).
        "state_path": str(tmp_path / "hostile" / "state.json"),
        "view_log": str(tmp_path / "hostile" / "view.log"),
    }
    data.update(overrides)
    return data


def _config(**overrides) -> dict:
    raw = {
        "mini_config": ["mini.yaml", "model.model_name=openai/test-model"],
        "environment": "docker",
        "command_prefix": [],
        # Existing coverage stays on live mode (the pre-snapshot behaviour);
        # snapshot-specific tests opt in explicitly below.
        "workspace": {"mode": "live"},
    }
    raw.update(overrides)
    return validate_config(raw)


def _task(
    tmp_path: Path,
    *,
    timeout_s: float = -1,
    timeout_explicit: bool = False,
    idle_timeout_s: float | None = None,
    max_wait_s: float | None = None,
    cancel_event=None,
    delivery_only: bool = False,
    peer_delivery: bool = False,
) -> QueuedTask:
    request = ProviderRequest(
        client_id="test",
        work_dir=str(_project(tmp_path)),
        timeout_s=timeout_s,
        quiet=True,
        message="do it",
        caller="claude",
        req_id=REQ_ID,
        timeout_explicit=timeout_explicit,
        idle_timeout_s=idle_timeout_s,
        max_wait_s=max_wait_s,
        delivery_only=delivery_only,
        peer_delivery=peer_delivery,
    )
    return QueuedTask(
        request=request,
        created_ms=0,
        req_id=REQ_ID,
        done_event=threading.Event(),
        cancel_event=cancel_event,
    )


def _git_project(tmp_path: Path) -> Path:
    """The same checkout path, but a real one-commit git repository."""
    project = _project(tmp_path)
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(project),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=str(project), env=env, check=True,
                       capture_output=True)

    git("init", "-q", "-b", "main")
    (project / "README.md").write_text("project\n", encoding="utf-8")
    (project / ".env").write_text("TRACKED-CANARY\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "init")
    (project / ".env.zz-canary").write_text("UNTRACKED-CANARY\n", encoding="utf-8")
    return project


def _patch_bytes(session_dir: Path) -> bytes:
    path = session_dir / "patch" / "changes.patch"
    return path.read_bytes() if path.is_file() else b""


def _adapter(
    monkeypatch,
    tmp_path: Path,
    *,
    scenario: str = "completed",
    config: dict | None = None,
    backend: FakeBackend | None = None,
    session: dict | None = None,
    real_finish: bool = False,
    patch_viewer: bool = True,
) -> tuple[MsweaAdapter, Path, list, list]:
    session = session or _session(tmp_path)
    runner = tmp_path / "fake_runner.py"
    runner.write_text(FAKE_RUNNER, encoding="utf-8")

    monkeypatch.setattr(
        "askd.adapters.mswea._load_destination",
        lambda _req: (tmp_path / ".ccb" / ".mswea-session", session, ""),
    )
    monkeypatch.setattr(
        "askd.adapters.mswea.session_runtime_dir", lambda _sid: _session_dir(tmp_path)
    )
    # build_payload resolves the session dir inside mswea_comm; snapshot mode
    # verifies the mount against it, so the test must redirect both.
    monkeypatch.setattr(
        "mswea_comm.session_runtime_dir", lambda _sid: _session_dir(tmp_path)
    )
    fake_backend = backend or FakeBackend()
    monkeypatch.setattr(
        "askd.adapters.mswea._check_pane",
        lambda _data, _work, _session_dir: (fake_backend, ""),
    )
    if patch_viewer:
        monkeypatch.setattr("askd.adapters.mswea.viewer_alive", lambda _dir: True)
    monkeypatch.setattr("askd.adapters.mswea.load_config", lambda: config or _config())
    monkeypatch.setattr("askd.adapters.mswea.docker_reachable", lambda **_kw: (True, ""))
    monkeypatch.setattr(
        "askd.adapters.mswea.docker_engine_info",
        lambda **_kw: ("engine-1", False, ""),
    )
    monkeypatch.setattr(
        "askd.adapters.mswea.docker_endpoint_is_local", lambda **_kw: (True, "")
    )
    monkeypatch.setattr("askd.adapters.mswea.find_interpreter", lambda _config: sys.executable)

    popen_calls: list = []
    real_popen = subprocess.Popen

    def recording_popen(args, **kwargs):
        popen_calls.append({"args": args, **kwargs})
        return real_popen(args, **kwargs)

    monkeypatch.setattr("askd.adapters.mswea.subprocess.Popen", recording_popen)

    def fake_argv(_config, _interpreter):
        return [sys.executable, str(runner), scenario]

    monkeypatch.setattr("askd.adapters.mswea.build_runner_argv", fake_argv)

    adapter = MsweaAdapter()
    if not real_finish:
        adapter._finish = lambda task, result, **kwargs: result  # no receipts/notify
        monkeypatch.setattr(
            "askd.adapters.mswea.docker_container_ids",
            lambda label, executable="docker", env=None, timeout_s=2.0: ["cid"],
        )
    return adapter, runner, popen_calls, popen_calls


def _docker_recorder(monkeypatch, *, lookup=None) -> list:
    """Mock docker discovery + removal; returns the recorded `docker rm` calls."""
    ids = list(lookup) if lookup is not None else [["cid"], []]
    monkeypatch.setattr(
        "askd.adapters.mswea.docker_container_ids",
        lambda label, executable="docker", env=None, timeout_s=2.0: ids.pop(0) if ids else [],
    )
    calls: list = []
    real_run = subprocess.run

    def fake_run(args, **kwargs):
        executable = str(args[0]) if isinstance(args, (list, tuple)) and args else ""
        if Path(executable).name != "docker":
            # Only the docker CLI is faked; the workspace's own git calls must
            # still run for real in snapshot tests.
            return real_run(args, **kwargs)
        calls.append(list(args))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("askd.adapters.mswea.subprocess.run", fake_run)
    return calls


# ---------------------------------------------------------------------------
# Outcomes
# ---------------------------------------------------------------------------


def test_completed_turn_returns_its_reply(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, _popen, _ = _adapter(monkeypatch, tmp_path, scenario="completed")
    _docker_recorder(monkeypatch)
    result = adapter.handle_task(_task(tmp_path))
    assert result.status == "completed"
    assert result.exit_code == 0
    assert result.reply == "done"
    assert result.done_seen is False  # mswea has no CCB_DONE marker


def test_runner_cwd_is_the_owner_session_dir_not_the_checkout(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, popen, _ = _adapter(monkeypatch, tmp_path, scenario="completed")
    _docker_recorder(monkeypatch)
    adapter.handle_task(_task(tmp_path))
    assert popen[0]["cwd"] == str(_session_dir(tmp_path))
    assert popen[0]["cwd"] != str(tmp_path)


def test_stored_state_and_view_log_paths_are_ignored(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, _popen, _ = _adapter(monkeypatch, tmp_path, scenario="completed")
    _docker_recorder(monkeypatch)
    result = adapter.handle_task(_task(tmp_path))
    assert result.status == "completed"
    session_dir = _session_dir(tmp_path)
    assert (session_dir / "view.log").is_file()
    assert not (tmp_path / "hostile").exists()


def test_runner_env_global_config_dir_is_owner_controlled(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, popen, _ = _adapter(monkeypatch, tmp_path, scenario="completed")
    _docker_recorder(monkeypatch)
    adapter.handle_task(_task(tmp_path))
    env = popen[0]["env"]
    assert env["MSWEA_GLOBAL_CONFIG_DIR"] == str(_session_dir(tmp_path) / "mini")
    assert not env["MSWEA_GLOBAL_CONFIG_DIR"].startswith(str(tmp_path / ".ccb"))
    assert "MSWEA_CONFIG_DIR" not in env


def test_session_and_mini_config_dirs_are_0700(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, _popen, _ = _adapter(monkeypatch, tmp_path, scenario="completed")
    _docker_recorder(monkeypatch)
    adapter.handle_task(_task(tmp_path))
    assert (_session_dir(tmp_path)).stat().st_mode & 0o777 == 0o700
    assert (_session_dir(tmp_path) / "mini").stat().st_mode & 0o777 == 0o700


def test_wall_time_s_is_a_hard_adapter_deadline(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, _popen, _ = _adapter(
        monkeypatch, tmp_path, scenario="cancel", config=_config(wall_time_s=0.5)
    )
    _docker_recorder(monkeypatch)
    started = time.monotonic()
    # No explicit timeout: progress mode's max_wait would otherwise be hours.
    result = adapter.handle_task(_task(tmp_path))
    elapsed = time.monotonic() - started
    assert result.status == "incomplete"
    assert "timed out" in result.reply
    assert elapsed < 4.0


def test_the_ask_creates_nothing_under_the_checkout(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, _popen, _ = _adapter(monkeypatch, tmp_path, scenario="completed")
    _docker_recorder(monkeypatch)
    adapter.handle_task(_task(tmp_path))
    project = _project(tmp_path)
    assert not (project / ".ccb").exists()
    assert not (project / ".ccb_config").exists()
    assert not (project / "mswea").exists()


def test_cleanup_uses_the_same_environment_as_the_runner(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, popen, _ = _adapter(monkeypatch, tmp_path, scenario="completed")
    seen: dict = {}

    def fake_engine(*, executable="docker", env=None, timeout_s=10.0):
        seen["probe"] = dict(env or {})
        seen["probe_executable"] = executable
        return "engine-1", False, ""

    def fake_ids(label, executable="docker", env=None, timeout_s=2.0):
        seen.setdefault("cleanup", []).append(dict(env or {}))
        seen.setdefault("cleanup_executable", executable)
        return []

    monkeypatch.setattr("askd.adapters.mswea.docker_engine_info", fake_engine)
    monkeypatch.setattr("askd.adapters.mswea.docker_container_ids", fake_ids)
    monkeypatch.setenv("DOCKER_HOST", "tcp://docker.example:2375")
    monkeypatch.setenv("DOCKER_CONTEXT", "canary")
    adapter.handle_task(_task(tmp_path))

    env = popen[0]["env"]
    assert seen["probe"] == env
    assert all(item == env for item in seen["cleanup"])
    pinned = env["MSWEA_DOCKER_EXECUTABLE"]
    assert pinned.endswith("docker")
    assert seen["probe_executable"] == pinned
    assert seen["cleanup_executable"] == pinned
    assert env["DOCKER_HOST"] == "tcp://docker.example:2375"
    assert env["DOCKER_CONTEXT"] == "canary"


def test_stdout_banner_does_not_hide_the_result(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, _popen, _ = _adapter(monkeypatch, tmp_path, scenario="banner")
    _docker_recorder(monkeypatch)
    result = adapter.handle_task(_task(tmp_path))
    assert result.status == "completed"
    assert result.reply == "done"


def test_runner_crash_is_a_failure(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, _popen, _ = _adapter(monkeypatch, tmp_path, scenario="crash")
    _docker_recorder(monkeypatch)
    result = adapter.handle_task(_task(tmp_path))
    assert result.status == "failed"
    assert "did not report a result" in result.reply


def test_auth_error_is_a_fixed_failure_sentence(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, _popen, _ = _adapter(monkeypatch, tmp_path, scenario="failed")
    _docker_recorder(monkeypatch)
    result = adapter.handle_task(_task(tmp_path))
    assert result.status == "failed"
    assert result.reply == "mini-SWE-agent could not authenticate to the model gateway."


def test_limit_status_is_incomplete(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, _popen, _ = _adapter(monkeypatch, tmp_path, scenario="incomplete")
    _docker_recorder(monkeypatch)
    result = adapter.handle_task(_task(tmp_path))
    assert result.status == "incomplete"


def test_empty_reply_is_a_failure(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, _popen, _ = _adapter(monkeypatch, tmp_path, scenario="empty")
    _docker_recorder(monkeypatch)
    result = adapter.handle_task(_task(tmp_path))
    assert result.status == "failed"
    assert "without a captured reply" in result.reply


def test_cancel_kills_the_runner(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, _popen, _ = _adapter(monkeypatch, tmp_path, scenario="cancel")
    _docker_recorder(monkeypatch)
    cancel = threading.Event()
    cancel.set()
    result = adapter.handle_task(_task(tmp_path, cancel_event=cancel))
    assert result.status == "cancelled"


def test_timeout_is_incomplete_and_terminates(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, _popen, _ = _adapter(monkeypatch, tmp_path, scenario="cancel")
    _docker_recorder(monkeypatch)
    result = adapter.handle_task(_task(tmp_path, timeout_s=0.4, timeout_explicit=True))
    assert result.status == "incomplete"
    assert "timed out" in result.reply


def test_task_reaches_the_runner_over_stdin(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, _popen, _ = _adapter(monkeypatch, tmp_path, scenario="stdin")
    _docker_recorder(monkeypatch)
    result = adapter.handle_task(_task(tmp_path))
    assert result.status == "completed"
    # The runner cwd is the session dir, so the fake runner writes there.
    assert (_session_dir(tmp_path) / "stdin_task.txt").read_text(encoding="utf-8") == "do it"


# ---------------------------------------------------------------------------
# G7: diagnostics are allowlisted and raw text stays in last-error.log
# ---------------------------------------------------------------------------


def test_secret_free_reply_receipt_view_log_and_state(monkeypatch, tmp_path: Path) -> None:
    import task_receipts

    tasks = tmp_path / "tasks"
    tasks.mkdir()
    monkeypatch.setattr(task_receipts, "task_dir", lambda: tasks)
    receipt = {"task_id": REQ_ID, "provider": "mswea", "log_file": str(tasks / "out.log")}
    task_receipts.write_receipt(task_receipts.receipt_path("mswea", REQ_ID, root=tasks), receipt)
    notified: list = []
    monkeypatch.setattr(
        "askd.adapters.mswea.notify_completion", lambda **kwargs: notified.append(kwargs)
    )

    adapter, _runner, _popen, _ = _adapter(
        monkeypatch, tmp_path, scenario="secret", real_finish=True
    )
    monkeypatch.setattr(
        "askd.adapters.mswea.docker_container_ids",
        lambda label, executable="docker", env=None, timeout_s=2.0: [],
    )
    result = adapter.handle_task(_task(tmp_path))
    assert result.status == "failed"

    session_dir = _session_dir(tmp_path)
    view_log = (session_dir / "view.log").read_text(encoding="utf-8")
    found = task_receipts.find_receipt(REQ_ID)
    assert found is not None
    stored = found[1]
    last_error = session_dir / "last-error.log"

    for surface in (result.reply, view_log, json.dumps(stored), notified[0]["reply"] if notified else ""):
        assert SECRET not in surface
        assert "Bearer sk-test" not in surface
        assert "user:pass@" not in surface
    # The raw text exists only in the redacted, 0600 diagnostics file.
    assert last_error.is_file()
    assert last_error.stat().st_mode & 0o777 == 0o600
    diagnostics = last_error.read_text(encoding="utf-8")
    assert "[REDACTED]" in diagnostics
    assert SECRET not in diagnostics
    assert "sk-test-999" not in diagnostics
    # Raw stderr never reaches the pane log.
    assert "stderr leak" not in view_log


def test_stderr_is_not_written_to_the_view_log(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, _popen, _ = _adapter(monkeypatch, tmp_path, scenario="crash")
    _docker_recorder(monkeypatch)
    adapter.handle_task(_task(tmp_path))
    view_log = (_session_dir(tmp_path) / "view.log").read_text(encoding="utf-8")
    assert "Traceback: boom" not in view_log


# ---------------------------------------------------------------------------
# G3/G4: cleanup, reachability and descendant termination
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("scenario", ["completed", "failed", "incomplete", "crash", "empty"])
def test_docker_cleanup_runs_on_every_outcome(monkeypatch, tmp_path: Path, scenario: str) -> None:
    adapter, _runner, _popen, _ = _adapter(monkeypatch, tmp_path, scenario=scenario)
    calls = _docker_recorder(monkeypatch)
    adapter.handle_task(_task(tmp_path))
    rm_calls = [call[1:] for call in calls if len(call) > 1 and call[1] == "rm"]
    assert ["rm", "-f", "cid"] in rm_calls, f"cleanup missing for {scenario}"


def test_docker_lookup_failure_warns_and_is_not_success(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, _popen, _ = _adapter(monkeypatch, tmp_path, scenario="failed")
    _docker_recorder(monkeypatch, lookup=[None])
    warnings: list = []
    monkeypatch.setattr("askd.adapters.mswea._write_log", lambda line: warnings.append(line))
    adapter.handle_task(_task(tmp_path))
    assert any("could not verify removal" in line for line in warnings)


def test_missing_docker_engine_fails_closed_before_spawn(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, _popen, _ = _adapter(monkeypatch, tmp_path)
    monkeypatch.setattr(
        "askd.adapters.mswea.docker_engine_info",
        lambda **_kw: ("", None, "the docker engine is not reachable from this environment"),
    )
    monkeypatch.setattr(
        "askd.adapters.mswea.subprocess.Popen",
        lambda *a, **k: pytest.fail("no runner may be spawned without a reachable docker engine"),
    )
    result = adapter.handle_task(_task(tmp_path))
    assert result.status == "failed"
    assert "cannot start Docker" in result.reply


def test_terminate_group_kills_a_descendant_after_the_leader_exits(tmp_path: Path) -> None:
    parent = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "print(child.pid, flush=True)\n"
        "time.sleep(30)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", parent],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    assert proc.stdout is not None
    child_pid = int(proc.stdout.readline().strip())
    proc.kill()
    proc.wait(timeout=5)

    _terminate_group(proc)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    pytest.fail("descendant survived the process-group kill")


# ---------------------------------------------------------------------------
# G4: ask and pend agree through the real worker path
# ---------------------------------------------------------------------------


def _receipt_in(monkeypatch, tmp_path: Path):
    import task_receipts

    tasks = tmp_path / "tasks"
    tasks.mkdir()
    monkeypatch.setattr(task_receipts, "task_dir", lambda: tasks)
    receipt = {"task_id": REQ_ID, "provider": "mswea", "log_file": str(tasks / "out.log")}
    task_receipts.write_receipt(task_receipts.receipt_path("mswea", REQ_ID, root=tasks), receipt)
    return task_receipts


def _slow_cleanup(monkeypatch) -> None:
    def slow_ids(label, executable="docker", env=None, timeout_s=2.0):
        time.sleep(0.3)
        return ["cid"]

    def slow_run(args, **kwargs):
        time.sleep(0.4)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("askd.adapters.mswea.docker_container_ids", slow_ids)
    monkeypatch.setattr("askd.adapters.mswea.subprocess.run", slow_run)


def test_worker_timeout_agrees_with_the_persisted_receipt(monkeypatch, tmp_path: Path) -> None:
    task_receipts = _receipt_in(monkeypatch, tmp_path)
    monkeypatch.setattr("askd.adapters.mswea.notify_completion", lambda **kwargs: None)
    adapter, _runner, _popen, _ = _adapter(
        monkeypatch, tmp_path, scenario="cancel", real_finish=True
    )
    _slow_cleanup(monkeypatch)
    worker = _SessionWorker("mswea:proj-1", adapter)

    started = time.monotonic()
    result = worker._handle_task(_task(tmp_path, timeout_s=0.5, timeout_explicit=True))
    elapsed = time.monotonic() - started

    assert result.status == "incomplete"
    found = task_receipts.find_receipt(REQ_ID)
    assert found is not None
    assert task_receipts.read_server_result_status(found[1]) == "incomplete"
    assert elapsed < 5.0  # deadline + bounded kill + bounded cleanup


def test_worker_cancel_agrees_with_the_persisted_receipt(monkeypatch, tmp_path: Path) -> None:
    task_receipts = _receipt_in(monkeypatch, tmp_path)
    monkeypatch.setattr("askd.adapters.mswea.notify_completion", lambda **kwargs: None)
    adapter, _runner, _popen, _ = _adapter(
        monkeypatch, tmp_path, scenario="cancel", real_finish=True
    )
    _slow_cleanup(monkeypatch)
    worker = _SessionWorker("mswea:proj-1", adapter)
    cancel = threading.Event()
    cancel.set()

    result = worker._handle_task(_task(tmp_path, cancel_event=cancel))
    assert result.status == "cancelled"
    found = task_receipts.find_receipt(REQ_ID)
    assert found is not None
    assert task_receipts.read_server_result_status(found[1]) == "cancelled"


# ---------------------------------------------------------------------------
# G6: a viewer that exited must not look alive
# ---------------------------------------------------------------------------


def test_viewer_pid_tracks_a_real_viewer_process(tmp_path: Path) -> None:
    from askd.adapters.mswea import viewer_alive

    session_dir = _session_dir(tmp_path)
    session_dir.mkdir(parents=True)
    log = session_dir / "view.log"
    viewer = Path(__file__).resolve().parents[1] / "bin" / "ccb-mswea-viewer"
    proc = subprocess.Popen([sys.executable, str(viewer), "--log", str(log)])
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not (session_dir / "viewer.pid").exists():
            time.sleep(0.05)
        assert viewer_alive(session_dir) is True
    finally:
        proc.terminate()
        proc.wait(timeout=5)
    assert viewer_alive(session_dir) is False
    assert not (session_dir / "viewer.pid").exists()


def test_check_pane_refuses_without_a_live_viewer_process(tmp_path: Path) -> None:
    from askd.adapters.mswea import _check_pane

    session_dir = _session_dir(tmp_path)
    session_dir.mkdir(parents=True)
    session = _session(tmp_path)
    backend = FakeBackend()
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr("askd.adapters.mswea.get_backend_for_session", lambda _data: backend)
        monkeypatch.setattr("askd.adapters.mswea.viewer_alive", lambda _dir: False)
        resolved, error = _check_pane(session, tmp_path, session_dir)
        assert resolved is None
        assert "viewer process is not available" in error

        monkeypatch.setattr("askd.adapters.mswea.viewer_alive", lambda _dir: True)
        resolved, error = _check_pane(session, tmp_path, session_dir)
        assert resolved is backend and error == ""
    finally:
        monkeypatch.undo()


def test_a_non_viewer_pid_is_not_alive(tmp_path: Path) -> None:
    from askd.adapters.mswea import viewer_alive

    session_dir = _session_dir(tmp_path)
    session_dir.mkdir(parents=True)
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        (session_dir / "viewer.pid").write_text(str(sleeper.pid) + "\n", encoding="utf-8")
        assert viewer_alive(session_dir) is False
    finally:
        sleeper.kill()
        sleeper.wait(timeout=5)


# ---------------------------------------------------------------------------
# Refusals: policy, pane, peer/notify, and local without ack
# ---------------------------------------------------------------------------


def test_policy_refusal_spawns_nothing(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, popen, _ = _adapter(monkeypatch, tmp_path)
    monkeypatch.setattr(delivery_policy, "refusal_for_request", lambda *a, **k: "role refused")
    monkeypatch.setattr(
        "askd.adapters.mswea.subprocess.Popen",
        lambda *a, **k: pytest.fail("no runner may be spawned after a policy refusal"),
    )
    result = adapter.handle_task(_task(tmp_path))
    assert result.status == "failed"
    assert result.reply == "role refused"
    assert popen == []


def test_a_dead_viewer_refuses_before_spawn(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, popen, _ = _adapter(monkeypatch, tmp_path)
    monkeypatch.setattr(
        "askd.adapters.mswea._check_pane",
        lambda _data, _work, _dir: (None, "mswea viewer process is not available."),
    )
    monkeypatch.setattr(
        "askd.adapters.mswea.subprocess.Popen",
        lambda *a, **k: pytest.fail("no runner may be spawned without a viewer"),
    )
    result = adapter.handle_task(_task(tmp_path))
    assert result.status == "failed"
    assert "viewer process is not available" in result.reply
    assert popen == []


def test_local_without_ack_fails_closed_in_the_adapter(monkeypatch, tmp_path: Path) -> None:
    config = _config()
    config["environment"] = "local"
    config["allow_unsandboxed"] = False
    adapter, _runner, _popen, _ = _adapter(monkeypatch, tmp_path, config=config)
    monkeypatch.setattr(
        "askd.adapters.mswea.subprocess.Popen",
        lambda *a, **k: pytest.fail("local without allow_unsandboxed must not spawn"),
    )
    result = adapter.handle_task(_task(tmp_path))
    assert result.status == "failed"
    assert "allow_unsandboxed" in result.reply


def test_peer_delivery_is_refused(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, _popen, _ = _adapter(monkeypatch, tmp_path)
    result = adapter.handle_task(_task(tmp_path, peer_delivery=True))
    assert result.status == "failed"
    assert "peer delivery" in result.reply.lower()


def test_notify_is_refused(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, _popen, _ = _adapter(monkeypatch, tmp_path)
    result = adapter.handle_task(_task(tmp_path, delivery_only=True))
    assert result.status == "failed"
    assert "notify" in result.reply.lower()


def test_daemon_ingress_refuses_peer_and_notify_for_mswea(tmp_path: Path) -> None:
    daemon = UnifiedAskDaemon(registry=ProviderRegistry())
    daemon.registry.register(MsweaAdapter())
    base = {
        "id": "1",
        "provider": "mswea",
        "caller": "claude",
        "work_dir": str(tmp_path),
        "message": "hi",
        "req_id": REQ_ID,
        "timeout_s": 1.0,
    }
    for flag, needle in (("peer_delivery", "peer delivery"), ("delivery_only", "notify")):
        response = daemon._handle_request({**base, flag: True})
        assert response.get("accepted") is False
        assert needle in response["reply"].lower()


# ---------------------------------------------------------------------------
# H2: one flock per session; waiters honour cancel and deadline
# ---------------------------------------------------------------------------


def _lock_session(monkeypatch, tmp_path: Path) -> int:
    import fcntl

    session_dir = _session_dir(tmp_path)
    session_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(session_dir / "run.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


def test_two_workers_never_run_the_same_session_at_once(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, _popen, _ = _adapter(monkeypatch, tmp_path, scenario="locktest")
    _docker_recorder(monkeypatch)
    results: list = []

    def run(key: str) -> None:
        results.append(_SessionWorker(key, adapter)._handle_task(_task(tmp_path)))

    threads = [threading.Thread(target=run, args=(key,)) for key in ("worker-a", "worker-b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
    assert [r.status for r in results] == ["completed", "completed"]

    log = (_session_dir(tmp_path) / "lock.log").read_text(encoding="utf-8").splitlines()
    events = [(line.split()[0], float(line.split()[1])) for line in log]
    starts = [t for kind, t in events if kind == "start"]
    ends = [t for kind, t in events if kind == "end"]
    assert len(starts) == len(ends) == 2
    assert max(starts) >= min(ends)


def test_a_waiting_ask_times_out_without_spawning(monkeypatch, tmp_path: Path) -> None:
    fd = _lock_session(monkeypatch, tmp_path)
    try:
        adapter, _runner, popen, _ = _adapter(monkeypatch, tmp_path)
        result = adapter.handle_task(_task(tmp_path, timeout_s=0.3, timeout_explicit=True))
        assert result.status == "incomplete"
        assert "waiting for another ask" in result.reply
        assert popen == []
    finally:
        os.close(fd)


def test_a_waiting_ask_honours_cancel_without_spawning(monkeypatch, tmp_path: Path) -> None:
    fd = _lock_session(monkeypatch, tmp_path)
    try:
        adapter, _runner, popen, _ = _adapter(monkeypatch, tmp_path)
        cancel = threading.Event()
        results: list = []
        thread = threading.Thread(
            target=lambda: results.append(adapter.handle_task(_task(tmp_path, cancel_event=cancel)))
        )
        thread.start()
        time.sleep(0.3)
        cancel.set()
        thread.join(timeout=5)
        assert results and results[0].status == "cancelled"
        assert "waiting for another ask" in results[0].reply
        assert popen == []
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# H3: normal-exit descendants and pinned docker identity
# ---------------------------------------------------------------------------


def test_a_normal_exit_still_kills_a_lingering_descendant(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, _popen, _ = _adapter(monkeypatch, tmp_path, scenario="orphan")
    _docker_recorder(monkeypatch)
    result = adapter.handle_task(_task(tmp_path))
    assert result.status == "completed"

    pid_file = _session_dir(tmp_path) / "orphan.pid"
    child_pid = int(pid_file.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    pytest.fail("a normal runner exit left a descendant alive")


# ---------------------------------------------------------------------------
# H4: pre-spawn deadline checks and the real daemon handler
# ---------------------------------------------------------------------------


def test_a_slow_probe_cannot_spawn_after_the_deadline(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, popen, _ = _adapter(monkeypatch, tmp_path, scenario="completed")
    _docker_recorder(monkeypatch)

    seen_timeout: list = []

    def slow_probe(*, executable="docker", env=None, timeout_s=10.0):
        seen_timeout.append(timeout_s)
        time.sleep(0.8)
        return "engine-1", False, ""

    monkeypatch.setattr("askd.adapters.mswea.docker_engine_info", slow_probe)
    monkeypatch.setattr(
        "askd.adapters.mswea.subprocess.Popen",
        lambda *a, **k: pytest.fail("no runner may be spawned after the deadline"),
    )
    result = adapter.handle_task(_task(tmp_path, timeout_s=0.4, timeout_explicit=True))
    assert result.status == "incomplete"
    assert "timed out" in result.reply
    assert popen == []
    assert seen_timeout and seen_timeout[0] <= 0.5  # bounded by the remaining budget


def test_the_real_daemon_handler_and_receipt_agree(monkeypatch, tmp_path: Path) -> None:
    task_receipts = _receipt_in(monkeypatch, tmp_path)
    monkeypatch.setattr("askd.adapters.mswea.notify_completion", lambda **kwargs: None)
    adapter, _runner, popen, _ = _adapter(
        monkeypatch, tmp_path, scenario="completed", real_finish=True
    )
    session = _session(tmp_path)
    monkeypatch.setattr(
        "askd.adapters.mswea.load_session_file",
        lambda _work, _path=None: (tmp_path / ".ccb" / ".mswea-session", session),
    )
    monkeypatch.setattr("askd.adapters.mswea.docker_container_ids", lambda *a, **k: [])
    monkeypatch.setattr(
        "askd.adapters.mswea.docker_engine_info",
        lambda *, executable="docker", env=None, timeout_s=10.0: (
            time.sleep(0.8) or "engine-1",
            False,
            "",
        ),
    )
    monkeypatch.setattr(
        "askd.adapters.mswea.subprocess.Popen",
        lambda *a, **k: pytest.fail("no runner may be spawned after the deadline"),
    )

    daemon = UnifiedAskDaemon(registry=ProviderRegistry())
    daemon.registry.register(adapter)
    response = daemon._handle_request({
        "id": "1",
        "provider": "mswea",
        "caller": "claude",
        "work_dir": str(_project(tmp_path)),
        "message": "do it",
        "req_id": REQ_ID,
        "timeout_s": 0.4,
        "timeout_explicit": True,
    })

    assert response["exit_code"] == 2
    assert response["meta"]["status"] == "incomplete"
    found = task_receipts.find_receipt(REQ_ID)
    assert found is not None
    assert task_receipts.read_server_result_status(found[1]) == "incomplete"
    assert popen == []


# ---------------------------------------------------------------------------
# H6: an in-flight viewer death ends the turn
# ---------------------------------------------------------------------------


def test_a_viewer_dying_mid_turn_ends_it_incomplete(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, _popen, _ = _adapter(
        monkeypatch, tmp_path, scenario="cancel", patch_viewer=False
    )
    _docker_recorder(monkeypatch)
    session_dir = _session_dir(tmp_path)
    session_dir.mkdir(parents=True)
    viewer = Path(__file__).resolve().parents[1] / "bin" / "ccb-mswea-viewer"
    viewer_proc = subprocess.Popen([sys.executable, str(viewer), "--log", str(session_dir / "view.log")])
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not (session_dir / "viewer.pid").exists():
            time.sleep(0.05)
        results: list = []
        thread = threading.Thread(target=lambda: results.append(adapter.handle_task(_task(tmp_path))))
        thread.start()
        time.sleep(1.3)
        viewer_proc.terminate()
        viewer_proc.wait(timeout=5)
        thread.join(timeout=10)
        assert results and results[0].status == "incomplete"
        assert "viewer process was lost" in results[0].reply
    finally:
        if viewer_proc.poll() is None:
            viewer_proc.kill()
            viewer_proc.wait(timeout=5)


def test_ping_reports_a_dead_viewer(tmp_path: Path, monkeypatch) -> None:
    from mswea_comm import MsweaCommunicator

    project = _project(tmp_path)
    (project / ".ccb").mkdir(parents=True, exist_ok=True)
    session = _session(tmp_path)
    (project / ".ccb" / ".mswea-session").write_text(json.dumps(session), encoding="utf-8")
    session_dir = _session_dir(tmp_path)
    monkeypatch.setattr(mswea_comm, "ccb_home_dir", lambda: session_dir.parent.parent)
    monkeypatch.setattr(mswea_comm, "load_config", lambda: _config())
    monkeypatch.setattr("terminal.TmuxBackend.is_alive", lambda self, _pane: True)
    monkeypatch.chdir(project)
    session_dir.mkdir(parents=True, exist_ok=True)

    viewer = Path(__file__).resolve().parents[1] / "bin" / "ccb-mswea-viewer"
    viewer_proc = subprocess.Popen([sys.executable, str(viewer), "--log", str(session_dir / "view.log")])
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not (session_dir / "viewer.pid").exists():
            time.sleep(0.05)
        healthy, message = MsweaCommunicator().ping(display=False)
        assert healthy is True, message
        viewer_proc.terminate()
        viewer_proc.wait(timeout=5)
        healthy, message = MsweaCommunicator().ping(display=False)
        assert healthy is False
        assert "viewer process" in message
    finally:
        if viewer_proc.poll() is None:
            viewer_proc.kill()
            viewer_proc.wait(timeout=5)


# ---------------------------------------------------------------------------
# J2: fail-closed lock and acceptance-time launch binding
# ---------------------------------------------------------------------------


def test_an_unlockable_lock_fails_closed(monkeypatch, tmp_path: Path) -> None:
    session_dir = _session_dir(tmp_path)
    session_dir.mkdir(parents=True)
    (session_dir / "run.lock").mkdir()  # a directory where the lock file belongs
    adapter, _runner, popen, _ = _adapter(monkeypatch, tmp_path)
    monkeypatch.setattr(
        "askd.adapters.mswea.subprocess.Popen",
        lambda *a, **k: pytest.fail("an unlockable session must not spawn"),
    )
    result = adapter.handle_task(_task(tmp_path))
    assert result.status == "failed"
    assert "run lock" in result.reply
    assert popen == []


def _two_receipts(monkeypatch, tmp_path: Path):
    import task_receipts

    tasks = tmp_path / "tasks"
    tasks.mkdir()
    monkeypatch.setattr(task_receipts, "task_dir", lambda: tasks)
    for task_id in ("req-one", "req-two"):
        receipt = {"task_id": task_id, "provider": "mswea", "log_file": str(tasks / f"{task_id}.log")}
        task_receipts.write_receipt(task_receipts.receipt_path("mswea", task_id, root=tasks), receipt)
    return task_receipts


def _queue_first_runner(monkeypatch, runner: Path) -> list:
    calls: list = []

    def argv(_config, _interpreter):
        calls.append(1)
        return [sys.executable, str(runner), "queuefirst" if len(calls) == 1 else "completed"]

    monkeypatch.setattr("askd.adapters.mswea.build_runner_argv", argv)
    return calls


def test_acceptance_binding_refuses_a_session_replaced_while_queued(monkeypatch, tmp_path: Path) -> None:
    task_receipts = _two_receipts(monkeypatch, tmp_path)
    monkeypatch.setattr("askd.adapters.mswea.notify_completion", lambda **kwargs: None)
    holder = {"session": _session(tmp_path)}
    adapter, runner, popen, _ = _adapter(
        monkeypatch, tmp_path, real_finish=True, scenario="queuefirst"
    )
    monkeypatch.setattr(
        "askd.adapters.mswea._load_destination",
        lambda _req: (tmp_path / ".ccb" / ".mswea-session", holder["session"], ""),
    )
    monkeypatch.setattr(
        "askd.adapters.mswea.load_session_file",
        lambda _work, _path=None: (tmp_path / ".ccb" / ".mswea-session", holder["session"]),
    )
    monkeypatch.setattr("askd.adapters.mswea.docker_container_ids", lambda *a, **k: [])
    calls = _queue_first_runner(monkeypatch, runner)

    daemon = UnifiedAskDaemon(registry=ProviderRegistry())
    daemon.registry.register(adapter)
    project = str(_project(tmp_path))
    first = {
        "id": "1", "provider": "mswea", "caller": "claude", "work_dir": project,
        "message": "first", "req_id": "req-one", "timeout_s": 30.0,
        "timeout_explicit": True, "async_submit": True,
    }
    assert daemon._handle_request(first).get("accepted") is True

    responses: list = []
    second = {
        "id": "2", "provider": "mswea", "caller": "claude", "work_dir": project,
        "message": "second", "req_id": "req-two", "timeout_s": 5.0,
        "timeout_explicit": True,
    }
    thread = threading.Thread(target=lambda: responses.append(daemon._handle_request(second)))
    thread.start()
    time.sleep(0.4)  # accepted against A, now queued behind the first ask
    replaced = dict(holder["session"])
    replaced["session_id"] = "sess-2"
    holder["session"] = replaced
    thread.join(timeout=15)

    assert responses and responses[0]["exit_code"] == 1
    assert "changed while this ask was queued" in responses[0]["reply"]
    found = task_receipts.find_receipt("req-two")
    assert found is not None
    assert task_receipts.read_server_result_status(found[1]) == "failed"
    assert len(calls) == 1  # only the first ask ran
    assert len(popen) == 1


class _StubPiAdapter(BaseProviderAdapter):
    def __init__(self) -> None:
        self.requests: list = []

    @property
    def key(self) -> str:
        return "pi"

    @property
    def spec(self):
        return HASKD_SPEC

    @property
    def session_filename(self) -> str:
        return ".pi-session"

    def load_session(self, work_dir):
        return None

    def compute_session_key(self, session) -> str:
        return "pi:test"

    def handle_task(self, task: QueuedTask) -> ProviderResult:
        self.requests.append(task.request)
        return ProviderResult(
            exit_code=0, reply="ok", req_id=task.req_id, session_key="pi:test",
            done_seen=True, status="completed",
        )


def test_a_non_mswea_request_carries_no_binding(tmp_path: Path) -> None:
    stub = _StubPiAdapter()
    daemon = UnifiedAskDaemon(registry=ProviderRegistry())
    daemon.registry.register(stub)
    response = daemon._handle_request({
        "id": "1", "provider": "pi", "caller": "claude",
        "work_dir": str(_project(tmp_path)), "message": "hi", "req_id": "pi-1",
        "timeout_s": 5.0, "timeout_explicit": True,
    })
    assert response["exit_code"] == 0
    assert stub.requests and stub.requests[0].mswea_session_id == ""


# ---------------------------------------------------------------------------
# J3: the adapter budget starts at submission, not at the worker claim
# ---------------------------------------------------------------------------


def test_a_queued_ask_uses_the_submission_time_and_agrees_with_its_receipt(
    monkeypatch, tmp_path: Path
) -> None:
    task_receipts = _two_receipts(monkeypatch, tmp_path)
    monkeypatch.setattr("askd.adapters.mswea.notify_completion", lambda **kwargs: None)
    adapter, runner, popen, _ = _adapter(
        monkeypatch, tmp_path, real_finish=True, scenario="queuefirst"
    )
    session = _session(tmp_path)
    monkeypatch.setattr(
        "askd.adapters.mswea.load_session_file",
        lambda _work, _path=None: (tmp_path / ".ccb" / ".mswea-session", session),
    )
    monkeypatch.setattr("askd.adapters.mswea.docker_container_ids", lambda *a, **k: [])
    monkeypatch.setattr("askd.adapters.mswea.docker_reachable", lambda **k: (True, ""))
    _queue_first_runner(monkeypatch, runner)

    daemon = UnifiedAskDaemon(registry=ProviderRegistry())
    daemon.registry.register(adapter)
    project = str(_project(tmp_path))
    assert daemon._handle_request({
        "id": "1", "provider": "mswea", "caller": "claude", "work_dir": project,
        "message": "first", "req_id": "req-one", "timeout_s": 30.0,
        "timeout_explicit": True, "async_submit": True,
    }).get("accepted") is True

    time.sleep(0.2)
    response = daemon._handle_request({
        "id": "2", "provider": "mswea", "caller": "claude", "work_dir": project,
        "message": "second", "req_id": "req-two", "timeout_s": 0.4,
        "timeout_explicit": True,
    })

    assert response["exit_code"] == 2
    assert response["meta"]["status"] == "incomplete"
    found = task_receipts.find_receipt("req-two")
    assert found is not None
    assert task_receipts.read_server_result_status(found[1]) == "incomplete"
    assert len(popen) == 1  # the queued ask was never spawned


# ---------------------------------------------------------------------------
# J6: the pinned docker executable is absolute
# ---------------------------------------------------------------------------


def test_the_pinned_docker_executable_is_absolute(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, popen, _ = _adapter(monkeypatch, tmp_path, scenario="completed")
    _docker_recorder(monkeypatch)
    monkeypatch.setattr("askd.adapters.mswea.shutil.which", lambda _cmd: "bin/docker")
    adapter.handle_task(_task(tmp_path))
    pinned = popen[0]["env"]["MSWEA_DOCKER_EXECUTABLE"]
    assert os.path.isabs(pinned)
    assert pinned.endswith("bin/docker")


# ---------------------------------------------------------------------------
# K2: an unrouted mswea ask with no session is refused at ingress
# ---------------------------------------------------------------------------


def test_ingress_refuses_an_unbound_unrouted_mswea_ask(tmp_path: Path, monkeypatch) -> None:
    daemon = UnifiedAskDaemon(registry=ProviderRegistry())
    adapter = MsweaAdapter()
    daemon.registry.register(adapter)
    monkeypatch.setattr("askd.adapters.mswea.load_session_file", lambda *a, **k: None)
    monkeypatch.setattr(
        "askd.adapters.mswea.subprocess.Popen",
        lambda *a, **k: pytest.fail("an unbound mswea ask must not be queued"),
    )

    response = daemon._handle_request({
        "id": "1", "provider": "mswea", "caller": "claude",
        "work_dir": str(_project(tmp_path)), "message": "hi", "req_id": REQ_ID,
        "timeout_s": 5.0, "timeout_explicit": True,
    })
    assert response["accepted"] is False
    assert "no active mswea session to bind" in response["reply"]
    assert daemon.pool._pools == {}  # nothing was queued


# ---------------------------------------------------------------------------
# K3: headroom for the post-deadline work
# ---------------------------------------------------------------------------


def test_the_headroom_margin_shrinks_a_long_explicit_budget(tmp_path: Path) -> None:
    from askd.adapters.mswea import _turn_bounds

    request = _task(tmp_path, timeout_s=16, timeout_explicit=True).request
    deadline, _idle = _turn_bounds(request, 100.0, 0)
    assert deadline == 113.5

    request.timeout_s = 14
    deadline, _idle = _turn_bounds(request, 100.0, 0)
    assert deadline == 114.0  # below the 15 s threshold: no margin

    request.timeout_s = 16
    deadline, _idle = _turn_bounds(request, 100.0, 3)
    assert deadline == 103.0  # never shrink a budget below 5 s


def test_the_margin_fits_a_slow_cleanup_inside_the_daemon_allowance(
    monkeypatch, tmp_path: Path
) -> None:
    task_receipts = _receipt_in(monkeypatch, tmp_path)
    monkeypatch.setattr("askd.adapters.mswea.notify_completion", lambda **kwargs: None)
    adapter, _runner, popen, _ = _adapter(
        monkeypatch, tmp_path, real_finish=True, scenario="timeout"
    )
    session = _session(tmp_path)
    monkeypatch.setattr(
        "askd.adapters.mswea.load_session_file",
        lambda _work, _path=None: (tmp_path / ".ccb" / ".mswea-session", session),
    )

    def slow_ids(label, executable="docker", env=None, timeout_s=2.0):
        # A call that consumes its whole bounded budget (real calls are capped
        # by the subprocess timeout the adapter passes).
        time.sleep(timeout_s)
        return []

    monkeypatch.setattr("askd.adapters.mswea.docker_container_ids", slow_ids)

    daemon = UnifiedAskDaemon(registry=ProviderRegistry())
    daemon.registry.register(adapter)
    response = daemon._handle_request({
        "id": "1", "provider": "mswea", "caller": "claude",
        "work_dir": str(_project(tmp_path)), "message": "hi", "req_id": REQ_ID,
        "timeout_s": 15.0, "timeout_explicit": True,
    })

    assert response["exit_code"] == 2
    assert response["meta"]["status"] == "incomplete"
    found = task_receipts.find_receipt(REQ_ID)
    assert found is not None
    assert task_receipts.read_server_result_status(found[1]) == "incomplete"
    assert len(popen) == 1  # the runner was spawned once and then killed


# ---------------------------------------------------------------------------
# Snapshot workspace: mount, trailer, cleanup verification, generations
# ---------------------------------------------------------------------------


def _snapshot_config(**overrides) -> dict:
    return _config(workspace={"mode": "snapshot"}, **overrides)


def test_snapshot_ask_mounts_the_workspace_and_carries_a_trailer(
    monkeypatch, tmp_path: Path
) -> None:
    _git_project(tmp_path)
    adapter, _runner, popen, _ = _adapter(
        monkeypatch, tmp_path, scenario="snapshot", config=_snapshot_config()
    )
    _docker_recorder(monkeypatch)
    result = adapter.handle_task(_task(tmp_path))

    assert result.status == "completed", result.reply
    assert result.reply.startswith("done")
    assert "[mswea workspace]" in result.reply
    assert "review, then run from the project root" in result.reply
    session_dir = _session_dir(tmp_path)
    patch = session_dir / "patch" / "changes.patch"
    assert patch.is_file()

    # The fake runner wrote through the mount, so the mount source was the
    # snapshot; the tracked `.env` and the untracked canary are absent.
    runner = _runner_call(popen)
    assert runner["env"]["MSWEA_DOCKER_EXECUTABLE"]
    ws = session_dir / "ws"
    assert (ws / "agent-note.txt").is_file()
    assert not (ws / ".env").exists()
    assert not (ws / ".env.zz-canary").exists()

    clean = tmp_path / "clean"
    subprocess.run(
        ["git", "clone", "-q", str(_project(tmp_path)), str(clean)],
        check=True, capture_output=True,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(clean)},
    )
    subprocess.run(
        ["git", "apply", "--check", str(patch)],
        cwd=str(clean), check=True, capture_output=True,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(clean)},
    )
    subprocess.run(
        ["git", "apply", str(patch)],
        cwd=str(clean), check=True, capture_output=True,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(clean)},
    )
    assert (clean / "agent-note.txt").read_text(encoding="utf-8") == "agent wrote this\n"
    assert (session_dir / "state.generation").read_text(encoding="utf-8").startswith(
        "snapshot:"
    )


def _runner_call(popen: list) -> dict:
    matches = [
        call
        for call in popen
        if any("fake_runner.py" in str(part) for part in call.get("args") or [])
    ]
    assert matches, "the runner was never spawned"
    return matches[-1]


def test_live_mode_reply_has_no_trailer(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, _popen, _ = _adapter(monkeypatch, tmp_path, scenario="completed")
    _docker_recorder(monkeypatch)
    result = adapter.handle_task(_task(tmp_path))
    assert result.status == "completed"
    assert result.reply == "done"
    assert "[mswea workspace]" not in result.reply


def test_unverified_cleanup_keeps_the_last_patch_and_blocks_the_next_ask(
    monkeypatch, tmp_path: Path
) -> None:
    _git_project(tmp_path)
    adapter, _runner, popen, _ = _adapter(
        monkeypatch, tmp_path, scenario="snapshot", config=_snapshot_config()
    )
    _docker_recorder(monkeypatch)
    first = adapter.handle_task(_task(tmp_path))
    assert first.status == "completed"
    session_dir = _session_dir(tmp_path)
    known_good = _patch_bytes(session_dir)
    assert known_good

    # A second ask whose cleanup cannot be verified: capture is skipped.
    (session_dir / "ws" / "agent-note.txt").write_text("more\n", encoding="utf-8")
    monkeypatch.setattr(
        "askd.adapters.mswea.docker_container_ids", lambda *a, **k: None
    )
    second = adapter.handle_task(_task(tmp_path))
    assert second.status == "completed"
    assert "no fresh patch: container removal could not be verified" in second.reply
    assert _patch_bytes(session_dir) == known_good
    intent = session_dir / "run-intent.json"
    assert intent.is_file()
    assert stat.S_IMODE(intent.stat().st_mode) == 0o600
    record = json.loads(intent.read_text(encoding="utf-8"))
    assert record["engine_id"] == "engine-1"
    assert record["req_id"] == REQ_ID
    assert record["session_id"] == "sess-1"
    assert record["DOCKER_HOST"] == record["DOCKER_HOST"]  # string field present
    assert record["executable"]

    # Still unverified: the NEXT ask refuses before spawning anything.
    before = len(popen)
    third = adapter.handle_task(_task(tmp_path))
    assert third.status == "failed"
    assert "could not be verified" in third.reply
    assert len(popen) == before


def test_a_remote_engine_is_refused_in_snapshot_mode(monkeypatch, tmp_path: Path) -> None:
    _git_project(tmp_path)
    adapter, _runner, popen, _ = _adapter(
        monkeypatch, tmp_path, scenario="snapshot", config=_snapshot_config()
    )
    monkeypatch.setattr(
        "askd.adapters.mswea.docker_endpoint_is_local",
        lambda **_kw: (False, "mswea snapshot mode needs a local Docker engine; "
                              "the configured endpoint is not a unix socket"),
    )
    result = adapter.handle_task(_task(tmp_path))
    assert result.status == "failed"
    assert "local Docker engine" in result.reply
    assert not any(
        "fake_runner.py" in str(part)
        for call in popen
        for part in call.get("args") or []
    )


def test_g4_an_orphan_sidecar_is_removed_even_when_the_generation_matches(
    tmp_path: Path,
) -> None:
    from askd.adapters.mswea import (
        GENERATION_SIDECAR_NAME,
        prepare_conversation,
        write_generation,
    )

    session = _session_dir(tmp_path)
    session.mkdir(parents=True, exist_ok=True)
    os.chmod(session, 0o700)
    write_generation(session, "live")

    assert prepare_conversation(session, "live") is False
    assert not (session / GENERATION_SIDECAR_NAME).exists()
    assert not (session / "state.json").exists()


def test_g2_a_surviving_runner_refuses_before_state_or_cleanup(
    monkeypatch, tmp_path: Path
) -> None:
    import fcntl

    adapter, _runner, popen, _ = _adapter(monkeypatch, tmp_path, scenario="completed")
    session = _session_dir(tmp_path)
    session.mkdir(parents=True, exist_ok=True)
    os.chmod(session, 0o700)
    state = session / "state.json"
    state.write_text('{"messages": []}', encoding="utf-8")
    cleanup: list = []
    prepared: list = []
    monkeypatch.setattr(
        "askd.adapters.mswea._docker_cleanup",
        lambda *_args, **_kwargs: cleanup.append(1) or True,
    )
    monkeypatch.setattr(
        "askd.adapters.mswea.prepare_conversation",
        lambda *_args, **_kwargs: prepared.append(1) or False,
    )
    fd = os.open(session / "runner.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        result = adapter.handle_task(_task(tmp_path))
    finally:
        os.close(fd)

    assert result.status == "failed"
    assert "still running" in result.reply
    assert state.read_text(encoding="utf-8") == '{"messages": []}'
    assert cleanup == []
    assert prepared == []
    assert popen == []


def test_h1_a_busy_refusal_releases_the_run_lock(monkeypatch, tmp_path: Path) -> None:
    import fcntl

    adapter, _runner, _popen, _ = _adapter(monkeypatch, tmp_path, scenario="completed")
    _docker_recorder(monkeypatch)
    session = _session_dir(tmp_path)
    session.mkdir(parents=True, exist_ok=True)
    os.chmod(session, 0o700)
    fd = os.open(session / "runner.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        first = adapter.handle_task(_task(tmp_path))
    finally:
        os.close(fd)
    assert first.status == "failed"
    assert "still running" in first.reply

    # The refused ask must not leak run.lock: the next ask runs, no timeout.
    second = adapter.handle_task(_task(tmp_path))
    assert second.status == "completed"


def test_h1_control_a_leaked_run_lock_times_the_next_ask_out(
    monkeypatch, tmp_path: Path
) -> None:
    import fcntl

    import askd.adapters.mswea as mswea_adapter

    adapter, _runner, _popen, _ = _adapter(monkeypatch, tmp_path, scenario="completed")
    _docker_recorder(monkeypatch)
    session = _session_dir(tmp_path)
    session.mkdir(parents=True, exist_ok=True)
    os.chmod(session, 0o700)

    acquired: list = []
    real_acquire = mswea_adapter._acquire_session_lock
    real_release = mswea_adapter._release_session_lock

    def recording_acquire(*args, **kwargs):
        fd = real_acquire(*args, **kwargs)
        acquired.append(fd)
        return fd

    calls = {"release": 0}

    def skip_first_release(fd):
        calls["release"] += 1
        if calls["release"] == 1:
            return  # simulate H1: the G2 refusal returns without releasing
        real_release(fd)

    monkeypatch.setattr(mswea_adapter, "_acquire_session_lock", recording_acquire)
    monkeypatch.setattr(mswea_adapter, "_release_session_lock", skip_first_release)

    fd = os.open(session / "runner.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        assert adapter.handle_task(_task(tmp_path)).status == "failed"
    finally:
        os.close(fd)
    second = adapter.handle_task(_task(tmp_path, timeout_s=2, timeout_explicit=True))
    assert second.status != "completed"
    assert "timed out" in second.reply
    for value in acquired:
        if isinstance(value, int):
            os.close(value)


def test_h2_an_unverifiable_runner_lock_refuses(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, popen, _ = _adapter(monkeypatch, tmp_path, scenario="completed")
    session = _session_dir(tmp_path)
    session.mkdir(parents=True, exist_ok=True)
    os.chmod(session, 0o700)
    state = session / "state.json"
    state.write_text('{"messages": []}', encoding="utf-8")
    cleanup: list = []
    prepared: list = []
    monkeypatch.setattr(
        "askd.adapters.mswea._docker_cleanup",
        lambda *_args, **_kwargs: cleanup.append(1) or True,
    )
    monkeypatch.setattr(
        "askd.adapters.mswea.prepare_conversation",
        lambda *_args, **_kwargs: prepared.append(1) or False,
    )
    monkeypatch.setattr(
        "askd.adapters.mswea.runner_lock_status", lambda _dir: "unknown"
    )

    result = adapter.handle_task(_task(tmp_path))
    assert result.status == "failed"
    assert "could not verify" in result.reply
    assert state.read_text(encoding="utf-8") == '{"messages": []}'
    assert cleanup == []
    assert prepared == []
    assert popen == []


def test_h2_control_a_free_probe_still_runs_the_ask(monkeypatch, tmp_path: Path) -> None:
    adapter, _runner, _popen, _ = _adapter(monkeypatch, tmp_path, scenario="completed")
    _docker_recorder(monkeypatch)
    monkeypatch.setattr("askd.adapters.mswea.runner_lock_status", lambda _dir: "free")
    assert adapter.handle_task(_task(tmp_path)).status == "completed"


def test_generation_sidecar_supersedes_only_on_a_generation_change(tmp_path: Path) -> None:
    from askd.adapters.mswea import (
        GENERATION_SIDECAR_NAME,
        prepare_conversation,
        write_generation,
    )

    session = _session_dir(tmp_path)
    session.mkdir(parents=True, exist_ok=True)
    os.chmod(session, 0o700)
    state = session / "state.json"
    state.write_text('{"messages": []}', encoding="utf-8")

    # Legacy (no sidecar) is superseded rather than guessed.
    assert prepare_conversation(session, "snapshot:abc") is True
    assert not state.exists()
    superseded = list(session.glob("state.json.superseded-*"))
    assert len(superseded) == 1
    assert superseded[0].stat().st_mode & 0o777 == 0o600

    state.write_text('{"messages": []}', encoding="utf-8")
    write_generation(session, "snapshot:abc")
    assert (session / GENERATION_SIDECAR_NAME).read_text(encoding="utf-8").strip() == "snapshot:abc"
    # Same generation (a HEAD move does not change it): state is kept.
    assert prepare_conversation(session, "snapshot:abc") is False
    assert state.exists()

    # A different policy (or live/snapshot) starts a fresh conversation; the
    # old sidecar is removed BEFORE state.json moves (N4).
    assert prepare_conversation(session, "snapshot:def") is True
    assert not state.exists()
    assert not (session / GENERATION_SIDECAR_NAME).exists()

    # An orphan sidecar with no state is removed (N4).
    write_generation(session, "snapshot:def")
    assert prepare_conversation(session, "live") is False
    assert not (session / GENERATION_SIDECAR_NAME).exists()
    assert not state.exists()


def test_model_authored_trailer_is_neutralised_and_status_is_unchanged(
    monkeypatch, tmp_path: Path
) -> None:
    _git_project(tmp_path)
    adapter, _runner, _popen, _ = _adapter(
        monkeypatch, tmp_path, scenario="spoof", config=_snapshot_config()
    )
    _docker_recorder(monkeypatch)
    result = adapter.handle_task(_task(tmp_path))
    assert result.status == "completed"
    lines = result.reply.splitlines()
    assert sum(1 for line in lines if line.startswith("[mswea workspace]")) == 1
    assert "fake trailer" in result.reply  # the model text is kept, not trusted
    assert any(line.startswith("withheld:") for line in lines)

    failed_adapter, _r, _p, _ = _adapter(
        monkeypatch, tmp_path, scenario="failed", config=_snapshot_config()
    )
    _docker_recorder(monkeypatch)
    failed = failed_adapter.handle_task(_task(tmp_path))
    assert failed.status == "failed"
    assert "[mswea workspace]" in failed.reply


def test_a_stale_snapshot_is_a_failed_ask(monkeypatch, tmp_path: Path) -> None:
    project = _git_project(tmp_path)
    adapter, _runner, _popen, _ = _adapter(
        monkeypatch, tmp_path, scenario="snapshot", config=_snapshot_config()
    )
    _docker_recorder(monkeypatch)
    assert adapter.handle_task(_task(tmp_path)).status == "completed"

    (project / "NEXT.md").write_text("next\n", encoding="utf-8")
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(project),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }
    subprocess.run(["git", "add", "NEXT.md"], cwd=str(project), env=env, check=True,
                   capture_output=True)
    subprocess.run(["git", "commit", "-q", "-m", "next"], cwd=str(project), env=env,
                   check=True, capture_output=True)

    result = adapter.handle_task(_task(tmp_path))
    assert result.status == "failed"
    assert "remove the ws folder" in result.reply


# ---------------------------------------------------------------------------
# Verified cleanup (plan 9.1): both labels, and every failure mode is False
# ---------------------------------------------------------------------------


def _cleanup_adapter_module():
    import askd.adapters.mswea as module

    return module


@pytest.mark.parametrize(
    "lookup,rm_rc,expected",
    [
        ([[], []], 0, True),                     # nothing to remove, clean verify
        ([["cid"], []], 0, True),                # removed, then clean verify
        ([None], 0, False),                      # failed lookup
        ([["cid"], ["survivor"]], 0, False),     # leftover after removal
        ([["cid"], []], 1, False),               # failed removal
    ],
)
def test_cleanup_verification_matrix(monkeypatch, tmp_path, lookup, rm_rc, expected) -> None:
    module = _cleanup_adapter_module()
    labels_seen: list = []
    ids = list(lookup)

    def fake_ids(label, executable="docker", env=None, timeout_s=2.0):
        labels_seen.append(label)
        return ids.pop(0) if ids else []

    def fake_run(args, **kwargs):
        return SimpleNamespace(returncode=rm_rc, stdout="", stderr="")

    monkeypatch.setattr(module, "docker_container_ids", fake_ids)
    monkeypatch.setattr("askd.adapters.mswea.subprocess.run", fake_run)
    monkeypatch.setattr(module, "_write_log", lambda line: None)

    assert module._docker_cleanup(
        "req-1", enabled=True, env={}, executable="docker", session_id="sess-1"
    ) is expected
    # One label only: the session label when it exists (I4).
    assert set(labels_seen) == {"ccb-mswea-session=sess-1"}


def test_cleanup_is_true_when_docker_is_not_used() -> None:
    assert _cleanup_adapter_module()._docker_cleanup(
        "req-1", enabled=False, env={}, executable="docker"
    ) is True


# ---------------------------------------------------------------------------
# Section 12: I1-I5, I8 controls
# ---------------------------------------------------------------------------


def _runner_spawned(popen: list) -> bool:
    return any(
        "fake_runner.py" in str(part)
        for call in popen
        for part in call.get("args") or []
    )


def test_pending_run_intent_blocks_a_different_engine(monkeypatch, tmp_path: Path) -> None:
    _git_project(tmp_path)
    adapter, _runner, _popen, _ = _adapter(
        monkeypatch, tmp_path, scenario="snapshot", config=_snapshot_config()
    )
    monkeypatch.setattr(
        "askd.adapters.mswea.docker_container_ids", lambda *a, **k: None
    )
    first = adapter.handle_task(_task(tmp_path))
    assert first.status == "completed"
    session_dir = _session_dir(tmp_path)
    intent = session_dir / "run-intent.json"
    assert intent.is_file()

    monkeypatch.setattr(
        "askd.adapters.mswea.docker_engine_info",
        lambda **_kw: ("engine-2", False, ""),
    )
    calls: list = []

    def forbidden(*args, **kwargs):
        calls.append(args)
        return []

    monkeypatch.setattr("askd.adapters.mswea.docker_container_ids", forbidden)
    result = adapter.handle_task(_task(tmp_path))
    assert result.status == "failed"
    assert "engine changed" in result.reply
    assert calls == []  # nothing was cleared or run
    assert intent.is_file()


def test_run_intent_write_failure_refuses_before_spawn(
    monkeypatch, tmp_path: Path
) -> None:
    _git_project(tmp_path)
    adapter, _runner, popen, _ = _adapter(
        monkeypatch, tmp_path, scenario="snapshot", config=_snapshot_config()
    )
    _docker_recorder(monkeypatch)
    monkeypatch.setattr(
        "askd.adapters.mswea.write_run_intent",
        lambda *a, **k: (_ for _ in ()).throw(OSError("injected")),
    )
    result = adapter.handle_task(_task(tmp_path))
    assert result.status == "failed"
    assert "run intent could not be recorded" in result.reply
    assert not _runner_spawned(popen)


def test_state_rename_failure_refuses_before_spawn(monkeypatch, tmp_path: Path) -> None:
    _git_project(tmp_path)
    adapter, _runner, popen, _ = _adapter(
        monkeypatch, tmp_path, scenario="snapshot", config=_snapshot_config()
    )
    _docker_recorder(monkeypatch)
    session_dir = _session_dir(tmp_path)
    session_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(session_dir, 0o700)
    state = session_dir / "state.json"
    state.write_text('{"messages": []}', encoding="utf-8")
    real_replace = os.replace

    def replace(src, dst, *args, **kwargs):
        if os.fspath(src) == os.fspath(state):
            raise OSError("injected rename failure")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr("askd.adapters.mswea.os.replace", replace)
    result = adapter.handle_task(_task(tmp_path))
    assert result.status == "failed"
    assert "could not be moved aside" in result.reply
    assert state.is_file()
    assert not (session_dir / "state.generation").exists()
    assert not _runner_spawned(popen)


def test_unparseable_probe_fails_in_snapshot_but_unknown_rootless_is_fine(
    monkeypatch, tmp_path: Path
) -> None:
    _git_project(tmp_path)
    adapter, _runner, popen, _ = _adapter(
        monkeypatch, tmp_path, scenario="snapshot", config=_snapshot_config()
    )
    _docker_recorder(monkeypatch)
    monkeypatch.setattr(
        "askd.adapters.mswea.docker_engine_info", lambda **_kw: ("", None, "")
    )
    failed = adapter.handle_task(_task(tmp_path))
    assert failed.status == "failed"
    assert "reports its id" in failed.reply
    assert not _runner_spawned(popen)

    second, _r, popen2, _ = _adapter(
        monkeypatch, tmp_path, scenario="snapshot", config=_snapshot_config()
    )
    _docker_recorder(monkeypatch)
    monkeypatch.setattr(
        "askd.adapters.mswea.docker_engine_info",
        lambda **_kw: ("engine-1", None, ""),
    )
    ok = second.handle_task(_task(tmp_path))
    assert ok.status == "completed"
    assert "[mswea workspace]" in ok.reply
    assert _runner_spawned(popen2)


def test_viewer_log_distinguishes_created_and_reused(monkeypatch, tmp_path: Path) -> None:
    _git_project(tmp_path)
    adapter, _runner, _popen, _ = _adapter(
        monkeypatch, tmp_path, scenario="snapshot", config=_snapshot_config()
    )
    _docker_recorder(monkeypatch)
    assert adapter.handle_task(_task(tmp_path)).status == "completed"
    view_log = _session_dir(tmp_path) / "view.log"
    assert "snapshot created:" in view_log.read_text(encoding="utf-8")

    assert adapter.handle_task(_task(tmp_path)).status == "completed"
    text = view_log.read_text(encoding="utf-8")
    assert "snapshot reused:" in text


def test_recorded_env_rebuilds_the_endpoint_from_the_record() -> None:
    from askd.adapters.mswea import recorded_env

    base = {
        "DOCKER_HOST": "tcp://current.example:2375",
        "DOCKER_CONTEXT": "current-context",
        "PATH": "/usr/bin",
    }
    record = {"DOCKER_HOST": "unix:///run/user/1000/docker.sock", "DOCKER_CONTEXT": ""}
    env = recorded_env(base, record)
    assert env["DOCKER_HOST"] == "unix:///run/user/1000/docker.sock"
    assert "DOCKER_CONTEXT" not in env
    assert env["PATH"] == "/usr/bin"


# N10: below 0.25 s remaining, the ask returns before any setup.
def test_below_the_minimum_budget_returns_before_starting(
    monkeypatch, tmp_path: Path
) -> None:
    _git_project(tmp_path)
    adapter, _runner, popen, _ = _adapter(
        monkeypatch, tmp_path, scenario="snapshot", config=_snapshot_config()
    )
    _docker_recorder(monkeypatch)
    result = adapter.handle_task(_task(tmp_path, timeout_s=0.01, timeout_explicit=True))
    assert result.status == "incomplete"
    assert "timed out before starting" in result.reply
    assert not _runner_spawned(popen)


# I1/N10: the trailer says "out of time" instead of capturing past the deadline.
def test_capture_is_skipped_when_the_deadline_is_gone(
    monkeypatch, tmp_path: Path
) -> None:
    _git_project(tmp_path)
    adapter, _runner, popen, _ = _adapter(
        monkeypatch,
        tmp_path,
        scenario="timeout",
        config=_snapshot_config(wall_time_s=0.6),
    )
    _docker_recorder(monkeypatch)
    calls: list = []

    def no_capture(*args, **kwargs):
        calls.append(args)
        raise AssertionError("capture must not run past the deadline")

    monkeypatch.setattr("askd.adapters.mswea.mswea_workspace.capture_patch", no_capture)
    result = adapter.handle_task(_task(tmp_path))
    assert result.status == "incomplete"
    assert _runner_spawned(popen)
    assert calls == []
    assert "no fresh patch: out of time" in result.reply


# ---------------------------------------------------------------------------
# Section 13: N4-N6, N10 controls
# ---------------------------------------------------------------------------


def test_generation_sidecar_unlink_failure_refuses(
    tmp_path: Path, monkeypatch
) -> None:
    from askd.adapters.mswea import (
        GENERATION_SIDECAR_NAME,
        ConversationResetError,
        prepare_conversation,
        write_generation,
    )

    session = _session_dir(tmp_path)
    session.mkdir(parents=True, exist_ok=True)
    os.chmod(session, 0o700)
    state = session / "state.json"
    state.write_text('{"messages": []}', encoding="utf-8")
    write_generation(session, "live")
    real_unlink = Path.unlink

    def unlink(self, *args, **kwargs):
        if self.name == GENERATION_SIDECAR_NAME:
            raise OSError("injected sidecar unlink failure")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    with pytest.raises(ConversationResetError):
        prepare_conversation(session, "snapshot:abc")
    assert state.is_file()  # the conversation was not moved


def test_atomic_write_survives_repeated_replace_failures(
    tmp_path: Path, monkeypatch
) -> None:
    from askd.adapters.mswea import _atomic_write

    target = tmp_path / "run-intent.json"
    real_replace = os.replace
    failures = {"left": 1}

    def replace(src, dst, *args, **kwargs):
        if failures["left"] > 0:
            failures["left"] -= 1
            raise OSError("injected replace failure")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr("askd.adapters.mswea.os.replace", replace)
    with pytest.raises(OSError):
        _atomic_write(target, "first")
    assert list(tmp_path.glob(".run-intent.json.*.tmp")) == []
    _atomic_write(target, "second")
    assert target.read_text(encoding="utf-8") == "second"


def _write_intent_file(session: Path, **overrides) -> dict:
    import askd.adapters.mswea as module

    record = {
        "req_id": "old-req",
        "session_id": "sess-1",
        "engine_id": "engine-1",
        "DOCKER_HOST": "unix:///run/user/1000/docker.sock",
        "DOCKER_CONTEXT": "",
        "executable": "/bin/true",
    }
    record.update(overrides)
    session.mkdir(parents=True, exist_ok=True)
    os.chmod(session, 0o700)
    (session / module.RUN_INTENT_NAME).write_text(
        json.dumps(record), encoding="utf-8"
    )
    return record


def test_recovery_refuses_while_the_recorded_runner_is_alive(
    monkeypatch, tmp_path: Path
) -> None:
    import askd.adapters.mswea as module

    session = _session_dir(tmp_path)
    ticks = module._proc_start_ticks(os.getpid())
    record = _write_intent_file(
        session, runner_pid=os.getpid(), runner_start_ticks=ticks
    )
    adapter, _runner, popen, _ = _adapter(monkeypatch, tmp_path, scenario="completed")
    result = adapter.handle_task(_task(tmp_path))
    assert result.status == "failed"
    assert "still alive" in result.reply
    assert str(session / "run-intent.json") in result.reply
    assert "delete" in result.reply
    assert not _runner_spawned(popen)
    assert json.loads((session / "run-intent.json").read_text(encoding="utf-8")) == record


def test_recovery_engine_check_uses_the_recorded_env(monkeypatch, tmp_path: Path) -> None:
    session = _session_dir(tmp_path)
    _write_intent_file(session)
    adapter, _runner, popen, _ = _adapter(monkeypatch, tmp_path, scenario="completed")
    seen: dict = {}

    def fake_engine(*, executable="docker", env=None, timeout_s=10.0):
        seen["executable"] = executable
        seen["env"] = dict(env or {})
        return "engine-2", False, ""

    monkeypatch.setattr("askd.adapters.mswea.docker_engine_info", fake_engine)
    result = adapter.handle_task(_task(tmp_path))
    assert result.status == "failed"
    assert "engine changed" in result.reply
    assert seen["executable"] == "/bin/true"
    assert seen["env"]["DOCKER_HOST"] == "unix:///run/user/1000/docker.sock"
    assert (session / "run-intent.json").is_file()
    assert not _runner_spawned(popen)


def test_recovery_runs_even_when_the_current_config_is_live(
    monkeypatch, tmp_path: Path
) -> None:
    session = _session_dir(tmp_path)
    _write_intent_file(session)
    adapter, _runner, popen, _ = _adapter(
        monkeypatch, tmp_path, scenario="completed", config=_config()
    )
    monkeypatch.setattr(
        "askd.adapters.mswea.docker_engine_info",
        lambda **_kw: ("engine-1", False, ""),
    )
    calls: list = []

    def fake_ids(label, executable="docker", env=None, timeout_s=2.0):
        calls.append(label)
        return []

    monkeypatch.setattr("askd.adapters.mswea.docker_container_ids", fake_ids)
    result = adapter.handle_task(_task(tmp_path))
    assert result.status == "completed"
    assert calls and calls[0] == "ccb-mswea-session=sess-1"
    assert not (session / "run-intent.json").exists()
    assert _runner_spawned(popen)


def test_run_intent_records_the_runner_pid(monkeypatch, tmp_path: Path) -> None:
    _git_project(tmp_path)
    adapter, _runner, _popen, _ = _adapter(
        monkeypatch, tmp_path, scenario="snapshot", config=_snapshot_config()
    )
    monkeypatch.setattr(
        "askd.adapters.mswea.docker_container_ids", lambda *a, **k: None
    )
    assert adapter.handle_task(_task(tmp_path)).status == "completed"
    record = json.loads(
        (_session_dir(tmp_path) / "run-intent.json").read_text(encoding="utf-8")
    )
    assert type(record.get("runner_pid")) is int
    assert type(record.get("runner_start_ticks")) is int


def test_destination_is_revalidated_under_the_lock(monkeypatch, tmp_path: Path) -> None:
    import askd.adapters.mswea as module

    adapter, _runner, popen, _ = _adapter(monkeypatch, tmp_path, scenario="completed")
    _docker_recorder(monkeypatch)
    current = module._load_destination
    calls = {"n": 0}

    def flaky(req):
        calls["n"] += 1
        if calls["n"] >= 2:
            return None, None, "mswea session is inactive."
        return current(req)

    monkeypatch.setattr("askd.adapters.mswea._load_destination", flaky)
    result = adapter.handle_task(_task(tmp_path))
    assert result.status == "failed"
    assert "inactive" in result.reply
    assert not _runner_spawned(popen)
    assert calls["n"] == 2


def test_a_failed_runner_record_kills_the_unrecorded_runner(
    monkeypatch, tmp_path: Path
) -> None:
    """N6: an unpublished runner must not stay alive and unrecorded."""
    import askd.adapters.mswea as module

    _git_project(tmp_path)
    session = _session_dir(tmp_path)
    session.mkdir(parents=True, exist_ok=True)
    os.chmod(session, 0o700)
    marker = session / "stdin-read.marker"
    script = tmp_path / "unrecorded_runner.py"
    # The marker proves the runner never read stdin (i.e. got no payload); the
    # 0.2 s start delay keeps that proof deterministic against the kill.
    script.write_text(
        "import sys, time\n"
        "time.sleep(0.2)\n"
        "data = sys.stdin.read()\n"
        f"open({str(marker)!r}, 'w', encoding='utf-8').write(data)\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    adapter, _runner, popen, _ = _adapter(
        monkeypatch,
        tmp_path,
        scenario="completed",
        config=_snapshot_config(wall_time_s=5.0),
    )
    monkeypatch.setattr(
        "askd.adapters.mswea.build_runner_argv",
        lambda _config, _interpreter: [sys.executable, str(script)],
    )
    # Cleanup cannot be verified, so the record written before the spawn stays.
    monkeypatch.setattr(
        "askd.adapters.mswea.docker_container_ids", lambda *a, **k: None
    )
    spawned: list = []
    current_popen = module.subprocess.Popen

    def capture(args, **kwargs):
        proc = current_popen(args, **kwargs)
        if any(str(part) == str(script) for part in args or ()):
            spawned.append(proc)
        return proc

    monkeypatch.setattr(module.subprocess, "Popen", capture)

    calls = {"n": 0}
    real_write = module._write_atomic_record

    def flaky(path, text):
        calls["n"] += 1
        if calls["n"] == 2:  # the SECOND call is the pid publication
            raise OSError("injected runner-record publication failure")
        return real_write(path, text)

    monkeypatch.setattr(module, "_write_atomic_record", flaky)

    result = adapter.handle_task(_task(tmp_path))

    assert calls["n"] == 2  # the run intent was written, the pid was not
    assert result.status == "failed"
    assert "could not record its runner" in result.reply
    assert not marker.exists()  # no payload was delivered
    assert len(spawned) == 1  # exactly one spawn
    assert spawned[0].poll() is not None  # it is dead
    assert spawned[0].stdin.closed and spawned[0].stdout.closed
    assert not _runner_spawned(popen) or len(popen) == 1
    assert (_session_dir(tmp_path) / "run-intent.json").is_file()


def test_an_unreadable_run_intent_names_the_record_and_the_manual_step(
    monkeypatch, tmp_path: Path
) -> None:
    import askd.adapters.mswea as module

    session = _session_dir(tmp_path)
    session.mkdir(parents=True, exist_ok=True)
    os.chmod(session, 0o700)
    record_path = session / module.RUN_INTENT_NAME
    record_path.write_text("{not json", encoding="utf-8")
    adapter, _runner, popen, _ = _adapter(monkeypatch, tmp_path, scenario="completed")
    result = adapter.handle_task(_task(tmp_path))
    assert result.status == "failed"
    assert str(record_path) in result.reply
    assert "then delete" in result.reply
    assert not _runner_spawned(popen)
