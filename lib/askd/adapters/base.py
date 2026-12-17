"""
Base provider adapter interface for the unified ask daemon.
"""
from __future__ import annotations

import os
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional, Protocol

from providers import ProviderDaemonSpec


@dataclass(frozen=True)
class ResolvedRoute:
    """A destination resolved once, host-side, before an ask is ever
    acknowledged.

    `live_id` names the destination live session exactly
    (`live_sessions.LiveSession.live_id`); `launch_id` is the launch-registry
    record scope that session was resolved under (`LiveSession.launch_id`,
    i.e. the record's `ccb_session_id` -- `pane_registry.
    resolve_live_session_by_id` re-reads that exact record to validate
    against, never a provider-wide search). `caller_live_id` is the identity
    of the session that issued the request (empty when the caller could not
    be, or did not need to be, identified).

    `pane_id`, `terminal`, `session_file` and `ccb_project_id` are ENDPOINT
    EVIDENCE captured at resolution time -- what the destination looked like
    when this route was made. They are deliberately NOT a cache: nothing
    ever reads them as a substitute for a fresh registry read. Their only
    use is at a validation checkpoint, AFTER re-reading the launch record
    fresh, to detect that the live_id has been silently repointed at a
    different pane, terminal backend, session file, or project -- turning
    that replacement into a refusal instead of a silent follow.

    `live_id` and `launch_id` default empty, meaning "no route": every
    existing `ProviderRequest` construction site is unaffected, and a
    record with no `live_sessions` inventory never produces one.
    """

    live_id: str = ""
    launch_id: str = ""
    caller_live_id: str = ""
    caller_token: str = ""
    caller_pane_id: str = ""
    caller_terminal: str = ""
    pane_id: str = ""
    terminal: str = ""
    session_file: str = ""
    ccb_project_id: str = ""

    @property
    def present(self) -> bool:
        return bool(self.live_id) and bool(self.launch_id)


def route_session_key(provider: str, route: ResolvedRoute) -> str:
    """The queue/session-routing key for a resolved route.

    Keyed by BOTH `launch_id` and `live_id`: live-id uniqueness is only
    enforced within one launch record's inventory (`live_sessions.
    read_inventory`), never globally, so two different launches could
    legally reuse the same `live_id` string. Keying by `live_id` alone
    would then wrongly serialize (or wrongly conflate) two entirely
    unrelated sessions. Defined once here so the daemon's enqueue-time
    worker selection and an adapter's own send-time bookkeeping can never
    derive two different strings for the same route.
    """
    return f"{provider}:launch:{route.launch_id}:live:{route.live_id}"


class MalformedRouteError(ValueError):
    """Raised when route data is SUPPLIED but does not form a coherent,
    complete route.

    This is deliberately a different outcome from "no route was supplied
    at all" (which parses to the empty `ResolvedRoute`, `.present is
    False`, and takes today's un-routed path): malformed data must never
    be quietly downgraded into "no route" and allowed to fall through to
    provider-default lookup. A caller that catches this must refuse the
    request outright.
    """


# The identity anchor: without both, there is no route to speak of.
_ROUTE_ANCHOR_FIELDS = ("live_id", "launch_id")
# The endpoint evidence Task/Finding 4's replacement detection depends on.
# Once a route is present at all, these are NOT optional: a route carrying
# only the anchor pair would parse "successfully" while defeating every
# comparison `pane_registry.validate_route` runs against it, because there
# would be nothing to compare -- an empty expectation is (deliberately,
# for the CAPTURED-at-resolution-time case) never treated as a
# contradiction. Ingested route data does not get that latitude.
_ROUTE_MANDATORY_EVIDENCE_FIELDS = ("pane_id", "terminal", "session_file", "ccb_project_id")
# Legitimately optional: a route can be resolved with no caller identified
# at all (a single unambiguous destination needs no caller to pick it).
_ROUTE_OPTIONAL_FIELDS = (
    "caller_live_id", "caller_token", "caller_pane_id", "caller_terminal",
)
_ROUTE_MAPPING_FIELDS = _ROUTE_ANCHOR_FIELDS + _ROUTE_MANDATORY_EVIDENCE_FIELDS + _ROUTE_OPTIONAL_FIELDS


