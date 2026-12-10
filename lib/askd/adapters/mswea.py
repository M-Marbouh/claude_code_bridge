"""Unified askd adapter for the `mswea` (mini-SWE-agent) provider.

Unlike the pane-injection providers, nothing is pasted into the viewer pane.
Each ask spawns `lib/mswea_runner.py` as a ONE-SHOT subprocess (in its own
session/process group), writes progress and the final reply to the session's
viewer log, and returns a `ProviderResult`. No server or daemon is left behind.

Runtime paths are OWNER-controlled: `<home>/.ccb/mswea/<session_id>/`, derived
only from a validated session id. A checkout cannot choose state, the view log
or mini's global config (G2), and the runner's own cwd is that directory, never
the project checkout (G1).

Timeouts mirror Hermes: progress mode means a wall-clock `deadline` plus an
`idle_timeout` fed by view-log growth. `wall_time_s` is also a hard adapter
deadline, because mini only checks its own limit between queries. Cancel and
timeout kill the whole runner process group (SIGTERM ~2 s, then SIGKILL) and
ALWAYS remove the labelled container with bounded docker calls that fit inside
the daemon's post-deadline allowance. mswea has no CCB_MSWEA_* timeout pair:
`askd_timeout` falls back to the Codex idle/max settings, as for Hermes.

The adapter subtracts a 2.5 s margin from an explicit budget of 15 s or more
(never shrinking a budget below 5 s) so the terminal result, cleanup and the
completion hook normally fit inside the daemon's 5 s allowance. A pathological
stall of EVERY cleanup step at once can still make the foreground reply say
failed while the persisted receipt says incomplete; the receipt is
authoritative.
"""
from __future__ import annotations

import contextlib
import json
import os
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any

import mswea_workspace

from askd_runtime import log_path, write_log
from askd_timeout import codex_idle_timeout_s, codex_max_wait_s, positive_timeout_s
from completion_hook import (
    COMPLETION_STATUS_CANCELLED,
    COMPLETION_STATUS_COMPLETED,
    COMPLETION_STATUS_FAILED,
    COMPLETION_STATUS_INCOMPLETE,
    notify_completion,
)
from mswea_comm import (
    MsweaConfigError,
    MsweaStateError,
    build_payload,
    build_runner_argv,
    classify_result,
    docker_container_ids,
    docker_endpoint_is_local,
    docker_engine_info,
    docker_reachable,
    find_interpreter,
    guard_container_work_dir,
    interpreter_error,
    load_config,
    load_session_file,
    parse_result,
    runner_env,
    sanitize_log_text,
    session_runtime_dir,
    viewer_alive,
    write_last_error,
)
from pane_registry import validate_route
from project_id import compute_ccb_project_id
from providers import HASKD_SPEC
from task_receipts import PersistOutcome, persist_proven_result
from terminal import get_backend_for_session

from askd.adapters.base import (
    BaseProviderAdapter,
    PaneDeathTracker,
    ProviderRequest,
    ProviderResult,
    QueuedTask,
    probe_pane_liveness,
    route_session_key,
)


def _write_log(line: str) -> None:
    write_log(log_path(HASKD_SPEC.log_file_name), line)


def _normalize_path(value: str) -> str:
    try:
        return str(Path(value).expanduser().resolve())
    except Exception:
        return os.path.normcase(os.path.abspath(os.path.expanduser(value)))


def _load_destination(req: ProviderRequest) -> tuple[Path | None, dict[str, Any] | None, str]:
    work_dir = Path(req.work_dir).expanduser().resolve()
    session_path = Path(req.route.session_file).expanduser() if req.route.present else None
    loaded = load_session_file(work_dir, session_path)
    if not loaded:
        return None, None, "No active mswea session found for work_dir."
    path, data = loaded
    if data.get("active") is not True:
        return path, data, "mswea session is inactive."
    recorded_work_dir = str(data.get("work_dir") or "").strip()
    if not recorded_work_dir or _normalize_path(recorded_work_dir) != _normalize_path(str(work_dir)):
        return path, data, "mswea session work directory does not match the request."
    if req.route.present:
        try:
            request_project_id = compute_ccb_project_id(work_dir)
        except Exception:
            request_project_id = ""
        outcome = validate_route(
            live_id=req.route.live_id,
            launch_id=req.route.launch_id,
            provider="mswea",
            pane_id=req.route.pane_id,
            terminal=req.route.terminal,
            session_file=req.route.session_file,
            ccb_project_id=req.route.ccb_project_id,
            request_project_id=request_project_id,
            caller_pane_id=req.caller_pane_id or req.route.caller_pane_id,
            caller_terminal=req.caller_terminal or req.route.caller_terminal,
            caller_live_id=req.route.caller_live_id,
            caller_token=req.route.caller_token,
        )
        if not outcome.ok:
            return path, data, f"Routed mswea destination is no longer available ({outcome.error})."
    return path, data, ""


def _check_pane(data: dict[str, Any], work_dir: Path, session_dir: Path) -> tuple[Any | None, str]:
    pane_id = str(data.get("pane_id") or "").strip()
    marker = str(data.get("pane_title_marker") or "").strip()
    if not pane_id or not marker:
        return None, "mswea session pane identity is incomplete."
    backend = get_backend_for_session(data)
    if backend is None:
        return None, "Terminal backend not available."
    try:
        if not backend.is_alive(pane_id):
            return None, "mswea viewer pane is not available."
        finder = getattr(backend, "find_pane_by_title_marker", None)
        resolved = str(finder(marker, str(work_dir)) or "").strip() if callable(finder) else ""
    except Exception:
        return None, "mswea viewer pane could not be verified."
    if resolved != pane_id:
        return None, "mswea viewer pane identity changed or could not be verified."
    if not viewer_alive(session_dir):
        return None, "mswea viewer process is not available."
    return backend, ""


def _append_view_log(path: Path, text: str) -> None:
    """Only runner progress and the adapter's fixed [status] line land here (G7)."""
    clean = sanitize_log_text(text)
    if not clean:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(clean if clean.endswith("\n") else clean + "\n")
    except OSError:
        pass


