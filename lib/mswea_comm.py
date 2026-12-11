"""Configuration, process plumbing and message helpers for the `mswea` provider.

`mswea` drives the MIT-licensed `mini-swe-agent` package as a headless one-shot
process per ask. This module is stdlib only and runs under CCB's own Python
(Python 3.10+). The process that actually imports `minisweagent` is
`lib/mswea_runner.py`; it may need a different interpreter (the one that has the
package installed).

Trust model (binding plan amendment 8.1): configuration is read ONLY from the
user-level file. A project checked out from a repository must never be able to
choose what runs on the host, which container image is used, or where an API
key is sent.

    $CCB_MSWEA_CONFIG, when set
    $XDG_CONFIG_HOME/ccb/mswea.json (or ~/.config/ccb/mswea.json)

The project-level `<project>/.ccb/mswea.json` is deliberately NOT read.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from collections import deque
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from mswea_workspace import WorkspaceError as _WorkspaceError
from mswea_workspace import guard_snapshot_mount

SUBMIT_COMMAND = "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"
SUBMIT_SYNTHETIC_REPLY = "<returncode>0</returncode>\n<output>\nTask submitted.\n</output>"
INTERRUPTED_SYNTHETIC_REPLY = (
    "<returncode>-1</returncode>\n<output>\n"
    "interrupted: the command was not executed\n</output>"
)

ANSWER_INSTRUCTION = (
    "Final answer rule: the user sees ONLY the text of the assistant message that "
    "issues the submit command (`echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT`). "
    "Write the complete final answer for the user in that same response's text. "
    "Do not rely on earlier messages or command output to carry it, and never submit "
    "with empty text."
)

FOLLOWUP = (
    "New message from the user: {task}\n\n"
    "Earlier you submitted, but the user now sent a follow-up, so you may keep working "
    "from the current state. The 'cannot continue after submitting' rule applies only to "
    "this new message. When finished, submit again by issuing "
    "`echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT` on its own.\n\n"
    + ANSWER_INSTRUCTION
)
FOLLOWUP_INTERRUPTED_ORPHAN = (
    "New message from the user: {task}\n\n"
    "The previous turn was interrupted before it finished. Its last command was not "
    "executed. Continue from the current state. When finished, submit again by issuing "
    "`echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT` on its own.\n\n"
    + ANSWER_INSTRUCTION
)
FOLLOWUP_INTERRUPTED_CHECKPOINT = (
    "New message from the user: {task}\n\n"
    "The previous turn ended before it finished. The command results shown above are "
    "real and already happened; verify the current state before repeating anything. "
    "When finished, submit again by issuing "
    "`echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT` on its own.\n\n"
    + ANSWER_INSTRUCTION
)

#: Terminal statuses mini reports that are not a captured answer. Everything
#: else ending in `Error` is an uncaught exception class (AuthenticationError,
#: BadRequestError, ...), which is a hard failure, never an incomplete turn.
INCOMPLETE_EXIT_STATUSES = frozenset(
    {
        "LimitsExceeded",
        "TimeExceeded",
        "RepeatedFormatError",
        "StepLimitExceeded",
        "CostLimitExceeded",
        "ContextWindowExceeded",
        "TimeoutError",
        "WallTimeExceeded",
    }
)

MINI_SUPPORTED_MAJOR_MINOR = "2.4."
MISSING_SESSION_HEADER_MARKER = "missing x-opencode-session"

DEFAULT_CONFIG = {
    "python": "",
    "command_prefix": [],
    "mini_config": [],
    "environment": "docker",
    "allow_unsandboxed": False,
    "docker": {
        "image": "debian:bookworm-slim",
        "network": "",
        "memory": "",
        "cpus": "",
        "host": "",
        "user": "auto",
        "hardening": True,
        "pids_limit": 512,
    },
    "workspace": {"mode": "snapshot", "exclude": [], "max_mb": 1024},
    "write_fence": None,
    "step_limit": 50,
    "wall_time_s": 1800,
    "model_retries": 3,
}

_TOP_LEVEL_KEYS = frozenset(DEFAULT_CONFIG)
_BUILTIN_CONFIG_NAMES = frozenset({"mini.yaml", "default.yaml", "mini_textbased.yaml"})
_DOCKER_KEYS = frozenset(
    {"image", "network", "memory", "cpus", "host", "user", "hardening", "pids_limit"}
)
_WORKSPACE_KEYS = frozenset({"mode", "exclude", "max_mb"})
_WRITE_FENCE_KEYS = frozenset(
    {"allow", "deny", "deny_names", "deny_segments", "protect_processes"}
)
_DEFAULT_DENY_NAMES = (".env", ".env.*")
_DEFAULT_DENY_SEGMENTS = (".git",)
_DOCKER_USERS = frozenset({"auto", "host", "root"})
_WORKSPACE_MODES = frozenset({"snapshot", "live"})
_FORBIDDEN_MINI_KEYS = frozenset(
    {"model.model_class", "agent.agent_class", "agent.output_path"}
)
_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_ANSI_OTHER_RE = re.compile(r"\x1b[@-Z\\-_]")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MEMORY_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?[bkmgBKMG]?$")
_CPUS_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?$")
_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]*$")


class MsweaConfigError(ValueError):
    """Configuration is missing, unreadable, or outside the v1 schema."""


class MsweaStateError(ValueError):
    """A recorded session/state binding is missing or outside the managed dir."""


# ---------------------------------------------------------------------------
# Log sanitising
# ---------------------------------------------------------------------------


def sanitize_log_text(text: Any) -> str:
    """Strip terminal control sequences from text bound for the viewer log.

    Model output and gateway error text are untrusted: ANSI/OSC sequences in a
    followed log could reprogram the operator's terminal.
    """
    raw = str(text or "")
    raw = _ANSI_OSC_RE.sub("", raw)
    raw = _ANSI_CSI_RE.sub("", raw)
    raw = _ANSI_OTHER_RE.sub("", raw)
    raw = _CONTROL_RE.sub("", raw)
    return raw


def append_view_log(path: str | Path, text: str) -> None:
    """Append one sanitised line to a session view log (best effort)."""
    clean = sanitize_log_text(text)
    if not clean:
        return
    target = Path(path)
    with contextlib.suppress(OSError):
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as handle:
            handle.write(clean if clean.endswith("\n") else clean + "\n")


# ---------------------------------------------------------------------------
# Conversation history (shared by the adapter and `autonew mswea`)
# ---------------------------------------------------------------------------

GENERATION_SIDECAR_NAME = "state.generation"
RUN_INTENT_NAME = "run-intent.json"
RUNNER_LOCK_NAME = "runner.lock"
CONVERSATION_RESET_SENTENCE = (
    "mswea refused to start: the previous conversation could not be moved "
    "aside; nothing was run."
)
RUN_INTENT_READ_ERROR = (
    "mswea refused to start: the previous run intent is unreadable; inspect the "
    "session directory"
)


class ConversationResetError(ValueError):
    """The saved conversation could not be moved aside; refuse before spawn."""


def utc_stamp() -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


def move_conversation_aside(session_dir: Path) -> bool:
    """Clear the saved conversation, keeping it as `state.json.superseded-*`.

    The generation sidecar is removed BEFORE `state.json` moves, so a crash
    cannot leave a sidecar claiming a conversation that was not reset. With no
    saved state an orphan sidecar is removed and nothing else happens. Any
    failure raises `ConversationResetError`.
    """
    state = session_dir / "state.json"
    sidecar = session_dir / GENERATION_SIDECAR_NAME
    if not state.exists():
        if sidecar.exists():
            try:
                sidecar.unlink()
            except OSError:
                raise ConversationResetError(CONVERSATION_RESET_SENTENCE) from None
        return False
    try:
        sidecar.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        raise ConversationResetError(CONVERSATION_RESET_SENTENCE) from None
    stamp = utc_stamp()
    target = session_dir / f"state.json.superseded-{stamp}"
    counter = 1
    while target.exists():
        target = session_dir / f"state.json.superseded-{stamp}-{counter}"
        counter += 1
    try:
        os.replace(state, target)
    except OSError:
        raise ConversationResetError(CONVERSATION_RESET_SENTENCE) from None
    with contextlib.suppress(OSError):
        os.chmod(target, 0o600)
    return True


def runner_lock_status(session_dir: Path) -> str:
    """Probe `<session_dir>/runner.lock`: "free", "held" or "unknown" (G2/H2).

    A platform without `fcntl` has no runner lock at all, so it is "free".
    Any open/flock failure other than "would block" is "unknown": the caller
    must NOT read it as proof that no runner is alive.
    """
    try:
        import fcntl
    except ImportError:  # pragma: no cover - Windows
        return "free"
    path = session_dir / RUNNER_LOCK_NAME
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return "unknown"
    try:
        with contextlib.suppress(OSError):
            os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "held"
        except OSError:
            return "unknown"
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        return "free"
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def runner_lock_held(session_dir: Path) -> bool:
    """True when a runner lock is held OR cannot be ruled out (H2)."""
    return runner_lock_status(session_dir) != "free"


def _proc_start_ticks(pid: int) -> int | None:
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        rest = text[text.rindex(")") + 2:].split()
        return int(rest[19])  # field 22 (starttime) overall
    except (OSError, ValueError, IndexError):
        return None


def read_run_intent(session_dir: Path) -> dict[str, Any]:
    """The recorded intent; raises ValueError when it cannot be trusted."""
    try:
        raw = (session_dir / RUN_INTENT_NAME).read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        raise ValueError(RUN_INTENT_READ_ERROR) from None
    if not isinstance(data, dict):
        raise ValueError(RUN_INTENT_READ_ERROR)
    for key in ("req_id", "session_id", "engine_id", "executable"):
        if not isinstance(data.get(key), str):
            raise ValueError(RUN_INTENT_READ_ERROR)
    for key in ("DOCKER_HOST", "DOCKER_CONTEXT"):
        if not isinstance(data.get(key), str):
            raise ValueError(RUN_INTENT_READ_ERROR)
    for key in ("runner_pid", "runner_start_ticks"):
        if key in data and type(data.get(key)) is not int:
            raise ValueError(RUN_INTENT_READ_ERROR)
    return data


def runner_still_alive(record: dict[str, Any]) -> bool:
    """Practical liveness: same pid AND same /proc start ticks (N6)."""
    pid = record.get("runner_pid")
    ticks = record.get("runner_start_ticks")
    if type(pid) is not int or pid <= 0 or type(ticks) is not int:
        return False
    return _proc_start_ticks(pid) == ticks


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def config_path(env: dict[str, str] | None = None) -> Path:
    """The ONLY config file v1 reads: user-level, never inside the project."""
    source = os.environ if env is None else env
    override = str(source.get("CCB_MSWEA_CONFIG") or "").strip()
    if override:
        return Path(override).expanduser()
    root = str(source.get("XDG_CONFIG_HOME") or "").strip()
    base = Path(root).expanduser() if root else Path.home() / ".config"
    return base / "ccb" / "mswea.json"


def _as_int(value: Any, default: int, *, minimum: int, name: str) -> int:
    if value is None or value == "":
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise MsweaConfigError(f"{name} must be an integer") from None
    if parsed < minimum:
        raise MsweaConfigError(f"{name} must be >= {minimum}")
    return parsed


def _as_strict_int(
    value: Any,
    default: int,
    *,
    minimum: int,
    maximum: int,
    name: str,
) -> int:
    """A true Python int only: no bools, strings, floats, inf/nan or overflow (N2)."""
    if value is None:
        return default
    if type(value) is not int:
        raise MsweaConfigError(f"{name} must be an integer")
    parsed = value
    if parsed < minimum or parsed > maximum:
        raise MsweaConfigError(
            f"{name} must be between {minimum} and {maximum}"
        )
    return parsed


def _as_positive_float(value: Any, default: float, *, name: str) -> float:
    if value is None or value == "":
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        raise MsweaConfigError(f"{name} must be a number") from None
    if parsed <= 0:
        raise MsweaConfigError(f"{name} must be > 0")
    return parsed


def _as_bool(value: Any, default: bool, *, name: str) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        raw = value.strip().lower()
        if raw in {"1", "true", "yes", "on"}:
            return True
        if raw in {"0", "false", "no", "off"}:
            return False
    raise MsweaConfigError(f"{name} must be a boolean")


def _spec_key(entry: str) -> str:
    text = entry.strip()
    if "=" not in text:
        return ""
    key = text.split("=", 1)[0].strip()
    # A Windows-style path ("C:\...") is a file spec, not a key.
    if not key or " " in key or "/" in key or "\\" in key:
        return ""
    return key.lower()


def _validate_mini_config(value: Any) -> list[str]:
    if value is None or value == "":
        raise MsweaConfigError(
            "mini_config is required and must set a model, for example "
            "'model.model_name=openai/<model>'"
        )
    if not isinstance(value, list):
        raise MsweaConfigError("mini_config must be a list of mini config specs")
    specs: list[str] = []
    has_model = False
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise MsweaConfigError("mini_config entries must be non-empty strings")
        entry = item.strip()
        key = _spec_key(entry)
        if not key and not Path(entry).is_absolute() and entry not in _BUILTIN_CONFIG_NAMES:
            raise MsweaConfigError(
                "mini_config file specs must be an absolute path or one of the built-in "
                "names " + ", ".join(sorted(_BUILTIN_CONFIG_NAMES)) + f": {entry!r}"
            )
        if key:
            if key.startswith("environment."):
                raise MsweaConfigError(
                    f"mini_config may not set {key}; the adapter owns the execution environment"
                )
            if key in _FORBIDDEN_MINI_KEYS or key.endswith("_class"):
                raise MsweaConfigError(f"mini_config may not set {key}")
            if key == "model.model_name":
                has_model = True
        specs.append(entry)
    if not has_model:
        raise MsweaConfigError(
            "mini_config must include a model (model.model_name=...)"
        )
    return specs


def _validate_docker(value: Any) -> dict[str, Any]:
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise MsweaConfigError("docker must be an object")
    unknown = set(value) - _DOCKER_KEYS
    if unknown:
        raise MsweaConfigError(
            "unknown docker key(s): " + ", ".join(sorted(unknown))
        )
    image = str(value.get("image") or DEFAULT_CONFIG["docker"]["image"]).strip()
    if not image or not _IMAGE_RE.match(image):
        raise MsweaConfigError("docker.image is not a valid image reference")
    network = str(value.get("network") or "").strip().lower()
    if network not in {"", "none", "bridge"}:
        raise MsweaConfigError("docker.network must be 'none' or 'bridge'")
    memory = str(value.get("memory") or "").strip()
    if memory and not _MEMORY_RE.match(memory):
        raise MsweaConfigError("docker.memory must look like '512m' or '2g'")
    cpus = str(value.get("cpus") or "").strip()
    if cpus and not _CPUS_RE.match(cpus):
        raise MsweaConfigError("docker.cpus must be a number")
    host = _validate_docker_host(value.get("host"))
    user = str(value.get("user") or DEFAULT_CONFIG["docker"]["user"]).strip().lower()
    if user not in _DOCKER_USERS:
        raise MsweaConfigError('docker.user must be "auto", "host" or "root"')
    hardening = _as_bool(
        value.get("hardening"),
        bool(DEFAULT_CONFIG["docker"]["hardening"]),
        name="docker.hardening",
    )
    pids_limit = _as_strict_int(
        value.get("pids_limit"),
        int(DEFAULT_CONFIG["docker"]["pids_limit"]),
        minimum=1,
        maximum=65535,
        name="docker.pids_limit",
    )
    return {
        "image": image,
        "network": network,
        "memory": memory,
        "cpus": cpus,
        "host": host,
        "user": user,
        "hardening": hardening,
        "pids_limit": pids_limit,
    }


def _validate_docker_host(value: Any) -> str:
    """`""` or a plain `unix:///absolute/path` socket; nothing else."""
    raw = str(value or "")
    if any(char.isspace() for char in raw):
        raise MsweaConfigError("docker.host may not contain whitespace")
    host = raw.strip()
    if not host:
        return ""
    if not host.startswith("unix:///"):
        raise MsweaConfigError(
            "docker.host must be empty or a unix:///absolute/path socket "
            "(tcp, ssh and relative paths are not supported)"
        )
    path = host[len("unix://"):]
    if not path or path == "/" or not path.startswith("/"):
        raise MsweaConfigError(
            "docker.host must name a socket file, for example "
            "unix:///run/user/1000/docker.sock"
        )
    if any(part == ".." for part in path.split("/")) or "\x00" in path or "\n" in path:
        raise MsweaConfigError("docker.host may not contain '..' or control characters")
    return host


def _validate_workspace(value: Any) -> dict[str, Any]:
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise MsweaConfigError("workspace must be an object")
    unknown = set(value) - _WORKSPACE_KEYS
    if unknown:
        raise MsweaConfigError(
            "unknown workspace key(s): " + ", ".join(sorted(unknown))
        )
    mode = str(value.get("mode") or DEFAULT_CONFIG["workspace"]["mode"]).strip().lower()
    if mode not in _WORKSPACE_MODES:
        raise MsweaConfigError('workspace.mode must be "snapshot" or "live"')
    exclude = value.get("exclude")
    if exclude is None:
        exclude = []
    if not isinstance(exclude, list) or any(
        not isinstance(item, str) or not item.strip() or "\x00" in item
        for item in exclude
    ):
        raise MsweaConfigError(
            "workspace.exclude must be a list of non-empty fnmatch patterns"
        )
    max_mb = _as_strict_int(
        value.get("max_mb"),
        int(DEFAULT_CONFIG["workspace"]["max_mb"]),
        minimum=1,
        maximum=1_048_576,
        name="workspace.max_mb",
    )
    return {
        "mode": mode,
        "exclude": [item.strip() for item in exclude],
        "max_mb": max_mb,
    }


def _validate_write_fence(value: Any, environment: str) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise MsweaConfigError("write_fence must be an object")
    unknown = set(value) - _WRITE_FENCE_KEYS
    if unknown:
        raise MsweaConfigError(
            "unknown write_fence key(s): " + ", ".join(sorted(unknown))
        )
    if environment == "docker":
        raise MsweaConfigError(
            "write_fence cannot be used with environment 'docker': host paths have "
            "no meaning inside the container"
        )
    if not sys.platform.startswith("linux"):
        raise MsweaConfigError(
            "write_fence needs Linux: the kill rule reads /proc to prove process ownership"
        )

    def _patterns(name: str) -> list[str]:
        raw = value.get(name)
        if raw is None:
            return []
        if not isinstance(raw, list) or any(
            not isinstance(item, str)
            or not item.strip()
            or "\x00" in item
            or "\n" in item
            for item in raw
        ):
            raise MsweaConfigError(
                f"write_fence.{name} must be a list of non-empty path patterns"
            )
        return [item.strip() for item in raw]

    allow = _patterns("allow")
    if not allow:
        raise MsweaConfigError("write_fence.allow must name at least one write root")
    deny = _patterns("deny")
    for name, patterns in (("allow", allow), ("deny", deny)):
        for pattern in patterns:
            if not (
                pattern.startswith("/")
                or pattern.startswith("~")
                or pattern.startswith("$HOME/")
                or pattern.startswith("${HOME}/")
            ):
                raise MsweaConfigError(
                    f"write_fence.{name} entries must be absolute or start with ~: {pattern!r}"
                )
    deny_names = _patterns("deny_names")
    deny_segments = _patterns("deny_segments")
    for name, patterns in (("deny_names", deny_names), ("deny_segments", deny_segments)):
        for pattern in patterns:
            if "/" in pattern or "\x00" in pattern:
                raise MsweaConfigError(
                    f"write_fence.{name} entries are single names/globs, not paths: {pattern!r}"
                )
    return {
        "allow": allow,
        "deny": deny,
        "deny_names": list(deny_names or _DEFAULT_DENY_NAMES),
        "deny_segments": list(deny_segments or _DEFAULT_DENY_SEGMENTS),
        "protect_processes": _as_bool(
            value.get("protect_processes"),
            True,
            name="write_fence.protect_processes",
        ),
    }


def validate_config(raw: Any, *, source: str = "") -> dict[str, Any]:
    """Validate one parsed config object and fill defaults.

    Unknown keys are refused rather than silently ignored: a typo in
    `allow_unsandboxed` must not read as "the safe default".
    """
    if not isinstance(raw, dict):
        raise MsweaConfigError("mswea config must be a JSON object")
    unknown = set(raw) - _TOP_LEVEL_KEYS
    if unknown:
        where = f" in {source}" if source else ""
        raise MsweaConfigError("unknown mswea config key(s)" + where + ": " + ", ".join(sorted(unknown)))

    environment = str(raw.get("environment") or "docker").strip().lower()
    if environment not in {"docker", "local"}:
        raise MsweaConfigError("environment must be 'docker' or 'local'")

    python = raw.get("python") or ""
    if not isinstance(python, str):
        raise MsweaConfigError("python must be a string path")

    prefix = raw.get("command_prefix") or []
    if not isinstance(prefix, list) or any(
        not isinstance(item, str) or not item for item in prefix
    ):
        raise MsweaConfigError(
            "command_prefix must be an argv list of non-empty strings (no shell string)"
        )

    allow_unsandboxed = _as_bool(
        raw.get("allow_unsandboxed"), False, name="allow_unsandboxed"
    )
    if environment == "local" and not allow_unsandboxed:
        raise MsweaConfigError(
            "environment 'local' requires allow_unsandboxed=true"
        )

    raw_workspace = raw.get("workspace")
    explicit_mode = (
        isinstance(raw_workspace, dict)
        and str(raw_workspace.get("mode") or "").strip() != ""
    )
    workspace = _validate_workspace(raw_workspace)
    if environment == "local" and workspace["mode"] == "snapshot":
        if explicit_mode:
            raise MsweaConfigError(
                "workspace.mode 'snapshot' cannot be used with environment 'local'"
            )
        # No sandbox exists locally, so snapshot mode has nothing to protect.
        workspace["mode"] = "live"

    config = {
        "python": python.strip(),
        "command_prefix": list(prefix),
        "mini_config": _validate_mini_config(raw.get("mini_config")),
        "environment": environment,
        "allow_unsandboxed": allow_unsandboxed,
        "docker": _validate_docker(raw.get("docker")),
        "workspace": workspace,
        "write_fence": _validate_write_fence(raw.get("write_fence"), environment),
        "step_limit": _as_int(
            raw.get("step_limit"), DEFAULT_CONFIG["step_limit"], minimum=1, name="step_limit"
        ),
        "wall_time_s": _as_positive_float(
            raw.get("wall_time_s"), DEFAULT_CONFIG["wall_time_s"], name="wall_time_s"
        ),
        "model_retries": _as_int(
            raw.get("model_retries"),
            DEFAULT_CONFIG["model_retries"],
            minimum=0,
            name="model_retries",
        ),
        "config_path": source,
    }
    return config


def load_config(
    env: dict[str, str] | None = None, *, path: str | Path | None = None
) -> dict[str, Any]:
    """Load and validate the user-level config. Never reads the project."""
    target = Path(path).expanduser() if path is not None else config_path(env)
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise MsweaConfigError(
            f"mswea config not found at {target}. Create it from config/mswea.example.json "
            "(user-level only; a project .ccb/mswea.json is not read)."
        ) from None
    except OSError as exc:
        raise MsweaConfigError(f"mswea config unreadable at {target}: {exc}") from None
    try:
        raw = json.loads(text)
    except ValueError as exc:
        raise MsweaConfigError(f"mswea config is not valid JSON ({target}): {exc}") from None
    return validate_config(raw, source=str(target))


def substitute_placeholders(value: str, *, session_id: str, work_dir: str | Path) -> str:
    return (
        str(value)
        .replace("{session_id}", str(session_id))
        .replace("{work_dir}", str(work_dir))
    )


# ---------------------------------------------------------------------------
# Interpreter discovery
# ---------------------------------------------------------------------------


def _shebang_interpreter(command: str) -> str:
    """The interpreter named by a console script's shebang, resolved on PATH."""
    try:
        path = shutil.which(command)
        if not path:
            return ""
        with open(path, encoding="utf-8", errors="replace") as handle:
            first = handle.readline().strip()
    except OSError:
        return ""
    if not first.startswith("#!"):
        return ""
    parts = first[2:].strip().split()
    if not parts:
        return ""
    if Path(parts[0]).name == "env":
        if len(parts) < 2:
            return ""
        return shutil.which(parts[1]) or ""
    return parts[0]