def parse_route_mapping(raw: Any) -> ResolvedRoute:
    """Parse a route mapping -- an RPC JSON object, an env-var-derived
    dict, or a freshly resolved route about to be carried -- into a
    `ResolvedRoute`, distinguishing three states:

      - `raw` is `None`, or a dict with none of the route fields set at
        all: ABSENT. No route was supplied. Returns the empty
        `ResolvedRoute` -- the legacy, un-routed case.
      - `raw` is not a dict, or is a dict naming the anchor pair (`live_id`
        and `launch_id`) but missing one of the MANDATORY endpoint
        evidence fields (`pane_id`, `terminal`, `session_file`,
        `ccb_project_id`), or with a field of the wrong type: INCOMPLETE /
        malformed. Raises `MalformedRouteError`. This is a hard failure,
        never downgraded to "no route" -- absent and incomplete are kept
        visibly distinct at every ingestion boundary that calls this.
      - a coherent, complete dict: returns the populated `ResolvedRoute`.
    """
    if raw is None:
        return ResolvedRoute()
    if not isinstance(raw, dict):
        raise MalformedRouteError("route must be an object")

    values: dict[str, str] = {}
    for key in _ROUTE_MAPPING_FIELDS:
        value = raw.get(key)
        if value is None:
            values[key] = ""
            continue
        if not isinstance(value, str):
            raise MalformedRouteError(f"route.{key} must be a string")
        values[key] = value.strip()

    if not any(values.values()):
        return ResolvedRoute()

    missing = [
        field_name
        for field_name in (_ROUTE_ANCHOR_FIELDS + _ROUTE_MANDATORY_EVIDENCE_FIELDS)
        if not values[field_name]
    ]
    if missing:
        raise MalformedRouteError(
            "route is present but missing required field(s): " + ", ".join(missing)
        )

    return ResolvedRoute(**values)


@dataclass(frozen=True)
class PeerDestination:
    """A cross-project peer reply's saved return-pane identity, carried
    from `bin/ccb-bridge-ask` through the daemon RPC exactly the way
    `ResolvedRoute` carries a LOCAL destination -- captured once, from the
    correlated receipt, and used ONLY to REFUSE on a mismatch, never
    substituted for a fresh read and never picked among candidates.

    Separate from ResolvedRoute because a peer sender belongs to a
    different launch and legacy return receipts need not carry a live ID.
    Local caller-exclusion is not a peer return-address rule.
    This type is revalidated by
    `peer_routing.revalidate_peer_destination` instead, using the same
    pane-alive / cwd-match / marker-match criteria
    `bin/ccb-bridge-ask._validated_direct_reply_target` already applies,
    at the SAME two checkpoints `validate_route` uses for local routing:
    daemon-side enqueue (`_UnifiedWorkerPool.submit`) and immediately
    before the actual send (`_SessionWorker._handle_task`).
    """

    pane_id: str = ""
    terminal: str = ""
    work_dir: str = ""
    ccb_project_id: str = ""
    pane_title_marker: str = ""
    #: The launch the endpoint was SELECTED from (`live_sessions` launch id), when the
    #: sender knew it. Optional and additive: absent means "not captured", never
    #: "any launch is fine" for the providers whose delivery demands it (a Pi peer
    #: delivery refuses without a binding that belongs to a live launch).
    launch_id: str = ""
    #: The INCARNATION witness captured when the endpoint was selected: on a backend that
    #: reports a pane process (tmux) that pid; on WezTerm the Pi process that published the
    #: snapshot. A pane respawned in place keeps its id, its binding and often its launch
    #: token, so this is compared again INSIDE the pane-injection lock immediately before the
    #: paste. Required for a Pi destination (captured before queueing); ignored by others.
    pane_pid: str = ""
    #: The launch token the Pi snapshot published when the endpoint was captured (WezTerm):
    #: together with `pane_pid` it proves the pane still holds the same Pi process.
    launch_token: str = ""

    @property
    def present(self) -> bool:
        return bool(self.pane_id) and bool(self.terminal) and bool(self.work_dir)


