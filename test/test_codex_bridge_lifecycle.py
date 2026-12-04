"""Codex bridge lifecycle: self-exit when orphaned, and launcher teardown.

Regression coverage for the 2026-12-04 leak report (44 `codex_dual_bridge.py`
processes at ppid 1 against deleted runtime dirs). Two independent fixes are
pinned here:

* the bridge exits on its own once its launcher or its runtime dir is gone,
  instead of blocking forever in `open()` of a FIFO nobody writes to, or
  spinning at 20 Hz once the FIFO path no longer exists;
* `ccb.cleanup()` stops the bridge recorded in `<runtime>/**/bridge.pid` before
  the runtime dir is removed -- and only when `bridge.pid` still belongs to a
  bridge of THAT runtime dir.

Every test drives real processes and a real `os.mkfifo`; nothing is mocked.
Pids are always cleaned up in a `finally`.

Runtime dirs are named `ai-1/codex`, mirroring production (`/tmp/claude-ai-<user>/
ai-<id>-<pid>/codex`, pair slots `ai-<id>-<pid>/<32 hex>/`) in shape without
spending `tmp_path`'s budget on a title: the glob under test is
`**/bridge.pid`, so the directory NAME plays no part in it.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from contextlib import suppress
from importlib.machinery import SourceFileLoader
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "lib" / "codex_dual_bridge.py"
LIB = ROOT / "lib"

#: These tests stand up real bridges, real FIFOs and real signals: nothing about
#: them is portable to Windows.
pytestmark = pytest.mark.skipif(os.name == "nt", reason="real FIFOs and signals: POSIX only")

#: Tests whose ASSERTION depends on launcher-side teardown actually SUCCEEDING
#: need `/proc` for argv identity. Refusal tests do not: refusing is trivially
#: true where identity cannot be proven, which is why they stay enabled. Linux
#: has /proc; macOS does not, so these skip there.
_HAS_PROC = Path("/proc/self/cmdline").exists()
needs_proc = pytest.mark.skipif(not _HAS_PROC, reason="launcher-side teardown needs /proc/<pid>/cmdline")

#: The launcher's own bridge script: identity is granted by realpath equality
#: with THIS file (a same-named copy elsewhere is a different program).
BRIDGE_SCRIPT = BRIDGE

#: Generous but finite: the bridge's own poll timeout defaults to 1.0 s.
EXIT_BUDGET_S = 5.0


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _load_ccb_module() -> Any:
    ccb_path = ROOT / "ccb"
    loader = SourceFileLoader("ccb_bridge_lifecycle_test", str(ccb_path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _pid_alive(pid: int) -> bool:
    """Alive and not a zombie (a terminated child stays visible until reaped)."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True
    try:
        tail = text[text.rindex(")") + 1 :].split()
    except ValueError:
        return True
    return not tail or tail[0] not in {"Z", "X", "x"}


