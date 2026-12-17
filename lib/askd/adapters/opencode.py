"""
OpenCode provider adapter for the unified ask daemon.

Wraps existing oaskd_* modules to provide a consistent interface.
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Optional

from askd.adapters.base import (
    BaseProviderAdapter,
    PaneDeathTracker,
    ProviderRequest,
    ProviderResult,
    QueuedTask,
    probe_pane_liveness,
)
from askd_runtime import log_path, write_log
from completion_hook import (
    COMPLETION_STATUS_CANCELLED,
    COMPLETION_STATUS_COMPLETED,
    COMPLETION_STATUS_FAILED,
    COMPLETION_STATUS_INCOMPLETE,
    default_reply_for_status,
    notify_completion,
)
from env_utils import env_bool
from ccb_protocol import append_trailing_notice, split_done_text
from oaskd_protocol import is_done_text, wrap_opencode_prompt
from oaskd_session import load_project_session
from opencode_comm import OpenCodeLogReader
from process_lock import ProviderLock
from project_id import compute_ccb_project_id
from providers import OASKD_SPEC
from task_receipts import PersistOutcome, persist_proven_result
from terminal import get_backend_for_session


def _now_ms() -> int:
    return int(time.time() * 1000)


def _write_log(line: str) -> None:
    write_log(log_path(OASKD_SPEC.log_file_name), line)


def _cancel_detection_enabled(default: bool = False) -> bool:
    return env_bool("CCB_OASKD_CANCEL_DETECT", default)


def _persist_and_notify(task: QueuedTask, req: ProviderRequest, result: ProviderResult, *, reply_for_hook: str, status: str) -> ProviderResult:
    """Shared tail for every exit from the wait loop -- normal completion
    AND the pane-died path -- so a caller declared dead is told about it
    exactly the same way a caller told "done" is: persist the proven
    result first (Task 2/Item 5 -- a receipt that exists but could not be
    saved suppresses notification entirely), then notify. Before this
    helper existed, the pane-died path `return`ed straight out of the
    wait loop and skipped all of this -- the caller was never told
    anything.
    """
    persist_outcome = PersistOutcome.NO_RECEIPT
    try:
        persist_outcome = persist_proven_result(task.req_id, reply=reply_for_hook, status=status)
    except Exception:
        persist_outcome = PersistOutcome.FAILED
    if persist_outcome == PersistOutcome.FAILED:
        _write_log(f"[WARN] proven result could not be saved; suppressing notification req_id={task.req_id}")
        return result

    notify_completion(
        provider="opencode",
        output_file=req.output_path,
        reply=reply_for_hook,
        req_id=task.req_id,
        done_seen=result.done_seen,
        status=status,
        caller=req.caller,
        email_req_id=req.email_req_id,
        email_msg_id=req.email_msg_id,
        email_from=req.email_from,
        work_dir=req.work_dir,
        caller_pane_id=req.caller_pane_id,
        caller_terminal=req.caller_terminal,
        caller_live_id=req.route.caller_live_id if req.route.present else "",
        route_launch_id=req.route.launch_id if req.route.present else "",
        caller_session_id=req.caller_session_id,
    )
    return result


class OpenCodeAdapter(BaseProviderAdapter):
    """Adapter for OpenCode provider."""

    @property
    def key(self) -> str:
        return "opencode"

    @property
    def spec(self):
        return OASKD_SPEC

    @property
    def session_filename(self) -> str:
        return ".opencode-session"

    def load_session(self, work_dir: Path) -> Optional[Any]:
        return load_project_session(work_dir)

    def compute_session_key(self, session: Any) -> str:
        if not session:
            return "opencode:unknown"
        ccb_project_id = ""
        try:
            ccb_project_id = str(session.data.get("ccb_project_id") or "").strip()
            if not ccb_project_id:
                ccb_project_id = compute_ccb_project_id(Path(session.work_dir))
        except Exception:
            pass
        return f"opencode:{ccb_project_id}" if ccb_project_id else "opencode:unknown"

    def handle_task(self, task: QueuedTask) -> ProviderResult:
        started_ms = _now_ms()
        req = task.request
        work_dir = Path(req.work_dir)
        _write_log(f"[INFO] start provider=opencode req_id={task.req_id} work_dir={req.work_dir}")

        if req.route.present:
            # This adapter does not yet implement the routed contract
            # (send-time re-validation, reading from the routed session's
            # own file). Queueing under a routed identity while sending via
            # provider-default lookup would silently bypass exact
            # selection, so a routed request is refused outright instead.
            return ProviderResult(
                exit_code=1,
                reply="OpenCode does not support routed live-session requests yet.",
                req_id=task.req_id,
                session_key="opencode:unsupported-route",
                done_seen=False,
                status=COMPLETION_STATUS_FAILED,
            )

        session = load_project_session(work_dir)
        session_key = self.compute_session_key(session)

        if not session:
            return ProviderResult(
                exit_code=1,
                reply="No active OpenCode session found for work_dir.",
                req_id=task.req_id,
                session_key=session_key,
                done_seen=False,
                status=COMPLETION_STATUS_FAILED,
            )

        # Cross-process serialization lock
        if float(req.timeout_s) < 0.0:
            lock_timeout = 300.0
        else:
            lock_timeout = min(300.0, max(1.0, float(req.timeout_s)))
        lock = ProviderLock("opencode", cwd=f"session:{session_key}", timeout=lock_timeout)
        if not lock.acquire():
            return ProviderResult(
                exit_code=1,
                reply="Another OpenCode request is in progress (session lock timeout).",
                req_id=task.req_id,
                session_key=session_key,
                done_seen=False,
                status=COMPLETION_STATUS_FAILED,
            )

        try:
            return self._handle_task_locked(task, session, session_key, started_ms)
        finally:
            lock.release()

    def _handle_task_locked(self, task: QueuedTask, session: Any, session_key: str, started_ms: int) -> ProviderResult:
        req = task.request

        ok, pane_or_err = session.ensure_pane()
        if not ok:
            return ProviderResult(
                exit_code=1,
                reply=f"Session pane not available: {pane_or_err}",
                req_id=task.req_id,
                session_key=session_key,
                done_seen=False,
                status=COMPLETION_STATUS_FAILED,
            )
        pane_id = pane_or_err

        backend = get_backend_for_session(session.data)
        if not backend:
            return ProviderResult(
                exit_code=1,
                reply="Terminal backend not available",
                req_id=task.req_id,
                session_key=session_key,
                done_seen=False,
                status=COMPLETION_STATUS_FAILED,
            )

        log_reader = OpenCodeLogReader(
            work_dir=Path(session.work_dir),
            project_id="global",
            session_id_filter=session.opencode_session_id_filter,
        )
        state = log_reader.capture_state()
        try:
            session.update_opencode_binding(
                session_id=state.get("session_id"),
                project_id=str(getattr(log_reader, "project_id", "") or ""),
            )
        except Exception:
            pass

        prompt = wrap_opencode_prompt(req.message, task.req_id)
        # Phase 3 (E5) + Item 1: the identity/role-policy recheck runs INSIDE
        # the cross-process pane-injection lock, so a revoked permission, a
        # replaced destination or another sender during the lock wait is judged
        # AFTER that wait and immediately before injection. `send_text` re-enters
        # the same lock harmlessly on this thread; the lock is released before
        # any wait for the provider's answer.
        from delivery_policy import refusal_for_request
        from pane_lock import PaneLockError, pane_injection_lock

        try:
            with pane_injection_lock(backend, pane_id, None):
                refusal = refusal_for_request(
                    req, self.key, expected_pane=pane_id, session=session
                )
                if refusal:
                    _write_log(
                        f"[INFO] policy refused provider=opencode req_id={task.req_id} reason={refusal}"
                    )
                    return ProviderResult(
                        exit_code=1,
                        reply=refusal,
                        req_id=task.req_id,
                        session_key=session_key,
                        done_seen=False,
                        status=COMPLETION_STATUS_FAILED,
                    )
                backend.send_text(pane_id, prompt)
        except PaneLockError as exc:
            # No injection happened: this IS proven non-delivery.
            _write_log(
                f"[WARN] pane injection lock unavailable provider=opencode req_id={task.req_id}: {exc}"
            )
            return ProviderResult(
                exit_code=1,
                reply=f"Pane injection lock unavailable: {exc}",
                req_id=task.req_id,
                session_key=session_key,
                done_seen=False,
                status=COMPLETION_STATUS_FAILED,
            )

        # Async mode: timeout_s == 0 means fire-and-forget
        if float(req.timeout_s) == 0.0:
            return ProviderResult(
                exit_code=0,
                reply="",
                req_id=task.req_id,
                session_key=session_key,
                done_seen=True,
                done_ms=_now_ms() - started_ms,
                status=COMPLETION_STATUS_COMPLETED,
            )

        deadline = None if float(req.timeout_s) < 0.0 else (time.time() + float(req.timeout_s))
        chunks: list[str] = []
        done_seen = False
        done_ms: Optional[int] = None

        pane_check_interval = float(os.environ.get("CCB_OASKD_PANE_CHECK_INTERVAL", "2.0"))
        last_pane_check = time.time()
        pane_death_tracker = PaneDeathTracker()
        # OpenCode logs give no end-of-turn record. Output that has stopped
        # changing for this long counts as a finished turn, so a whole-line
        # marker followed by extra prose still completes the request.
        settle_s = float(os.environ.get("CCB_OASKD_DONE_SETTLE_S", "10.0"))
        last_change_at = time.time()

        while True:
            # Check for cancellation
            if task.cancel_event and task.cancel_event.is_set():
                _write_log(f"[INFO] Task cancelled during wait loop: req_id={task.req_id}")
                break

            if deadline is not None:
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                wait_step = min(remaining, 1.0)
            else:
                wait_step = 1.0

            if time.time() - last_pane_check >= pane_check_interval:
                liveness = probe_pane_liveness(backend, pane_id)
                if pane_death_tracker.observe(liveness):
                    _write_log(
                        f"[ERROR] Pane {pane_id} died during request req_id={task.req_id} "
                        f"(liveness={liveness})"
                    )
                    dead_result = ProviderResult(
                        exit_code=1,
                        reply="OpenCode pane died during request",
                        req_id=task.req_id,
                        session_key=session_key,
                        done_seen=False,
                        status=COMPLETION_STATUS_FAILED,
                    )
                    return _persist_and_notify(task, req, dead_result, reply_for_hook=dead_result.reply, status=COMPLETION_STATUS_FAILED)
                last_pane_check = time.time()

            reply, state = log_reader.wait_for_message(state, wait_step)
            if not reply:
                if (
                    chunks
                    and time.time() - last_change_at >= settle_s
                    and is_done_text("\n".join(chunks), task.req_id, turn_ended=True)
                ):
                    done_seen = True
                    done_ms = _now_ms() - started_ms
                    break
                continue
            last_change_at = time.time()
            chunks.append(reply)
            combined = "\n".join(chunks)
            if is_done_text(combined, task.req_id):
                done_seen = True
                done_ms = _now_ms() - started_ms
                break

        combined = "\n".join(chunks)
        final_reply, trailing = split_done_text(combined, task.req_id)
        final_reply = append_trailing_notice(final_reply, trailing)
        status = COMPLETION_STATUS_COMPLETED if done_seen else COMPLETION_STATUS_INCOMPLETE
        if task.cancelled:
            status = COMPLETION_STATUS_CANCELLED
        reply_for_hook = final_reply
        if not reply_for_hook.strip():
            reply_for_hook = default_reply_for_status(status, done_seen=done_seen)
        result = ProviderResult(
            exit_code=0 if done_seen else 2,
            reply=final_reply,
            req_id=task.req_id,
            session_key=session_key,
            done_seen=done_seen,
            done_ms=done_ms,
            status=status,
        )
        _write_log(f"[INFO] done provider=opencode req_id={task.req_id} exit={result.exit_code}")

        # Task 2/Item 5: persist the proven result BEFORE any notification.
        # `_persist_and_notify` is the same tail the pane-died path uses.
        return _persist_and_notify(task, req, result, reply_for_hook=reply_for_hook, status=status)