def find_interpreter(
    config: dict[str, Any], env: dict[str, str] | None = None
) -> str:
    """Resolve the interpreter that has `minisweagent` installed.

    Order: config `python` -> env `CCB_MSWEA_PYTHON` -> the interpreter in the
    shebang of `mini`/`mini-extra` on PATH. Empty when none was found.
    """
    source = os.environ if env is None else env
    for candidate in (
        str(config.get("python") or "").strip(),
        str(source.get("CCB_MSWEA_PYTHON") or "").strip(),
    ):
        if candidate:
            return candidate
    for command in ("mini", "mini-extra"):
        found = _shebang_interpreter(command)
        if found:
            return found
    return ""


def interpreter_error() -> str:
    return (
        "mini-SWE-agent is not installed for any interpreter CCB can find. "
        "Install it with `pip install mini-swe-agent` (or `pipx install mini-swe-agent`), "
        "or set `python` in ~/.config/ccb/mswea.json to the interpreter that has it."
    )


# ---------------------------------------------------------------------------
# Runner argv, environment and payload
# ---------------------------------------------------------------------------


def runner_script_path() -> Path:
    return Path(__file__).resolve().with_name("mswea_runner.py")


def build_runner_argv(config: dict[str, Any], interpreter: str) -> list[str]:
    """argv for the runner process. No task, no settings, no secrets: stdin only."""
    argv = [str(part) for part in config.get("command_prefix") or []]
    argv.extend([interpreter, str(runner_script_path())])
    return argv


SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def ccb_home_dir() -> Path:
    """The same home root `pane_registry._registry_dir()` uses (`~/.ccb`)."""
    return Path.home() / ".ccb"


def session_runtime_dir(session_id: Any) -> Path:
    """`<home>/.ccb/mswea/<session_id>` -- the ONLY runtime location (G2).

    Derived from a validated session id, never from a path stored in a project
    session file, so a checkout cannot point state, the view log or mini's
    global config at a directory it controls.
    """
    sid = str(session_id or "").strip()
    if not SESSION_ID_RE.fullmatch(sid):
        raise MsweaStateError("mswea session id is missing or contains unsafe characters")
    return ccb_home_dir() / "mswea" / sid


def session_state_path(session_id: Any) -> Path:
    return session_runtime_dir(session_id) / "state.json"


def session_view_log(session_id: Any) -> Path:
    return session_runtime_dir(session_id) / "view.log"


def session_mini_config_dir(session_id: Any) -> Path:
    return session_runtime_dir(session_id) / "mini"


def session_last_error_path(session_id: Any) -> Path:
    return session_runtime_dir(session_id) / "last-error.log"


def viewer_pid_path(session_dir: str | Path) -> Path:
    return Path(session_dir) / "viewer.pid"


def viewer_alive(session_dir: str | Path) -> bool:
    """Is the viewer process named by `viewer.pid` still alive? (H6)

    A WezTerm keep-open pane outlives the viewer process, so a live pane and
    title are not enough. A missing/dead pid, or a pid whose `/proc` cmdline is
    not `ccb-mswea-viewer`, means the viewer is gone.
    """
    pid_file = viewer_pid_path(session_dir)
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError:
        return False
    cmdline = Path(f"/proc/{pid}/cmdline")
    if cmdline.exists():
        try:
            content = cmdline.read_bytes()
        except OSError:
            return False
        if b"ccb-mswea-viewer" not in content:
            return False
    return True


