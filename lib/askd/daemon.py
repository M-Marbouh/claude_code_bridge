"""
Unified Ask Daemon - Single daemon for all AI providers.
"""
from __future__ import annotations

import json
import math
import os
import queue
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Optional

from askd.adapters.base import (
    BaseProviderAdapter,
    MalformedRouteError,
    PeerDestination,
    ProviderRequest,
    ProviderResult,
    QueuedTask,
    ResolvedRoute,
    parse_peer_destination_mapping,
    parse_route_mapping,
    route_session_key,
)
from askd.completion_delivery import persist_and_notify
from askd.unsent import finalize_unsent
from askd.registry import ProviderRegistry
from askd_timeout import (
    idle_timeout_s as provider_idle_timeout_s,
    max_wait_s as provider_max_wait_s,
    positive_timeout_s,
)
from askd_runtime import log_path, random_token, state_file_path, write_log
from ccb_protocol import make_req_id
from completion_hook import COMPLETION_STATUS_FAILED
from pane_registry import validate_route
from project_id import compute_ccb_project_id
from providers import PROGRESS_MODE_PROVIDERS, ProviderDaemonSpec
from worker_pool import BaseSessionWorker, PerSessionWorkerPool


ASKD_SPEC = ProviderDaemonSpec(
    daemon_key="askd",
    protocol_prefix="ask",
    state_file_name="askd.json",
    log_file_name="askd.log",
    idle_timeout_env="CCB_ASKD_IDLE_TIMEOUT_S",
    lock_name="askd",
)


def _result_is_refusal(result: ProviderResult) -> bool:
    """Did this already-recorded result refuse the request?

    Only a nonzero exit or a failure status is a refusal. A completed success
    that simply finished before the acknowledgement was built is not.
    """
    try:
        if int(result.exit_code or 0) != 0:
            return True
    except (TypeError, ValueError):
        return True
    status = str(result.status or "").strip().lower()
    return status in {
        COMPLETION_STATUS_FAILED.lower(),
        "cancelled",
        "canceled",
        "refused",
    }


def _destination_refusal_reason(outcome) -> str:
    """`error`, plus `detail` when the resolution carries one -- the reason a pane failed identity.

    Both resolution types this is used with (`peer_routing.DestinationResolution` and
    `pane_registry`/`live_sessions.Resolution`) define `detail`, so the refusal text can say WHY a
    destination is no longer available instead of only that it is.
    """
    error = str(getattr(outcome, "error", "") or "")
    detail = str(getattr(outcome, "detail", "") or "")
    return f"{error}: {detail}" if detail else error


def _now_ms() -> int:
    return int(time.time() * 1000)


def _write_log(line: str) -> None:
    write_log(log_path(ASKD_SPEC.log_file_name), line)


def _request_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        raw = value.strip().lower()
        if not raw:
            return False
        return raw in {"1", "true", "yes", "on"}
    return bool(value)


class _SessionWorker(BaseSessionWorker[QueuedTask, ProviderResult]):
    """Worker thread for processing tasks for a specific session."""

    def __init__(self, session_key: str, adapter: BaseProviderAdapter):
        super().__init__(session_key)
        self.adapter = adapter

    def _handle_task(self, task: QueuedTask) -> ProviderResult:
        request = task.request
        if request.peer_delivery and self.adapter.key == "pi" and not request.peer_destination.present:
            # A5, second checkpoint: a Pi peer delivery without a verified endpoint is refused
            # here too, so no path can fall through to the ordinary Pi adapter / CCB_DONE capture.
            _write_log(
                f"[WARN] refused peer delivery provider=pi req_id={task.req_id} "
                "reason=no verified endpoint"
            )
            return ProviderResult(
                exit_code=1,
                reply=(
                    "Pi peer delivery needs a verified live Pi pane; this request carries no "
                    "endpoint identity, so nothing was sent."
                ),
                req_id=task.req_id,
                session_key=self.session_key,
                done_seen=False,
                status=COMPLETION_STATUS_FAILED,
            )
        if request.peer_destination.present:
            # Checkpoint B (Item 1): re-confirm the saved peer destination
            # immediately before the actual send -- at ENQUEUE time
            # (`_UnifiedWorkerPool.submit`) this was already checked once;
            # this closes the gap between a task sitting queued behind
            # this session's other work and this worker actually acting on
            # it. Never redirected to a sibling; a destination that fails
            # here is refused outright. Delivery uses this exact endpoint,
            # without asking the adapter to select a provider-default pane.
            from peer_routing import revalidate_peer_destination

            outcome = revalidate_peer_destination(request.peer_destination)
            if not outcome.ok:
                if getattr(task, "remote_record_id", ""):
                    # Proven pre-dispatch refusal: the remote journal must say
                    # so instead of leaving the record queued forever.
                    from remote_delivery import record_pre_dispatch_failure

                    record_pre_dispatch_failure(
                        task.remote_record_id,
                        "destination unavailable at the send checkpoint",
                        owner=getattr(task, "remote_owner", ""),
                    )
                return ProviderResult(
                    exit_code=1,
                    reply=(
                        "Peer destination is no longer available "
                        f"({_destination_refusal_reason(outcome)})."
                    ),
                    req_id=task.req_id,
                    session_key=self.session_key,
                    done_seen=False,
                    status=COMPLETION_STATUS_FAILED,
                )
            # Peer messages are delivery-only. The validated endpoint is
            # the send target, never an adapter's mutable provider default.
            # G6: the role-policy recheck lives INSIDE send_peer_message, as
            # the last step before its own send_text, so it judges the
            # endpoint that send actually resolved.
            if getattr(task, "remote_record_id", ""):
                # Remote delivery: keep the destination journal in step with
                # the send (durable dispatch intent, then delivered/failed/
                # outcome-unknown). Everything else is the local peer path.
                from remote_delivery import deliver_remote_task

                return deliver_remote_task(task, self.adapter.key, self.session_key)

            from peer_routing import send_peer_message

            return send_peer_message(task, self.adapter.key, self.session_key)
        task.has_actionable_waiting = self._has_actionable_waiting
        return self.adapter.handle_task(task)

    def _has_actionable_waiting(self) -> bool:
        with self._q.mutex:
            return any(
                not getattr(task, "cancelled", False)
                and not (getattr(task, "cancel_event", None) and task.cancel_event.is_set())
                for task in self._q.queue
            )

    def _handle_exception(self, exc: Exception, task: QueuedTask) -> ProviderResult:
        _write_log(f"[ERROR] provider={self.adapter.key} session={self.session_key} req_id={task.req_id} {exc}")
        if getattr(task, "remote_record_id", ""):
            # An unexpected worker failure proves nothing about delivery, so it
            # can never be recorded as `failed`.
            from remote_delivery import record_outcome_unknown

            record_outcome_unknown(
                task.remote_record_id,
                "unexpected worker exception",
                owner=getattr(task, "remote_owner", ""),
            )
        return self.adapter.handle_exception(exc, task)


