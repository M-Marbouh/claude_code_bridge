"""Clear one live mswea conversation (the `autonew mswea` path).

mswea is headless: there is no pane to type `/new` into. "A new session" means
the saved conversation (`state.json`) is moved aside so the next ask starts
fresh with the first-turn instruction again. History is kept, never deleted.

The reset is fail-closed, mirroring the Pi branch of `autonew`:

* exactly ONE live mswea session must belong to this project, verified against
  the project's session file; zero and several both refuse;
* BOTH locks must be held for the whole move-aside -- the daemon's `run.lock`
  and the runner's `runner.lock` (A1); either one held refuses;
* an unexpired run-intent whose runner is still alive refuses (snapshot mode);
* the session file is re-read under the locks, so a relaunch between
  resolution and locking refuses instead of clearing the wrong directory.
"""
from __future__ import annotations

import contextlib
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

try:  # H5: autonew mswea must not traceback on a platform without fcntl.
    import fcntl
except ImportError:  # pragma: no cover - native Windows
    fcntl = None  # type: ignore[assignment]

import mswea_comm
from mswea_comm import (
    RUNNER_LOCK_NAME,
    RUN_INTENT_NAME,
    ConversationResetError,
    append_view_log,
    load_session_file,
    move_conversation_aside,
    read_run_intent,
    runner_still_alive,
    session_runtime_dir,
    session_view_log,
    viewer_alive,
)

BUSY_MESSAGE = "mswea is working on an ask; retry after it replies"

SessionFinder = Callable[[str], list[dict[str, Any]]]
PaneVerifier = Callable[[dict[str, Any], Path], str]


class LiveInventoryError(RuntimeError):
    """A launch record's live-session inventory is unusable; refuse (G3)."""


def _normalized(path: str | Path) -> str:
    return str(Path(path).expanduser().resolve())


def live_mswea_sessions(project_id: str) -> list[dict[str, Any]]:
    """Every live mswea viewer this project publishes, from its OWN inventory.

    G3: the source is the same published `live_sessions` inventory the rest of
    CCB uses (`peer_routing._live_entries_for_project`, which owns the stale/
    owner/project filtering and refuses a broken inventory). A session counts
    only when it is ACTIVE, its pane is alive with the matching title marker,
    and the viewer process is alive (`mswea_comm.viewer_alive`, the same check
    the adapter's `_check_pane` adds for a keep-open shell).
    """
    from peer_routing import InvalidInventoryError, _live_entries_for_project
    from terminal import get_backend_for_session

    wanted = (project_id or "").strip()
    if not wanted:
        return []
    try:
        entries, _present = _live_entries_for_project(wanted, "mswea")
    except InvalidInventoryError as exc:
        raise LiveInventoryError(str(exc)) from None

    found: list[dict[str, Any]] = []
    for record, live in entries:
        if not live.active:
            continue
        pane_id = str(live.pane_id or "").strip()
        marker = str(live.pane_title_marker or "").strip()
        if not pane_id or not marker:
            continue
        terminal = str(live.terminal or record.get("terminal") or "").strip().lower()
        backend = get_backend_for_session({"terminal": terminal})
        if backend is None:
            continue
        try:
            if not backend.is_alive(pane_id):
                continue
            finder = getattr(backend, "find_pane_by_title_marker", None)
            resolved = (
                str(finder(marker, str(live.work_dir or "")) or "").strip()
                if callable(finder)
                else ""
            )
        except Exception:
            continue
        if resolved != pane_id:
            continue
        launch_id = str(live.launch_id or record.get("ccb_session_id") or "").strip()
        try:
            runtime = session_runtime_dir(launch_id)
        except mswea_comm.MsweaStateError:
            continue
        if not viewer_alive(runtime):
            continue
        found.append(
            {
                "pane_id": pane_id,
                "pane_title_marker": marker,
                "session_file": str(live.session_file or "").strip(),
                "terminal": terminal,
                "work_dir": str(live.work_dir or record.get("work_dir") or "").strip(),
                "launch_id": launch_id,
            }
        )
    return found


def verify_session_pane(session: dict[str, Any], work_dir: Path) -> str:
    """The session file's pane identity must still be that exact live pane."""
    from terminal import get_backend_for_session

    pane_id = str(session.get("pane_id") or "").strip()
    marker = str(session.get("pane_title_marker") or "").strip()
    backend = get_backend_for_session(session)
    if not pane_id or not marker:
        return "mswea session pane identity is incomplete"
    if backend is None or not backend.is_alive(pane_id):
        return "mswea viewer pane is not active"
    finder = getattr(backend, "find_pane_by_title_marker", None)
    if not callable(finder) or str(finder(marker, str(work_dir)) or "").strip() != pane_id:
        return "mswea pane identity could not be verified"
    return ""