def guard_container_work_dir(
    work_dir: str | Path, *, session_dir: str | Path | None = None
) -> Path:
    """Refuse a Docker mount that overlaps trusted owner paths (H1).

    CCB accepts its invocation directory as the project root, so a launch from
    the home directory would mount `~` (and `~/.config/ccb/mswea.json`,
    `~/.ccb`) read-write into the container. Only a plain project directory is
    acceptable.
    """
    root = Path(work_dir).expanduser().resolve()
    if root == Path(root.anchor):
        raise MsweaConfigError(
            "mswea refuses to mount the filesystem root into Docker; start CCB from a project directory"
        )
    # The config FILE itself (not its directory): a project that merely lives
    # under the directory that holds a custom config file exposes nothing.
    guarded = [
        Path.home().resolve(),
        ccb_home_dir().resolve(),
        config_path().expanduser().resolve(),
    ]
    if session_dir is not None:
        guarded.append(Path(session_dir).expanduser().resolve())
    for path in guarded:
        if path == root or path.is_relative_to(root):
            raise MsweaConfigError(
                "mswea refuses to mount a path that is an ancestor of the owner's home, "
                "CCB state or config (or equal to it); start CCB from a project directory"
            )
    xdg = (os.environ.get("XDG_CONFIG_HOME") or "").strip()
    default_config_dir = (Path(xdg) if xdg else Path.home() / ".config") / "ccb"
    for path in (ccb_home_dir().resolve(), default_config_dir.expanduser().resolve()):
        if root.is_relative_to(path):
            raise MsweaConfigError(
                "mswea refuses to mount a path inside the owner's CCB state or config "
                "directory; start CCB from a project directory"
            )
    return root