def _wait_for(predicate, timeout: float = 10.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _wait_gone(pid: int, timeout: float = EXIT_BUDGET_S) -> bool:
    return _wait_for(lambda: not _pid_alive(pid), timeout=timeout)


def _bridge_env(
    runtime_dir: Path,
    *,
    launcher_pid: int | None,
    session_id: str = "ai-1",
    extra: dict | None = None,
) -> dict:
    """The environment the launcher gives a bridge (the ccb:2728 / ccb:3340 shape)."""
    env = os.environ.copy()
    env.pop("CCB_PARENT_PID", None)
    env.pop("CCB_BRIDGE_IDLE_SLEEP", None)
    if launcher_pid is not None:
        env["CCB_PARENT_PID"] = str(launcher_pid)
    env["CODEX_TERMINAL"] = "tmux"
    env["CODEX_TMUX_SESSION"] = "%999"
    env["CODEX_SESSION_ID"] = session_id
    env["CODEX_RUNTIME_DIR"] = str(runtime_dir)
    env["CODEX_INPUT_FIFO"] = str(runtime_dir / "input.fifo")
    env["CODEX_OUTPUT_FIFO"] = str(runtime_dir / "output.fifo")
    env["PYTHONPATH"] = str(LIB) + os.pathsep + env.get("PYTHONPATH", "")
    # The injection target does not exist in a test, so the pane lock's identity
    # query would only add latency (and a real tmux dependency) before the same
    # failure. This switch exists for exactly this; delivery is proven by the
    # history entry, not by a pane.
    env["CCB_PANE_LOCK_DISABLE"] = "1"
    if extra:
        env.update({key: str(value) for key, value in extra.items()})
    return env


def _spawn_bridge(
    runtime_dir: Path,
    *,
    launcher_pid: int | None,
    session_id: str = "ai-1",
    extra_env: dict | None = None,
) -> subprocess.Popen:
    """Start the REAL bridge script the way the launcher does: own session."""
    return subprocess.Popen(
        [sys.executable, str(BRIDGE), "--runtime-dir", str(runtime_dir), "--session-id", session_id],
        env=_bridge_env(runtime_dir, launcher_pid=launcher_pid, session_id=session_id, extra=extra_env),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _make_runtime(runtime_dir: Path) -> None:
    """Create a runtime dir with a real FIFO, as `ccb` does before the Popen."""
    runtime_dir.mkdir(parents=True, exist_ok=True)
    fifo = runtime_dir / "input.fifo"
    if not fifo.exists():
        os.mkfifo(fifo, 0o600)


def _history_entries(runtime_dir: Path) -> list[dict]:
    """Every fully written history entry; a half-written line is skipped."""
    try:
        text = (runtime_dir / "history" / "session.jsonl").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    entries: list[dict] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return entries


def _proc_argv(pid: int) -> list[str] | None:
    """`pid`'s argv exactly as the kernel stores it: ONE trailing NUL stripped.

    Kept independent of `ccb._pid_argv` on purpose -- a precondition that reuses
    the code under test proves nothing about it.
    """
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return None
    if not raw:
        return None
    if raw.endswith(b"\0"):
        raw = raw[:-1]
    return [part.decode("utf-8", "replace") for part in raw.split(b"\0")]


def _bridge_log_text(runtime_dir: Path) -> str:
    """The bridge's own log, for lifecycle and drop evidence."""
    try:
        return (runtime_dir / "bridge.log").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _claude_contents(runtime_dir: Path) -> list[str]:
    return [str(entry.get("content")) for entry in _history_entries(runtime_dir) if entry.get("role") == "claude"]


def _write_fifo(fifo: Path, data: bytes, timeout: float = 10.0) -> None:
    """Write one payload, waiting for the bridge to open its read end."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            fd = os.open(str(fifo), os.O_WRONLY | os.O_NONBLOCK)
            break
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.02)
    try:
        _write_all(fd, data)
    finally:
        os.close(fd)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        try:
            written = os.write(fd, view)
        except BlockingIOError:
            time.sleep(0.01)
            continue
        view = view[written:]


def _write_partial_then_close(fifo: Path, data: bytes) -> None:
    """Write bytes with NO trailing newline and disconnect, like a dying writer."""
    deadline = time.monotonic() + 10.0
    while True:
        try:
            fd = os.open(str(fifo), os.O_WRONLY | os.O_NONBLOCK)
            break
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.02)
    try:
        _write_all(fd, data)
    finally:
        os.close(fd)


def _request_line(content: str, marker: str) -> bytes:
    payload = {"content": content, "timestamp": "2026-12-04T00:00:00+00:00", "marker": marker}
    return json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n"


def _stop(procs: list[subprocess.Popen]) -> None:
    for proc in procs:
        if proc.poll() is None:
            with suppress(OSError):
                proc.kill()
        with suppress(Exception):
            proc.wait(timeout=5)


def _recorded_pid(runtime_dir: Path) -> int | None:
    try:
        raw = (runtime_dir / "bridge.pid").read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return None
    return int(raw) if raw.isdigit() else None


_PARENT_SCRIPT = """
import os, subprocess, sys, time
from pathlib import Path

runtime = Path(sys.argv[1])
bridge = sys.argv[2]
session = sys.argv[3]

env = dict(os.environ)
env["CCB_PARENT_PID"] = str(os.getpid())
proc = subprocess.Popen(
    [sys.executable, bridge, "--runtime-dir", str(runtime), "--session-id", session],
    env=env,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    start_new_session=True,
)
try:
    (runtime / "bridge.pid").write_text(str(proc.pid), encoding="utf-8")
except OSError:
    pass

# Wait until the bridge finished initialising, plus a moment so it is parked in
# the FIFO read, and only then die -- the launcher-death shape.
deadline = time.time() + 10.0
while time.time() < deadline:
    if (runtime / "history").is_dir():
        break
    time.sleep(0.02)
time.sleep(0.3)
"""


def _spawn_intermediate_parent(tmp_path: Path, runtime_dir: Path) -> subprocess.Popen:
    script = tmp_path / "parent.py"
    script.write_text(_PARENT_SCRIPT, encoding="utf-8")
    env = os.environ.copy()
    env.pop("CCB_PARENT_PID", None)
    env["PYTHONPATH"] = str(LIB) + os.pathsep + env.get("PYTHONPATH", "")
    env["CODEX_TERMINAL"] = "tmux"
    env["CODEX_TMUX_SESSION"] = "%999"
    env["CCB_PANE_LOCK_DISABLE"] = "1"
    return subprocess.Popen(
        [sys.executable, str(script), str(runtime_dir), str(BRIDGE), "ai-1"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


# --------------------------------------------------------------------------- #
# 1. Runtime dir removed under an idle bridge with no FIFO writer
# --------------------------------------------------------------------------- #


def test_bridge_exits_when_runtime_dir_gone(tmp_path: Path) -> None:
    """Must hang on the old code: it blocked in `open()` of a writer-less FIFO."""
    runtime = tmp_path / "ai-1" / "codex"
    _make_runtime(runtime)
    proc = _spawn_bridge(runtime, launcher_pid=os.getpid())
    try:
        assert _wait_for(lambda: (runtime / "history").is_dir()), "bridge never initialised"
        # Idle: no writer, and nothing else to wake the bridge.
        time.sleep(0.5)
        assert proc.poll() is None, "bridge exited before the runtime dir was removed"

        shutil.rmtree(runtime, ignore_errors=True)

        assert proc.wait(timeout=EXIT_BUDGET_S) == 0
        assert not runtime.exists(), "bridge recreated the runtime dir it must only observe"
    finally:
        _stop([proc])


# --------------------------------------------------------------------------- #
# 2. Launcher death after the bridge started
# --------------------------------------------------------------------------- #


def test_bridge_exits_when_launcher_dies(tmp_path: Path) -> None:
    runtime = tmp_path / "ai-1" / "codex"
    _make_runtime(runtime)
    parent = _spawn_intermediate_parent(tmp_path, runtime)
    pid: int | None = None
    try:
        assert _wait_for(lambda: _recorded_pid(runtime) is not None), "parent never recorded a bridge pid"
        pid = _recorded_pid(runtime)
        assert pid and _pid_alive(pid), "bridge is not running"
        assert _wait_for(lambda: (runtime / "history").is_dir()), "bridge never initialised"

        assert parent.wait(timeout=20) == 0
        assert _wait_gone(pid), "bridge outlived its launcher"
        assert runtime.exists(), "the bridge must not delete the launcher's runtime dir"
    finally:
        _stop([parent])
        if pid and _pid_alive(pid):
            with suppress(OSError):
                os.kill(pid, 9)


# --------------------------------------------------------------------------- #
# 3. Launcher already gone before the bridge initialised
# --------------------------------------------------------------------------- #


def test_bridge_exits_before_init_when_launcher_gone(tmp_path: Path) -> None:
    """CCB_PARENT_PID naming a dead/foreign pid: exit without touching disk."""
    exited = subprocess.Popen([sys.executable, "-c", "pass"])
    exited.wait(timeout=20)
    dead_pid = exited.pid
    assert not _pid_alive(dead_pid)

    runtime = tmp_path / "ai-1" / "codex"
    _make_runtime(runtime)
    proc = _spawn_bridge(runtime, launcher_pid=dead_pid)
    try:
        assert proc.wait(timeout=EXIT_BUDGET_S) == 0
        assert not (runtime / "history").exists(), "an orphaned bridge must create nothing"
    finally:
        _stop([proc])


def test_bridge_does_not_create_missing_runtime_dir(tmp_path: Path) -> None:
    runtime = tmp_path / "ai-1" / "codex"
    assert not runtime.exists()
    proc = _spawn_bridge(runtime, launcher_pid=os.getpid())
    try:
        assert proc.wait(timeout=EXIT_BUDGET_S) == 0
        assert not runtime.exists(), "`history_dir.mkdir(parents=True)` used to recreate it"
    finally:
        _stop([proc])


# --------------------------------------------------------------------------- #
# 4. Control: a healthy bridge keeps running and still serves the FIFO
# --------------------------------------------------------------------------- #


def test_live_bridge_serves_fifo(tmp_path: Path) -> None:
    runtime = tmp_path / "ai-1" / "codex"
    _make_runtime(runtime)
    fifo = runtime / "input.fifo"
    proc = _spawn_bridge(runtime, launcher_pid=os.getpid())
    try:
        assert _wait_for(lambda: (runtime / "history").is_dir()), "bridge never initialised"

        # A launcher that is still alive, with its runtime dir present, is not an orphan.
        time.sleep(3.0)
        assert proc.poll() is None, "a healthy bridge exited on its own"

        _write_fifo(fifo, _request_line("first after idle", "marker-idle"))
        assert _wait_for(lambda: "first after idle" in _claude_contents(runtime)), "idle request was not processed"

        # Two lines in ONE write: both must be processed.
        _write_fifo(fifo, _request_line("one write a", "marker-a") + _request_line("one write b", "marker-b"))
        assert _wait_for(
            lambda: {"one write a", "one write b"} <= set(_claude_contents(runtime))
        ), "a second line in the same write was dropped"

        # A non-utf8 line is dropped; the valid line behind it still lands.
        _write_fifo(fifo, b"\xff\xfe not a valid request\n" + _request_line("after bad bytes", "marker-after-bad"))
        assert _wait_for(lambda: "after bad bytes" in _claude_contents(runtime)), "valid line after bad bytes was lost"

        # The dropped line invented nothing, and the bridge is still healthy.
        assert _claude_contents(runtime).count("after bad bytes") == 1
        assert proc.poll() is None, "a healthy bridge exited while serving requests"
    finally:
        _stop([proc])


# --------------------------------------------------------------------------- #
# 5. Launcher teardown: _stop_codex_bridges
# --------------------------------------------------------------------------- #


@needs_proc
def test_stops_both_pair_slots(tmp_path: Path) -> None:
    ccb = _load_ccb_module()
    root = tmp_path / "ai-1"
    procs: list[subprocess.Popen] = []
    try:
        for slot_name in ("aa", "bb"):
            slot = root / slot_name
            _make_runtime(slot)
            proc = _spawn_bridge(slot, launcher_pid=os.getpid())
            procs.append(proc)
            assert _wait_for(lambda d=slot: (d / "history").is_dir()), "bridge never initialised"
            (slot / "bridge.pid").write_text(str(proc.pid), encoding="utf-8")
        assert all(_pid_alive(proc.pid) for proc in procs)

        assert ccb._stop_codex_bridges(root, BRIDGE_SCRIPT) == 2
        assert all(_wait_gone(proc.pid) for proc in procs), "a pair slot bridge survived teardown"
    finally:
        _stop(procs)


def test_never_signals_unrelated_pid(tmp_path: Path) -> None:
    ccb = _load_ccb_module()
    slot = tmp_path / "ai-1" / "codex"
    slot.mkdir(parents=True)
    bystander = subprocess.Popen(["sleep", "30"])
    try:
        (slot / "bridge.pid").write_text(str(bystander.pid), encoding="utf-8")
        assert ccb._stop_codex_bridges(slot.parent, BRIDGE_SCRIPT) == 0
        time.sleep(0.3)
        assert bystander.poll() is None, "an unrelated pid was signalled"
    finally:
        _stop([bystander])


def test_never_signals_other_runtime_bridge(tmp_path: Path) -> None:
    ccb = _load_ccb_module()
    root = tmp_path / "ai-1"
    slot = root / "codex"
    slot.mkdir(parents=True)
    other = tmp_path / "ai-2" / "codex"
    _make_runtime(other)
    foreign = _spawn_bridge(other, launcher_pid=os.getpid())
    try:
        assert _wait_for(lambda: (other / "history").is_dir()), "foreign bridge never initialised"
        # The pid file sits in `slot`, but the process proves a different runtime dir.
        (slot / "bridge.pid").write_text(str(foreign.pid), encoding="utf-8")

        assert ccb._stop_codex_bridges(root, BRIDGE_SCRIPT) == 0
        time.sleep(0.3)
        assert foreign.poll() is None, "a bridge of a different runtime dir was signalled"
    finally:
        _stop([foreign])


def test_ignores_stale_and_garbage_pid_files(tmp_path: Path) -> None:
    ccb = _load_ccb_module()
    root = tmp_path / "ai-1"
    (root / "codex").mkdir(parents=True)
    (root / "bb").mkdir(parents=True)

    exited = subprocess.Popen([sys.executable, "-c", "pass"])
    exited.wait(timeout=20)

    (root / "codex" / "bridge.pid").write_text(str(exited.pid), encoding="utf-8")
    (root / "bb" / "bridge.pid").write_text("not-a-pid", encoding="utf-8")

    assert ccb._stop_codex_bridges(root, BRIDGE_SCRIPT) == 0
    assert ccb._stop_codex_bridges(tmp_path / "does-not-exist", BRIDGE_SCRIPT) == 0


# --------------------------------------------------------------------------- #
# 6. Fix-back 1: argv identity is positional, never "contains"
# --------------------------------------------------------------------------- #


def test_misleading_argv_is_never_signalled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`codex_dual_bridge.py` and `--runtime-dir <dir>` NOT at argv[1:4].

    Both launch sites spawn `[python, <script>, --runtime-dir, <dir>, ...]`, so
    anything that only MENTIONS both tokens further along its command line is a
    different process. It must not be signalled at all -- not merely left alive.
    """
    ccb = _load_ccb_module()
    slot = tmp_path / "ai-1" / "codex"
    slot.mkdir(parents=True)

    impostor = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import time; time.sleep(30)",
            str(BRIDGE),
            "--runtime-dir",
            str(slot),
        ]
    )
    signals: list[tuple[int, int]] = []

    def _record_kill(pid: int, sig: int) -> None:
        signals.append((pid, sig))

    def _record_killpg(pgid: int, sig: int) -> None:
        signals.append((-pgid, sig))

    try:
        (slot / "bridge.pid").write_text(str(impostor.pid), encoding="utf-8")
        # Record and forward nothing: the point is that nothing is sent at all.
        monkeypatch.setattr(ccb.os, "kill", _record_kill)
        monkeypatch.setattr(ccb.os, "killpg", _record_killpg)

        assert ccb._stop_codex_bridges(slot.parent, BRIDGE_SCRIPT) == 0
        assert signals == [], f"a process with a misleading argv was signalled: {signals}"
        assert impostor.poll() is None
    finally:
        # `Popen.kill()` goes through the same `os.kill`, so restore first.
        monkeypatch.undo()
        _stop([impostor])