def _pi_peer_destination_witness(request, destination):
    """The Pi peer destination to queue, with its incarnation witness captured before queueing.

    Returns `(destination, reason)`. A REPLY keeps the witness its original receipt recorded and is
    refused when the receipt has none -- re-reading it here would adopt a replacement pane. A
    forward request is captured now, from a fresh verified read, and refused when no trustworthy
    witness exists (F1: a Pi destination without one is never pasted into).
    """
    import dataclasses

    from pi_comm import pi_incarnation_witness

    is_reply = bool(request.reply_to) or str(request.kind or "").strip().lower() == "reply"
    if destination.pane_pid or destination.launch_token:
        return destination, ""
    if is_reply:
        return destination, "the original receipt recorded no Pi process witness"
    witness, error = pi_incarnation_witness(
        destination.work_dir,
        pane_id=destination.pane_id,
        terminal=destination.terminal,
        launch_id=destination.launch_id,
    )
    if error or not witness:
        return destination, error or "no Pi process witness could be captured"
    return dataclasses.replace(destination, **witness), ""


#: The daemon waits for a queued request for its timeout PLUS this allowance (`_progress_budgets`,
#: and the post-claim wait), so a timeout this close to `threading.TIMEOUT_MAX` cannot be waited for.
DAEMON_WAIT_ALLOWANCE_S = 5.0


def _pi_peer_timeout_problem(raw) -> str:
    """Why a Pi peer delivery's `timeout_s` cannot be honoured, else "" (G3).

    A MISSING value keeps the historical 300 s default. A present one must be a real, strictly
    positive, finite number the daemon can actually wait for: the delivery budgets its queue wait,
    its readiness wait and its lock wait from it, so `0`, NaN and infinity can neither expire nor be
    honoured, and Pi has no unlimited peer budget. (A negative value still means "use
    `PI_PEER_DELIVERY_MAX_S`".)

    The upper bound is `threading.TIMEOUT_MAX`: the daemon's own wait for the queue phase is the
    request's timeout plus its five-second allowance (`_progress_budgets`), and a longer
    `Event.wait` raises `OverflowError` in the waiting thread instead of waiting.
    """
    if raw is None:
        return ""
    if isinstance(raw, str) and not raw.strip():
        return ""
    if isinstance(raw, bool):
        return "Pi peer delivery needs a numeric timeout, not a boolean."
    try:
        value = float(raw)
    except OverflowError:
        # e.g. 10**400: a JSON integer too large for a float, so certainly too large to wait for.
        return "Pi peer delivery needs a timeout the daemon can wait for; nothing was sent."
    except (TypeError, ValueError):
        return f"Pi peer delivery needs a numeric timeout, not {raw!r}."
    if not math.isfinite(value):
        return "Pi peer delivery needs a finite timeout; nothing was sent."
    if value == 0:
        return "Pi peer delivery needs a positive timeout; nothing was sent."
    wait_limit = getattr(threading, "TIMEOUT_MAX", 0.0)
    if value > 0 and wait_limit and value + DAEMON_WAIT_ALLOWANCE_S > wait_limit:
        return (
            "Pi peer delivery needs a timeout the daemon can wait for "
            f"(at most {wait_limit - DAEMON_WAIT_ALLOWANCE_S:.0f}s); nothing was sent."
        )
    return ""


def _pi_peer_paste_deadline(raw) -> tuple[float | None, str]:
    """The absolute paste-start deadline a Pi peer delivery carried, and why it is unusable (A1).

    `bin/ccb-bridge-ask` fixes this instant at ITS start and sends it alongside the remaining
    relative `timeout_s`; askd refuses a paste that would START after it. It is optional -- an
    older bridge sends none and keeps the relative-only behaviour -- but a present one must be a
    real, strictly positive, finite number, never a boolean.

    There is deliberately NO `threading.TIMEOUT_MAX` bound here: that bound belongs to a DURATION
    this daemon has to wait for, and it is already enforced on the relative `timeout_s`. As an
    epoch, a perfectly valid deadline can legitimately exceed `TIMEOUT_MAX` (a request just under
    the limit plus today's wall clock does), so comparing the two would refuse valid deliveries.
    """
    if raw is None:
        return None, ""
    if isinstance(raw, str) and not raw.strip():
        return None, ""
    if isinstance(raw, bool):
        return None, "Pi peer delivery needs a numeric paste deadline, not a boolean."
    try:
        value = float(raw)
    except OverflowError:
        # e.g. 10**400: a JSON integer too large for a float, so certainly not an instant.
        return None, "Pi peer delivery needs a paste deadline the daemon can read; nothing was sent."
    except (TypeError, ValueError):
        return None, f"Pi peer delivery needs a numeric paste deadline, not {raw!r}."
    if not math.isfinite(value):
        return None, "Pi peer delivery needs a finite paste deadline; nothing was sent."
    if value <= 0:
        return None, "Pi peer delivery needs a positive paste deadline; nothing was sent."
    return value, ""