def docker_run_args(
    config: dict[str, Any],
    *,
    req_id: str,
    work_dir: str | Path,
    session_dir: str | Path | None = None,
    uid: int | None = None,
    gid: int | None = None,
    mount_dir: str | Path | None = None,
    session_id: str = "",
    rootless: bool | None = None,
) -> list[str]:
    """The container boundary: one mount source, project .ccb masked, no secrets.

    Live mode mounts the project directory (today's behaviour). Snapshot mode
    passes `mount_dir=<session_dir>/ws`; the PROJECT directory still goes
    through `guard_container_work_dir` first, and the mount itself is accepted
    only by `guard_snapshot_mount`. `--tmpfs /workspace/.ccb` is deliberately
    placed AFTER the bind mount so the agent cannot read or rewrite CCB session
    files, state, the viewer log or a project-level config that the next ask
    might execute.

    `rootless` comes from the engine probe (plan 9.5): container root maps to
    the owner under rootless Docker, so `--user 0:0` is used there instead of
    the image's own USER. `None` means "unknown", which stays rootful.
    """
    guard_container_work_dir(work_dir, session_dir=session_dir)
    if mount_dir is None:
        mount = guard_container_work_dir(work_dir, session_dir=session_dir)
    else:
        if session_dir is None:
            raise MsweaConfigError(
                "mswea snapshot mode needs the session directory to verify the mount"
            )
        try:
            mount = guard_snapshot_mount(mount_dir, session_dir)
        except _WorkspaceError as exc:
            raise MsweaConfigError(str(exc)) from None
    docker = config.get("docker") or {}
    resolved_uid = os.getuid() if uid is None and hasattr(os, "getuid") else (uid if uid is not None else 1000)
    resolved_gid = os.getgid() if gid is None and hasattr(os, "getgid") else (gid if gid is not None else 1000)
    user_mode = str(docker.get("user") or "auto")
    container_root = user_mode == "root" or (user_mode == "auto" and rootless is True)
    user_arg = "0:0" if container_root else f"{resolved_uid}:{resolved_gid}"
    args = ["--rm", "--label", f"ccb-mswea={req_id}"]
    if session_id:
        args.extend(["--label", f"ccb-mswea-session={session_id}"])
    args.extend(
        [
            "--user",
            user_arg,
            "-v",
            f"{mount}:/workspace",
            "-e",
            "HOME=/tmp",
            "--tmpfs",
            "/workspace/.ccb",
        ]
    )
    # A legacy project config dir is masked too, but only when the operator's
    # checkout already has one. Never create it. The mask follows the MOUNT,
    # because that is what the container can see.
    if (mount / ".ccb_config").is_dir():
        args.extend(["--tmpfs", "/workspace/.ccb_config"])
    if docker.get("hardening", True):
        args.extend(
            [
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--pids-limit",
                str(int(docker.get("pids_limit") or 512)),
            ]
        )
    network = str(docker.get("network") or "")
    if network:
        args.extend(["--network", network])
    memory = str(docker.get("memory") or "")
    if memory:
        args.extend(["--memory", memory])
    cpus = str(docker.get("cpus") or "")
    if cpus:
        args.extend(["--cpus", cpus])
    return args


def mini_config_rule_path(spec: str) -> Path:
    """mini's OWN suffix rule applied FIRST, before any resolution (I6)."""
    path = Path(str(spec)).expanduser()
    if path.suffix != ".yaml":
        path = path.with_suffix(".yaml")
    return path


def mini_config_final_path(spec: str) -> Path:
    """The FINAL path mini would load for an absolute config spec (K1).

    mini appends `.yaml` when the spec's suffix is not `.yaml` and follows
    symlinks; the guard, the payload and the runner must all agree on that
    exact file, not on the spec string.
    """
    resolved = _resolve_mini_path(spec)
    # L1: the runner/mini apply the suffix rule AGAIN to whatever path we hand
    # over. If resolving followed a symlink to a non-.yaml target, mini would
    # rewrite the suffix and open a different file than the one guarded.
    if resolved.suffix != ".yaml":
        raise MsweaConfigError(
            "mswea refuses a mini_config spec that resolves to a non-.yaml file "
            f"({resolved}); mini would rewrite the suffix and open a different file"
        )
    return resolved


_MINI_PATH_HOP_LIMIT = 40
_MINI_PATH_INSIDE = (
    "mswea refuses a mini_config path inside the mounted work directory"
)


def _single_anchor(path: Path) -> Path:
    """Collapse a slash-only POSIX anchor to a single `/` (N9).

    `Path("//tmp/x").parts[0]` is `"//"`, so `is_relative_to` silently fails
    for a path that Linux opens as `/tmp/x`. Every comparison against the
    mounted dir therefore walks and stores the single-slash form.
    """
    parts = path.parts
    if parts and parts[0] and not parts[0].strip("/"):
        return Path("/", *parts[1:])
    return path


def _resolve_mini_path(spec: str, root: Path | None = None) -> Path:
    """mini's suffix rule first, then one component-by-component resolver (N9).

    Every visited prefix is checked against `root` (the mounted directory)
    BEFORE normalisation; each symlink target is spliced in (absolute or
    relative, `..` applied against the current resolved prefix as the OS
    does), with at most `_MINI_PATH_HOP_LIMIT` hops. A path, root or symlink
    target whose anchor is only slashes (`//x`, `///x`) is walked as `/x` so
    the guard sees the same file Linux opens.
    """
    path = _single_anchor(mini_config_rule_path(spec))
    if not path.is_absolute():
        return path.absolute()
    if root is not None:
        root = _single_anchor(root)
    parts = path.parts
    remaining = deque(parts[1:])
    resolved = Path(parts[0])
    hops = 0
    while remaining:
        part = remaining.popleft()
        if part == "..":
            resolved = resolved.parent
            continue
        candidate = resolved / part
        if root is not None and (candidate == root or candidate.is_relative_to(root)):
            raise MsweaConfigError(_MINI_PATH_INSIDE)
        try:
            st = os.lstat(candidate)
        except FileNotFoundError:
            resolved = candidate
            continue
        except OSError:
            raise MsweaConfigError(
                "mswea could not inspect the mini_config path"
            ) from None
        if stat.S_ISLNK(st.st_mode):
            hops += 1
            if hops > _MINI_PATH_HOP_LIMIT:
                raise MsweaConfigError(
                    "mswea refuses a mini_config path with too many symlink hops"
                )
            try:
                target = _single_anchor(Path(os.readlink(candidate)))
            except OSError:
                raise MsweaConfigError(
                    "mswea could not inspect the mini_config path"
                ) from None
            if target.is_absolute():
                resolved = Path(target.parts[0])
                remaining.extendleft(reversed(target.parts[1:]))
            else:
                remaining.extendleft(reversed(target.parts))
            continue
        resolved = candidate
    if root is not None and (resolved == root or resolved.is_relative_to(root)):
        raise MsweaConfigError(_MINI_PATH_INSIDE)
    return _single_anchor(resolved)


def guard_mini_config_paths(
    config: dict[str, Any],
    work_dir: str | Path,
    *,
    session_id: str = "",
    mount_dir: str | Path | None = None,
) -> None:
    """Refuse an absolute custom config inside the Docker-mounted directory (J1).

    The mounted directory is writable by the container, so a config file there
    could be rewritten between asks and change the gateway the next ask talks
    to. Built-in names are package paths and are unaffected. K1: the check runs
    on the FINAL path mini would open (placeholders expanded, `.yaml` appended,
    symlinks resolved). Plan 9.6: a spec whose lexical or symlink-step path
    traverses the mounted directory is refused even when the final resolved
    YAML lies outside it.
    """
    if config.get("environment") != "docker":
        return
    root = _single_anchor(
        Path(mount_dir if mount_dir is not None else work_dir).expanduser().resolve()
    )
    for raw in config.get("mini_config") or []:
        if "=" in raw:
            continue
        spec = substitute_placeholders(raw, session_id=session_id, work_dir=work_dir)
        if not Path(spec).expanduser().is_absolute():
            continue
        _resolve_mini_path(spec, root)  # raises on any visited prefix inside root
        resolved = mini_config_final_path(spec)
        if resolved == root or resolved.is_relative_to(root):
            raise MsweaConfigError(
                "mswea refuses a mini_config file inside the mounted work directory "
                f"({resolved}); the container could rewrite it between asks"
            )