@needs_proc
def test_identity_change_before_escalation_blocks_sigkill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SIGKILL needs its OWN identity proof, re-read after the wait.

    The pid may be reused while the launcher waits for SIGTERM, so the second
    read has to agree as well. Here SIGTERM is recorded but never delivered and
    the second identity read answers for a different argv.
    """
    ccb = _load_ccb_module()
    slot = tmp_path / "ai-1" / "codex"
    _make_runtime(slot)
    bridge = _spawn_bridge(slot, launcher_pid=os.getpid())
    signals: list[tuple[int, int]] = []
    real_argv = ccb._pid_argv
    calls = {"count": 0}

    def _argv_changing_identity(pid: int) -> list[str] | None:
        calls["count"] += 1
        if calls["count"] == 1:
            return real_argv(pid)
        # Someone else's process now occupies the pid.
        return ["/usr/bin/sleep", "30"]

    real_kill = os.kill

    def _record_kill(pid: int, sig: int) -> None:
        # Signal 0 is a liveness probe, not a signal: it must still work, or the
        # launcher could never tell "exited" from "still there".
        if sig == 0:
            real_kill(pid, sig)
            return
        signals.append((pid, sig))

    def _record_killpg(pgid: int, sig: int) -> None:
        signals.append((-pgid, sig))

    try:
        assert _wait_for(lambda: (slot / "history").is_dir()), "bridge never initialised"
        (slot / "bridge.pid").write_text(str(bridge.pid), encoding="utf-8")
        monkeypatch.setattr(ccb, "_pid_argv", _argv_changing_identity)
        monkeypatch.setattr(ccb.os, "kill", _record_kill)
        monkeypatch.setattr(ccb.os, "killpg", _record_killpg)

        ccb._stop_codex_bridges(slot.parent, BRIDGE_SCRIPT)

        assert [sig for _pid, sig in signals] == [ccb.signal.SIGTERM], (
            f"expected SIGTERM only, recorded {signals}"
        )
        assert calls["count"] >= 2, "identity was not re-read before escalation"
    finally:
        monkeypatch.undo()
        _stop([bridge])


# --------------------------------------------------------------------------- #
# 7. Fix-back 1: an interrupted writer must not swallow the next request
# --------------------------------------------------------------------------- #


def test_interrupted_writer_does_not_swallow_next_request(tmp_path: Path) -> None:
    """Must fail on the round-1 reader: the fragment would be glued to the next line."""
    runtime = tmp_path / "ai-1" / "codex"
    _make_runtime(runtime)
    fifo = runtime / "input.fifo"
    # A short poll timeout means the bridge re-checks the fragment promptly, so
    # the drop happens well before the valid line is written.
    proc = _spawn_bridge(
        runtime,
        launcher_pid=os.getpid(),
        extra_env={"CCB_BRIDGE_FRAGMENT_TIMEOUT_S": 0.5, "CCB_BRIDGE_POLL_TIMEOUT": 0.1},
    )
    try:
        assert _wait_for(lambda: (runtime / "history").is_dir()), "bridge never initialised"

        # A writer that dies mid-line: a NEWLINE-LESS fragment, then disconnect.
        _write_partial_then_close(fifo, b'{"content": "abandoned", "marker": "marker-partial"')

        # Well past the fragment timeout, so the fragment is provably stale and
        # already discarded -- never glued onto the line this test writes next.
        assert _wait_for(
            lambda: "incomplete request fragment" in _bridge_log_text(runtime), timeout=4.0
        ), "the stale fragment was never discarded"

        _write_fifo(fifo, _request_line("survivor", "marker-survivor"))
        assert _wait_for(lambda: "survivor" in _claude_contents(runtime)), (
            "the stale fragment swallowed the next valid request"
        )
        assert "abandoned" not in _claude_contents(runtime), "a stale fragment was processed"
    finally:
        _stop([proc])


# --------------------------------------------------------------------------- #
# 8. Fix-back 1: a persistent read error must not keep an orphan alive
# --------------------------------------------------------------------------- #


def test_read_error_does_not_keep_orphan_alive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The lifecycle check must not depend on the read result.

    Round-1 gated `_orphan_reason` on a successful read, so a persistent
    selector/read error looped forever inside an orphaned bridge. Here every
    read raises, and the runtime dir disappears underneath the running loop.
    """
    bridge_mod = _load_bridge_module()

    class _AlwaysRaisingReader:
        def read_line(self, _timeout: float) -> str | None:
            raise OSError("selector is broken")

        def close(self) -> None:
            return None

    runtime = tmp_path / "ai-1" / "codex"
    _make_runtime(runtime)
    monkeypatch.setenv("CODEX_TERMINAL", "tmux")
    monkeypatch.setenv("CODEX_TMUX_SESSION", "%999")
    monkeypatch.setattr(bridge_mod.DualBridge, "_make_reader", lambda _self: _AlwaysRaisingReader())

    # The owner of this process is its parent, not itself: passing our own pid
    # would make the bridge an orphan at construction time and prove nothing.
    bridge = bridge_mod.DualBridge(runtime, "ai-1", launcher_pid=os.getppid())
    assert bridge._exit_reason == "", "test setup failed: the bridge started orphaned"

    result: dict[str, int] = {}
    # Daemon: if the round-1 behaviour came back, the loop would never end and a
    # non-daemon thread would hang the whole run instead of failing this test.
    worker = threading.Thread(target=lambda: result.update(code=bridge.run()), daemon=True)
    started = time.monotonic()
    worker.start()
    try:
        time.sleep(0.5)
        assert worker.is_alive(), "the loop exited before the runtime dir was removed"
        shutil.rmtree(runtime, ignore_errors=True)
        worker.join(timeout=EXIT_BUDGET_S)
        assert not worker.is_alive(), "a persistent read error kept the orphan alive"
        assert result.get("code") == 0
        assert time.monotonic() - started < EXIT_BUDGET_S + 2.0
    finally:
        if worker.is_alive():
            bridge._running = False
            worker.join(timeout=2.0)