class _UnifiedWorkerPool:
    """Worker pool that routes tasks to provider-specific workers."""

    def __init__(self, registry: ProviderRegistry):
        self._registry = registry
        self._pools: Dict[str, PerSessionWorkerPool[_SessionWorker]] = {}
        self._lock = threading.Lock()

    def _get_pool(self, provider_key: str) -> PerSessionWorkerPool[_SessionWorker]:
        with self._lock:
            if provider_key not in self._pools:
                self._pools[provider_key] = PerSessionWorkerPool[_SessionWorker]()
            return self._pools[provider_key]

    def submit(
        self,
        provider: str,
        request: ProviderRequest,
        *,
        remote_record_id: str = "",
        remote_owner: str = "",
        worker_cap_s: float | None = None,
        queue_deadline: float | None = None,
    ) -> Optional[QueuedTask]:
        adapter = self._registry.get(provider)
        if not adapter:
            return None

        req_id = request.req_id or make_req_id()
        cancel_event = threading.Event()
        task = QueuedTask(
            request=request,
            created_ms=_now_ms(),
            req_id=req_id,
            done_event=threading.Event(),
            cancelled=False,
            cancel_event=cancel_event,
            remote_record_id=remote_record_id,
            remote_owner=remote_owner,
            provider_key=provider,
            # ITEM 2: attached HERE, before `worker.enqueue` below, so a worker
            # that claims the task immediately already sees its budgets.
            worker_cap_s=worker_cap_s,
            queue_deadline=queue_deadline,
        )

        if request.route.present:
            # This request was already resolved to an exact destination in
            # client-side preflight. Re-CONFIRM that destination still names
            # the same live session -- never re-select among candidates,
            # never fall back to a provider-wide lookup. A destination that
            # is gone, replaced, or now ambiguous fails the request outright
            # here, before it is ever enqueued to a worker. The route's own
            # endpoint evidence (pane, terminal, session file, project) is
            # compared against a FRESH read, never substituted for one.
            try:
                request_project_id = compute_ccb_project_id(Path(request.work_dir))
            except Exception:
                request_project_id = ""
            outcome = validate_route(
                live_id=request.route.live_id,
                launch_id=request.route.launch_id,
                provider=provider,
                pane_id=request.route.pane_id,
                terminal=request.route.terminal,
                session_file=request.route.session_file,
                ccb_project_id=request.route.ccb_project_id,
                request_project_id=request_project_id,
                caller_pane_id=request.caller_pane_id or request.route.caller_pane_id,
                caller_terminal=request.caller_terminal or request.route.caller_terminal,
                caller_live_id=request.route.caller_live_id,
                caller_token=request.route.caller_token,
            )
            if not outcome.ok:
                task.refused_before_queue = True
                task.result = ProviderResult(
                    exit_code=1,
                    reply=(
                        "Routed destination is no longer available "
                        f"({_destination_refusal_reason(outcome)})."
                    ),
                    req_id=req_id,
                    session_key=route_session_key(provider, request.route),
                    done_seen=False,
                    status=COMPLETION_STATUS_FAILED,
                )
                task.done_event.set()
                return task
            session_key = route_session_key(provider, request.route)
        else:
            if request.peer_destination.present:
                # Checkpoint A (Item 1): re-confirm the saved peer
                # destination fresh, before this task is ever enqueued to
                # a worker -- the same shape `validate_route` gives LOCAL
                # routing's enqueue-time check, applied here without
                # requiring the `live_sessions` inventory that mechanism
                # depends on (no production destination carries one yet,
                # and gating peer delivery on it would refuse every
                # ordinary single-session peer reply). Peer queue keys and
                # sends use the saved endpoint, not adapter.load_session.
                from peer_routing import revalidate_peer_destination

                outcome = revalidate_peer_destination(request.peer_destination)
                if not outcome.ok:
                    task.refused_before_queue = True
                    task.result = ProviderResult(
                        exit_code=1,
                        reply=(
                            "Peer destination is no longer available "
                            f"({_destination_refusal_reason(outcome)})."
                        ),
                        req_id=req_id,
                        session_key=f"{provider}:peer:{request.peer_destination.pane_id}",
                        done_seen=False,
                        status=COMPLETION_STATUS_FAILED,
                    )
                    task.done_event.set()
                    return task
            if request.peer_destination.present:
                destination = request.peer_destination
                if provider == "pi":
                    # F1: a Pi destination's INCARNATION witness is captured HERE, host-side and
                    # BEFORE queueing, so it is settled before any queue/lock wait and a caller that
                    # cannot read the terminal itself (a sandboxed Codex pane) still routes. A reply
                    # already carries the witness its receipt recorded; filling it here would adopt
                    # whatever pane exists now, which is exactly the substitution to refuse.
                    destination, reason = _pi_peer_destination_witness(request, destination)
                    if reason:
                        task.refused_before_queue = True
                        task.result = ProviderResult(
                            exit_code=1,
                            reply=f"Pi peer destination cannot be bound ({reason}).",
                            req_id=req_id,
                            session_key=f"{provider}:peer:{request.peer_destination.pane_id}",
                            done_seen=False,
                            status=COMPLETION_STATUS_FAILED,
                        )
                        task.done_event.set()
                        return task
                    request.peer_destination = destination
                session_key = "peer:" + json.dumps(
                    [provider, destination.terminal, destination.pane_id, destination.pane_title_marker]
                )
            else:
                session = adapter.load_session(Path(request.work_dir))
                session_key = adapter.compute_session_key(session) if session else f"{provider}:unknown"

        pool = self._get_pool(provider)
        worker = pool.get_or_create(
            session_key,
            lambda sk: _SessionWorker(sk, adapter),
        )
        worker.enqueue(task)
        return task


def _queue_entries(
    pools: Dict[str, PerSessionWorkerPool[_SessionWorker]],
    provider: str = "",
    session_key: str = "",
) -> list[dict]:
    entries: list[dict] = []
    for key, pool in sorted(pools.items()):
        if provider and key != provider:
            continue
        for worker in pool.workers():
            try:
                snapshot = worker.queue_snapshot()
            except Exception:
                continue
            snapshot["provider"] = key
            if session_key and snapshot.get("session_key") != session_key:
                continue
            entries.append(snapshot)
    return entries


def _record_unsent_request(
    task: QueuedTask, provider: str, budget_s: float | None = None
) -> None:
    """Deprecated shim. `askd.unsent.finalize_unsent` is the ONE finalizer.

    Kept because it is a documented, test-visible entry point; it now delegates
    so there can never be two implementations that disagree.
    """
    finalize_unsent(task, provider, budget_s=budget_s)


def _progress_budgets(
    provider: str, request: ProviderRequest
) -> tuple[bool, float | None, float | None]:
    """Decide, once and BEFORE enqueueing, how long each phase may run.

    Returns ``(two_phase, worker_cap_s, wait_for_result_s)``:

    * ``two_phase`` is true only for Pi in progress mode. It is the ONLY
      provider whose request is split into a queue phase and a turn phase, so
      Codex/Hermes/explicit-timeout timings are untouched.
    * ``worker_cap_s`` is the turn allowance counted from the CLAIM. It is also
      attached to the task before enqueueing, so a worker that claims
      immediately still sees it.
    * ``wait_for_result_s`` is how long the daemon waits for the queue phase.
    """
    progress_budget = (
        provider in PROGRESS_MODE_PROVIDERS
        and not request.timeout_explicit
        and not request.delivery_only
        and request.idle_timeout_s is not None
    )
    if progress_budget and provider == "pi":
        max_wait = positive_timeout_s(request.max_wait_s, provider_max_wait_s(provider))
        return True, max_wait, max_wait + DAEMON_WAIT_ALLOWANCE_S
    if progress_budget:
        # Codex/Hermes: one budget, unchanged.
        return False, None, positive_timeout_s(
            request.max_wait_s, provider_max_wait_s(provider)
        ) + DAEMON_WAIT_ALLOWANCE_S
    # Explicit timeout / legacy client / non-progress provider: ONE wall clock.
    return (
        False,
        None,
        None
        if float(request.timeout_s) < 0.0
        else (float(request.timeout_s) + DAEMON_WAIT_ALLOWANCE_S),
    )