def build_environment(
    config: dict[str, Any],
    *,
    req_id: str,
    work_dir: str | Path,
    session_dir: str | Path | None = None,
    session_id: str = "",
    mount_dir: str | Path | None = None,
    rootless: bool | None = None,
    docker_executable: str = "",
) -> dict[str, Any]:
    """The mini `environment` config the runner merges LAST (it always wins)."""
    guard_mini_config_paths(
        config, work_dir, session_id=session_id, mount_dir=mount_dir
    )
    if config.get("environment") == "local":
        if not config.get("allow_unsandboxed"):
            # Unreachable after validate_config, kept as a second fail-closed gate.
            raise MsweaConfigError("environment 'local' requires allow_unsandboxed=true")
        return {"environment_class": "local", "cwd": str(Path(work_dir).expanduser().resolve())}
    docker = config.get("docker") or {}
    environment: dict[str, Any] = {
        "environment_class": "docker",
        "image": str(docker.get("image") or DEFAULT_CONFIG["docker"]["image"]),
        "cwd": "/workspace",
        "run_args": docker_run_args(
            config,
            req_id=req_id,
            work_dir=work_dir,
            session_dir=session_dir,
            mount_dir=mount_dir,
            session_id=session_id,
            rootless=rootless,
        ),
        # mini passes this string to `sleep` (e.g. "600s"); an int fails its pydantic config.
        "container_timeout": f"{int(float(config.get('wall_time_s') or DEFAULT_CONFIG['wall_time_s']))}s",
        "forward_env": [],
    }
    if docker_executable:
        # mini 2.4.6 DockerEnvironmentConfig.executable: run/exec use exactly
        # the binary CCB probed (I3).
        environment["executable"] = str(docker_executable)
    return environment


def build_payload(
    config: dict[str, Any],
    *,
    req_id: str,
    task: str,
    session_id: str,
    work_dir: str | Path,
    state_path: str | Path,
    view_log: str | Path,
    mount_dir: str | Path | None = None,
    rootless: bool | None = None,
    engine_id: str = "",
    workspace_mode: str = "",
    docker_executable: str = "",
) -> dict[str, Any]:
    """ONE JSON object for stdin (plan 8.3): task and settings never in argv."""
    specs: list[str] = []
    for raw in config.get("mini_config") or []:
        spec = substitute_placeholders(raw, session_id=session_id, work_dir=work_dir)
        if "=" not in spec and Path(spec).expanduser().is_absolute():
            # Hand the runner the exact file mini would load (K1), not a
            # spec it might resolve to something else.
            spec = str(mini_config_final_path(spec))
        specs.append(spec)
    session_dir = session_runtime_dir(session_id)
    payload = {
        "task": task,
        "session_id": session_id,
        "state_path": str(state_path),
        "cwd": str(Path(work_dir).expanduser().resolve()),
        "view_log": str(view_log),
        "mini_config": specs,
        "environment": build_environment(
            config,
            req_id=req_id,
            work_dir=work_dir,
            session_dir=session_dir,
            session_id=session_id,
            mount_dir=mount_dir,
            rootless=rootless,
            docker_executable=docker_executable,
        ),
        "workspace_mode": str(workspace_mode or (config.get("workspace") or {}).get("mode") or "live"),
        "docker_engine_id": str(engine_id or ""),
        "agent": {
            "step_limit": int(config["step_limit"]),
            "wall_time_s": float(config["wall_time_s"]),
        },
        "model_retries": int(config["model_retries"]),
        "supported_mini_version": MINI_SUPPORTED_MAJOR_MINOR,
    }
    fence = config.get("write_fence")
    if fence:
        from mswea_guard import build_policy

        # Absent key: no payload entry at all, so a config without a fence is
        # byte-identical to before this feature.
        payload["fence"] = build_policy(fence, work_dir, session_id)
    return payload


def runner_env(
    base: dict[str, str] | None = None,
    *,
    global_config_dir: str | Path,
    model_retries: int,
    docker_executable: str = "",
    docker_host: str = "",
) -> dict[str, str]:
    """Environment for the runner. It never contains a secret CCB knows about.

    H3: the docker executable is pinned once per ask and handed to mini through
    `MSWEA_DOCKER_EXECUTABLE`, so the container mini starts is the same binary
    CCB probed and will clean up. DOCKER_HOST/DOCKER_CONTEXT are copied
    explicitly from the daemon's environment (best effort: a command_prefix
    wrapper could still rewrite them, which CCB cannot prevent).
    """
    env = dict(os.environ if base is None else base)
    env["MSWEA_CONFIGURED"] = "true"
    env["MSWEA_GLOBAL_CONFIG_DIR"] = str(global_config_dir)
    env["MSWEA_COST_TRACKING"] = "ignore_errors"
    env["MSWEA_MODEL_RETRY_STOP_AFTER_ATTEMPT"] = str(int(model_retries))
    if docker_executable:
        env["MSWEA_DOCKER_EXECUTABLE"] = docker_executable
    if docker_host:
        # The docker CLI lets DOCKER_CONTEXT override DOCKER_HOST, so a
        # configured socket MUST drop an inherited context.
        env["DOCKER_HOST"] = docker_host
        env.pop("DOCKER_CONTEXT", None)
        return env
    for name in ("DOCKER_HOST", "DOCKER_CONTEXT"):
        value = (os.environ if base is None else base).get(name)
        if value:
            env[name] = value
    return env


# ---------------------------------------------------------------------------
# Result parsing and status mapping
# ---------------------------------------------------------------------------


def parse_result(stdout: str) -> dict[str, Any] | None:
    """The runner's single final JSON line, tolerant of import-time banners.

    Scans from the end because stdout is reserved for the result: anything a
    dependency prints before the runner can redirect it lands above it.
    """
    for line in reversed(str(stdout or "").splitlines()):
        text = line.strip()
        if not text.startswith("{"):
            continue
        try:
            parsed = json.loads(text)
        except ValueError:
            continue
        if isinstance(parsed, dict) and ("exit_status" in parsed or "error" in parsed):
            return parsed
    return None


def _diagnostic_class(exit_status: str, error: str) -> str:
    """Map an exit class/name to a fixed, allowlisted diagnostic sentence (G7).

    Neither the reply, the receipt, the completion hook nor the view log may
    carry raw exception text: it can contain URLs, headers or tokens. The raw
    text is written only to `last-error.log` after redaction.
    """
    name = exit_status or "Error"
    lowered = error.lower()
    if name == "AuthenticationError":
        return "mini-SWE-agent could not authenticate to the model gateway."
    if name in {"BadRequestError", "NotFoundError", "PermissionDeniedError", "UnsupportedParamsError"}:
        if MISSING_SESSION_HEADER_MARKER in lowered:
            return (
                "mini-SWE-agent gateway rejected the request: missing x-opencode-session "
                "header. Add the per-session header through mini_config and a "
                "{session_id} placeholder."
            )
        return f"mini-SWE-agent's gateway rejected the request ({name})."
    if name == "RateLimitError":
        return "mini-SWE-agent was rate-limited by the model gateway."
    if name in {"APIConnectionError", "APITimeoutError", "Timeout", "TimeoutError", "ConnectionError"}:
        return "mini-SWE-agent could not reach the model gateway (connection or timeout)."
    if name == "DockerEngineMismatch":
        return (
            "mswea refused to start: the Docker engine seen by the runner is not "
            "the one CCB checked."
        )
    if name == "StateUnreadable":
        return "the saved mini-SWE-agent state is unreadable; this turn did not run."
    if name in {"ImportError", "ModuleNotFoundError"}:
        return "mini-SWE-agent is unavailable or its installed version is unsupported."
    return f"mini-SWE-agent run failed ({name})."


