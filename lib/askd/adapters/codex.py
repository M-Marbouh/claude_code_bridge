"""
Codex provider adapter for the unified ask daemon.

Wraps existing caskd_* modules to provide a consistent interface.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Optional

from askd.adapters.base import (
    routed_refusal_reason,
    saved_destination_refusal,
    BaseProviderAdapter,
    PaneDeathTracker,
    ProviderRequest,
    ProviderResult,
    QueuedTask,
    probe_pane_liveness,
    route_session_key,
)
from askd_timeout import codex_idle_timeout_s, codex_max_wait_s, positive_timeout_s
from askd_runtime import log_path, write_log
from ccb_protocol import (
    REQ_ID_PREFIX,
    is_done_text,
    select_codex_reply,
    strip_done_text,
    wrap_codex_delivery_prompt,
    wrap_codex_prompt,
)
from caskd_session import CodexProjectSession, compute_session_key, load_project_session
from codex_comm import (
    CodexCommunicator,
    CodexLogReader,
    CodexTurnContext,
    _codex_log_is_descendant,
    read_latest_turn_context,
)
from completion_hook import (
    COMPLETION_STATUS_CANCELLED,
    COMPLETION_STATUS_COMPLETED,
    COMPLETION_STATUS_FAILED,
    COMPLETION_STATUS_INCOMPLETE,
    default_reply_for_status,
    notify_completion,
)
from pane_registry import load_registry_by_session_id, read_inventory_for_record, session_data_from_live, validate_route
from project_id import compute_ccb_project_id, normalize_work_dir
from provider_log_reader import delivery_text_matches
from providers import CASKD_SPEC
from task_receipts import PersistOutcome, persist_proven_result, record_request_seen
from terminal import get_backend_for_session, is_windows


#: Evidence window for "Codex was still working": transcript growth within this many seconds.
CODEX_WORKING_EVIDENCE_S = 60.0


def _now_ms() -> int:
    return int(time.time() * 1000)


def _write_log(line: str) -> None:
    write_log(log_path(CASKD_SPEC.log_file_name), line)


def _tail_state_for_log(log_path_val: Optional[Path], *, tail_bytes: int) -> dict:
    if not log_path_val:
        return {"log_path": None, "offset": 0}
    try:
        size = log_path_val.stat().st_size
    except OSError:
        size = 0
    offset = max(0, int(size) - int(tail_bytes))
    return {"log_path": log_path_val, "offset": offset}


def _assemble_reply(
    terminal_reply: Optional[str],
    latest_final: Optional[str],
    combined: str,
    req_id: str,
) -> str:
    """
    Assemble the reply Codex returns to the caller.

    Modern Codex logs tag the final report with phase=="final_answer"; interim
    progress is phase=="commentary" and the duplicate event_msg twin is
    phase=="event". Prefer the event carrying this request's terminating
    CCB_DONE marker, then the latest final_answer for degraded idle completion.
    Otherwise fall back to the legacy full-span extraction for older Codex logs.
    """
    return select_codex_reply(terminal_reply, latest_final, combined, req_id)


def _show_tier_footer() -> bool:
    return (os.environ.get("CCB_CODEX_SHOW_TIER") or "").strip().lower() in {"1", "true", "yes", "on"}


def _format_tier_footer(provider_key: str, ctx: CodexTurnContext | None) -> str:
    model = ctx.model if ctx and ctx.model else "unknown"
    effort = ctx.effort if ctx and ctx.effort else "unknown"
    sandbox = ctx.sandbox if ctx and ctx.sandbox else "unknown"
    return f"[{provider_key} model={model} effort={effort} sandbox={sandbox}]"


def _append_tier_footer(reply: str, footer: str) -> str:
    base = reply.rstrip("\n")
    if not base:
        return footer
    return f"{base}\n{footer}"


def _log_contains_req_anchor(log_path: Path, req_id: str, *, tail_bytes: int = 2 * 1024 * 1024) -> bool:
    marker = f"{REQ_ID_PREFIX} {req_id}"
    try:
        with log_path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - tail_bytes), os.SEEK_SET)
            text = handle.read(tail_bytes).decode("utf-8", errors="ignore")
            return marker in text
    except Exception:
        return False


def _state_at_req_anchor(log_path: Path, req_id: str, *, tail_bytes: int = 2 * 1024 * 1024) -> dict:
    """Return reader state positioned at the exact request's JSONL entry."""
    marker = f"{REQ_ID_PREFIX} {req_id}".encode("utf-8")
    try:
        with log_path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            start = max(0, size - tail_bytes)
            handle.seek(start, os.SEEK_SET)
            data = handle.read(tail_bytes)
        marker_at = data.find(marker)
        if marker_at < 0:
            return {"log_path": log_path, "offset": 0}
        line_at = data.rfind(b"\n", 0, marker_at)
        offset = start if line_at < 0 else start + line_at + 1
        return {"log_path": log_path, "offset": offset}
    except OSError:
        return {"log_path": log_path, "offset": 0}