# --------------------------------------------------------------------------- #
# 9. Fix-back 1: cleanup() reaches the bridge, and respects its two flags
# --------------------------------------------------------------------------- #


def _minimal_launcher(ccb: Any, runtime_dir: Path, *, project_id: str) -> Any:
    """An AILauncher carrying only what `cleanup()` touches, with I/O stubbed out.

    Fourteen attributes and five stubs, all of them attributes `cleanup()`
    actually reads -- no behavioural fake of the launcher, well inside the
    fix-back's ~15 attribute budget.
    """
    launcher = object.__new__(ccb.AILauncher)
    launcher._cleaned = False
    launcher.runtime_dir = runtime_dir
    # cleanup() names the bridge script from here; without it the teardown call
    # raises inside cleanup()'s best-effort guard and silently signals nothing.
    launcher.script_dir = ROOT
    # Real identity, so the role invalidation touches only this tmp_path.
    launcher.session_id = project_id
    launcher.ccb_pid = os.getpid()
    launcher.project_root = runtime_dir.parent
    launcher.terminal_type = "tmux"
    launcher.providers = ["codex"]
    launcher._live_slots = []
    launcher.tmux_panes = {}
    launcher.wezterm_panes = {}
    launcher.extra_panes = {}
    launcher._stop_daemon_watchdog = lambda: None
    launcher._set_tmux_ui_active = lambda _active: None
    launcher._publish_live_inventory = lambda: True
    launcher._project_session_file = lambda name: runtime_dir / name
    launcher._read_json_file = lambda _path: None
    return launcher