def classify_result(
    parsed: dict[str, Any] | None, *, exit_code: int
) -> tuple[str, str, bool]:
    """(status, reply, done_seen) from the runner's reported result.

    `done_seen` is the CCB_DONE marker, which mini-SWE-agent has none of: the
    process exit is the completion signal, and the explicit status carries the
    outcome. `completed` therefore returns done_seen=False. Completion also
    requires a ZERO exit code: a crash that happened to record "Submitted"
    must never read as completed (G5).
    """
    if parsed is None:
        return ("failed", "mini-SWE-agent runner did not report a result.", False)

    exit_status = str(parsed.get("exit_status") or "").strip()
    reply = str(parsed.get("reply") or "").strip()
    error = str(parsed.get("error") or "").strip()

    if exit_status == "Submitted" and exit_code == 0 and reply:
        return ("completed", reply, False)
    if exit_status == "Submitted":
        if exit_code != 0:
            return ("failed", "mini-SWE-agent exited abnormally after submitting.", False)
        return ("failed", "mini-SWE-agent submitted without a captured reply.", False)

    if exit_status in INCOMPLETE_EXIT_STATUSES:
        return ("incomplete", f"mini-SWE-agent ended without completing ({exit_status}).", False)

    if error or exit_status:
        return ("failed", _diagnostic_class(exit_status, error), False)
    if exit_code != 0:
        return ("failed", f"mini-SWE-agent runner exited ({exit_code}) without a result.", False)
    return ("failed", "mini-SWE-agent produced no usable result.", False)


# ---------------------------------------------------------------------------
# Diagnostics: redacted last-error.log (G7)
# ---------------------------------------------------------------------------

_AUTH_HEADER = (
    r"(?i)([\"']?(?:authorization|proxy-authorization|api-key|x-api-key|apikey|api_key)"
    r"[\"']?\s*[:=]\s*[\"']?)"
)
_REDACTIONS = (
    # Authorization / Proxy-Authorization / api-key forms, quoted or bare.
    (re.compile(_AUTH_HEADER + r"(?:Bearer|Basic)\s+[^\s\"',}]+"), r"\1[REDACTED]"),
    (re.compile(_AUTH_HEADER + r"[^\s\"',}]+"), r"\1[REDACTED]"),
    # A bare Basic/Bearer credential, only when the value is token-shaped:
    # "Basic arithmetic is enough." must stay ordinary prose (J4).
    (
        re.compile(
            r"\b([Bb]asic)\s+"
            r"(?=[A-Za-z0-9+/]{8,}={0,2}\b)"
            r"(?=[A-Za-z0-9+/=]*[A-Z0-9+/=])"
            r"[A-Za-z0-9+/=]+"
        ),
        r"\1 [REDACTED]",
    ),
    (
        re.compile(
            r"\b([Bb]earer)\s+"
            r"(?=[A-Za-z0-9._~+/=\-]{6,}\b)"
            r"(?=[A-Za-z0-9._~+/=\-]*[0-9._~+/=\-])"
            r"[A-Za-z0-9._~+/=\-]+"
        ),
        r"\1 [REDACTED]",
    ),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"), "[REDACTED]"),
    # URL userinfo (https://user:pass@host).
    (re.compile(r"(?i)(https?://)[^/\s:@]+:[^/\s@]+@"), r"\1[REDACTED]@"),
    # Remaining x-* header values (e.g. x-opencode-session).
    (re.compile(r"(?im)^(x-[a-z0-9-]+\s*:\s*).+$"), r"\1[REDACTED]"),
)


def redact_secrets(text: Any) -> str:
    cleaned = sanitize_log_text(text)
    for pattern, replacement in _REDACTIONS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


def write_last_error(path: str | Path, text: Any) -> None:
    """The only place raw runner diagnostics may land: 0600 and redacted."""
    target = Path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        body = redact_secrets(text).strip()
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, (body + "\n").encode("utf-8", errors="replace"))
        finally:
            os.close(fd)
        os.chmod(target, 0o600)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Message repair and reply capture (shared with the runner)
# ---------------------------------------------------------------------------


def _tool_call_command(tool_call: dict[str, Any]) -> str:
    function = tool_call.get("function") if isinstance(tool_call, dict) else None
    arguments = function.get("arguments") if isinstance(function, dict) else ""
    if isinstance(arguments, dict):
        return str(arguments.get("command") or "")
    text = str(arguments or "")
    try:
        parsed = json.loads(text)
    except ValueError:
        return text
    if isinstance(parsed, dict):
        return str(parsed.get("command") or "")
    return text


def is_submit_tool_call(tool_call: dict[str, Any]) -> bool:
    return _tool_call_command(tool_call).strip() == SUBMIT_COMMAND


def _pairing_plan(messages: Iterable[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
    msgs = list(messages)
    out: list[dict[str, Any]] = []
    interrupted = False
    i = 0
    while i < len(msgs):
        message = msgs[i]
        out.append(message)
        i += 1
        if message.get("role") != "assistant" or not message.get("tool_calls"):
            continue
        replied: set[str] = set()
        while i < len(msgs) and msgs[i].get("role") == "tool":
            replied.add(str(msgs[i].get("tool_call_id") or ""))
            out.append(msgs[i])
            i += 1
        for tool_call in message.get("tool_calls") or []:
            call_id = str(tool_call.get("id") or "")
            if call_id in replied:
                continue
            # The submit call is normally unpaired because mini raises before
            # recording its observation; that is a completed submit, not an
            # interruption. Any OTHER orphan means its command never ran.
            if is_submit_tool_call(tool_call):
                content = SUBMIT_SYNTHETIC_REPLY
            else:
                content = INTERRUPTED_SYNTHETIC_REPLY
                interrupted = True
            out.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": content,
                    "extra": {"synthetic": True},
                }
            )
    return out, interrupted