class UnifiedAskDaemon:
    """
    Unified daemon server for all AI providers.

    Handles requests for Claude, Codex, Gemini, and OpenCode
    in a single process with per-provider worker pools.
    """

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        *,
        state_file: Optional[Path] = None,
        registry: Optional[ProviderRegistry] = None,
        work_dir: Optional[str] = None,
    ):
        self.host = host
        self.port = port
        self.state_file = state_file or state_file_path(ASKD_SPEC.state_file_name)
        self.token = random_token()
        self.registry = registry or ProviderRegistry()
        self.pool = _UnifiedWorkerPool(self.registry)
        self.work_dir = work_dir
        # M2: this daemon polls the outbound receipts it was registered as the
        # owner of. The receipts themselves are the durable registration, so a
        # restart resumes from disk; nothing here crosses daemon ownership.
        self._watch_stop = threading.Event()
        self._watch_wake = threading.Event()
        self._watch_thread: Optional[threading.Thread] = None

    def _handle_request(self, msg: dict) -> dict:
        """Handle an incoming request."""
        operation = str(msg.get("operation") or "").strip().lower()
        if operation == "list_projects":
            return self._handle_list_projects(msg)
        if operation == "runtime_status":
            return self._handle_runtime_status(msg)
        if operation == "queue_status":
            return self._handle_queue_status(msg)
        if operation == "set_role":
            return self._handle_set_role(msg)
        if operation == "show_role":
            return self._handle_show_role(msg)
        if operation == "resolve_route":
            return self._handle_resolve_route(msg)
        if operation == "peer_identify_sender":
            return self._handle_peer_identify_sender(msg)
        if operation == "check_delivery":
            return self._handle_check_delivery(msg)
        # Cross-machine (T2): narrow remote ops, never the general dispatcher.
        if operation == "remote_list":
            return self._remote_service().handle_list(msg)
        if operation == "remote_submit":
            return self._remote_service().handle_submit(msg)
        if operation == "remote_status":
            return self._remote_service().handle_status(msg)
        if operation == "remote_fetch":
            return self._remote_service().handle_fetch(msg)
        if operation == "remote_reply":
            return self._remote_service().handle_reply(msg)
        if operation == "remote_watch":
            return self._handle_remote_watch(msg)

        provider = str(msg.get("provider") or "").strip().lower()
        if not provider:
            return {
                "type": "ask.response",
                "v": 1,
                "id": msg.get("id"),
                "exit_code": 1,
                "reply": "Missing 'provider' field",
            }

        if ":" in provider:
            return {
                "type": "ask.response",
                "v": 1,
                "id": msg.get("id"),
                "exit_code": 1,
                "reply": f"Provider instances are no longer supported: {provider}",
            }

        adapter = self.registry.get(provider)
        if not adapter:
            return {
                "type": "ask.response",
                "v": 1,
                "id": msg.get("id"),
                "exit_code": 1,
                "reply": f"Unknown provider: {provider}",
            }

        caller = str(msg.get("caller") or "").strip()
        if not caller:
            return {
                "type": "ask.response",
                "v": 1,
                "id": msg.get("id"),
                "exit_code": 1,
                "reply": "Missing 'caller' field (required).",
            }

        # Finding 5: malformed route data must never be quietly downgraded
        # into "no route supplied" and allowed to fall through to
        # provider-default lookup -- it is a hard failure of the request.
        try:
            route = parse_route_mapping(msg.get("route"))
        except MalformedRouteError as exc:
            return {
                "type": "ask.response",
                "v": 1,
                "id": msg.get("id"),
                "exit_code": 1,
                "reply": f"Malformed route: {exc}",
            }

        try:
            peer_destination = parse_peer_destination_mapping(msg.get("peer_destination"))
        except MalformedRouteError as exc:
            return {
                "type": "ask.response",
                "v": 1,
                "id": msg.get("id"),
                "exit_code": 1,
                "reply": f"Malformed peer_destination: {exc}",
            }

        sender_member_id = str(msg.get("sender_member_id") or "")
        sender_member_token = str(msg.get("sender_member_token") or "")
        kind = str(msg.get("kind") or "").strip().lower()
        to_role = str(msg.get("to_role") or "").strip().lower()
        reply_to = str(msg.get("reply_to") or "").strip()

        # Progress budgets, resolved per provider (B2).
        #
        # Codex and Hermes keep their ESTABLISHED rule byte-for-byte: a missing
        # idle/max field is filled from Codex's values, so an older client that
        # omits them still gets the same request object it always did.
        #
        # Pi is stricter, because its progress mode is new: it enters progress
        # mode only when the caller SUPPLIED an idle budget AND left the timeout
        # implicit AND wants a reply. A caller that sends no idle_timeout_s is
        # an older client and keeps wall-clock semantics for Pi.
        request_idle_timeout_s = None
        request_max_wait_s = None
        if provider in PROGRESS_MODE_PROVIDERS:
            supplied_idle = msg.get("idle_timeout_s")
            supplied_implicit = not _request_bool(msg.get("timeout_explicit", True))
            supplied_reply = not bool(
                msg.get("delivery_only") or msg.get("no_reply_wait") or False
            )
            if provider == "pi":
                if supplied_idle is not None and supplied_implicit and supplied_reply:
                    request_idle_timeout_s = positive_timeout_s(
                        supplied_idle, provider_idle_timeout_s(provider)
                    )
                    request_max_wait_s = positive_timeout_s(
                        msg.get("max_wait_s"), provider_max_wait_s(provider)
                    )
            else:
                # Codex and Hermes keep the ESTABLISHED rule exactly: a missing
                # idle/max field is filled from that provider's values, with no
                # implicit/reply gating at all. Changing this would alter the
                # request object an older client produces today.
                request_idle_timeout_s = positive_timeout_s(
                    supplied_idle, provider_idle_timeout_s(provider)
                )
                request_max_wait_s = positive_timeout_s(
                    msg.get("max_wait_s"), provider_max_wait_s(provider)
                )

        peer_delivery = _request_bool(msg.get("peer_delivery"))
        paste_deadline_s: float | None = None
        if peer_delivery and provider == "pi":
            # G3: the historical `float(msg.get("timeout_s") or 300.0)` turns a NUMERIC 0 into the
            # default, so a Pi peer delivery could be queued with a budget nobody asked for. Pi
            # peer deliveries are judged here, at the real ingress, before anything is queued.
            timeout_problem = _pi_peer_timeout_problem(msg.get("timeout_s"))
            if timeout_problem:
                _write_log(
                    f"[WARN] refused peer delivery provider=pi req_id={msg.get('req_id') or '-'} "
                    f"reason={timeout_problem}"
                )
                return {
                    "type": "ask.response",
                    "v": 1,
                    "id": msg.get("id"),
                    "req_id": str(msg.get("req_id") or ""),
                    "exit_code": 1,
                    "reply": timeout_problem,
                    "accepted": False,
                }
            # A1: the optional ABSOLUTE paste-start deadline is judged the same way, here.
            paste_deadline_s, deadline_problem = _pi_peer_paste_deadline(msg.get("paste_deadline"))
            if deadline_problem:
                _write_log(
                    f"[WARN] refused peer delivery provider=pi req_id={msg.get('req_id') or '-'} "
                    f"reason={deadline_problem}"
                )
                return {
                    "type": "ask.response",
                    "v": 1,
                    "id": msg.get("id"),
                    "req_id": str(msg.get("req_id") or ""),
                    "exit_code": 1,
                    "reply": deadline_problem,
                    "accepted": False,
                }

        # J2b (mswea only): bind the launch at ACCEPTANCE. An unrouted mswea
        # ask records the session id it was accepted against; the adapter
        # refuses if the session it loads at run time is a different one.
        mswea_session_id = ""
        if provider == "mswea" and not route.present and not peer_destination.present:
            try:
                accepted = adapter.load_session(Path(str(msg.get("work_dir") or "")))
                if isinstance(accepted, dict):
                    mswea_session_id = str(accepted.get("session_id") or "")
            except Exception:
                mswea_session_id = ""
        try:
            request = ProviderRequest(
                client_id=str(msg.get("id") or ""),
                work_dir=str(msg.get("work_dir") or ""),
                timeout_s=float(msg.get("timeout_s") or 300.0),
                quiet=bool(msg.get("quiet") or False),
                message=str(msg.get("message") or ""),
                caller=caller,
                timeout_explicit=_request_bool(msg.get("timeout_explicit", True)),
                idle_timeout_s=request_idle_timeout_s,
                max_wait_s=request_max_wait_s,
                output_path=str(msg.get("output_path")) if msg.get("output_path") else None,
                req_id=str(msg.get("req_id")) if msg.get("req_id") else None,
                no_wrap=bool(msg.get("no_wrap") or False),
                show_tier=_request_bool(msg.get("show_tier")),
                delivery_only=bool(msg.get("delivery_only") or msg.get("no_reply_wait") or False),
                suppress_completion_hook=bool(msg.get("suppress_completion_hook") or False),
                email_req_id=str(msg.get("email_req_id") or ""),
                email_msg_id=str(msg.get("email_msg_id") or ""),
                email_from=str(msg.get("email_from") or ""),
                caller_pane_id=str(msg.get("caller_pane_id") or ""),
                caller_terminal=str(msg.get("caller_terminal") or ""),
                caller_work_dir=str(msg.get("caller_work_dir") or ""),
                caller_session_id=str(msg.get("caller_session_id") or ""),
                route=route,
                peer_destination=peer_destination,
                kind=kind,
                to_role=to_role,
                sender_member_id=sender_member_id,
                sender_member_token=sender_member_token,
                reply_to=reply_to,
                peer_delivery=peer_delivery,
                paste_deadline_s=paste_deadline_s,
                mswea_session_id=mswea_session_id,
            )
        except Exception as exc:
            return {
                "type": "ask.response",
                "v": 1,
                "id": msg.get("id"),
                "exit_code": 1,
                "reply": f"Bad request: {exc}",
            }

        # A5: fail closed. A Pi peer delivery with no verified destination endpoint must never be
        # enqueued -- it would reach the ordinary Pi adapter, paste into whatever pane the
        # destination project happens to bind, and arm CCB_DONE capture for a message nobody is
        # waiting on. `peer_delivery` is the bridge's own claim; `peer_destination` is the proof.
        if request.peer_delivery and provider == "pi" and not request.peer_destination.present:
            _write_log(
                f"[WARN] refused peer delivery provider=pi req_id={request.req_id or '-'} "
                "reason=no verified endpoint"
            )
            return {
                "type": "ask.response",
                "v": 1,
                "id": request.client_id,
                "req_id": request.req_id or "",
                "exit_code": 1,
                "reply": (
                    "Pi peer delivery needs a verified live Pi pane; this request carries no "
                    "endpoint identity, so nothing was sent."
                ),
                "accepted": False,
            }

        # mswea is one-shot and local-only in v1. A peer delivery has no
        # verified cross-project endpoint contract, and a one-way notify has no
        # turn to run and no reply to wait for: both fail closed HERE, at the
        # real ingress, before anything is queued (the adapter refuses too).
        if provider == "mswea" and (request.peer_delivery or request.delivery_only):
            reason = (
                "Cross-project peer delivery to mswea is not supported in this version; "
                "nothing was run."
                if request.peer_delivery
                else "mswea does not support one-way notify in this version; use a normal ask "
                "that waits for a reply."
            )
            _write_log(
                f"[WARN] refused request provider=mswea req_id={request.req_id or '-'} "
                f"reason={'peer_delivery' if request.peer_delivery else 'delivery_only'}"
            )
            return {
                "type": "ask.response",
                "v": 1,
                "id": request.client_id,
                "req_id": request.req_id or "",
                "exit_code": 1,
                "reply": reason,
                "accepted": False,
            }

        if (
            provider == "mswea"
            and not route.present
            and not peer_destination.present
            and not mswea_session_id
        ):
            _write_log(
                f"[WARN] refused mswea ask with no session to bind req_id={msg.get('req_id') or '-'}"
            )
            return {
                "type": "ask.response",
                "v": 1,
                "id": msg.get("id"),
                "req_id": str(msg.get("req_id") or ""),
                "exit_code": 1,
                "reply": (
                    "no active mswea session to bind this ask to; start `ccb mswea` and retry"
                ),
                "accepted": False,
            }

        # Role delivery policy (Phase 3): the accept gate. Evaluated BEFORE
        # anything is enqueued, so a refusal never reaches a queue or a pane.
        # With no role_policy on the destination launch this returns allow
        # unless the caller explicitly asserted a target role.
        from delivery_policy import evaluate_request

        # G1: judge the destination the adapter will actually deliver to.
        # For an unrouted request that is whatever `load_session` binds --
        # a subdirectory request binds to its project's session, whose own
        # project/launch scope decides the policy.
        bound_session = None
        if not request.route.present and not request.peer_destination.present:
            try:
                bound_session = adapter.load_session(Path(request.work_dir))
            except Exception as exc:
                _write_log(f"[WARN] policy could not load the destination session: {exc}")
                bound_session = None
        policy = evaluate_request(request, provider, session=bound_session)
        if not policy.allowed:
            _write_log(f"[INFO] policy refused provider={provider} req_id={request.req_id or '-'} reason={policy.reason}")
            return {
                "type": "ask.response",
                "v": 1,
                "id": request.client_id,
                "req_id": request.req_id or "",
                "exit_code": 1,
                "reply": policy.reason,
                "accepted": False,
            }

        # ITEM 2: the budget fields must exist BEFORE the task is enqueued.
        # `pool.submit` hands the task straight to a worker, which may claim it
        # immediately -- and the async path returns before any later assignment
        # could run. So the budgets are computed here and passed INTO submit,
        # where they are set on the QueuedTask before `worker.enqueue`.
        two_phase, worker_cap_s, wait_timeout = _progress_budgets(provider, request)
        queue_deadline = (
            time.monotonic() + worker_cap_s if two_phase and worker_cap_s else None
        )

        # Only a two-phase (Pi progress-mode) request carries these, so every
        # other provider's submit call is byte-for-byte what it always was --
        # including for pool doubles that predate the two-phase budget.
        submit_budget: dict = (
            {"worker_cap_s": worker_cap_s, "queue_deadline": queue_deadline}
            if two_phase
            else {}
        )
        task = self.pool.submit(provider, request, **submit_budget)
        if not task:
            return {
                "type": "ask.response",
                "v": 1,
                "id": msg.get("id"),
                "exit_code": 1,
                "reply": f"Failed to submit task for provider: {provider}",
            }

        if _request_bool(msg.get("async_submit")):
            # A7: submit() may already have refused this request (route, peer
            # destination or policy) and recorded the result without ever
            # enqueueing it. Reporting accepted:True there told the caller a
            # rejected request had been accepted; report the actual outcome --
            # but only a REFUSAL. A task that really completed must keep
            # accepted:True and its own exit code.
            preset = task.result
            if preset is not None and _result_is_refusal(preset):
                return {
                    "type": "ask.response",
                    "v": 1,
                    "id": request.client_id,
                    "req_id": preset.req_id or task.req_id,
                    "exit_code": int(preset.exit_code),
                    "reply": preset.reply,
                    "accepted": False,
                    "provider": provider,
                    "meta": {
                        "session_key": preset.session_key,
                        "status": preset.status,
                        "done_seen": preset.done_seen,
                    },
                }
            return {
                "type": "ask.response",
                "v": 1,
                "id": request.client_id,
                "req_id": task.req_id,
                "exit_code": 0,
                "reply": "",
                "accepted": True,
            }

        # `two_phase`, `worker_cap_s` and `wait_timeout` were decided BEFORE the
        # task was enqueued (see `_progress_budgets`), so a worker can never
        # claim a task whose budget fields are still unset.
        task.done_event.wait(timeout=wait_timeout)
        result = task.result

        # F2: the queue phase ended without a result. If a worker CLAIMED the
        # task, the turn is still legitimately running -- give it the turn
        # allowance measured from the claim, and never the blanket 10 s. The
        # claim lock decides "skipped" vs "started" exactly once.
        if not result and not task.done_event.is_set() and worker_cap_s is not None:
            claim_lock = getattr(task, "claim_lock", None)
            claimed_at = None
            if claim_lock is not None:
                with claim_lock:
                    if getattr(task, "started", False):
                        claimed_at = getattr(task, "claimed_at", None) or time.monotonic()
            if claimed_at is not None:
                remaining_turn = (claimed_at + worker_cap_s) - time.monotonic()
                _write_log(
                    f"[INFO] post-claim turn allowance provider={provider} "
                    f"req_id={task.req_id} remaining_s={int(max(0.0, remaining_turn))}"
                )
                if remaining_turn > 0:
                    task.done_event.wait(timeout=remaining_turn + DAEMON_WAIT_ALLOWANCE_S)
                    result = task.result

        # If timeout occurred and task is still running, mark it as cancelled. A task the
        # worker never claimed was never sent at all: record and notify that explicitly
        # instead of losing it silently. A started task keeps today's cooperative cancel,
        # which every provider except Pi acts on exactly as before.
        unsent = False
        if not result and not task.done_event.is_set():
            _write_log(f"[WARN] Task timeout, marking as cancelled: provider={provider} req_id={task.req_id}")
            claim_lock = getattr(task, "claim_lock", None)
            if claim_lock is not None:
                # Same lock the worker takes before it starts the task, so the two sides
                # agree on exactly one of "skipped" and "started".
                with claim_lock:
                    unsent = not getattr(task, "started", False)
                    task.cancelled = True
                    if task.cancel_event:
                        task.cancel_event.set()
            else:
                task.cancelled = True
                if task.cancel_event:
                    task.cancel_event.set()

        if unsent:
            # ONE finalizer for both expiry paths (worker and daemon). It
            # records + publishes exactly once and RETURNS the result, so the
            # direct reply below is the same honest sentence the caller would
            # have got from a receipt -- never an empty reply.
            result = finalize_unsent(
                task, provider,
                budget_s=(wait_timeout - DAEMON_WAIT_ALLOWANCE_S) if wait_timeout is not None else None,
            )
        elif result is None and not getattr(task, "started", False):
            # Finished with no result and never claimed by a worker: the same
            # proven-unsent case, so it gets the same finalizer.
            result = finalize_unsent(task, provider)
        elif result is None:
            # A CLAIMED task was cancelled (today's cooperative cancel for every
            # provider except Pi). It was NOT unsent, so it must never be
            # recorded as one -- but the caller still gets words, not silence.
            result = ProviderResult(
                exit_code=2,
                reply=(
                    f"{provider.capitalize()} request stopped before it produced a result; "
                    "it was already handed to the provider, so check its pane before resending."
                ),
                req_id=task.req_id,
                session_key=(
                    route_session_key(provider, request.route)
                    if request.route.present
                    else f"{provider}:unknown"
                ),
                done_seen=False,
                status=COMPLETION_STATUS_FAILED,
            )

        if result is None:  # pragma: no cover - finalize_unsent always returns
            return {
                "type": "ask.response",
                "v": 1,
                "id": request.client_id,
                "exit_code": 2,
                "reply": "",
            }

        return {
            "type": "ask.response",
            "v": 1,
            "id": request.client_id,
            "req_id": result.req_id,
            "exit_code": result.exit_code,
            "reply": result.reply,
            "provider": provider,
            "meta": {
                "session_key": result.session_key,
                "status": result.status,
                "done_seen": result.done_seen,
                "done_ms": result.done_ms,
                "anchor_seen": result.anchor_seen,
                "anchor_ms": result.anchor_ms,
                "fallback_scan": result.fallback_scan,
                "log_path": result.log_path,
                "log_offset": (result.extra or {}).get("log_offset"),
                "confirmation": (result.extra or {}).get("confirmation", ""),
            },
        }

    def _handle_list_projects(self, msg: dict) -> dict:
        """Run terminal-aware project discovery outside a managed client sandbox."""
        ccb_list = Path(__file__).resolve().parents[2] / "bin" / "ccb-list"
        argv = [sys.executable, str(ccb_list), "--json", "--direct"]
        if _request_bool(msg.get("include_stale")):
            argv.append("--stale")
        try:
            result = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except Exception as exc:
            return {
                "type": "ask.response",
                "v": 1,
                "id": msg.get("id"),
                "exit_code": 1,
                "reply": f"Project discovery failed: {exc}",
            }
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "ccb-list failed").strip()
            return {
                "type": "ask.response",
                "v": 1,
                "id": msg.get("id"),
                "exit_code": 1,
                "reply": f"Project discovery failed: {detail}",
            }
        try:
            entries = json.loads(result.stdout)
        except Exception as exc:
            return {
                "type": "ask.response",
                "v": 1,
                "id": msg.get("id"),
                "exit_code": 1,
                "reply": f"Project discovery returned invalid JSON: {exc}",
            }
        if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
            return {
                "type": "ask.response",
                "v": 1,
                "id": msg.get("id"),
                "exit_code": 1,
                "reply": "Project discovery returned an invalid result",
            }
        return {
            "type": "ask.response",
            "v": 1,
            "id": msg.get("id"),
            "exit_code": 0,
            "reply": "",
            "entries": entries,
        }

    def _handle_set_role(self, msg: dict) -> dict:
        """Record a session's own role for a sandboxed caller that cannot write the run dir.

        The session's own launch credential is the authorization;
        `set_own_role` refuses anything else. New clients send it as
        `member_id`/`member_token`; the historical `live_id`/`live_token`
        fields remain accepted so older panes keep working.
        """
        from live_roles import set_own_role

        try:
            ok, detail = set_own_role(
                str(msg.get("member_id") or msg.get("live_id") or ""),
                str(msg.get("member_token") or msg.get("live_token") or ""),
                str(msg.get("role") or ""),
            )
        except Exception as exc:
            ok, detail = False, f"role update failed: {exc}"
        return {
            "type": "ask.response",
            "v": 1,
            "id": msg.get("id"),
            "exit_code": 0 if ok else 1,
            "reply": detail,
        }

    def _handle_show_role(self, msg: dict) -> dict:
        """Return a session's own recorded role for a sandboxed caller.

        Read-only counterpart of `_handle_set_role`: the session's own launch
        credential is the authorization, and the reply is the role alone on
        success -- nothing else is a role.
        """
        from live_roles import show_own_role

        try:
            ok, detail = show_own_role(
                str(msg.get("member_id") or msg.get("live_id") or ""),
                str(msg.get("member_token") or msg.get("live_token") or ""),
            )
        except Exception as exc:
            ok, detail = False, f"role lookup failed: {exc}"
        return {
            "type": "ask.response",
            "v": 1,
            "id": msg.get("id"),
            "exit_code": 0 if ok else 1,
            "reply": detail,
        }

    def _remote_service(self):
        """Lazily built remote delivery service (journal + destination config).

        The journal and config belong to the destination USER, not to this
        project, so `list`/`status` answer identically from any of the user's
        daemons; whichever daemon accepts a `submit` becomes that record's
        owner and is the only one that processes it.
        """
        if getattr(self, "_remote_service_instance", None) is None:
            from remote_delivery import RemoteDeliveryService

            self._remote_service_instance = RemoteDeliveryService(
                registry=self.registry,
                enqueue=self._enqueue_remote,
                owner_daemon=str(self.state_file),
                log=_write_log,
            )
        return self._remote_service_instance

    def _enqueue_remote(self, provider: str, request, remote_record_id: str):
        return self.pool.submit(
            provider,
            request,
            remote_record_id=remote_record_id,
            remote_owner=str(self.state_file),
        )

    def _recover_remote_records(self) -> None:
        try:
            self._remote_service().recover()
        except Exception as exc:
            _write_log(f"[WARN] remote journal recovery failed: {exc}")

    # -- M2 source-side reply watcher ------------------------------------ #

    def _handle_remote_watch(self, msg: dict) -> dict:
        """Register a reply-expected receipt for this daemon's poller.

        The receipt itself is the durable registration (its `poll_owner` names
        this daemon's state file); this op only validates that and wakes the
        poller, so a crash between the two costs a poll cycle, never a receipt.
        """
        from remote_client import watch_target_ok

        request_id = str(msg.get("request_id") or "").strip()
        ok, reason = watch_target_ok(request_id, str(self.state_file))
        if not ok:
            return {
                "type": "ask.response",
                "v": 1,
                "id": msg.get("id"),
                "ok": False,
                "exit_code": 1,
                "reply": reason,
                "error": {"code": "invalid_request", "message": reason},
            }
        self._start_reply_watcher()
        return {
            "type": "ask.response",
            "v": 1,
            "id": msg.get("id"),
            "ok": True,
            "reply": "",
            "remote": {"request_id": request_id, "watching": True},
        }

    def _start_reply_watcher(self) -> None:
        if self._watch_thread is None:
            self._watch_thread = threading.Thread(
                target=self._watch_reply_receipts,
                name="ccb-remote-reply-watch",
                daemon=True,
            )
            self._watch_thread.start()
        self._watch_wake.set()

    def _watch_reply_receipts(self) -> None:
        from remote_client import watch_loop

        try:
            watch_loop(
                self._watch_stop,
                self._watch_wake,
                owner=str(self.state_file),
                log=_write_log,
            )
        except Exception as exc:  # pragma: no cover - the loop is defensive itself
            _write_log(f"[WARN] remote reply watcher stopped: {exc}")

    def _on_owned(self) -> None:
        """Runs once this process exclusively owns the daemon."""
        self._recover_remote_records()
        self._start_reply_watcher()

    def _handle_check_delivery(self, msg: dict) -> dict:
        """Read-only role-policy preflight for an async sender.

        Advisory only: the accept gate in `_handle_request` stays
        authoritative and re-evaluates the same request before anything is
        enqueued. This exists so a refusal can be reported before a
        background submission is announced.
        """
        from askd.adapters.base import (
            PeerDestination,
            ProviderRequest,
            ResolvedRoute,
            parse_peer_destination_mapping,
            parse_route_mapping,
        )
        from delivery_policy import evaluate_request

        # Deliberately NOT the `provider` field: an older daemon that does
        # not know this operation would fall through to normal dispatch, and
        # an empty `provider` makes it refuse instead of enqueueing anything.
        provider = str(msg.get("target_provider") or "").strip().lower()
        if not provider:
            return {
                "type": "ask.response",
                "v": 1,
                "id": msg.get("id"),
                "exit_code": 1,
                "reply": "Delivery check requires a provider",
            }
        try:
            route = parse_route_mapping(msg.get("route"))
            peer_destination = parse_peer_destination_mapping(msg.get("peer_destination"))
        except MalformedRouteError as exc:
            return {
                "type": "ask.response",
                "v": 1,
                "id": msg.get("id"),
                "exit_code": 1,
                "reply": f"Malformed delivery check: {exc}",
                "allowed": False,
            }
        request = ProviderRequest(
            client_id=str(msg.get("id") or ""),
            work_dir=str(msg.get("work_dir") or ""),
            timeout_s=float(msg.get("timeout_s") or 300.0),
            quiet=True,
            message="",
            caller=str(msg.get("caller") or ""),
            caller_session_id=str(msg.get("caller_session_id") or ""),
            delivery_only=bool(msg.get("delivery_only") or False),
            route=route if isinstance(route, ResolvedRoute) else ResolvedRoute(),
            peer_destination=(
                peer_destination if isinstance(peer_destination, PeerDestination) else PeerDestination()
            ),
            kind=str(msg.get("kind") or "").strip().lower(),
            to_role=str(msg.get("to_role") or "").strip().lower(),
            sender_member_id=str(msg.get("sender_member_id") or ""),
            sender_member_token=str(msg.get("sender_member_token") or ""),
            reply_to=str(msg.get("reply_to") or "").strip(),
        )
        project_hint = str(msg.get("project_hint") or "").strip()
        peer_transport = bool(msg.get("peer_transport") or project_hint)
        try:
            destination = None
            if project_hint and not route.present and not peer_destination.present:
                from delivery_policy import destination_from_project_hint

                destination = destination_from_project_hint(
                    provider, project_hint, member_id=str(msg.get("target_live_id") or "")
                )
            elif not route.present and not peer_destination.present:
                from delivery_policy import destination_for_session

                adapter = self.registry.get(provider)
                if adapter is not None:
                    try:
                        bound = adapter.load_session(Path(request.work_dir))
                    except Exception:
                        bound = None
                    if bound is not None:
                        destination = destination_for_session(provider, bound)
            decision = evaluate_request(
                request,
                provider,
                destination=destination,
                peer_transport=peer_transport,
            )
        except Exception as exc:
            return {
                "type": "ask.response",
                "v": 1,
                "id": msg.get("id"),
                "exit_code": 0,
                "reply": "",
                "allowed": False,
                "reason": f"role policy cannot be determined: {exc}",
            }
        return {
            "type": "ask.response",
            "v": 1,
            "id": msg.get("id"),
            "exit_code": 0,
            "reply": "",
            "allowed": bool(decision.allowed),
            "reason": decision.reason,
        }

    def _handle_queue_status(self, msg: dict) -> dict:
        """Per-session queue depth and the in-flight task, so a stuck queue is visible."""
        provider = str(msg.get("provider") or "").strip().lower()
        session_key = str(msg.get("session_key") or "").strip()
        with self.pool._lock:
            pools = dict(self.pool._pools)
        return {
            "type": "ask.response",
            "v": 1,
            "id": msg.get("id"),
            "exit_code": 0,
            "reply": "",
            "queues": _queue_entries(pools, provider, session_key),
        }

    def _handle_runtime_status(self, msg: dict) -> dict:
        """Resolve terminal-aware provider status outside a managed client sandbox."""
        raw_work_dir = msg.get("work_dir")
        if not isinstance(raw_work_dir, str) or not raw_work_dir.strip():
            return {
                "type": "ask.response",
                "v": 1,
                "id": msg.get("id"),
                "exit_code": 1,
                "reply": "Runtime status requires a work_dir",
            }
        try:
            from ccb_runtime_status import resolve_project_runtime_status
            from project_id import compute_ccb_project_id

            check_daemon = _request_bool(msg.get("check_daemon", True))
            daemon_work_dir = self.work_dir or os.getcwd()
            same_project = compute_ccb_project_id(Path(daemon_work_dir)) == compute_ccb_project_id(
                Path(raw_work_dir)
            )
            project = resolve_project_runtime_status(
                raw_work_dir,
                include_stale=_request_bool(msg.get("include_stale")),
                check_daemon=check_daemon,
                _allow_daemon_proxy=False,
                _daemon_online_override=(True if same_project else None) if check_daemon else False,
            )
        except Exception as exc:
            return {
                "type": "ask.response",
                "v": 1,
                "id": msg.get("id"),
                "exit_code": 1,
                "reply": f"Runtime status failed: {exc}",
            }
        return {
            "type": "ask.response",
            "v": 1,
            "id": msg.get("id"),
            "exit_code": 0,
            "reply": "",
            "project": project.to_dict(),
        }

    def _handle_resolve_route(self, msg: dict) -> dict:
        """Host-side live-session route resolution (Finding 1): run here,
        unsandboxed, with real filesystem AND terminal/daemon visibility,
        for a caller (e.g. a managed Codex sandbox) that cannot compute
        this itself. Returns one of exactly three outcomes -- an exact
        validated route, an explicit refusal, or a genuinely verified
        "no inventory" legacy case -- never a bypass.
        """
        raw_work_dir = msg.get("work_dir")
        if not isinstance(raw_work_dir, str) or not raw_work_dir.strip():
            return {
                "type": "ask.response",
                "v": 1,
                "id": msg.get("id"),
                "exit_code": 1,
                "reply": "Route resolution requires a work_dir",
            }
        provider = str(msg.get("provider") or "").strip().lower()
        if not provider:
            return {
                "type": "ask.response",
                "v": 1,
                "id": msg.get("id"),
                "exit_code": 1,
                "reply": "Route resolution requires a provider",
            }
        try:
            from ccb_runtime_status import _live_session_to_route_outcome_dict, _resolve_live_route_host

            outcome = _resolve_live_route_host(
                provider,
                raw_work_dir,
                caller_pane_id=str(msg.get("caller_pane_id") or ""),
                caller_terminal=str(msg.get("caller_terminal") or ""),
                caller_live_id=str(msg.get("caller_live_id") or ""),
                caller_token=str(msg.get("caller_token") or ""),
                check_daemon=_request_bool(msg.get("check_daemon", True)),
                target_live_id=str(msg.get("target_live_id") or ""),
            )
            payload = _live_session_to_route_outcome_dict(outcome)
        except Exception as exc:
            return {
                "type": "ask.response",
                "v": 1,
                "id": msg.get("id"),
                "exit_code": 1,
                "reply": f"Route resolution failed: {exc}",
            }
        return {
            "type": "ask.response",
            "v": 1,
            "id": msg.get("id"),
            "exit_code": 0,
            "reply": "",
            "route_outcome": payload,
        }

    def _handle_peer_identify_sender(self, msg: dict) -> dict:
        """Host-side peer-sender identity (Task 2 / Item 3): run here,
        unsandboxed, with real filesystem AND terminal/daemon visibility,
        for a caller (e.g. a managed Codex sandbox) that cannot reliably
        enumerate `~/.ccb/run/*` or inspect real terminal state itself.

        Identifies the caller's EXACT candidate session (through the
        record's own authoritative `live_sessions` inventory, never a
        collapsed provider-wide aggregate) and validates THAT candidate's
        own operational availability -- so a sandboxed sender that is one
        of several sibling sessions of one provider is identified as
        itself instead of being falsely rejected, or falsely authorised,
        by another sibling's status.
        """
        raw_work_dir = msg.get("work_dir")
        if not isinstance(raw_work_dir, str) or not raw_work_dir.strip():
            return {
                "type": "ask.response",
                "v": 1,
                "id": msg.get("id"),
                "exit_code": 1,
                "reply": "Sender identification requires a work_dir",
            }
        provider = str(msg.get("provider") or "").strip().lower()
        if not provider:
            return {
                "type": "ask.response",
                "v": 1,
                "id": msg.get("id"),
                "exit_code": 1,
                "reply": "Sender identification requires a provider",
            }
        try:
            from peer_routing import identify_sender_host, resolution_to_dict

            resolution = identify_sender_host(
                raw_work_dir,
                provider,
                pane_id=str(msg.get("pane_id") or ""),
                terminal=str(msg.get("terminal") or ""),
                check_daemon=_request_bool(msg.get("check_daemon", False)),
            )
        except Exception as exc:
            return {
                "type": "ask.response",
                "v": 1,
                "id": msg.get("id"),
                "exit_code": 1,
                "reply": f"Sender identification failed: {exc}",
            }
        return {
            "type": "ask.response",
            "v": 1,
            "id": msg.get("id"),
            "exit_code": 0,
            "reply": "",
            "resolution": resolution_to_dict(resolution),
        }

    def serve_forever(self) -> int:
        """Start the daemon and serve requests."""
        from askd_server import AskDaemonServer
        import askd_rpc

        self.registry.start_all()

        def _on_stop() -> None:
            self._watch_stop.set()
            self._watch_wake.set()
            self.registry.stop_all()
            self._cleanup_state_file()

        server = AskDaemonServer(
            spec=ASKD_SPEC,
            host=self.host,
            port=self.port,
            token=self.token,
            state_file=self.state_file,
            request_handler=self._handle_request,
            request_queue_size=128,
            on_stop=_on_stop,
            work_dir=self.work_dir,
            # Recovery and the reply watcher run only once this process has
            # taken exclusive ownership of the daemon (see
            # AskDaemonServer._take_ownership).
            on_owned=self._on_owned,
        )
        return server.serve_forever()

    def _cleanup_state_file(self) -> None:
        import askd_rpc
        try:
            st = askd_rpc.read_state(self.state_file)
        except Exception:
            st = None
        try:
            if isinstance(st, dict) and int(st.get("pid") or 0) == os.getpid():
                self.state_file.unlink(missing_ok=True)
        except TypeError:
            try:
                if isinstance(st, dict) and int(st.get("pid") or 0) == os.getpid():
                    if self.state_file.exists():
                        self.state_file.unlink()
            except Exception:
                pass
        except Exception:
            pass


def read_state(state_file: Optional[Path] = None) -> Optional[dict]:
    import askd_rpc
    state_file = state_file or state_file_path(ASKD_SPEC.state_file_name)
    return askd_rpc.read_state(state_file)


def ping_daemon(timeout_s: float = 0.5, state_file: Optional[Path] = None) -> bool:
    import askd_rpc
    state_file = state_file or state_file_path(ASKD_SPEC.state_file_name)
    return askd_rpc.ping_daemon("ask", timeout_s, state_file)


def shutdown_daemon(timeout_s: float = 1.0, state_file: Optional[Path] = None) -> bool:
    import askd_rpc
    state_file = state_file or state_file_path(ASKD_SPEC.state_file_name)
    return askd_rpc.shutdown_daemon("ask", timeout_s, state_file)