def _stub_cleanup_io(ccb: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep cleanup() off the machine's real temp dirs, daemons and role store."""
    monkeypatch.setattr(ccb, "_cleanup_tmpclaude_artifacts", lambda: 0)
    monkeypatch.setattr(ccb, "_cleanup_stale_runtime_dirs", lambda **_kw: 0)
    monkeypatch.setattr(ccb, "_shrink_ccb_logs", lambda: 0)
    monkeypatch.setattr(ccb, "state_file_path", lambda _name: tmp_path / "no-such-askd.json")
    monkeypatch.setattr(ccb, "shutdown_daemon", lambda *_a, **_kw: None)
    # `cleanup()` imports this lazily from `live_roles`; the module-level name in
    # ccb is not the one it calls, so stub the source. A string target is what the
    # suite already uses for this module (test_ccb_ping.py): monkeypatch imports
    # it at patch time, which keeps lib/ off this module's import graph.
    monkeypatch.setattr("live_roles.invalidate_roles_for_launch", lambda _launch_id: 0, raising=False)


def _cleanup_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    ccb = _load_ccb_module()
    project_id = ccb.compute_ccb_project_id(tmp_path)
    runtime = tmp_path / "ai-1"
    slot = runtime / "codex"
    _make_runtime(slot)
    bridge = _spawn_bridge(slot, launcher_pid=os.getpid())
    assert _wait_for(lambda: (slot / "history").is_dir()), "bridge never initialised"
    (slot / "bridge.pid").write_text(str(bridge.pid), encoding="utf-8")
    _stub_cleanup_io(ccb, monkeypatch, tmp_path)
    launcher = _minimal_launcher(ccb, runtime, project_id=project_id)
    return ccb, runtime, bridge, launcher


@needs_proc
def test_cleanup_stops_bridge_and_removes_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _ccb, runtime, bridge, launcher = _cleanup_case(tmp_path, monkeypatch)
    try:
        launcher.cleanup(quiet=True)
        assert _wait_gone(bridge.pid), "cleanup() left the bridge running"
        assert not runtime.exists(), "cleanup() did not remove the runtime dir"
    finally:
        _stop([bridge])


@needs_proc
def test_cleanup_keeps_runtime_when_asked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _ccb, runtime, bridge, launcher = _cleanup_case(tmp_path, monkeypatch)
    try:
        launcher.cleanup(quiet=True, remove_runtime=False)
        assert _wait_gone(bridge.pid), "the bridge is a leak even when the dir is kept"
        assert runtime.exists(), "remove_runtime=False must keep the dir"
    finally:
        _stop([bridge])


@needs_proc
def test_cleanup_leaves_bridge_when_panes_are_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _ccb, runtime, bridge, launcher = _cleanup_case(tmp_path, monkeypatch)
    try:
        # The dir must stay too: otherwise the bridge exits on its own because
        # its runtime is gone, which proves nothing about the signalling gate.
        launcher.cleanup(quiet=True, kill_panes=False, remove_runtime=False)
        time.sleep(0.5)
        assert bridge.poll() is None, "kill_panes=False must not have signalled the bridge"
        assert (runtime / "codex" / "history").is_dir(), "the bridge exited for an unrelated reason"
        # And the pid file is still the only reason to look: the bridge is still
        # the process that file names, which is what the gate withheld.
        assert (runtime / "codex" / "bridge.pid").read_text(encoding="utf-8").strip() == str(bridge.pid)
    finally:
        _stop([bridge])


def _load_bridge_module() -> Any:
    loader = SourceFileLoader("codex_dual_bridge_under_test", str(BRIDGE))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = module
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------------- #
# 10. Fix-back 2: empty-argument shift in argv identity
# --------------------------------------------------------------------------- #


@needs_proc
def test_empty_argv_element_does_not_shift_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`[<cmd>, "", <bridge>, --runtime-dir, X]` is NOT the bridge.

    Dropping empty argv parts would shift every position by one, which is how a
    process could present the real script at what *looked* like argv[1]. The
    empty element is real here: the kernel keeps it in /proc/<pid>/cmdline.

    `yes` is the host process. GNU `yes` parses options in its default mode and
    dies on an unrecognised `--runtime-dir`, which would leave the test asserting
    against a process that had already exited -- so it is spawned with
    `POSIXLY_CORRECT=1`, where the arguments are merely strings to repeat and it
    stays up. The precondition below then proves the /proc argv really is the
    intended one before any identity work happens.
    """
    ccb = _load_ccb_module()
    root = tmp_path / "ai-1"
    slot = root / "codex"
    slot.mkdir(parents=True)

    intended_argv = [
        "yes",
        "",
        str(BRIDGE),
        "--runtime-dir",
        str(slot),
        "--session-id",
        "ai-1",
    ]
    env = os.environ.copy()
    env["POSIXLY_CORRECT"] = "1"
    impostor = subprocess.Popen(
        intended_argv,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    signals: list[tuple[int, int]] = []

    def _record_kill(pid: int, sig: int) -> None:
        signals.append((pid, sig))

    def _record_killpg(pgid: int, sig: int) -> None:
        signals.append((-pgid, sig))

    try:
        # Precondition: the process is UP *and* /proc shows the intended argv,
        # empty element included. Without this the test could assert about an
        # argv that never existed (or about a process `yes` already exited).
        assert _wait_for(lambda: _proc_argv(impostor.pid) == intended_argv, timeout=2.0), (
            f"precondition failed: /proc argv is {_proc_argv(impostor.pid)!r}, "
            f"expected {intended_argv!r}"
        )
        assert impostor.poll() is None, "the host process exited before the assertion"

        (slot / "bridge.pid").write_text(str(impostor.pid), encoding="utf-8")
        monkeypatch.setattr(ccb.os, "kill", _record_kill)
        monkeypatch.setattr(ccb.os, "killpg", _record_killpg)

        assert ccb._stop_codex_bridges(root, BRIDGE_SCRIPT) == 0
        assert signals == [], f"an empty-argument shift was signalled: {signals}"
        assert impostor.poll() is None
    finally:
        monkeypatch.undo()
        _stop([impostor])


# --------------------------------------------------------------------------- #
# 11. Fix-back 2: a same-named script elsewhere is a different program
# --------------------------------------------------------------------------- #


def test_same_named_script_elsewhere_is_never_signalled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The identity is the launcher's OWN script path, not the file name."""
    ccb = _load_ccb_module()
    root = tmp_path / "ai-1"
    slot = root / "codex"
    _make_runtime(slot)

    # A byte-identical copy: only its realpath differs.
    other_lib = tmp_path / "other" / "lib"
    other_lib.mkdir(parents=True)
    copy_script = other_lib / "codex_dual_bridge.py"
    shutil.copyfile(BRIDGE, copy_script)

    copy_proc = subprocess.Popen(
        [sys.executable, str(copy_script), "--runtime-dir", str(slot), "--session-id", "ai-1"],
        env=_bridge_env(slot, launcher_pid=os.getpid()),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        # A direct child, so it still sees a live launcher and stays up.
        start_new_session=False,
    )
    signals: list[tuple[int, int]] = []

    def _record_kill(pid: int, sig: int) -> None:
        signals.append((pid, sig))

    def _record_killpg(pgid: int, sig: int) -> None:
        signals.append((-pgid, sig))

    try:
        assert _wait_for(lambda: (slot / "history").is_dir()), "the copy never initialised"
        (slot / "bridge.pid").write_text(str(copy_proc.pid), encoding="utf-8")
        monkeypatch.setattr(ccb.os, "kill", _record_kill)
        monkeypatch.setattr(ccb.os, "killpg", _record_killpg)

        assert ccb._stop_codex_bridges(root, BRIDGE_SCRIPT) == 0
        assert signals == [], f"a same-named copy elsewhere was signalled: {signals}"
        assert copy_proc.poll() is None, "a same-named copy elsewhere was stopped"
    finally:
        monkeypatch.undo()
        _stop([copy_proc])


# --------------------------------------------------------------------------- #
# 12. Fix-back 2: bytes arriving after the deadline, before the next poll wakes
# --------------------------------------------------------------------------- #


def test_late_fragment_is_not_glued_despite_long_poll(tmp_path: Path) -> None:
    """Must fail on round-1/2 code: the fragment outlives a 2.0 s poll timeout.

    The reader must bound its own wait by the fragment deadline instead of
    sleeping the whole poll timeout and then gluing whatever arrived.
    """
    runtime = tmp_path / "ai-1" / "codex"
    _make_runtime(runtime)
    fifo = runtime / "input.fifo"
    proc = _spawn_bridge(
        runtime,
        launcher_pid=os.getpid(),
        extra_env={"CCB_BRIDGE_FRAGMENT_TIMEOUT_S": 0.5, "CCB_BRIDGE_POLL_TIMEOUT": 2.0},
    )
    try:
        assert _wait_for(lambda: (runtime / "history").is_dir()), "bridge never initialised"

        _write_partial_then_close(fifo, b'{"content": "abandoned", "marker": "marker-late"')
        # Past the 0.5 s fragment deadline, far inside the 2.0 s poll timeout --
        # and no discard log is awaited, so the timing is the assertion.
        time.sleep(0.7)

        _write_fifo(fifo, _request_line("late survivor", "marker-late-survivor"))
        assert _wait_for(lambda: "late survivor" in _claude_contents(runtime)), (
            "the expired fragment swallowed the request that followed it"
        )
        assert "abandoned" not in _claude_contents(runtime)
    finally:
        _stop([proc])


# --------------------------------------------------------------------------- #
# 13. Fix-back 3: a RELATIVE argv element is not identity evidence
# --------------------------------------------------------------------------- #


@needs_proc
def test_relative_script_path_is_never_signalled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Must fail on round-3 code: realpath alone would match the real script.

    `os.path.realpath` resolves a relative element against THIS process's cwd.
    With both processes in the repo root, `lib/codex_dual_bridge.py` canonicalizes
    to the launcher's own script, so a check without an absolute-path proof
    before canonicalizing would signal a process that only *looks* like it.
    """
    ccb = _load_ccb_module()
    root = tmp_path / "ai-1"
    slot = root / "codex"
    _make_runtime(slot)
    relative_script = os.path.join("lib", "codex_dual_bridge.py")

    # argv[1] is relative and cwd is ROOT, so it names the REAL script from the
    # launcher's cwd as well -- which is exactly the trap.
    relative_proc = subprocess.Popen(
        [sys.executable, relative_script, "--runtime-dir", str(slot), "--session-id", "ai-1"],
        env=_bridge_env(slot, launcher_pid=os.getpid()),
        cwd=str(ROOT),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        # A direct child, so it still sees a live launcher and stays up.
        start_new_session=False,
    )
    signals: list[tuple[int, int]] = []

    def _record_kill(pid: int, sig: int) -> None:
        signals.append((pid, sig))

    def _record_killpg(pgid: int, sig: int) -> None:
        signals.append((-pgid, sig))

    try:
        assert _wait_for(lambda: (slot / "history").is_dir()), "the relative-path bridge never initialised"
        # Confirms the trap is live: the relative element DOES name our script
        # from the launcher's cwd, so only the isabs guard can refuse it.
        argv = _proc_argv(relative_proc.pid)
        assert argv is not None and argv[1] == relative_script

        (slot / "bridge.pid").write_text(str(relative_proc.pid), encoding="utf-8")
        monkeypatch.chdir(ROOT)
        monkeypatch.setattr(ccb.os, "kill", _record_kill)
        monkeypatch.setattr(ccb.os, "killpg", _record_killpg)

        assert ccb._stop_codex_bridges(root, BRIDGE_SCRIPT) == 0
        assert signals == [], f"a relative script path was signalled: {signals}"
        assert relative_proc.poll() is None, "a relative script path was stopped"
    finally:
        monkeypatch.undo()
        _stop([relative_proc])