def repair_tool_pairing(messages: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Pair every assistant tool_call with a tool reply, as OpenAI-style APIs demand.

    The submit command raises before its observation is recorded, leaving the
    final assistant tool_call unpaired. Any OTHER orphan belongs to an
    interrupted turn: it gets an "interrupted" reply (never "Task submitted.")
    so the model is told the command never ran.
    """
    return _pairing_plan(messages)[0]


def repair_tool_pairing_with_state(
    messages: Iterable[dict[str, Any]]
) -> tuple[list[dict[str, Any]], bool]:
    """`repair_tool_pairing`, plus whether an interrupted orphan was repaired."""
    return _pairing_plan(messages)


def last_turn_reply(messages: Iterable[dict[str, Any]], turn_start: int) -> str:
    """Reply text from THIS turn only (plan 8.5): no history-wide fallback.

    Preference order:
    1. the assistant message that carries the exact submit tool call;
    2. L2: when there is NO exact submit call (mini detected the submission from
       command OUTPUT), the text of the LAST assistant message of this turn
       before the terminal exit row;
    3. the runner's explicit submission payload.
    Nothing before `turn_start`, and never an older turn's assistant text.
    """
    msgs = list(messages)
    start = max(0, int(turn_start))
    exit_index = next(
        (i for i in range(start, len(msgs)) if msgs[i].get("role") == "exit"),
        len(msgs),
    )

    exact = None
    for index in range(exit_index - 1, start - 1, -1):
        message = msgs[index]
        if message.get("role") != "assistant":
            continue
        if any(is_submit_tool_call(tc) for tc in message.get("tool_calls") or []):
            exact = message
            break
    if exact is not None:
        content = exact.get("content")
        if isinstance(content, str) and content.strip():
            return content.strip()
    else:
        # Output-detected submission: the command text is not the exact submit
        # spelling, so the answer is the message text that accompanied it.
        for index in range(exit_index - 1, start - 1, -1):
            message = msgs[index]
            if message.get("role") != "assistant":
                continue
            content = message.get("content")
            if isinstance(content, str) and content.strip():
                return content.strip()

    for index in range(exit_index, len(msgs)):
        message = msgs[index]
        if message.get("role") != "exit":
            continue
        raw_extra = message.get("extra")
        extra = raw_extra if isinstance(raw_extra, dict) else {}
        submission = str(extra.get("submission") or "").strip()
        if submission:
            return submission
    return ""


# ---------------------------------------------------------------------------
# Session file and ping
# ---------------------------------------------------------------------------


def load_session_file(
    work_dir: Path, explicit_path: str | Path | None = None
) -> tuple[Path, dict[str, Any]] | None:
    from session_utils import find_project_session_file

    path = (
        Path(explicit_path).expanduser()
        if explicit_path
        else find_project_session_file(work_dir, ".mswea-session")
    )
    if not path:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return path, data


def state_path_for_session(session: dict[str, Any], work_dir: str | Path | None = None) -> Path:
    """The ONE exact state path for this session (G2).

    `work_dir` is accepted for call-site compatibility and deliberately
    ignored: state is derived from a validated `session_id` under the owner's
    home, never from a project-controlled path. Routed and legacy asks both
    come through here, so a sibling launch's recorded path cannot be followed.
    """
    return session_state_path(session.get("session_id"))


class MsweaCommunicator:
    """Health probe used by `ccb-ping mswea`: pane alive and config readable."""

    def ping(self, display: bool = True) -> tuple[bool, str]:
        from terminal import TmuxBackend, WeztermBackend

        work_dir = Path.cwd()
        explicit = os.environ.get("CCB_SESSION_FILE")
        loaded = load_session_file(work_dir, explicit)
        if not loaded:
            return False, "mswea session file not found"
        _path, data = loaded
        pane_id = str(data.get("pane_id") or "").strip()
        terminal = str(data.get("terminal") or "").strip().lower()
        backend = WeztermBackend() if terminal == "wezterm" else TmuxBackend() if terminal == "tmux" else None
        if not data.get("active") or not pane_id or backend is None or not backend.is_alive(pane_id):
            return False, "mswea viewer pane is not active"
        try:
            session_dir = session_runtime_dir(data.get("session_id"))
        except MsweaStateError as exc:
            return False, str(exc)
        if not viewer_alive(session_dir):
            return False, "mswea viewer process is not active"
        try:
            load_config()
        except MsweaConfigError as exc:
            return False, str(exc)
        return True, "mswea viewer process and config OK"


def docker_engine_info(
    *,
    executable: str = "docker",
    env: dict[str, str] | None = None,
    timeout_s: float = 10.0,
) -> tuple[str, bool | None, str]:
    """(engine id, rootless, fixed error sentence) from ONE `docker info` (plan 9.5).

    The adapter records the id in the payload so the runner can refuse a
    different engine after any `command_prefix` wrapper has run. A reachable
    engine whose output cannot be parsed reports `rootless=None` and an empty
    error, so the caller proceeds rootful and can name the explicit override.
    """
    if not (shutil.which(executable) or Path(executable).is_file()):
        return "", None, "the docker executable was not found"
    try:
        result = subprocess.run(
            [executable, "info", "--format", "{{.ID}}|{{json .SecurityOptions}}"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env=dict(os.environ if env is None else env),
        )
    except subprocess.TimeoutExpired:
        return "", None, "the docker engine probe timed out"
    except (OSError, subprocess.SubprocessError):
        return "", None, "the docker CLI could not be executed"
    text = (result.stdout or "").strip()
    if result.returncode != 0 or not text:
        return "", None, "the docker engine is not reachable from this environment"
    engine_id, sep, options = text.partition("|")
    engine_id = engine_id.strip()
    if not sep:
        # Reachable but the format was not understood: unknown, never fatal.
        return "", None, ""
    rootless: bool | None = None
    try:
        parsed = json.loads(options)
    except ValueError:
        parsed = None
    if isinstance(parsed, list):
        rootless = any(
            isinstance(item, str)
            and any(
                token.strip().casefold() == "name=rootless"
                for token in item.split(",")
            )
            for item in parsed
        )
    elif isinstance(parsed, str):
        rootless = "name=rootless" in {
            token.strip().casefold() for token in parsed.split(",")
        }
    return engine_id, rootless, ""


def docker_endpoint_is_local(
    *,
    executable: str = "docker",
    env: dict[str, str] | None = None,
    timeout_s: float = 10.0,
) -> tuple[bool, str]:
    """Whether the effective Docker endpoint is a local unix socket (9.5, I3).

    Precedence is Docker's own: an explicit `DOCKER_CONTEXT` first (inspect
    that context), then `DOCKER_HOST`, then the current context. Snapshot mode
    needs a local engine because the workspace exists only on the host.
    """
    source = os.environ if env is None else env
    context = str(source.get("DOCKER_CONTEXT") or "").strip()
    host = str(source.get("DOCKER_HOST") or "").strip()
    if not context and host:
        if host.startswith("unix://"):
            return True, ""
        return (
            False,
            "mswea snapshot mode needs a local Docker engine; the configured "
            "endpoint is not a unix socket",
        )
    if not (shutil.which(executable) or Path(executable).is_file()):
        return False, "the docker executable was not found"
    argv = [executable, "context", "inspect"]
    if context:
        argv.append(context)
    argv.extend(["--format", "{{.Endpoints.docker.Host}}"])
    try:
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env=dict(source),
        )
    except subprocess.TimeoutExpired:
        return False, "the docker context probe timed out"
    except (OSError, subprocess.SubprocessError):
        return False, "the docker CLI could not be executed"
    endpoint = (result.stdout or "").strip()
    if result.returncode == 0 and endpoint.startswith("unix://"):
        return True, ""
    if context:
        return (
            False,
            "mswea snapshot mode needs a local Docker engine; the selected "
            "Docker context does not use a unix socket",
        )
    return (
        False,
        "mswea snapshot mode needs a local Docker engine; the current Docker "
        "context does not use a unix socket",
    )


def docker_reachable(
    *,
    executable: str = "docker",
    env: dict[str, str] | None = None,
    timeout_s: float = 10.0,
) -> tuple[bool, str]:
    """Probe the docker ENGINE (not just PATH) before the first spawn (G3).

    The probe uses the SAME environment dict the runner and cleanup get, so
    `DOCKER_HOST`/`DOCKER_CONTEXT` resolve identically. A failure is reported
    as a fixed sentence; the daemon's stderr is not echoed into a reply.
    """
    if not (shutil.which(executable) or Path(executable).is_file()):
        return False, "the docker executable was not found"
    try:
        result = subprocess.run(
            [executable, "version", "--format", "{{.Server.Version}}"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env=dict(os.environ if env is None else env),
        )
    except subprocess.TimeoutExpired:
        return False, "the docker engine probe timed out"
    except (OSError, subprocess.SubprocessError):
        return False, "the docker CLI could not be executed"
    if result.returncode != 0 or not (result.stdout or "").strip():
        return False, "the docker engine is not reachable from this environment"
    return True, ""


def docker_container_ids(
    label: str,
    *,
    executable: str = "docker",
    env: dict[str, str] | None = None,
    timeout_s: float = 2.0,
) -> list[str] | None:
    """Container ids carrying a label, or None when the LOOKUP failed.

    None (not []) means "could not verify": cleanup must warn, never treat a
    failed lookup as "nothing to remove" (G3).
    """
    if not (shutil.which(executable) or Path(executable).is_file()):
        return None
    try:
        result = subprocess.run(
            [executable, "ps", "-aq", "--filter", f"label={label}"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env=dict(os.environ if env is None else env),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return [line.strip() for line in (result.stdout or "").splitlines() if line.strip()]