_PEER_DESTINATION_FIELDS = (
    "pane_id",
    "terminal",
    "work_dir",
    "ccb_project_id",
    "pane_title_marker",
    "launch_id",
    "pane_pid",
    "launch_token",
)
_PEER_DESTINATION_MANDATORY_FIELDS = ("pane_id", "terminal", "work_dir")


def parse_peer_destination_mapping(raw: Any) -> PeerDestination:
    """Parse a `peer_destination` mapping the same way `parse_route_mapping`
    parses a route: absent (`None` or all-empty) returns the empty
    `PeerDestination`; present but missing a mandatory field, or of the
    wrong type, raises `MalformedRouteError` -- never silently downgraded
    to absent.
    """
    if raw is None:
        return PeerDestination()
    if not isinstance(raw, dict):
        raise MalformedRouteError("peer_destination must be an object")

    values: dict[str, str] = {}
    for key in _PEER_DESTINATION_FIELDS:
        value = raw.get(key)
        if value is None:
            values[key] = ""
            continue
        if not isinstance(value, str):
            raise MalformedRouteError(f"peer_destination.{key} must be a string")
        values[key] = value.strip()

    if not any(values.values()):
        return PeerDestination()

    missing = [name for name in _PEER_DESTINATION_MANDATORY_FIELDS if not values[name]]
    if missing:
        raise MalformedRouteError(
            "peer_destination is present but missing required field(s): " + ", ".join(missing)
        )
    return PeerDestination(**values)


@dataclass
class ProviderRequest:
    """Unified request structure for all providers."""
    client_id: str
    work_dir: str
    timeout_s: float
    quiet: bool
    message: str
    caller: str
    output_path: Optional[str] = None
    req_id: Optional[str] = None
    no_wrap: bool = False
    show_tier: bool = False
    delivery_only: bool = False
    suppress_completion_hook: bool = False
    # Email-related fields for email caller
    email_req_id: str = ""
    email_msg_id: str = ""
    email_from: str = ""
    # Caller pane ID for direct routing back to the originating terminal pane
    caller_pane_id: str = ""
    caller_terminal: str = ""
    caller_work_dir: str = ""
    # Original launch/session id captured at ask time (request-bound evidence).
    caller_session_id: str = ""
    # Route snapshot: the exact destination this request was resolved to in
    # client-side preflight, if any. Defaults to the empty `ResolvedRoute`
    # (`route.present` is False), so every existing construction site is
    # unaffected. When present, this is authoritative: nothing downstream
    # may re-run provider lookup to pick a destination, only re-validate
    # this exact one (see `pane_registry.validate_route`).
    route: ResolvedRoute = field(default_factory=ResolvedRoute)
    # A cross-project peer reply's saved return-pane identity, if any --
    # see `PeerDestination`. Defaults empty, so every existing
    # construction site (including every non-peer request) is unaffected.
    peer_destination: PeerDestination = field(default_factory=PeerDestination)
    # Missing on older daemon clients, which retain explicit wall-clock semantics.
    timeout_explicit: bool = True
    idle_timeout_s: Optional[float] = None
    max_wait_s: Optional[float] = None
    # Role delivery policy (Phase 3). `kind` is the LOGICAL intent, independent
    # of how the message is transported: request / notify / reply (empty keeps
    # the pre-policy behaviour). `to_role` is the caller's explicit target-role
    # assertion, always verified when supplied. The sender credential is the
    # caller's own launch credential, verified host-side; it is what makes a
    # sender a member of the destination launch rather than external.
    kind: str = ""
    to_role: str = ""
    sender_member_id: str = ""
    sender_member_token: str = ""
    reply_to: str = ""
    #: True only for a CROSS-PROJECT peer submission (set by bin/ccb-bridge-ask). It is what lets
    #: the daemon judge "this is a peer delivery, so a verified endpoint is mandatory" without
    #: inferring it from `delivery_only`, which a LOCAL one-way notify also sets. Inert for every
    #: provider except Pi, whose peer delivery fails closed (A5).
    peer_delivery: bool = False
    #: mswea-only launch binding: the destination session id this request was
    #: ACCEPTED against. Empty for every other provider, and for a routed mswea
    #: ask (validate_route already covers those), so their requests are
    #: byte-identical to before this field existed.
    mswea_session_id: str = ""
    #: The ABSOLUTE wall-clock instant (epoch seconds) after which a Pi peer delivery may no longer
    #: START a paste (A1). Fixed by `bin/ccb-bridge-ask` at ITS start and carried through the
    #: daemon, so daemon discovery, the preflight and askd's own queue/wait can never stretch the
    #: caller's deadline. `None` for every request that does not carry one -- including every
    #: Claude/Codex request and every older client, whose relative `timeout_s` keeps its meaning.
    paste_deadline_s: float | None = None