class _Locks:
    """Both session locks, released together in reverse order."""

    def __init__(self, session_dir: Path) -> None:
        self.paths = (session_dir / "run.lock", session_dir / RUNNER_LOCK_NAME)
        self.fds: list[int] = []

    def acquire(self) -> bool:
        for path in self.paths:
            try:
                fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
            except OSError:
                self.release()
                raise
            with contextlib.suppress(OSError):
                os.fchmod(fd, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                self.release()
                return False
            except OSError:
                os.close(fd)
                self.release()
                raise
            self.fds.append(fd)
        return True

    def release(self) -> None:
        while self.fds:
            fd = self.fds.pop()
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)


def _same_session(
    session: dict[str, Any], session_id: str, work_dir: Path, launch_id: str = ""
) -> bool:
    if session.get("active") is not True:
        return False
    if str(session.get("session_id") or "").strip() != session_id:
        return False
    if launch_id:
        # G1: the session file's session_id IS the launch id; ccb_session_id,
        # when present, must agree with it too.
        for key in ("session_id", "ccb_session_id"):
            value = str(session.get(key) or "").strip()
            if value and value != launch_id:
                return False
    recorded = str(session.get("work_dir") or "").strip()
    return bool(recorded) and _normalized(recorded) == _normalized(work_dir)


def reset_conversation(
    work_dir: str | Path,
    *,
    sessions_fn: SessionFinder | None = None,
    verify_pane_fn: PaneVerifier | None = None,
) -> tuple[bool, str]:
    """Clear the single live session's conversation. `(ok, message)`."""
    from project_id import compute_ccb_project_id

    if fcntl is None:
        return False, "mswea refresh is not supported on this platform"
    root = Path(work_dir).expanduser().resolve()
    try:
        project_id = compute_ccb_project_id(root)
    except Exception as exc:
        return False, f"mswea project identity could not be computed: {exc}"

    try:
        sessions = (sessions_fn or live_mswea_sessions)(project_id)
    except LiveInventoryError as exc:
        return False, f"{exc}; refusing to clear"
    if not sessions:
        return False, "no live mswea session for this project; refusing to clear"
    if len(sessions) != 1:
        return (
            False,
            f"{len(sessions)} live mswea sessions for this project; refusing to pick one",
        )
    live = sessions[0]

    loaded = load_session_file(root)
    if not loaded:
        return False, "mswea session file not found"
    session_path, session = loaded
    if session.get("active") is not True:
        return False, "mswea session is inactive"
    recorded = str(session.get("work_dir") or "").strip()
    if not recorded or _normalized(recorded) != str(root):
        return False, "mswea session work directory does not match this project"
    session_id = str(session.get("session_id") or "").strip()
    live_launch = str(live.get("launch_id") or "").strip()
    # G1: the session file's session_id IS the launch id (ccb writes both).
    for key in ("session_id", "ccb_session_id"):
        value = str(session.get(key) or "").strip()
        if live_launch and value and live_launch != value:
            return False, "mswea session file and launch record disagree on the launch id"
    try:
        session_dir = session_runtime_dir(session_id)
    except mswea_comm.MsweaStateError as exc:
        return False, str(exc)

    # The registry entry and the session file must describe the same pane.
    for key in ("pane_id", "pane_title_marker"):
        expected = str(live.get(key) or "").strip()
        actual = str(session.get(key) or "").strip()
        if expected and actual and expected != actual:
            return False, f"mswea session file and launch record disagree on {key}"
    recorded_file = str(live.get("session_file") or "").strip()
    if recorded_file and _normalized(recorded_file) != _normalized(session_path):
        return False, "mswea session file and launch record disagree"
    verify = verify_pane_fn or verify_session_pane
    error = verify(session, root)
    if error:
        return False, error

    if not session_dir.exists():
        return True, "nothing to clear"
    locks = _Locks(session_dir)
    try:
        if not locks.acquire():
            return False, BUSY_MESSAGE

        # A relaunch between resolution and locking must refuse, not clear the
        # wrong directory (A1).
        reread = load_session_file(root)
        if not reread or not _same_session(reread[1], session_id, root, live_launch):
            return False, "the mswea session changed while resolving; nothing was cleared"

        intent = session_dir / RUN_INTENT_NAME
        if intent.exists():
            try:
                record = read_run_intent(session_dir)
            except ValueError as exc:
                return False, f"{exc}; refusing to clear"
            if runner_still_alive(record):
                return False, BUSY_MESSAGE

        try:
            moved = move_conversation_aside(session_dir)
        except ConversationResetError as exc:
            return False, str(exc)
        if not moved:
            return True, "nothing to clear"
        append_view_log(
            session_view_log(session_id), "[reset] conversation cleared by autonew"
        )
        return True, "conversation cleared; previous history kept as state.json.superseded-*"
    finally:
        locks.release()