RUN_INTENT_NAME = "run-intent.json"
GENERATION_SIDECAR_NAME = "state.generation"
TRAILER_PREFIX = "[mswea workspace]"
_MAX_TRAILER_NAMES = 12
_MAX_TRAILER_NAME_CHARS = 120
_TRAILER_LABELS = (
    "base commit",
    "files changed",
    "changed",
    "patch",
    "review, then run",
    "execution surface",
    "withheld",
    "omitted from patch",
    "no fresh patch",
    "ref",
)

_ERROR_HISTORY_RESET = (
    "mswea refused to start: the previous conversation could not be moved "
    "aside; nothing was run."
)
_ERROR_RUN_INTENT_WRITE = (
    "mswea refused to start: the run intent could not be recorded; nothing was run."
)
_ERROR_RUN_INTENT_READ = (
    "mswea refused to start: the previous run intent is unreadable; inspect the "
    "session directory"
)
_ERROR_PREVIOUS_RUN = (
    "mswea refused to start: a previous container removal could not be "
    "verified; nothing was run."
)
_ERROR_ENGINE_CHANGED = (
    "mswea refused to start: the Docker engine changed since the previous run; "
    "nothing was run."
)
_ERROR_ENGINE_ID_REQUIRED = (
    "mswea snapshot mode needs a Docker engine that reports its id; the engine "
    "probe did not provide one."
)


class ConversationResetError(ValueError):
    """The saved conversation could not be moved aside; refuse before spawn."""


def _utc_stamp() -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


def _atomic_write(path: Path, text: str) -> None:
    """Unique 0600 staging beside `path`; the staging file is always removed on
    a failed publication (N5)."""
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    temp = Path(temp_name)
    try:
        try:
            os.write(fd, text.encode("utf-8", errors="replace"))
            os.fsync(fd)
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


def _write_private(path: Path, text: str) -> None:
    """Atomic 0600 write for host-side sidecars (patch files are the module's job)."""
    try:
        _atomic_write(path, text)
    except OSError:
        pass


def _write_atomic_record(path: Path, text: str) -> None:
    """Atomic 0600 write that RAISES: the caller must refuse when it fails (I1)."""
    _atomic_write(path, text)


def write_run_intent(session_dir: Path, record: dict[str, Any]) -> None:
    _write_atomic_record(
        session_dir / RUN_INTENT_NAME,
        json.dumps(record, sort_keys=True) + "\n",
    )


def read_run_intent(session_dir: Path) -> dict[str, Any]:
    """The recorded intent; raises ValueError when it cannot be trusted."""
    try:
        raw = (session_dir / RUN_INTENT_NAME).read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        raise ValueError(_ERROR_RUN_INTENT_READ) from None
    if not isinstance(data, dict):
        raise ValueError(_ERROR_RUN_INTENT_READ)
    for key in ("req_id", "session_id", "engine_id", "executable"):
        if not isinstance(data.get(key), str):
            raise ValueError(_ERROR_RUN_INTENT_READ)
    for key in ("DOCKER_HOST", "DOCKER_CONTEXT"):
        if not isinstance(data.get(key), str):
            raise ValueError(_ERROR_RUN_INTENT_READ)
    for key in ("runner_pid", "runner_start_ticks"):
        if key in data and type(data.get(key)) is not int:
            raise ValueError(_ERROR_RUN_INTENT_READ)
    return data


def _proc_start_ticks(pid: int) -> int | None:
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        rest = text[text.rindex(")") + 2:].split()
        return int(rest[19])  # field 22 (starttime) overall
    except (OSError, ValueError, IndexError):
        return None


def runner_still_alive(record: dict[str, Any]) -> bool:
    """Practical liveness: same pid AND same /proc start ticks (N6)."""
    pid = record.get("runner_pid")
    ticks = record.get("runner_start_ticks")
    if type(pid) is not int or pid <= 0 or type(ticks) is not int:
        return False
    return _proc_start_ticks(pid) == ticks


def _manual_step(record_path: Path) -> str:
    return (
        "verify no container with the mswea label runs on the recorded engine, "
        f"then delete {record_path}"
    )


def manual_clear_sentence(record_path: Path) -> str:
    return (
        "mswea refused to start: the previous runner is still alive; "
        + _manual_step(record_path)
    )


def remove_run_intent(session_dir: Path) -> None:
    with contextlib.suppress(OSError):
        (session_dir / RUN_INTENT_NAME).unlink()


def recorded_env(base_env: dict[str, str], record: dict[str, Any]) -> dict[str, str]:
    """Rebuild the docker env from the RECORD, not from the current process (I1)."""
    env = dict(base_env)
    for key in ("DOCKER_HOST", "DOCKER_CONTEXT"):
        env.pop(key, None)
        value = str(record.get(key) or "")
        if value:
            env[key] = value
    return env


def workspace_generation(config: dict[str, Any]) -> str:
    """Conversation identity: `live` or `snapshot:<policy id>` (plan 9.4)."""
    workspace = config.get("workspace") or {}
    if str(workspace.get("mode") or "live") == "live":
        return "live"
    return "snapshot:" + mswea_workspace.policy_id(
        tuple(workspace.get("exclude") or [])
    )


def _read_generation(session_dir: Path) -> str:
    try:
        return (session_dir / GENERATION_SIDECAR_NAME).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def prepare_conversation(session_dir: Path, generation: str) -> bool:
    """Move an incompatible conversation aside; True when it moved (I2, N4).

    The generation sidecar is removed BEFORE `state.json` moves (so a crash
    cannot leave a sidecar claiming a conversation that was not reset), and an
    orphan sidecar is removed when no state exists. Any failure raises so the
    ask is refused before spawn.
    """
    state = session_dir / "state.json"
    sidecar = session_dir / GENERATION_SIDECAR_NAME
    if not state.exists():
        if sidecar.exists():
            try:
                sidecar.unlink()
            except OSError:
                raise ConversationResetError(_ERROR_HISTORY_RESET) from None
        return False
    if _read_generation(session_dir) == generation:
        return False
    try:
        sidecar.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        raise ConversationResetError(_ERROR_HISTORY_RESET) from None
    stamp = _utc_stamp()
    target = session_dir / f"state.json.superseded-{stamp}"
    counter = 1
    while target.exists():
        target = session_dir / f"state.json.superseded-{stamp}-{counter}"
        counter += 1
    try:
        os.replace(state, target)
    except OSError:
        raise ConversationResetError(_ERROR_HISTORY_RESET) from None
    with contextlib.suppress(OSError):
        os.chmod(target, 0o600)
    return True