@dataclass
class ProviderResult:
    """Unified result structure for all providers."""
    exit_code: int
    reply: str
    req_id: str
    session_key: str
    done_seen: bool
    done_ms: Optional[int] = None
    anchor_seen: bool = False
    anchor_ms: Optional[int] = None
    fallback_scan: bool = False
    log_path: Optional[str] = None
    extra: Optional[dict] = None
    status: str = ""


class QueuedTaskLike(Protocol):
    """Protocol for queued tasks."""
    req_id: str
    done_event: threading.Event
    result: Optional[ProviderResult]


@dataclass
class QueuedTask:
    """A task queued for processing by a provider adapter."""
    request: ProviderRequest
    created_ms: int
    req_id: str
    done_event: threading.Event
    result: Optional[ProviderResult] = None
    cancelled: bool = False  # Cancellation flag for timeout/expiry
    cancel_event: Optional[threading.Event] = None  # Event for cooperative cancellation
    # Claim bookkeeping (queue-time expiry): the worker marks `started` under
    # `claim_lock` when it dequeues, so the daemon's wait expiry can tell a task
    # that was never sent apart from one already handed to the adapter.
    claim_lock: threading.Lock = field(default_factory=threading.Lock)
    started: bool = False
    # F2 (B3): a progress-mode turn is bounded in TWO phases so a long queue
    # wait can never eat the turn's own budget. `queue_deadline` is the
    # monotonic time by which a worker must CLAIM this task (it expires unsent
    # after that), and `worker_cap_s` is how long the turn may then run, counted
    # FROM THE CLAIM. Both are None for every request that does not use progress
    # mode, which keeps those waits exactly as they were.
    queue_deadline: Optional[float] = None
    worker_cap_s: Optional[float] = None
    #: Set (under `claim_lock`) by whichever path finalises an UNSENT expiry --
    #: the worker's queue check or the daemon's wait. Exactly one of them may
    #: record and publish the outcome, so the caller always gets one honest
    #: result instead of a silent empty reply.
    unsent_finalized: bool = False
    #: The provider this task belongs to, so a non-adapter owner (the worker,
    #: which only knows a session key) can finalise an unsent expiry with the
    #: right wording and log line.
    provider_key: str = ""
    #: Monotonic time the worker CLAIMED this task (set under `claim_lock`
    #: together with `started`). The turn's cap is counted from here, so a long
    #: queue wait can never shorten it.
    claimed_at: Optional[float] = None
    # Remote (cross-machine) deliveries only: the host-qualified request id of
    # the destination journal record this task must keep in step. Set by the
    # remote submit path BEFORE the task is enqueued, so the worker can never
    # race the assignment; empty for every local task.
    remote_record_id: str = ""
    #: The daemon that owns the remote journal record (its askd state file).
    remote_owner: str = ""
    #: True ONLY when this task was refused by the enqueue-time destination
    #: check, before any worker could see it. Never inferred from the shape of
    #: `result`: a synchronous worker can leave an unsuccessful result behind
    #: after a partial send, and nothing may call that "proven pre-dispatch".
    refused_before_queue: bool = False
    # Adapter-reported progress of the in-flight task (phase, timestamps),
    # read by the daemon's queue status so a stuck queue is visible.
    progress: dict = field(default_factory=dict)
    has_actionable_waiting: Optional[Callable[[], bool]] = None