def _codex_log_session_id(log_path: Path) -> Optional[str]:
    try:
        return CodexCommunicator._extract_session_id(log_path)
    except Exception:
        return None


def _codex_log_work_dir_matches(log_path: Path, work_dir: Path) -> bool:
    try:
        expected = normalize_work_dir(work_dir)
    except Exception:
        expected = str(work_dir)
    try:
        with log_path.open("r", encoding="utf-8", errors="ignore") as handle:
            for _ in range(50):
                line = handle.readline()
                if not line:
                    break
                try:
                    entry = json.loads(line)
                except Exception:
                    continue
                if not isinstance(entry, dict) or entry.get("type") != "session_meta":
                    continue
                payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else {}
                cwd = payload.get("cwd")
                if not isinstance(cwd, str) or not cwd.strip():
                    return False
                try:
                    return normalize_work_dir(cwd) == expected
                except Exception:
                    return cwd == str(work_dir)
    except Exception:
        return False
    return False


def _scan_latest_candidate_log(
    work_dir: Path,
    *,
    exclude_session_ids: set[str] | None = None,
    req_id: str | None = None,
    root: Path | None = None,
) -> Optional[Path]:
    root = Path(root or os.environ.get("CODEX_SESSION_ROOT") or (Path.home() / ".codex" / "sessions")).expanduser()
    if not root.exists():
        return None
    excluded = {str(s or "").strip() for s in (exclude_session_ids or set()) if str(s or "").strip()}
    try:
        logs = sorted(
            (p for p in root.glob("**/*.jsonl") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except Exception:
        return None
    for candidate in logs[:400]:
        sid = _codex_log_session_id(candidate)
        if sid and sid in excluded:
            continue
        if not _codex_log_work_dir_matches(candidate, work_dir):
            continue
        # A native subagent transcript shares the parent's cwd and can quote the
        # request anchor, so it can outrank the real conversation on mtime.
        if _codex_log_is_descendant(candidate):
            continue
        # Never switch logs based only on cwd: the exact request anchor proves
        # that this Codex session received the task.
        if req_id and not _log_contains_req_anchor(candidate, req_id):
            continue
        return candidate
    return None


def _is_log_stale(preferred: Optional[Path], latest: Optional[Path], threshold_s: float) -> bool:
    if not latest:
        return False
    if not preferred or not preferred.exists():
        return True
    if threshold_s <= 0:
        return False
    try:
        preferred_mtime = preferred.stat().st_mtime
        latest_mtime = latest.stat().st_mtime
    except OSError:
        return True
    return latest_mtime - preferred_mtime >= threshold_s


def _sibling_conversation_ids(route) -> set[str]:
    """Conversation IDs owned by other Codex members in this exact launch."""
    if not route.present:
        return set()
    record = load_registry_by_session_id(route.launch_id)
    inventory = read_inventory_for_record(record or {})
    if not inventory.valid:
        return set()
    result = set()
    for sibling in inventory.sessions:
        if sibling.live_id == route.live_id or sibling.provider != "codex":
            continue
        data = session_data_from_live(sibling) or {}
        session_id = str(data.get("codex_session_id") or "").strip()
        if session_id:
            result.add(session_id)
    return result


def _persist_and_notify(
    task: QueuedTask,
    req: ProviderRequest,
    result: ProviderResult,
    *,
    reply_for_hook: str,
    status: str,
    transcript_path: str,
    conversation_id: str,
) -> ProviderResult:
    """Shared tail for every exit from the wait loop -- normal completion
    AND the pane-died path -- so a caller declared dead is told about it
    exactly the same way a caller told "done" is: persist the proven
    result first (Task 2/Item 5 -- a receipt that exists but could not be
    saved suppresses notification entirely, since delivering "your task
    is done/failed" when the durable answer failed to save is exactly the
    failure this ordering prevents), then honour `suppress_completion_hook`,
    then the `PersistOutcome.FAILED` suppression, then notify. Before this
    helper existed, the pane-died path `return`ed straight out of the wait
    loop and skipped all of this -- the caller was never told anything.
    """
    persist_outcome = PersistOutcome.NO_RECEIPT
    try:
        persist_outcome = persist_proven_result(
            task.req_id,
            reply=reply_for_hook,
            status=status,
            transcript_path=transcript_path,
            conversation_id=conversation_id,
        )
    except Exception:
        _write_log(f"[WARN] persist_proven_result raised req_id={task.req_id}")
        persist_outcome = PersistOutcome.FAILED

    if req.suppress_completion_hook:
        _write_log(f"[INFO] completion hook suppressed req_id={task.req_id}")
        return result

    if persist_outcome == PersistOutcome.FAILED:
        _write_log(
            f"[WARN] proven result could not be saved; suppressing notification req_id={task.req_id}"
        )
        return result

    _write_log(f"[INFO] notify_completion caller={req.caller} status={status} done_seen={result.done_seen}")
    notify_completion(
        provider="codex",
        output_file=req.output_path,
        reply=reply_for_hook,
        req_id=task.req_id,
        done_seen=result.done_seen,
        status=status,
        caller=req.caller,
        email_req_id=req.email_req_id,
        email_msg_id=req.email_msg_id,
        email_from=req.email_from,
        work_dir=req.caller_work_dir or req.work_dir,
        caller_pane_id=req.caller_pane_id or (req.route.caller_pane_id if req.route.present else ""),
        caller_terminal=req.caller_terminal or (req.route.caller_terminal if req.route.present else ""),
        caller_live_id=req.route.caller_live_id if req.route.present else "",
        route_launch_id=req.route.launch_id if req.route.present else "",
        caller_session_id=req.caller_session_id,
    )
    return result


class CodexAdapter(BaseProviderAdapter):
    """Adapter for Codex (WezTerm) provider."""

    @property
    def key(self) -> str:
        return "codex"

    @property
    def spec(self):
        return CASKD_SPEC

    @property
    def session_filename(self) -> str:
        return ".codex-session"

    def load_session(self, work_dir: Path) -> Optional[CodexProjectSession]:
        return load_project_session(work_dir)

    def compute_session_key(self, session: Any) -> str:
        return compute_session_key(session) if session else "codex:unknown"

    def _wait_for_delivery(
        self,
        task: QueuedTask,
        session_key: str,
        started_ms: int,
        reader: CodexLogReader,
        state: dict,
        deadline: Optional[float] = None,
    ) -> ProviderResult:
        """Acknowledge peer delivery without collecting a Codex response."""
        ack_timeout = float(os.environ.get("CCB_CASKD_DELIVERY_ACK_TIMEOUT", "2.0"))
        local_deadline = time.monotonic() + max(0.1, ack_timeout)
        if deadline is not None:
            local_deadline = min(local_deadline, deadline)

        anchor_seen = False
        anchor_ms: Optional[int] = None

        while True:
            if task.cancel_event and task.cancel_event.is_set():
                break

            remaining = local_deadline - time.monotonic()
            if remaining <= 0:
                break

            event, state = reader.wait_for_event(state, min(remaining, 0.5))
            if event is None:
                continue

            role, text, _phase = event
            if role == "user" and delivery_text_matches("codex", text, task.req_id):
                if not anchor_seen:
                    record_request_seen(task.req_id)
                anchor_seen = True
                anchor_ms = _now_ms() - started_ms
                break

        cancelled = bool(task.cancelled or (task.cancel_event and task.cancel_event.is_set()))
        if cancelled:
            status = COMPLETION_STATUS_CANCELLED
            exit_code = 2
            reply = "Peer message delivery cancelled."
            confirmation = "cancelled"
        elif anchor_seen:
            status = COMPLETION_STATUS_COMPLETED
            exit_code = 0
            reply = "Peer message delivered."
            confirmation = "observed"
        else:
            status = COMPLETION_STATUS_COMPLETED
            exit_code = 0
            reply = "Peer message typed but not confirmed; it may still arrive."
            confirmation = "sent"

        log_path_value = state.get("log_path") if isinstance(state, dict) else None
        return ProviderResult(
            exit_code=exit_code,
            reply=reply,
            req_id=task.req_id,
            session_key=session_key,
            done_seen=False,
            anchor_seen=anchor_seen,
            anchor_ms=anchor_ms,
            log_path=str(log_path_value) if log_path_value else None,
            status=status,
            extra={"confirmation": confirmation},
        )

    def handle_task(self, task: QueuedTask) -> ProviderResult:
        started_ms = _now_ms()
        started_at = time.time()
        started_monotonic = time.monotonic()
        req = task.request
        work_dir = Path(req.work_dir)
        _write_log(f"[INFO] start provider=codex req_id={task.req_id} work_dir={req.work_dir} caller={req.caller}")

        if req.route.present:
            # Re-confirm the destination this request was already routed to
            # -- at ENQUEUE time (daemon.py) this was checked once already;
            # this is the second checkpoint, immediately before the SEND,
            # closing the gap between a task sitting queued and this worker
            # actually acting on it. Never re-select; a destination that
            # failed this check is refused, not redirected to a sibling.
            session_key = route_session_key(self.key, req.route)
            try:
                request_project_id = compute_ccb_project_id(work_dir)
            except Exception:
                request_project_id = ""
            outcome = validate_route(
                live_id=req.route.live_id,
                launch_id=req.route.launch_id,
                provider=self.key,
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
                return ProviderResult(
                    exit_code=1,
                    reply=(
                        "Routed destination is no longer available "
                        f"({routed_refusal_reason(outcome)})."
                    ),
                    req_id=task.req_id,
                    session_key=session_key,
                    done_seen=False,
                    status=COMPLETION_STATUS_FAILED,
                )
            live_data = session_data_from_live(outcome.session)
            if live_data is None:
                return ProviderResult(
                    exit_code=1,
                    reply="Routed destination has no readable session binding.",
                    req_id=task.req_id,
                    session_key=session_key,
                    done_seen=False,
                    status=COMPLETION_STATUS_FAILED,
                )
            # This session's OWN file and binding, never the work_dir-wide
            # `.codex-session` default `load_project_session` would read --
            # a sibling live session in the same work_dir may own that file.
            session = CodexProjectSession(
                session_file=Path(outcome.session.session_file).expanduser(),
                data=live_data,
            )
        else:
            session = load_project_session(work_dir)
            session_key = self.compute_session_key(session)

        if not session:
            return ProviderResult(
                exit_code=1,
                reply="No active Codex session found for work_dir.",
                req_id=task.req_id,
                session_key=session_key,
                done_seen=False,
                status=COMPLETION_STATUS_FAILED,
            )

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

        if req.delivery_only:
            prompt = wrap_codex_delivery_prompt(req.message, task.req_id)
        else:
            prompt = wrap_codex_prompt(req.message, task.req_id)
        preferred_log = session.codex_session_path or None
        codex_session_id = session.codex_session_id or None
        sibling_session_ids = _sibling_conversation_ids(req.route)
        if codex_session_id and codex_session_id in sibling_session_ids:
            return ProviderResult(
                exit_code=1,
                reply="Routed Codex session is bound to its sibling's conversation.",
                req_id=task.req_id,
                session_key=session_key,
                done_seen=False,
                status=COMPLETION_STATUS_FAILED,
            )
        # The daemon's own account/root need not be the mounted pane's.
        recorded_root = session.data.get("codex_session_root")
        reader_options = {"root": Path(recorded_root).expanduser()} if recorded_root else {}
        require_anchor_before_collect = True
        reader = CodexLogReader(
            **reader_options,
            log_path=preferred_log,
            session_id_filter=codex_session_id,
            work_dir=Path(session.work_dir),
            allow_stale_switch=False,
        )
        state = reader.capture_state()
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
                # Fix 5: the destination is re-confirmed AFTER the lock wait,
                # before the policy check and the injection. A route binding, a
                # session or a pane replaced while this task waited is refused
                # here, with nothing sent.
                destination_refusal = saved_destination_refusal(
                    route=req.route,
                    provider=self.key,
                    work_dir=str(session.work_dir),
                    pane_id=pane_id,
                    backend=backend,
                    terminal=str(session.data.get("terminal") or ""),
                    pane_title_marker=str(getattr(session, "pane_title_marker", "") or ""),
                    validate_route_fn=validate_route,
                )
                if destination_refusal:
                    _write_log(
                        f"[WARN] destination changed provider=codex "
                        f"req_id={task.req_id}: {destination_refusal}"
                    )
                    return ProviderResult(
                        exit_code=1,
                        reply=destination_refusal,
                        req_id=task.req_id,
                        session_key=session_key,
                        done_seen=False,
                        status=COMPLETION_STATUS_FAILED,
                    )
                refusal = refusal_for_request(
                    req, self.key, expected_pane=pane_id, session=session
                )
                if refusal:
                    _write_log(
                        f"[INFO] policy refused provider=codex req_id={task.req_id} reason={refusal}"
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
                f"[WARN] pane injection lock unavailable provider=codex req_id={task.req_id}: {exc}"
            )
            return ProviderResult(
                exit_code=1,
                reply=f"Pane injection lock unavailable: {exc}",
                req_id=task.req_id,
                session_key=session_key,
                done_seen=False,
                status=COMPLETION_STATUS_FAILED,
            )

        deadline = None if float(req.timeout_s) < 0.0 else (time.monotonic() + float(req.timeout_s))
        progress_mode = not req.timeout_explicit and not req.delivery_only
        progress_max_wait = positive_timeout_s(req.max_wait_s, codex_max_wait_s()) if progress_mode else None
        max_wait_deadline = started_monotonic + progress_max_wait if progress_mode else None
        if req.delivery_only:
            result = self._wait_for_delivery(task, session_key, started_ms, reader, state, deadline)
            _write_log(
                f"[INFO] delivered provider=codex req_id={task.req_id} exit={result.exit_code} "
                f"anchor={result.anchor_seen}"
            )
            return result

        chunks: list[str] = []
        latest_final: Optional[str] = None
        terminal_reply: Optional[str] = None
        anchor_seen = False
        done_seen = False
        anchor_ms: Optional[int] = None
        done_ms: Optional[int] = None
        fallback_scan = False
        # Item 2: the receipt's recovery proof must be captured at the
        # moment the request anchor itself is confirmed, in that same
        # transcript -- never from whatever the reader happens to be
        # pointed at afterward (which can differ after a stale-log switch,
        # and is set unconditionally on every exit path, anchored or not).
        codex_log_path_at_anchor: Optional[str] = None
        codex_session_id_at_anchor: Optional[str] = None
        anchor_bound_log: Optional[str] = None
        last_transcript_growth_at: Optional[float] = None
        last_transcript_size: Optional[int] = None
        timeout_reason: Optional[str] = None
        terminal_note: Optional[str] = None
        pending_turn_id: Optional[str] = None
        anchored_turn_id: Optional[str] = None
        aborted_turn_id: Optional[str] = None
        anchored_turn_terminal = False
        seen_evidence = False

        # Idle timeout detection for degraded completion
        idle_timeout = float(os.environ.get("CCB_CASKD_IDLE_TIMEOUT", "8.0"))
        transcript_idle_timeout = positive_timeout_s(req.idle_timeout_s, codex_idle_timeout_s()) if progress_mode else None
        _last_reply_snapshot = ""
        _last_reply_changed_at = time.time()

        anchor_collect_grace = (
            min(deadline, time.monotonic() + 2.0) if deadline else (time.monotonic() + 2.0)
        )
        last_pane_check = time.time()
        pane_death_tracker = PaneDeathTracker()
        default_interval = "5.0" if is_windows() else "2.0"
        pane_check_interval = float(os.environ.get("CCB_CASKD_PANE_CHECK_INTERVAL", default_interval))
        stale_grace_s = float(os.environ.get("CCB_CASKD_STALE_LOG_GRACE_SECONDS", "2.5"))
        stale_check_interval = float(os.environ.get("CCB_CASKD_STALE_LOG_CHECK_INTERVAL", "1.0"))
        stale_threshold_s = float(os.environ.get("CCB_CODEX_STALE_LOG_SECONDS", "10.0"))
        last_stale_check = time.time()

        def apply_event(event: tuple[str, str, str], event_state: dict) -> Optional[str]:
            nonlocal anchor_seen, anchor_ms, anchor_bound_log, last_transcript_growth_at
            nonlocal last_transcript_size, codex_log_path_at_anchor, codex_session_id_at_anchor
            nonlocal pending_turn_id, anchored_turn_id, aborted_turn_id, anchored_turn_terminal, terminal_note
            nonlocal seen_evidence
            nonlocal terminal_reply, latest_final, done_seen, done_ms
            nonlocal _last_reply_snapshot, _last_reply_changed_at

            role, text, phase = event
            event_log = event_state.get("log_path") if isinstance(event_state, dict) else None
            event_log = str(event_log) if event_log else None
            if progress_mode and anchor_seen and anchor_bound_log and event_log != anchor_bound_log:
                return None
            if progress_mode and anchor_seen and anchor_bound_log and event_log == anchor_bound_log:
                last_transcript_growth_at = time.monotonic()

            if role == "turn":
                if not progress_mode:
                    return None
                if phase == "task_started":
                    pending_turn_id = text
                    if anchor_seen and aborted_turn_id and text != aborted_turn_id:
                        anchored_turn_id = text
                        aborted_turn_id = None
                        anchored_turn_terminal = False
                        terminal_note = None
                        latest_final = None
                        task.progress.update({"phase": "replying", "last_activity_at": time.time()})
                elif anchor_seen and anchored_turn_id and text == anchored_turn_id:
                    if phase == "task_complete":
                        anchored_turn_terminal = True
                        terminal_note = "[Incomplete: Codex turn ended without CCB_DONE.]"
                        return "incomplete"
                    if phase == "turn_aborted":
                        aborted_turn_id = text
                        anchored_turn_terminal = True
                        task.progress.update({"phase": "interrupted", "last_activity_at": time.time()})
                return None

            if role == "user":
                if f"{REQ_ID_PREFIX} {task.req_id}" not in text:
                    return None
                anchor_log = event_state.get("log_path") if isinstance(event_state, dict) else None
                if anchor_log and _codex_log_is_descendant(Path(anchor_log)):
                    return None
                if not seen_evidence and delivery_text_matches("codex", text, task.req_id):
                    seen_evidence = True
                    record_request_seen(task.req_id)
                anchor_seen = True
                anchored_turn_id = pending_turn_id
                if progress_mode:
                    anchor_bound_log = str(anchor_log) if anchor_log else None
                    if anchor_bound_log:
                        pin_to_log = getattr(reader, "pin_to_log", None)
                        if callable(pin_to_log):
                            pin_to_log(Path(anchor_bound_log))
                        last_transcript_growth_at = time.monotonic()
                        try:
                            last_transcript_size = Path(anchor_bound_log).stat().st_size
                        except OSError:
                            last_transcript_size = None
                if anchor_ms is None:
                    anchor_ms = _now_ms() - started_ms
                if codex_log_path_at_anchor is None and anchor_log:
                    codex_log_path_at_anchor = str(anchor_log)
                    try:
                        codex_session_id_at_anchor = _codex_log_session_id(Path(codex_log_path_at_anchor))
                    except Exception:
                        codex_session_id_at_anchor = None
                return None

            if role != "assistant":
                return None
            if (not anchor_seen) and (require_anchor_before_collect or time.monotonic() < anchor_collect_grace):
                return None

            chunks.append(text)
            combined = "\n".join(chunks)
            done_now = is_done_text(
                text,
                task.req_id,
                turn_ended=(phase == "final_answer"),
                allow_inline=(phase == "final_answer"),
            )
            if phase == "final_answer":
                latest_final = text
            if done_now:
                terminal_reply = text
                done_seen = True
                done_ms = _now_ms() - started_ms
                return "completed"
            if combined != _last_reply_snapshot:
                _last_reply_snapshot = combined
                _last_reply_changed_at = time.time()
            elif not progress_mode and combined and time.time() - _last_reply_changed_at >= idle_timeout:
                _write_log(
                    f"[WARN] Codex reply idle for {idle_timeout}s without CCB_DONE, "
                    f"accepting as complete req_id={task.req_id}"
                )
                done_seen = True
                done_ms = _now_ms() - started_ms
                return "completed"
            return None

        def drain_bound_transcript() -> tuple[bool, Optional[str]]:
            nonlocal state, last_transcript_growth_at, last_transcript_size
            grew = False
            if anchor_bound_log:
                try:
                    current_size = Path(anchor_bound_log).stat().st_size
                except OSError:
                    current_size = last_transcript_size
                if current_size is not None and (
                    last_transcript_size is None or current_size > last_transcript_size
                ):
                    last_transcript_size = current_size
                    last_transcript_growth_at = time.monotonic()
                    grew = True
            try_get_event = getattr(reader, "try_get_event", None)
            if not callable(try_get_event):
                return grew, None
            while True:
                event, state = try_get_event(state)
                if event is None:
                    return grew, None
                event_log = state.get("log_path") if isinstance(state, dict) else None
                if not anchor_bound_log or not event_log or str(event_log) != anchor_bound_log:
                    continue
                grew = True
                last_transcript_growth_at = time.monotonic()
                decision = apply_event(event, state)
                if decision:
                    return grew, decision

        while True:
            # Check for cancellation
            if task.cancel_event and task.cancel_event.is_set():
                _write_log(f"[INFO] Task cancelled during wait loop: req_id={task.req_id}")
                break

            if progress_mode and aborted_turn_id and task.has_actionable_waiting and task.has_actionable_waiting():
                _grew, decision = drain_bound_transcript()
                if decision:
                    break
                if not aborted_turn_id:
                    continue
                terminal_note = "[Incomplete: Codex turn was interrupted; released for queued work.]"
                break

            now = time.monotonic()
            active_deadline = max_wait_deadline if (progress_mode and anchor_seen) else deadline
            if active_deadline is not None:
                remaining = active_deadline - now
                if remaining <= 0:
                    if progress_mode and anchor_seen:
                        timeout_reason = "cap"
                        _grew, decision = drain_bound_transcript()
                        if decision:
                            timeout_reason = None
                            break
                    break
                wait_step = min(remaining, 0.5)
            else:
                wait_step = 0.5

            if progress_mode and anchor_seen and last_transcript_growth_at is not None:
                idle_remaining = transcript_idle_timeout - (now - last_transcript_growth_at)
                if idle_remaining <= 0:
                    timeout_reason = "idle"
                    grew, decision = drain_bound_transcript()
                    if decision:
                        timeout_reason = None
                        break
                    if grew:
                        timeout_reason = None
                        continue
                    break
                wait_step = min(wait_step, idle_remaining)

            if time.time() - last_pane_check >= pane_check_interval:
                liveness = probe_pane_liveness(backend, pane_id)
                if pane_death_tracker.observe(liveness):
                    _write_log(
                        f"[ERROR] Pane {pane_id} died during request req_id={task.req_id} "
                        f"(liveness={liveness})"
                    )
                    codex_log_path = None
                    try:
                        lp = reader.current_log_path()
                        if lp:
                            codex_log_path = str(lp)
                    except Exception:
                        pass
                    dead_result = ProviderResult(
                        exit_code=1,
                        reply="Codex pane died during request",
                        req_id=task.req_id,
                        session_key=session_key,
                        done_seen=False,
                        anchor_seen=anchor_seen,
                        fallback_scan=fallback_scan,
                        anchor_ms=anchor_ms,
                        log_path=codex_log_path,
                        status=COMPLETION_STATUS_FAILED,
                    )
                    return _persist_and_notify(
                        task,
                        req,
                        dead_result,
                        reply_for_hook=dead_result.reply,
                        status=COMPLETION_STATUS_FAILED,
                        transcript_path=codex_log_path_at_anchor or "",
                        conversation_id=codex_session_id_at_anchor or "",
                    )
                last_pane_check = time.time()

            event, state = reader.wait_for_event(state, wait_step)

            if progress_mode and anchor_seen and anchor_bound_log:
                state_log = state.get("log_path") if isinstance(state, dict) else None
                if state_log and str(state_log) == anchor_bound_log:
                    try:
                        transcript_size = Path(anchor_bound_log).stat().st_size
                    except OSError:
                        transcript_size = last_transcript_size
                    if transcript_size is not None and (
                        last_transcript_size is None or transcript_size > last_transcript_size
                    ):
                        last_transcript_size = transcript_size
                        last_transcript_growth_at = time.monotonic()

            if event is None:
                # Stale log detection: if no anchor and no chunks yet,
                # check whether a newer session log appeared (e.g. after pane restart).
                if (not anchor_seen) and (not chunks):
                    now = time.time()
                    if now - started_at >= stale_grace_s and now - last_stale_check >= stale_check_interval:
                        last_stale_check = now
                        latest_log = _scan_latest_candidate_log(
                            Path(session.work_dir),
                            exclude_session_ids=sibling_session_ids,
                            req_id=task.req_id,
                            **reader_options,
                        )
                        current_log = state.get("log_path")
                        if isinstance(current_log, str):
                            current_log = Path(current_log)
                        if latest_log and latest_log != current_log and _is_log_stale(current_log, latest_log, stale_threshold_s):
                            reader = CodexLogReader(
                                **reader_options,
                                log_path=latest_log,
                                session_id_filter=None,
                                work_dir=Path(session.work_dir),
                                allow_stale_switch=False,
                            )
                            # The prompt can land in a newly-created rollout before
                            # stale-log discovery runs. Starting at EOF would skip
                            # that anchor forever and reject the later CCB_DONE.
                            state = _state_at_req_anchor(latest_log, task.req_id)
                            pending_turn_id = None
                            fallback_scan = True
                            try:
                                new_session_id = CodexCommunicator._extract_session_id(latest_log)
                            except Exception:
                                new_session_id = None
                            try:
                                session.update_codex_log_binding(
                                    log_path=str(latest_log),
                                    session_id=new_session_id,
                                )
                            except Exception:
                                pass
                            preferred_log = str(latest_log)
                            codex_session_id = new_session_id or None
                            _write_log(f"[WARN] stale codex log detected; switching to {latest_log}")
                continue

            decision = apply_event(event, state)
            if decision:
                break

        combined = "\n".join(chunks)
        reply = _assemble_reply(terminal_reply, latest_final, combined, task.req_id)
        if terminal_note:
            reply = f"{reply.rstrip()}\n\n{terminal_note}" if reply.strip() else terminal_note
        if timeout_reason:
            timeout_note = (
                "Codex transcript idle timeout expired without CCB_DONE."
                if timeout_reason == "idle"
                else "Codex maximum wait cap reached without CCB_DONE."
            )
            reply = f"{reply.rstrip()}\n\n[Incomplete: {timeout_note}]" if reply.strip() else timeout_note
        cancelled = bool(
            task.cancelled or (task.cancel_event and task.cancel_event.is_set())
        )
        working_evidence = bool(
            not done_seen
            and anchor_seen
            and anchored_turn_id
            and anchored_turn_terminal is False
            and not aborted_turn_id
            and last_transcript_growth_at is not None
            and (time.monotonic() - last_transcript_growth_at) <= CODEX_WORKING_EVIDENCE_S
        )
        stopped_working = working_evidence and (timeout_reason == "cap" or cancelled)
        working_note = "CCB stopped waiting; Codex was still working when last checked."
        if stopped_working and reply.strip():
            reply = f"{reply.rstrip()} {working_note}"
        status = COMPLETION_STATUS_COMPLETED if done_seen else COMPLETION_STATUS_INCOMPLETE
        if task.cancelled:
            status = COMPLETION_STATUS_CANCELLED

        codex_log_path = None
        try:
            lp = state.get("log_path")
            if lp:
                codex_log_path = str(lp)
        except Exception:
            pass

        if anchor_seen and done_seen and codex_log_path:
            try:
                confirmed_path = Path(codex_log_path)
                confirmed_sid = _codex_log_session_id(confirmed_path)
                session.update_codex_log_binding(
                    log_path=str(confirmed_path),
                    session_id=confirmed_sid,
                )
                codex_session_id = confirmed_sid or codex_session_id
            except Exception:
                pass

        if req.show_tier or _show_tier_footer():
            provider_key = "codex"
            ctx = read_latest_turn_context(
                codex_log_path,
                session_id_filter=codex_session_id,
            )
            reply = _append_tier_footer(reply, _format_tier_footer(provider_key, ctx))

        result = ProviderResult(
            exit_code=0 if done_seen else 2,
            reply=reply,
            req_id=task.req_id,
            session_key=session_key,
            done_seen=done_seen,
            done_ms=done_ms,
            anchor_seen=anchor_seen,
            anchor_ms=anchor_ms,
            fallback_scan=fallback_scan,
            log_path=codex_log_path,
            status=status,
        )
        _write_log(
            f"[INFO] done provider=codex req_id={task.req_id} exit={result.exit_code} "
            f"anchor={result.anchor_seen} done={result.done_seen}"
        )

        reply_for_hook = reply
        if not reply_for_hook.strip():
            reply_for_hook = default_reply_for_status(status, done_seen=done_seen)
            if stopped_working:
                reply_for_hook = f"{reply_for_hook} {working_note}"

        # Item 2: `codex_log_path_at_anchor`/`codex_session_id_at_anchor`
        # are the transcript proof captured when the anchor was confirmed,
        # not the finalization-time reader state. `_persist_and_notify`
        # (below) is the same tail the pane-died path uses.
        return _persist_and_notify(
            task,
            req,
            result,
            reply_for_hook=reply_for_hook,
            status=status,
            transcript_path=codex_log_path_at_anchor or "",
            conversation_id=codex_session_id_at_anchor or "",
        )