def write_generation(session_dir: Path, generation: str) -> None:
    _write_private(session_dir / GENERATION_SIDECAR_NAME, generation + "\n")


def _safe_trailer_name(name: Any) -> str:
    """One filename, stripped of controls and bidi overrides, then length-capped."""
    text = sanitize_log_text(name)
    escaped: list[str] = []
    for char in text:
        if char.isprintable() and char not in "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069":
            escaped.append(char)
        else:
            escaped.append(f"\\u{ord(char):04x}")
    capped = "".join(escaped)
    if len(capped) > _MAX_TRAILER_NAME_CHARS:
        capped = capped[:_MAX_TRAILER_NAME_CHARS] + "\u2026"
    return capped


def _normalised_line(line: str) -> str:
    """NFKC, drop format/control characters, casefold, collapse whitespace (I5)."""
    text = unicodedata.normalize("NFKC", str(line))
    kept: list[str] = []
    for char in text:
        if unicodedata.category(char) in {"Cf", "Cc", "Cs", "Co", "Cn"}:
            continue
        kept.append(char)
    return " ".join("".join(kept).casefold().split())


def _spoofs_trailer(normalised: str) -> bool:
    """(a) the trailer header, or (b) a label immediately followed by a colon (N1)."""
    if normalised == "mswea workspace" or normalised.startswith("[mswea workspace"):
        return True
    for label in _TRAILER_LABELS:
        if not normalised.startswith(label):
            continue
        rest = normalised[len(label):]
        if rest.lstrip().startswith(":"):
            return True
    return False


def neutralise_trailer_spoof(reply: str) -> str:
    """No model-authored line may pass for the host trailer or its fields (N1)."""
    lines: list[str] = []
    for line in str(reply or "").splitlines():
        lines.append("> " + line if _spoofs_trailer(_normalised_line(line)) else line)
    return "\n".join(lines)


def _trailer_ref(info: Any, patch: Any) -> str:
    sha = str(getattr(patch, "sha256", "") or "") if patch is not None else ""
    return (sha or str(info.base_commit))[:8]


def build_workspace_trailer(
    info: Any,
    patch: Any,
    *,
    note: str = "",
    names: list[str] | None = None,
) -> str:
    """Host values only: counts, shas, paths and sanitized display names."""
    if names is None and patch is not None:
        names = list(getattr(patch, "changed_paths", ()) or ())
    lines = [
        TRAILER_PREFIX,
        f"ref: {_trailer_ref(info, patch)}",
        f"base commit: {str(info.base_commit)[:8]}",
    ]
    if note:
        lines.append(f"no fresh patch: {sanitize_log_text(note)}")
    elif patch is not None and patch.has_changes and patch.patch_path is not None:
        lines.append(
            f"files changed: {int(patch.files_changed)} "
            f"(+{int(patch.additions)} -{int(patch.deletions)})"
        )
        if names:
            shown = [_safe_trailer_name(name) for name in names[:_MAX_TRAILER_NAMES]]
            extra = len(names) - len(shown)
            line = "changed: " + ", ".join(shown)
            if extra > 0:
                line += f" (and {extra} more)"
            lines.append(line)
        path = shlex.quote(sanitize_log_text(str(patch.patch_path)))
        lines.append(f"patch: {path} sha256 {str(patch.sha256)[:8]}")
        lines.append(
            "review, then run from the project root: "
            f"git apply --check {path} && git apply {path}"
        )
        flags = list(patch.flags or [])
        if flags:
            shown_flags = flags[:12]
            line = "execution surface: " + ", ".join(
                _safe_trailer_name(flag) for flag in shown_flags
            )
            if len(flags) > len(shown_flags):
                line += f" (and {len(flags) - len(shown_flags)} more)"
            lines.append(line)
    else:
        lines.append("no workspace changes")
    lines.append(
        f"withheld: {int(info.withheld)} file(s) by filename screening only"
    )
    if patch is not None:
        lines.append(f"omitted from patch: {int(patch.omitted)} path(s)")
    return "\n".join(lines)


def _terminate_group(proc: subprocess.Popen, *, grace_s: float = 2.0) -> None:
    """SIGTERM the group, then SIGKILL it EVEN IF the leader already exited (G3).

    `start_new_session=True` makes the child its own group leader, so the saved
    pgid is the leader pid even after it is reaped. Killing only while the
    leader runs would leave a descendant holding the container or the pipe.
    """
    pgid = int(proc.pid)
    if proc.poll() is None:
        try:
            if hasattr(os, "killpg"):
                os.killpg(pgid, signal.SIGTERM)
            else:  # pragma: no cover - Windows
                proc.terminate()
        except (ProcessLookupError, OSError):
            pass
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=grace_s)
    try:
        if hasattr(os, "killpg"):
            os.killpg(pgid, signal.SIGKILL)
        else:  # pragma: no cover - Windows
            proc.kill()
    except (ProcessLookupError, OSError):
        pass
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=0.3)


def _abandon_unrecorded_runner(proc: subprocess.Popen) -> None:
    """Kill and reap a runner whose identity could not be recorded (N6).

    A live runner that no record points at would let the next ask's recovery
    decide the previous run is gone and spawn a second one. SIGKILL the whole
    group first (so it cannot read stdin before it dies), then reap it and
    close its pipes.
    """
    pgid = int(proc.pid)
    try:
        if hasattr(os, "killpg"):
            os.killpg(pgid, signal.SIGKILL)
        else:  # pragma: no cover - Windows
            proc.kill()
    except ProcessLookupError:  # already gone
        pass
    except OSError:  # no permission or no such group; the reap below decides
        pass
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=2)
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            with contextlib.suppress(OSError):
                stream.close()


def _sweep_group(pgid: int) -> None:
    """SIGKILL any process still in the runner's saved group (H3a).

    A runner that exits normally can leave a descendant (a shell, a docker
    client) behind; `_terminate_group` only runs on cancel/timeout.
    """
    try:
        if hasattr(os, "killpg"):
            os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, OSError):
        pass