class BaseProviderAdapter(ABC):
    """
    Abstract base class for provider adapters.

    Each provider (codex, gemini, opencode, claude) implements
    this interface to integrate with the unified daemon.
    """

    @property
    @abstractmethod
    def key(self) -> str:
        """Provider key (codex, gemini, opencode, or claude)."""
        ...

    @property
    @abstractmethod
    def spec(self) -> ProviderDaemonSpec:
        """Provider daemon specification."""
        ...

    @property
    @abstractmethod
    def session_filename(self) -> str:
        """Session file name (e.g., '.codex-session')."""
        ...

    @abstractmethod
    def load_session(self, work_dir: Path) -> Optional[Any]:
        """Load session for the given work directory."""
        ...

    @abstractmethod
    def compute_session_key(self, session: Any) -> str:
        """Compute a unique session key for routing."""
        ...

    @abstractmethod
    def handle_task(self, task: QueuedTask) -> ProviderResult:
        """
        Handle a queued task and return the result.

        This is the main entry point for processing requests.
        """
        ...

    def handle_exception(self, exc: Exception, task: QueuedTask) -> ProviderResult:
        """Handle an exception during task processing."""
        return ProviderResult(
            exit_code=1,
            reply=str(exc),
            req_id=task.req_id,
            session_key=f"{self.key}:unknown",
            done_seen=False,
            status="failed",
        )

    def on_start(self) -> None:
        """Called when the daemon starts. Override for initialization."""
        pass

    def on_stop(self) -> None:
        """Called when the daemon stops. Override for cleanup."""
        pass


def routed_refusal_reason(outcome) -> str:
    """`error`, plus `detail` when the route verdict carries one -- why a destination is gone.

    `pane_registry.validate_route` returns `live_sessions.Resolution`, which defines `detail` (the
    specific mismatch: a replaced pane, a changed marker, a dead launcher). Naming it makes a refusal
    diagnosable instead of only classifying it; a verdict without a detail keeps the old text.
    """
    error = str(getattr(outcome, "error", "") or "")
    detail = str(getattr(outcome, "detail", "") or "")
    return f"{error}: {detail}" if detail else error