def _submission_started(task: QueuedTask) -> float:
    """Monotonic time of SUBMISSION, not worker start (J3).

    The daemon measures its wait from submission; measuring from the claim made
    a queued ask return `failed` at the daemon limit while its receipt later
    said `incomplete`.
    """
    started = time.monotonic()
    try:
        created_ms = float(getattr(task, "created_ms", 0) or 0)
    except (TypeError, ValueError):
        created_ms = 0.0
    if created_ms > 0:
        waited = max(0.0, (time.time() * 1000.0 - created_ms) / 1000.0)
        started -= waited
    return started


def _turn_bounds(req: ProviderRequest, started: float, wall_time_s: float) -> tuple[float | None, float | None]:
    """(hard deadline, idle timeout) for one turn (H4).

    Mirrors the Hermes budget and additionally makes `wall_time_s` a hard
    adapter deadline, so a blocked model call cannot outlive it.
    """
    progress_mode = not req.timeout_explicit and not req.delivery_only
    idle_timeout = positive_timeout_s(req.idle_timeout_s, codex_idle_timeout_s()) if progress_mode else None
    max_wait = positive_timeout_s(req.max_wait_s, codex_max_wait_s()) if progress_mode else None
    deadline = (
        started + max_wait
        if max_wait is not None
        else (None if float(req.timeout_s) < 0 else started + float(req.timeout_s))
    )
    if wall_time_s > 0:
        wall_deadline = started + wall_time_s
        deadline = wall_deadline if deadline is None else min(deadline, wall_deadline)
    # K3: leave headroom for termination, cleanup and the completion hook
    # inside the daemon's 5 s allowance, without making a short budget shorter.
    if req.timeout_explicit and float(req.timeout_s) >= 15.0 and deadline is not None:
        reduced = deadline - 2.5
        if reduced >= started + 5.0:
            deadline = reduced
    return deadline, idle_timeout


def _acquire_session_lock(session_dir: Path, task: QueuedTask, deadline: float | None):
    """Advisory exclusive flock for one session (H2); None if unavailable.

    Returns an fd on success, or the string "cancelled"/"timeout" when the
    waiter must give up without spawning.
    """
    try:
        import fcntl
    except ImportError:  # pragma: no cover - Windows
        return None
    path = session_dir / "run.lock"
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return "error"  # fail closed: an unlockable session must not run (J2)
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if task.cancel_event and task.cancel_event.is_set():
                os.close(fd)
                return "cancelled"
            if deadline is not None and time.monotonic() >= deadline:
                os.close(fd)
                return "timeout"
            time.sleep(0.1)
        except OSError:
            os.close(fd)
            return "error"


def _release_session_lock(fd) -> None:
    if not isinstance(fd, int):
        return
    try:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)
    except (ImportError, OSError):
        pass
    with contextlib.suppress(OSError):
        os.close(fd)


def _docker_cleanup(
    req_id: str,
    *,
    enabled: bool,
    env: dict[str, str],
    executable: str,
    session_id: str = "",
) -> bool:
    """Bounded, VERIFIED, label-based removal after EVERY outcome (G3, 9.1, I4).

    One label only: the SESSION label when a session id exists (every container
    carries it), otherwise the request label. Two lookups plus one removal keep
    a full cleanup inside the existing 0.7/1.2/0.7 s budget. True only when the
    post-removal lookup affirmatively shows none; any failure or leftover is
    False.
    """
    if not enabled:
        return True
    label = (
        f"ccb-mswea-session={session_id}"
        if session_id
        else f"ccb-mswea={req_id}"
    )
    try:
        ids = docker_container_ids(
            label, executable=executable, env=env, timeout_s=0.7
        )
        if ids is None:
            _write_log(f"[WARN] mswea container cleanup could not verify removal req_id={req_id}")
            return False
        if ids:
            result = subprocess.run(
                [executable, "rm", "-f", *ids],
                capture_output=True,
                text=True,
                timeout=1.2,
                env=env,
            )
            if result.returncode != 0:
                _write_log(
                    f"[WARN] mswea container removal failed req_id={req_id} label={label}"
                )
                return False
        remaining = docker_container_ids(
            label, executable=executable, env=env, timeout_s=0.7
        )
        if remaining is None:
            _write_log(f"[WARN] mswea container cleanup could not verify removal req_id={req_id}")
            return False
        if remaining:
            _write_log(
                f"[WARN] mswea container cleanup left {len(remaining)} container(s) "
                f"label={label}"
            )
            return False
        return True
    except Exception as exc:  # never mask the turn's own result
        _write_log(f"[WARN] mswea docker cleanup failed req_id={req_id}: {type(exc).__name__}")
        return False


class _StreamCollector(threading.Thread):
    def __init__(self, stream) -> None:
        super().__init__(daemon=True)
        self._stream = stream
        self.chunks: list[str] = []

    def run(self) -> None:
        with contextlib.suppress(Exception):
            for line in iter(self._stream.readline, ""):
                self.chunks.append(line)
        with contextlib.suppress(Exception):
            self._stream.close()

    @property
    def text(self) -> str:
        return "".join(self.chunks)


class MsweaAdapter(BaseProviderAdapter):
    """Run mini-SWE-agent headless, one short process per ask, with memory."""

    @property
    def key(self) -> str:
        return "mswea"

    @property
    def spec(self):
        return HASKD_SPEC

    @property
    def session_filename(self) -> str:
        return ".mswea-session"

    def load_session(self, work_dir: Path):
        loaded = load_session_file(work_dir)
        return loaded[1] if loaded else None

    def compute_session_key(self, session: Any) -> str:
        if not isinstance(session, dict):
            return "mswea:unknown"
        project_id = str(session.get("ccb_project_id") or "").strip()
        return f"mswea:{project_id}" if project_id else "mswea:unknown"

    def _failed(self, task: QueuedTask, session_key: str, reply: str) -> ProviderResult:
        return self._finish(task, ProviderResult(
            exit_code=1, reply=reply, req_id=task.req_id, session_key=session_key,
            done_seen=False, status=COMPLETION_STATUS_FAILED,
        ))

    def handle_task(self, task: QueuedTask) -> ProviderResult:
        req = task.request
        started = _submission_started(task)
        work_dir = Path(req.work_dir).expanduser().resolve()
        docker = False
        env: dict[str, str] = {}

        session_path, session, error = _load_destination(req)
        if error or session is None:
            return self._finish(task, ProviderResult(
                exit_code=1, reply=error or "mswea session unavailable.", req_id=task.req_id,
                session_key=self.compute_session_key(session), done_seen=False,
                status=COMPLETION_STATUS_FAILED,
            ))

        session_key = (
            route_session_key(self.key, req.route) if req.route.present
            else self.compute_session_key(session)
        )

        # J2b: an unrouted ask is bound at acceptance. A relaunch between
        # acceptance and the worker running would otherwise run another launch.
        if req.mswea_session_id and str(session.get("session_id") or "") != req.mswea_session_id:
            return self._failed(
                task, session_key,
                "the mswea session changed while this ask was queued; nothing was run.",
            )

        if req.peer_delivery:
            return self._failed(
                task, session_key,
                "Cross-project peer delivery to mswea is not supported in this version; "
                "nothing was run.",
            )
        if req.delivery_only:
            return self._failed(
                task, session_key,
                "mswea does not support one-way notify in this version; use a normal ask "
                "that waits for a reply.",
            )

        try:
            config = load_config()
        except MsweaConfigError as exc:
            return self._failed(task, session_key, str(exc))
        docker = config.get("environment") == "docker"

        session_id = str(session.get("session_id") or "").strip()
        try:
            session_dir = session_runtime_dir(session_id)
        except MsweaStateError as exc:
            return self._failed(task, session_key, str(exc))
        try:
            session_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(session_dir, 0o700)
        except OSError:
            pass
        state_path = session_dir / "state.json"
        view_log = session_dir / "view.log"
        mini_dir = session_dir / "mini"
        last_error = session_dir / "last-error.log"
        try:
            mini_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(mini_dir, 0o700)
        except OSError:
            pass

        backend, error = _check_pane(session, work_dir, session_dir)
        if error or backend is None:
            return self._failed(task, session_key, error)
        pane_id = str(session["pane_id"])

        interpreter = find_interpreter(config)
        if not interpreter:
            return self._failed(task, session_key, interpreter_error())

        # Role/policy refusal BEFORE anything can be spawned. Repeated right
        # before spawn below, so a revocation during setup is still judged.
        from delivery_policy import refusal_for_request

        refusal = refusal_for_request(
            req, self.key, expected_pane=pane_id, session=session
        )
        if refusal:
            _write_log(
                f"[INFO] policy refused provider=mswea req_id={task.req_id} reason={refusal}"
            )
            return self._failed(task, session_key, refusal)

        # Re-check destination identity and role immediately before spawning:
        # the pane or viewer can be replaced during config/interpreter resolution.
        backend, error = _check_pane(session, work_dir, session_dir)
        if error or backend is None:
            return self._failed(task, session_key, error)
        refusal = refusal_for_request(
            req, self.key, expected_pane=pane_id, session=session
        )
        if refusal:
            return self._failed(task, session_key, refusal)

        wall_time_s = float(config.get("wall_time_s") or 0)
        deadline, idle_timeout = _turn_bounds(req, started, wall_time_s)

        # H4: never spawn after the adapter has already decided the turn is over.
        if task.cancel_event and task.cancel_event.is_set():
            return self._finish(task, ProviderResult(
                exit_code=1, reply="mini-SWE-agent request cancelled before starting.",
                req_id=task.req_id, session_key=session_key, done_seen=False,
                status=COMPLETION_STATUS_CANCELLED,
            ))
        if deadline is not None and time.monotonic() >= deadline:
            return self._finish(task, ProviderResult(
                exit_code=2, reply="mini-SWE-agent timed out before starting.",
                req_id=task.req_id, session_key=session_key, done_seen=False,
                status=COMPLETION_STATUS_INCOMPLETE,
            ))

        # H2: one advisory flock per session, held for the whole runner lifetime.
        lock = _acquire_session_lock(session_dir, task, deadline)
        if lock == "cancelled":
            return self._finish(task, ProviderResult(
                exit_code=1,
                reply="mini-SWE-agent request cancelled while waiting for another ask in this session.",
                req_id=task.req_id, session_key=session_key, done_seen=False,
                status=COMPLETION_STATUS_CANCELLED,
            ))
        if lock == "timeout":
            return self._finish(task, ProviderResult(
                exit_code=2,
                reply="mini-SWE-agent timed out waiting for another ask in this session.",
                req_id=task.req_id, session_key=session_key, done_seen=False,
                status=COMPLETION_STATUS_INCOMPLETE,
            ))
        if lock == "error":
            return self._failed(
                task, session_key,
                "mswea could not acquire this session's run lock; nothing was run.",
            )
        def _authorise() -> tuple[Any | None, str]:
            """Exact destination + pane + role validation, re-run under the lock (N10).

            The SESSION is re-loaded from the request, never taken from the
            cached copy accepted before the lock.
            """
            nonlocal session
            _path, fresh, error = _load_destination(req)
            if error or fresh is None:
                return None, error or "mswea session unavailable."
            if req.mswea_session_id and str(fresh.get("session_id") or "") != req.mswea_session_id:
                return None, (
                    "the mswea session changed while this ask was queued; "
                    "nothing was run."
                )
            if not str(fresh.get("pane_id") or "").strip():
                return None, "mswea session pane identity is incomplete."
            session = fresh
            checked, err = _check_pane(fresh, work_dir, session_dir)
            if err or checked is None:
                return None, err
            refusal = refusal_for_request(
                req,
                self.key,
                expected_pane=str(fresh.get("pane_id") or ""),
                session=fresh,
            )
            if refusal:
                return None, refusal
            return checked, ""

        try:
            backend, auth_error = _authorise()
            if auth_error or backend is None:
                return self._failed(task, session_key, auth_error)
            pane_id = str(session["pane_id"])

            found = shutil.which("docker") if docker else ""
            docker_bin = (
                os.path.realpath(os.path.abspath(found)) if found else ("docker" if docker else "")
            )
            env = runner_env(
                global_config_dir=mini_dir,
                model_retries=int(config.get("model_retries", 3)),
                docker_executable=docker_bin,
                docker_host=str((config.get("docker") or {}).get("host") or ""),
            )

            workspace = config.get("workspace") or {}
            snapshot = str(workspace.get("mode") or "live") == "snapshot"
            generation = workspace_generation(config)
            workspace_info: Any = None
            patch_result: Any = None
            patch_note = ""
            engine_id = ""
            rootless: bool | None = None
            run_record: dict[str, Any] | None = None

            def _remaining() -> float | None:
                if deadline is None:
                    return None
                return max(0.0, deadline - time.monotonic())

            def _cancelled() -> ProviderResult:
                return self._finish(task, ProviderResult(
                    exit_code=1, reply="mini-SWE-agent request cancelled before starting.",
                    req_id=task.req_id, session_key=session_key, done_seen=False,
                    status=COMPLETION_STATUS_CANCELLED,
                ))

            def _timed_out(note: str) -> ProviderResult:
                return self._finish(task, ProviderResult(
                    exit_code=2, reply=note, req_id=task.req_id,
                    session_key=session_key, done_seen=False,
                    status=COMPLETION_STATUS_INCOMPLETE,
                ))

            # I4: authorization is re-run before ANY setup, under the lock.
            backend, auth_error = _authorise()
            if auth_error or backend is None:
                return self._failed(task, session_key, auth_error)

            def _step_budget(default: float) -> tuple[float | None, ProviderResult | None]:
                """min(default, remaining); below 0.25 s the ask is out of time (N10)."""
                left = _remaining()
                if left is not None and left < 0.25:
                    return None, _timed_out("mini-SWE-agent timed out before starting.")
                return (default if left is None else min(default, left)), None

            # N6: a recorded intent blocks THIS session in ANY current mode. The
            # engine is re-probed with the RECORDED env/executable before any
            # cleanup or clearing; a live recorded runner refuses outright.
            if (session_dir / RUN_INTENT_NAME).exists():
                record_path = session_dir / RUN_INTENT_NAME
                try:
                    run_record = read_run_intent(session_dir)
                except ValueError:
                    return self._failed(
                        task,
                        session_key,
                        f"{_ERROR_RUN_INTENT_READ} ({_manual_step(record_path)})",
                    )
                if runner_still_alive(run_record):
                    return self._failed(
                        task, session_key, manual_clear_sentence(record_path)
                    )
                rec_env = recorded_env(env, run_record)
                rec_exe = str(run_record.get("executable") or "").strip() or "docker"
                probe_timeout, expired = _step_budget(10.0)
                if expired is not None:
                    return expired
                current_id, _current_rootless, probe_error = docker_engine_info(
                    executable=rec_exe,
                    env=rec_env,
                    timeout_s=probe_timeout or 10.0,
                )
                recorded_engine = str(run_record.get("engine_id") or "")
                if probe_error or not current_id or current_id != recorded_engine:
                    return self._failed(
                        task,
                        session_key,
                        _ERROR_ENGINE_CHANGED + f" ({_manual_step(record_path)})",
                    )
                verified = _docker_cleanup(
                    str(run_record.get("req_id") or task.req_id),
                    enabled=True,
                    env=rec_env,
                    executable=rec_exe,
                    session_id=str(run_record.get("session_id") or session_id),
                )
                if not verified:
                    return self._failed(
                        task,
                        session_key,
                        _ERROR_PREVIOUS_RUN + f" ({_manual_step(record_path)})",
                    )
                remove_run_intent(session_dir)
                run_record = None

            # I3: one engine probe for the CURRENT ask.
            if docker:
                if task.cancel_event and task.cancel_event.is_set():
                    return _cancelled()
                if deadline is not None and time.monotonic() >= deadline:
                    return _timed_out("mini-SWE-agent timed out before starting.")
                probe_timeout, expired = _step_budget(10.0)
                if expired is not None:
                    return expired
                user_mode = str((config.get("docker") or {}).get("user") or "auto")
                if snapshot or user_mode == "auto":
                    engine_id, rootless, reason = docker_engine_info(
                        executable=docker_bin,
                        env=env,
                        timeout_s=probe_timeout or 10.0,
                    )
                    if reason:
                        return self._failed(
                            task, session_key,
                            "mswea cannot start Docker: " + reason + ". If the daemon "
                            "uses a non-default socket, set docker.host in "
                            "~/.config/ccb/mswea.json.",
                        )
                    if snapshot and not engine_id:
                        return self._failed(task, session_key, _ERROR_ENGINE_ID_REQUIRED)
                    if rootless is None:
                        _append_view_log(
                            view_log,
                            "[workspace] Docker rootless status unknown; treating it as "
                            "rootful (set docker.user explicitly to override)",
                        )
                    if snapshot:
                        # N10: the locality probe gets min(default, remaining).
                        local_timeout, expired = _step_budget(10.0)
                        if expired is not None:
                            return expired
                        local, why = docker_endpoint_is_local(
                            executable=docker_bin,
                            env=env,
                            timeout_s=local_timeout or 10.0,
                        )
                        if not local:
                            return self._failed(task, session_key, why)
                else:
                    reachable, reason = docker_reachable(
                        executable=docker_bin,
                        env=env,
                        timeout_s=probe_timeout or 10.0,
                    )
                    if not reachable:
                        return self._failed(
                            task, session_key,
                            "mswea cannot start Docker: " + reason + ". If the daemon "
                            "uses a non-default socket, set docker.host in "
                            "~/.config/ccb/mswea.json.",
                        )
                if task.cancel_event and task.cancel_event.is_set():
                    return _cancelled()
                if deadline is not None and time.monotonic() >= deadline:
                    return _timed_out("mini-SWE-agent timed out while checking Docker.")

            # I4: the project guard runs BEFORE any snapshot work.
            if snapshot:
                try:
                    guard_container_work_dir(work_dir, session_dir=session_dir)
                except MsweaConfigError as exc:
                    return self._failed(task, session_key, str(exc))
                if task.cancel_event and task.cancel_event.is_set():
                    return _cancelled()
                budget, expired = _step_budget(60.0)
                if expired is not None:
                    return expired
                try:
                    workspace_info = mswea_workspace.ensure_snapshot(
                        work_dir,
                        session_dir,
                        exclude=tuple(workspace.get("exclude") or []),
                        max_mb=int(workspace.get("max_mb") or 1024),
                        timeout_s=budget or 60.0,
                    )
                except mswea_workspace.WorkspaceError as exc:
                    return self._failed(task, session_key, str(exc))
                if workspace_info.created_new:
                    _append_view_log(
                        view_log,
                        f"[workspace] snapshot created: {workspace_info.files} files, "
                        f"{workspace_info.withheld} withheld",
                    )
                else:
                    _append_view_log(
                        view_log,
                        f"[workspace] snapshot reused: {workspace_info.files} files",
                    )
                if task.cancel_event and task.cancel_event.is_set():
                    return _cancelled()

            # N10: no history prep after the budget is gone.
            left = _remaining()
            if left is not None and left < 0.25:
                return _timed_out("mini-SWE-agent timed out before starting.")
            # I2: a conversation that cannot be moved aside fails BEFORE spawn.
            try:
                reset = prepare_conversation(session_dir, generation)
            except ConversationResetError as exc:
                return self._failed(task, session_key, str(exc))
            if reset:
                _append_view_log(
                    view_log,
                    "[workspace] conversation reset: the workspace generation changed",
                )
            if task.cancel_event and task.cancel_event.is_set():
                return _cancelled()

            mount_dir = workspace_info.ws if workspace_info is not None else None
            try:
                payload = build_payload(
                    config,
                    req_id=task.req_id,
                    task=req.message,
                    session_id=session_id,
                    work_dir=work_dir,
                    state_path=state_path,
                    view_log=view_log,
                    mount_dir=mount_dir,
                    rootless=rootless,
                    engine_id=engine_id,
                    workspace_mode=str(workspace.get("mode") or "live"),
                    docker_executable=docker_bin,
                )
                argv = build_runner_argv(config, interpreter)
            except MsweaConfigError as exc:
                # Fail closed on the SECOND environment gate too (local without ack).
                return self._failed(task, session_key, str(exc))

            # I4: pane/role authorization immediately before the spawn.
            backend, auth_error = _authorise()
            if auth_error or backend is None:
                return self._failed(task, session_key, auth_error)

            # I1: record the intent BEFORE the spawn; failure refuses the ask.
            if snapshot:
                record = {
                    "req_id": task.req_id,
                    "session_id": session_id,
                    "engine_id": engine_id,
                    "DOCKER_HOST": str(env.get("DOCKER_HOST") or ""),
                    "DOCKER_CONTEXT": str(env.get("DOCKER_CONTEXT") or ""),
                    "executable": docker_bin or "docker",
                }
                try:
                    write_run_intent(session_dir, record)
                except OSError:
                    return self._failed(task, session_key, _ERROR_RUN_INTENT_WRITE)
                run_record = record

            status = COMPLETION_STATUS_FAILED
            reply = "mini-SWE-agent produced no usable result."
            extra: dict[str, Any] = {}
            cleanup_verified = not docker
            cleanup_env = recorded_env(env, run_record) if run_record else env
            cleanup_exe = (
                str(run_record.get("executable") or "")
                if run_record
                else ""
            ) or docker_bin or "docker"
            try:
                status, reply, extra = self._run_runner(
                    task,
                    argv=argv,
                    env=env,
                    payload=payload,
                    session_dir=session_dir,
                    view_log=view_log,
                    backend=backend,
                    pane_id=pane_id,
                    marker=str(session.get("pane_title_marker") or ""),
                    deadline=deadline,
                    idle_timeout=idle_timeout,
                    budget_start=started,
                    run_record=run_record,
                )
            finally:
                # EVERY outcome: success, failure, cancel, timeout, runner crash.
                cleanup_verified = _docker_cleanup(
                    task.req_id,
                    enabled=docker,
                    env=cleanup_env,
                    executable=cleanup_exe,
                    session_id=session_id,
                )

            # The record is cleared ONLY after an affirmatively verified cleanup.
            if run_record is not None and cleanup_verified:
                remove_run_intent(session_dir)

            # The conversation sidecar is written after the runner, only when a
            # saved state exists (plan 9.4). A missing sidecar next time is
            # legacy => superseded (I2).
            if state_path.exists():
                write_generation(session_dir, generation)

            # Patch and trailer: snapshot mode only, after verified cleanup.
            if snapshot and workspace_info is not None:
                if cleanup_verified:
                    remaining = _remaining()
                    if remaining is not None and remaining <= 0:
                        patch_note = "out of time"
                    else:
                        capture_timeout = (
                            20.0 if remaining is None else min(20.0, remaining)
                        )
                        try:
                            patch_result = mswea_workspace.capture_patch(
                                session_dir,
                                workspace_info,
                                exclude=tuple(workspace.get("exclude") or []),
                                max_mb=int(workspace.get("max_mb") or 1024),
                                timeout_s=capture_timeout,
                            )
                        except mswea_workspace.WorkspaceError as exc:
                            patch_note = (
                                "the workspace patch could not be captured ("
                                + str(exc)
                                + ")"
                            )
                else:
                    patch_note = "container removal could not be verified"
                names = (
                    list(patch_result.changed_paths)
                    if patch_result is not None and patch_result.has_changes
                    else []
                )
                trailer = build_workspace_trailer(
                    workspace_info, patch_result, note=patch_note, names=names
                )
                reply = neutralise_trailer_spoof(str(reply or "")) + "\n\n" + trailer
                _append_view_log(view_log, trailer)
        finally:
            _release_session_lock(lock)

        raw_error = str(extra.get("raw_error") or "")
        stderr_text = str(extra.get("stderr") or "")
        if status != COMPLETION_STATUS_COMPLETED and (raw_error or stderr_text):
            write_last_error(
                last_error,
                "runner error:\\n" + raw_error + "\\n\\nrunner stderr:\\n" + stderr_text,
            )

        _append_view_log(view_log, f"[{status}] {reply}")

        result = ProviderResult(
            exit_code=0 if status == COMPLETION_STATUS_COMPLETED else (2 if status == COMPLETION_STATUS_INCOMPLETE else 1),
            reply=reply,
            req_id=task.req_id,
            session_key=session_key,
            done_seen=False,  # mswea has no CCB_DONE marker; status carries the outcome
            log_path=str(view_log),
            status=status,
            extra={"state_path": str(state_path), "session_id": session_id},
        )
        return self._finish(task, result, conversation_id=session_id)

    def _run_runner(
        self,
        task: QueuedTask,
        *,
        argv: list[str],
        env: dict[str, str],
        payload: dict[str, Any],
        session_dir: Path,
        view_log: Path,
        backend: Any,
        pane_id: str,
        marker: str,
        deadline: float | None,
        idle_timeout: float | None,
        budget_start: float,
        run_record: dict[str, Any] | None = None,
    ) -> tuple[str, str, dict[str, Any]]:
        if task.cancel_event and task.cancel_event.is_set():
            return COMPLETION_STATUS_CANCELLED, "mini-SWE-agent request cancelled before a reply was observed.", {}
        if deadline is not None and time.monotonic() >= deadline:
            return COMPLETION_STATUS_INCOMPLETE, "mini-SWE-agent timed out before starting.", {}

        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(session_dir),  # G1: never the project checkout
                env=env,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
        except OSError:
            return (
                COMPLETION_STATUS_FAILED,
                "mini-SWE-agent could not be started.",
                {"raw_error": "OSError while starting the runner", "stderr": ""},
            )

        if run_record is not None:
            # N6: practical liveness only (pid + /proc start ticks), best-effort
            # where /proc is missing.
            run_record["runner_pid"] = int(proc.pid)
            ticks = _proc_start_ticks(int(proc.pid))
            if ticks is not None:
                run_record["runner_start_ticks"] = ticks
            try:
                _write_atomic_record(
                    session_dir / RUN_INTENT_NAME,
                    json.dumps(run_record, sort_keys=True) + "\n",
                )
            except OSError:
                # N6: a runner whose identity was not published must not keep
                # running. Kill it, deliver nothing, and leave the record as
                # written before the spawn (recovery handles it next ask).
                _abandon_unrecorded_runner(proc)
                return (
                    COMPLETION_STATUS_FAILED,
                    "mini-SWE-agent could not record its runner, so no task was started.",
                    {
                        "raw_error": "OSError while publishing the runner identity",
                        "stderr": "",
                    },
                )

        stdout_collector = _StreamCollector(proc.stdout)
        stderr_collector = _StreamCollector(proc.stderr)
        stdout_collector.start()
        stderr_collector.start()

        stdin_stream = proc.stdin

        def _feed_stdin() -> None:
            if stdin_stream is None:
                return
            with contextlib.suppress(Exception):
                stdin_stream.write(json.dumps(payload, ensure_ascii=False))
                stdin_stream.close()

        threading.Thread(target=_feed_stdin, daemon=True).start()

        pane_death = PaneDeathTracker()
        last_pane_check = 0.0
        last_change = budget_start
        last_size = -1
        outcome = ""

        while True:
            if task.cancel_event and task.cancel_event.is_set():
                outcome = "cancelled"
                _terminate_group(proc)
                break
            if proc.poll() is not None:
                break
            now = time.monotonic()
            try:
                size = view_log.stat().st_size
            except OSError:
                size = last_size
            if size != last_size:
                last_size = size
                last_change = now
                task.progress.update({"phase": "mswea_runner", "last_change_at": now, "log_bytes": size})
            if now - last_pane_check >= 1.0:
                liveness = probe_pane_liveness(backend, pane_id)
                if pane_death.observe(liveness):
                    outcome = "pane_died"
                    _terminate_group(proc)
                    break
                try:
                    resolved = str(backend.find_pane_by_title_marker(marker, str(session_dir)) or "").strip()
                    if resolved != pane_id:
                        outcome = "pane_replaced"
                        _terminate_group(proc)
                        break
                except Exception:
                    outcome = "pane_unverified"
                    _terminate_group(proc)
                    break
                if not viewer_alive(session_dir):
                    outcome = "viewer_died"
                    _terminate_group(proc)
                    break
                last_pane_check = now
            if idle_timeout is not None and now - last_change >= idle_timeout:
                outcome = "idle"
                _terminate_group(proc)
                break
            if deadline is not None and now >= deadline:
                outcome = "timeout"
                _terminate_group(proc)
                break
            time.sleep(0.25)

        # H3a: a NORMAL exit can still leave group members behind.
        _sweep_group(int(proc.pid))
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=2)
        stdout_collector.join(timeout=2)
        # Let the stderr drain finish before the diagnostics are written.
        stderr_collector.join(timeout=1.5)

        extra: dict[str, Any] = {"stderr": stderr_collector.text}
        if outcome == "cancelled":
            return COMPLETION_STATUS_CANCELLED, "mini-SWE-agent request cancelled before a reply was observed.", extra
        if outcome in {"pane_died", "pane_replaced", "pane_unverified", "viewer_died"}:
            return COMPLETION_STATUS_INCOMPLETE, "mswea viewer process was lost during the request.", extra
        if outcome == "idle":
            return COMPLETION_STATUS_INCOMPLETE, "mini-SWE-agent went idle before completing.", extra
        if outcome == "timeout":
            return COMPLETION_STATUS_INCOMPLETE, "mini-SWE-agent timed out before completing.", extra

        parsed = parse_result(stdout_collector.text)
        status, reply, _done = classify_result(parsed, exit_code=int(proc.returncode or 0))
        if parsed:
            extra.update(
                {
                    "raw_error": str(parsed.get("error") or ""),
                    "resumed": bool(parsed.get("resumed")),
                    "api_calls": parsed.get("api_calls"),
                    "messages_total": parsed.get("messages_total"),
                }
            )
        return status, reply, extra

    def _finish(
        self,
        task: QueuedTask,
        result: ProviderResult,
        *,
        conversation_id: str = "",
    ) -> ProviderResult:
        req = task.request
        persist_outcome = PersistOutcome.NO_RECEIPT
        try:
            persist_outcome = persist_proven_result(
                task.req_id, reply=result.reply, status=result.status,
                conversation_id=conversation_id,
            )
        except Exception:
            persist_outcome = PersistOutcome.FAILED
        if req.suppress_completion_hook or persist_outcome == PersistOutcome.FAILED:
            return result
        notify_completion(
            provider="mswea", output_file=req.output_path, reply=result.reply, req_id=task.req_id,
            done_seen=result.done_seen, status=result.status, caller=req.caller,
            email_req_id=req.email_req_id, email_msg_id=req.email_msg_id, email_from=req.email_from,
            work_dir=req.caller_work_dir or req.work_dir,
            caller_pane_id=req.caller_pane_id or (req.route.caller_pane_id if req.route.present else ""),
            caller_terminal=req.caller_terminal or (req.route.caller_terminal if req.route.present else ""),
            caller_live_id=req.route.caller_live_id if req.route.present else "",
            route_launch_id=req.route.launch_id if req.route.present else "",
        )
        return result