def saved_destination_refusal(
    *,
    route,
    provider: str,
    work_dir: str,
    pane_id: str,
    backend,
    terminal: str = "",
    pane_title_marker: str = "",
    validate_route_fn=None,
) -> str:
    """Re-confirm, AFTER the pane-injection lock is held, the EXACT destination.

    Everything a routed task depends on -- the live session binding, launch,
    session file, project, pane, terminal -- was resolved BEFORE the wait for
    the lock. Another sender, a relaunch or an operator can replace it while
    this task waits, so this read-only check runs last, immediately before the
    role policy and the injection. Returns "" when the destination is still the
    saved one, else a refusal (the caller must then send nothing).

    Read-only on purpose: `ensure_pane()` may CREATE a pane, which must never
    happen while holding the injection lock.
    """
    if route is not None and getattr(route, "present", False):
        from project_id import compute_ccb_project_id

        if validate_route_fn is None:
            from pane_registry import validate_route as validate_route_fn

        try:
            request_project_id = compute_ccb_project_id(Path(work_dir))
        except Exception:
            request_project_id = ""
        outcome = validate_route_fn(
            live_id=route.live_id,
            launch_id=route.launch_id,
            provider=provider,
            pane_id=route.pane_id,
            terminal=route.terminal,
            session_file=route.session_file,
            ccb_project_id=route.ccb_project_id,
            request_project_id=request_project_id,
            caller_pane_id=getattr(route, "caller_pane_id", ""),
            caller_terminal=getattr(route, "caller_terminal", ""),
            caller_live_id=getattr(route, "caller_live_id", ""),
            caller_token=getattr(route, "caller_token", ""),
        )
        if not outcome.ok:
            return (
                "Routed destination is no longer available "
                f"({routed_refusal_reason(outcome)})."
            )
        if route.pane_id and pane_id and route.pane_id != pane_id:
            return "Routed destination pane changed while this task waited."
        if route.terminal and terminal and route.terminal != terminal:
            return "Routed destination terminal changed while this task waited."

    if backend is None:
        return "Terminal backend is unavailable."
    # Liveness/cwd/marker checks apply only when the backend can report them;
    # a backend with no such capability is not evidence of a replacement (the
    # routed binding check above is the unconditional one).
    is_alive = getattr(backend, "is_alive", None)
    if callable(is_alive):
        try:
            alive = bool(is_alive(pane_id))
        except Exception:
            return "Destination pane identity could not be confirmed."
        if not alive:
            return "Destination pane is no longer alive."

    cwd_check = getattr(backend, "pane_matches_cwd_strict", None)
    if callable(cwd_check):
        try:
            matches = bool(cwd_check(pane_id, work_dir))
        except Exception:
            return "Destination pane identity could not be confirmed."
        if not matches:
            return "Destination pane no longer matches its recorded project."

    if terminal != "wezterm" and pane_title_marker:
        resolver = getattr(backend, "find_pane_by_title_marker", None)
        if callable(resolver):
            try:
                resolved = str(resolver(pane_title_marker, work_dir) or "").strip()
            except Exception:
                return "Destination pane identity could not be confirmed."
            if resolved != pane_id:
                return "Destination pane no longer matches its recorded marker."
    return ""


def _pane_gone_probes_threshold() -> int:
    """How many consecutive "gone" liveness probes a wait loop must see
    before declaring a pane dead.

    Env-tunable via `CCB_PANE_GONE_PROBES` (default 3), shared by every
    provider adapter's wait loop so they all agree on one number. Parsed
    defensively: anything that doesn't parse as a positive int falls back
    to the default rather than letting a bad env value disable the
    death-streak requirement entirely.
    """
    raw = (os.environ.get("CCB_PANE_GONE_PROBES") or "").strip()
    if not raw:
        return 3
    try:
        value = int(raw)
    except ValueError:
        return 3
    return max(1, value)


class PaneDeathTracker:
    """Consecutive-"gone"-probe counter shared by every provider adapter's
    wait loop.

    This exists because a single "gone" (or exception) from a liveness
    probe is exactly the failure it replaces: `wezterm cli list` and the
    tmux control socket can both time out or error under load, and one
    bad probe used to be enough to fail a task that was actually still
    running (see `terminal.TerminalBackend.pane_liveness`). A pane is only
    declared dead after `threshold` consecutive "gone" probes in a row.
    "alive" resets the streak to zero; "unknown" -- a listing failure, a
    timeout, or an exception from the probe itself -- is left untouched,
    because it is evidence of nothing, not of death.
    """

    def __init__(self, threshold: Optional[int] = None):
        self._threshold = threshold if threshold is not None else _pane_gone_probes_threshold()
        self._streak = 0

    def observe(self, liveness: str) -> bool:
        """Record one probe result ("alive"/"gone"/"unknown"). Returns
        True once the streak has reached the threshold -- the caller
        should now treat the pane as dead."""
        if liveness == "gone":
            self._streak += 1
        elif liveness == "alive":
            self._streak = 0
        return self._streak >= self._threshold


def probe_pane_liveness(backend: Any, pane_id: str) -> str:
    """Call `backend.pane_liveness(pane_id)`, folding any exception (or an
    unrecognized return value) into "unknown". A probe that could not run
    proves nothing about the pane, so it must never be counted as "gone"."""
    try:
        liveness = backend.pane_liveness(pane_id)
    except Exception:
        return "unknown"
    return liveness if liveness in ("alive", "gone", "unknown") else "unknown"
