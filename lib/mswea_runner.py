"""One-shot, resumable runner around mini-SWE-agent 2.4.x.

Started by the CCB askd adapter as:

    <interpreter-with-minisweagent> lib/mswea_runner.py

with ONE JSON object on stdin (task, state path, cwd, view log, merged mini
settings; never argv, plan amendment 8.3). It prints exactly one final JSON
line on its ORIGINAL stdout:

    {"exit_status"?, "reply", "resumed", "api_calls", "messages_total", "error"?}

Everything else -- mini's banners, dependency chatter -- is redirected away
from that stream. Failures are loud: an ImportError, an unsupported installed
mini version or any uncaught exception still produces one JSON line whose
`exit_status` is the exception class, with a short `error` text.

State is saved atomically (temp file in the same directory, os.replace). An
unreadable/truncated saved state fails the turn instead of silently starting
fresh.
"""
from __future__ import annotations

import contextlib
import copy
import importlib
import importlib.metadata
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import mswea_guard
from mswea_comm import (
    ANSWER_INSTRUCTION,
    FOLLOWUP,
    FOLLOWUP_INTERRUPTED_CHECKPOINT,
    FOLLOWUP_INTERRUPTED_ORPHAN,
    RUNNER_LOCK_NAME,
    SUBMIT_COMMAND,
    mini_config_final_path,
    redact_secrets,
    repair_tool_pairing_with_state,
    sanitize_log_text,
)

# ---------------------------------------------------------------------------
# Result emission (stdout is reserved for this single line)
# ---------------------------------------------------------------------------

_ORIGINAL_STDOUT = sys.stdout


def _emit(payload: dict[str, Any]) -> None:
    with contextlib.suppress(Exception):
        _ORIGINAL_STDOUT.write(json.dumps(payload, ensure_ascii=False) + "\n")
        _ORIGINAL_STDOUT.flush()


def _fail(exc: BaseException, *, note: str = "") -> int:
    message = f"{type(exc).__name__}: {exc}"
    if note:
        message = f"{message} ({note})"
    _emit({"exit_status": type(exc).__name__, "error": message[:500]})
    return 1


class DockerEngineMismatch(RuntimeError):
    """The engine the runner can reach is not the one the adapter checked."""


DOCKER_ENGINE_MISMATCH_SENTENCE = (
    "mswea refused to start: the Docker engine seen by the runner is not the "
    "one CCB checked."
)


def _verify_docker_engine(
    payload: dict[str, Any], *, env: dict[str, str] | None = None, timeout_s: float = 5.0
) -> None:
    """Refuse when the engine visible AFTER any command_prefix wrapper differs.

    The adapter pins the docker executable and records the engine id from its
    own probe. A wrapper that rewrites DOCKER_HOST/DOCKER_CONTEXT changes what
    the runner would use; this check runs under the runner's own environment,
    i.e. after that wrapper has already run.
    """
    expected = str(payload.get("docker_engine_id") or "").strip()
    if not expected:
        return
    source = os.environ if env is None else env
    # N3: the executable mini itself uses for run/exec, from the payload block.
    block = payload.get("environment")
    block_executable = (
        str(block.get("executable") or "").strip()
        if isinstance(block, dict)
        else ""
    )
    executable = block_executable or "docker"
    try:
        result = subprocess.run(
            [executable, "info", "--format", "{{.ID}}"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env=dict(source),
        )
    except (OSError, subprocess.SubprocessError):
        raise DockerEngineMismatch(DOCKER_ENGINE_MISMATCH_SENTENCE) from None
    actual = (result.stdout or "").strip()
    if result.returncode != 0 or not actual or actual != expected:
        raise DockerEngineMismatch(DOCKER_ENGINE_MISMATCH_SENTENCE)


# ---------------------------------------------------------------------------
# mini-SWE-agent import and version gate
# ---------------------------------------------------------------------------


def installed_mini_version() -> str:
    try:
        return importlib.metadata.version("mini-swe-agent")
    except importlib.metadata.PackageNotFoundError:
        return ""


def _require_supported_mini(version: str, supported: str = "2.4.") -> None:
    if not version:
        raise ImportError(
            "cannot determine the installed mini-swe-agent version; "
            "expected " + supported + "x"
        )
    if not version.startswith(supported):
        raise ImportError(
            f"installed mini-swe-agent {version} is outside the supported "
            f"{supported}x range; install mini-swe-agent 2.4.6"
        )


def _import_mini():
    """Import mini only after MSWEA_* env vars are fixed and stdout is reserved.

    Resolved dynamically because the package lives in a DIFFERENT interpreter:
    a static import here would be an unresolved import for CCB's own Python and
    would tell a reader nothing about the runtime environment.
    """
    modules = {
        "DefaultAgent": "minisweagent.agents.default",
        "get_config_from_spec": "minisweagent.config",
        "get_environment": "minisweagent.environments",
        "get_model": "minisweagent.models",
        "recursive_merge": "minisweagent.utils.serialize",
        "FormatError": "minisweagent.exceptions",
        "InterruptAgentFlow": "minisweagent.exceptions",
        "Submitted": "minisweagent.exceptions",
        "builtin_config_dir": "minisweagent.config",
    }
    loaded: dict[str, Any] = {}
    for name, module_name in modules.items():
        module = importlib.import_module(module_name)
        try:
            loaded[name] = getattr(module, name)
        except AttributeError:
            raise ImportError(
                f"mini-swe-agent does not expose {name} in {module_name}; "
                "an API change outside 2.4.x"
            ) from None
    return loaded


# ---------------------------------------------------------------------------
# Message handling, shared with the adapter's tests through mswea_comm
# ---------------------------------------------------------------------------


def _progress_log(path: Path, line: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(sanitize_log_text(line).rstrip("\n") + "\n")
    except OSError:
        pass


class StateUnreadable(RuntimeError):
    """The saved state exists but cannot be trusted as a conversation history."""


class SessionBusy(RuntimeError):
    """Another runner holds this session's `runner.lock`; do nothing else."""


def acquire_runner_lock(session_dir: Path) -> int | None:
    """Exclusive non-blocking `runner.lock`, held until this process exits.

    The fd is opened without inheritance (PEP 446), so a command the runner
    starts -- even a backgrounded one -- cannot keep the lock. `None` means the
    lock is HELD by another runner, not that the session directory is broken.
    `-1` means this platform has no `fcntl`: the lock is skipped (no refresh
    protection there), exactly like the adapter's own lock helper (G5).
    """
    try:
        import fcntl
    except ImportError:  # pragma: no cover - native Windows
        return -1

    session_dir.mkdir(parents=True, exist_ok=True)
    path = session_dir / RUNNER_LOCK_NAME
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    with contextlib.suppress(OSError):
        os.fchmod(fd, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except OSError:
        os.close(fd)
        raise
    return fd


def load_prior_messages(state_path: Path) -> list[dict[str, Any]] | None:
    if not state_path.exists():
        return None
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise StateUnreadable(f"saved state is unreadable: {exc}") from None
    messages = data.get("messages") if isinstance(data, dict) else None
    if not isinstance(messages, list):
        raise StateUnreadable("saved state has no readable messages list")
    return messages


def make_agent_class(mini: dict[str, Any]):
    class ResumableAgent(mini["DefaultAgent"]):
        """DefaultAgent with resumable history and a stable local stdout.

        The stock `run()` resets `messages`, which would erase the conversation
        on turn two. This keeps the loaded history (minus the terminal `exit`
        row), repairs unpaired tool calls, appends the follow-up user message,
        and runs the same loop as `DefaultAgent.run()`.
        """

        turn_start = 0
        _view_log: Path | None = None
        n_empty_submit_rejections = 0
        # M1: the text of the assistant message whose submission mini actually
        # ACCEPTED this turn. Reset on every turn; never derived from history.
        accepted_reply = ""

        EMPTY_SUBMIT_REJECTION = (
            "not executed: your message had no text; write the complete final "
            "answer for the user as text in the same response and issue the "
            "submit command again"
        )

        def step(self) -> list[dict]:
            """Reject a tool-only submit; the reply contract is ENFORCED (J5).

            The submit command is only valid when the same assistant message
            carries the user-visible final answer. A tool-only submit is not
            executed; its tool calls get error observations and the turn keeps
            going. The third one ends the turn with an empty Submitted row, so
            the existing mapping reports "submitted without a captured reply".
            """
            message = self.query()
            actions = message.get("extra", {}).get("actions") or []
            has_submit = any(
                str(action.get("command") or "").strip() == SUBMIT_COMMAND
                for action in actions
            )
            content = message.get("content")
            if has_submit and not (isinstance(content, str) and content.strip()):
                self.n_empty_submit_rejections += 1
                self._add_empty_submit_rejection(message, actions)
                if self.n_empty_submit_rejections >= 3:
                    self.add_messages(
                        {
                            "role": "exit",
                            "content": "",
                            "extra": {"exit_status": "Submitted", "submission": ""},
                        }
                    )
                return message
            try:
                return self.execute_actions(message)
            except mini["Submitted"]:
                # K4b/M1: mini detects submission from the COMMAND OUTPUT, so
                # a printf-style marker bypasses the command-text check. When
                # it is ACCEPTED, record THIS message's text as the reply.
                text = content.strip() if isinstance(content, str) else ""
                if text:
                    self.accepted_reply = text
                    raise
                self.n_empty_submit_rejections += 1
                self._add_empty_submit_rejection(message, actions)
                if self.n_empty_submit_rejections >= 3:
                    self.add_messages(
                        {
                            "role": "exit",
                            "content": "",
                            "extra": {"exit_status": "Submitted", "submission": ""},
                        }
                    )
                return message

        def _add_empty_submit_rejection(self, message: dict, actions: list[dict]) -> None:
            outputs = [
                {
                    "returncode": -1,
                    "output": "",
                    "exception_info": self.EMPTY_SUBMIT_REJECTION,
                }
                for _ in actions
            ]
            self.add_messages(
                *self.model.format_observation_messages(
                    message, outputs, self.get_template_vars()
                )
            )

        def run(self, task: str = "", *, prior_messages: list[dict[str, Any]] | None = None, **kwargs) -> dict:
            self.extra_template_vars |= {"task": task, **kwargs}
            self.n_empty_submit_rejections = 0
            self.accepted_reply = ""
            if prior_messages:
                kept, orphan = repair_tool_pairing_with_state(
                    [m for m in prior_messages if m.get("role") != "exit"]
                )
                # H5: two different truths. An orphan tool call means its
                # command never ran; a checkpoint without an exit row means
                # the shown results ARE real and already happened.
                checkpoint_interrupted = prior_messages[-1].get("role") != "exit"
                self.messages = []
                if orphan:
                    template = FOLLOWUP_INTERRUPTED_ORPHAN
                elif checkpoint_interrupted:
                    template = FOLLOWUP_INTERRUPTED_CHECKPOINT
                else:
                    template = FOLLOWUP
                self.add_messages(
                    *kept,
                    self.model.format_message(
                        role="user", content=template.format(task=task)
                    ),
                )
                self.turn_start = len(kept)
                self.resumed = True
            else:
                self.messages = []
                self.add_messages(
                    self.model.format_message(
                        role="system",
                        content=self._render_template(self.config.system_template),
                    ),
                    self.model.format_message(
                        role="user",
                        content=self._render_template(self.config.instance_template),
                    ),
                )
                self.turn_start = 1
                self.resumed = False
            return self._loop()

        def serialize(self, *extra_dicts) -> dict:
            # G7: the saved state keeps messages, never the resolved model /
            # environment / agent configuration (headers and paths).
            data = super().serialize(*extra_dicts)
            info = data.get("info")
            if isinstance(info, dict):
                info.pop("config", None)
            # J4: mini's serialize returns the LIVE message objects. Redact a
            # DETACHED copy of only the diagnostic fields, never normal
            # assistant/user/tool content, and never the live list.
            detached: list[dict[str, Any]] = []
            for message in data.get("messages") or []:
                if not isinstance(message, dict):
                    continue
                copied = copy.deepcopy(message)
                extra = copied.get("extra")
                if isinstance(extra, dict):
                    for key in ("exception_str", "traceback"):
                        if isinstance(extra.get(key), str):
                            extra[key] = redact_secrets(extra[key])
                if copied.get("role") == "exit" and isinstance(copied.get("content"), str):
                    copied["content"] = redact_secrets(copied["content"])
                detached.append(copied)
            data["messages"] = detached
            return data

        def save(self, path) -> None:
            """Atomic save: never leave a half-written history for the next turn."""
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            temp = target.with_name(target.name + ".tmp")
            super().save(temp)
            os.replace(temp, target)
            if self._view_log is not None:
                _progress_log(
                    self._view_log,
                    f"[step {int(getattr(self, 'n_calls', 0) or 0)}] saved; "
                    f"messages={len(self.messages)}",
                )

        def _loop(self) -> dict:
            while True:
                try:
                    self.step()
                    self.n_consecutive_format_errors = 0
                except mini["FormatError"] as e:
                    self.cost += e.messages[0].get("extra", {}).get("cost", 0.0)
                    self.n_consecutive_format_errors += 1
                    if 0 < self.config.max_consecutive_format_errors <= self.n_consecutive_format_errors:
                        self.add_messages(
                            *e.messages,
                            {
                                "role": "exit",
                                "content": "RepeatedFormatError",
                                "extra": {"exit_status": "RepeatedFormatError", "submission": ""},
                            },
                        )
                    else:
                        self.add_messages(*e.messages)
                except mini["InterruptAgentFlow"] as e:
                    self.add_messages(*e.messages)
                except Exception as e:
                    self.handle_uncaught_exception(e)
                    raise
                finally:
                    self.save(self.config.output_path)
                if self.messages[-1].get("role") == "exit":
                    break
            return self.messages[-1].get("extra", {})

    return ResumableAgent


# ---------------------------------------------------------------------------
# Turn
# ---------------------------------------------------------------------------


MODEL_KEYS = frozenset(
    {
        "model_name",
        "model_kwargs",
        "observation_template",
        "format_error_template",
        "multimodal_regex",
        "set_cache_control",
        "cost_tracking",
        "litellm_model_registry",
    }
)


def _resolve_config_specs(mini: dict[str, Any], specs: list[str]) -> list[str]:
    """Resolve built-in names under mini's own package, never the checkout (G1).

    mini's `get_config_path` tries the CURRENT DIRECTORY first for a bare name,
    so a project file called `mini.yaml` would win. Every built-in is rewritten
    to an absolute path; every other file spec must already be absolute.
    """
    builtin = Path(str(mini["builtin_config_dir"]))
    resolved: list[str] = []
    for spec in specs:
        if "=" in spec:
            resolved.append(spec)
            continue
        path = Path(spec)
        if path.is_absolute():
            # K1/L1: use the exact final file the adapter guarded and handed
            # over; prove mini's own suffix rule is the identity on it.
            final = mini_config_final_path(spec)
            rewritten = final if final.suffix == ".yaml" else final.with_suffix(".yaml")
            if rewritten != final:
                raise ValueError(
                    "resolved mini config path is not stable under mini's .yaml rule"
                )
            resolved.append(str(final))
            continue
        builtin_path = builtin / path.name
        if path.name in {p.name for p in builtin.glob("*.yaml")} and builtin_path.is_file():
            resolved.append(str(builtin_path))
            continue
        raise ValueError(
            "mini_config file specs must be an absolute path or a built-in name "
            f"(mini.yaml, default.yaml, mini_textbased.yaml): {spec!r}"
        )
    return resolved


def _reject_class_keys(
    block: dict[str, Any], where: str, *, allow: frozenset[str] = frozenset()
) -> None:
    for key in block:
        if isinstance(key, str) and key.endswith("_class") and key not in allow:
            raise ValueError(f"mini config may not set {where}.{key}")


def _build_config(mini: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    specs = _resolve_config_specs(
        mini, list(payload.get("mini_config") or ["mini.yaml"])
    )
    config = mini["recursive_merge"](*[mini["get_config_from_spec"](spec) for spec in specs])

    # G1(c): the environment block is REPLACED wholesale, never merged, so a
    # file spec cannot inject executable/run_args/forward_env.
    config["environment"] = dict(payload["environment"])
    if payload.get("fence"):
        # A2: the marker is the session id, inherited by every process this
        # session starts. It is only added when a fence is configured, so a
        # config without `write_fence` keeps byte-identical behaviour.
        environment_config = config["environment"]
        marker_env = dict(environment_config.get("env") or {})
        marker_env[mswea_guard.SESSION_ENV] = str(payload.get("session_id") or "")
        environment_config["env"] = marker_env

    model = dict(config.get("model") or {})
    _reject_class_keys(model, "model")
    unknown = set(model) - MODEL_KEYS
    if unknown:
        raise ValueError(
            "unsupported model config key(s): " + ", ".join(sorted(unknown))
        )
    if not model.get("model_name"):
        raise ValueError("no model configured: mini_config must set model.model_name")
    kwargs = dict(model.get("model_kwargs") or {})
    # H9: exactly `model_retries` gateway attempts. litellm's own retry layer
    # would multiply the outer tenacity bound (2 x 3 = 6 requests observed), so
    # the outer loop is the single attempt counter.
    kwargs["num_retries"] = 0
    model["model_kwargs"] = kwargs
    config["model"] = model

    agent = config.get("agent") or {}
    _reject_class_keys(agent, "agent")
    # `environment_class` is the adapter's own key; any OTHER *_class in the
    # block would choose a different environment implementation.
    _reject_class_keys(
        config["environment"], "environment", allow=frozenset({"environment_class"})
    )
    if (
        str(config["environment"].get("environment_class") or "")
        not in {"docker", "local"}
    ):
        raise ValueError("mini config attempted to choose an unsupported environment")
    return config


def agent_settings(config: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """The agent kwargs for one turn; the adapter's limits win on conflict.

    `wall_time_s` becomes mini's own `wall_time_limit_seconds`, so a real turn
    ends with `TimeExceeded` instead of outliving its configured budget.
    """
    settings = {
        key: value
        for key, value in (config.get("agent") or {}).items()
        if key
        in (
            "system_template",
            "instance_template",
            "step_limit",
            "cost_limit",
            "max_consecutive_format_errors",
            "wall_time_limit_seconds",
        )
    }
    settings["step_limit"] = int(payload["agent"]["step_limit"])
    wall_time = payload["agent"].get("wall_time_s")
    if wall_time is not None:
        settings["wall_time_limit_seconds"] = int(float(wall_time))
    return settings


# G6: the lock fd lives until the PROCESS exits, not just until run_turn
# returns: main() emits the final JSON line after run_turn, and a reset landing
# in that window must still see the runner as alive. Keyed by session dir so a
# second in-process turn (tests) reuses the lock instead of deadlocking.
_RUNNER_LOCKS: dict[str, int] = {}


def release_runner_locks() -> None:
    """Test-only: release the process-lifetime runner locks held in-process."""
    while _RUNNER_LOCKS:
        _key, fd = _RUNNER_LOCKS.popitem()
        with contextlib.suppress(OSError):
            os.close(fd)


def run_turn(mini: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    state_path = Path(payload["state_path"]).expanduser()
    # A1: the runner's own lifetime lock, taken before reading state. It closes
    # the reset race a dead daemon would otherwise open and keeps two runners
    # from overlapping in live mode.
    lock_key = str(state_path.parent)
    runner_lock = _RUNNER_LOCKS.get(lock_key)
    if runner_lock is None:
        runner_lock = acquire_runner_lock(state_path.parent)
        if runner_lock == -1:
            # G5: no fcntl on this platform; there is no runner lock to hold.
            runner_lock = -1
        elif runner_lock is None:
            raise SessionBusy("another mswea runner holds this session")
        else:
            _RUNNER_LOCKS[lock_key] = runner_lock
    # Deliberately NOT closed here (G6): the holder keeps it until process exit.
    return _run_turn_locked(mini, payload, state_path)


def _run_turn_locked(
    mini: dict[str, Any], payload: dict[str, Any], state_path: Path
) -> dict[str, Any]:
    view_log = Path(payload["view_log"]).expanduser()
    prior = load_prior_messages(state_path)

    config = _build_config(mini, payload)
    # I3: after mini is imported (so dotenv from the session config dir has
    # been applied), re-check the engine id under the runner's own environment.
    _verify_docker_engine(payload)
    agent_cfg = agent_settings(config, payload)
    agent_cfg["output_path"] = str(state_path)

    model = mini["get_model"](config=config["model"])
    environment = mini["get_environment"](
        config["environment"],
        default_type="docker"
        if config["environment"].get("environment_class") == "docker"
        else "local",
    )
    fence = payload.get("fence")
    if fence:
        mswea_guard.wrap_environment(
            environment,
            fence,
            submit_command=SUBMIT_COMMAND,
            on_refusal=lambda reason: _progress_log(
                view_log, f"[fence] refused: {reason}"
            ),
        )
    agent_cls = make_agent_class(mini)
    agent = agent_cls(model, environment, **agent_cfg)
    agent._view_log = view_log
    _progress_log(view_log, f"[turn] start resumed={prior is not None}")

    task = str(payload.get("task") or "")
    if prior is None:
        # The ask text itself is unchanged in the receipt; this instruction is
        # runner-only and tells the model where the captured answer must go.
        task = f"{task}\n\n{ANSWER_INSTRUCTION}"
        if fence:
            task = f"{task}\n\n{mswea_guard.fence_rule_text(fence)}"
    result = agent.run(task, prior_messages=prior)
    reply = str(getattr(agent, "accepted_reply", "") or "")
    _progress_log(
        view_log,
        f"[turn] end exit_status={result.get('exit_status')} reply_chars={len(reply)}",
    )
    return {
        "exit_status": result.get("exit_status"),
        "reply": reply,
        "resumed": bool(prior is not None),
        "api_calls": int(getattr(agent, "n_calls", 0) or 0),
        "messages_total": len(agent.messages),
    }


def main() -> int:
    # Reserve stdout BEFORE importing anything that might print.
    sys.stdout = sys.stderr

    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError as exc:
        return _fail(exc, note="stdin must be one JSON object")
    if not isinstance(payload, dict):
        return _fail(ValueError("stdin must be one JSON object"))

    version = installed_mini_version()
    os.environ.setdefault("MSWEA_CONFIGURED", "true")
    os.environ.setdefault("MSWEA_COST_TRACKING", "ignore_errors")
    os.environ.setdefault(
        "MSWEA_MODEL_RETRY_STOP_AFTER_ATTEMPT", str(int(payload.get("model_retries", 3)))
    )
    state_dir = Path(payload["state_path"]).expanduser().parent if payload.get("state_path") else None
    if state_dir is not None:
        state_dir.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(state_dir, 0o700)

    try:
        _require_supported_mini(
            version, str(payload.get("supported_mini_version") or "2.4.")
        )
        mini = _import_mini()
    except ImportError as exc:
        return _fail(exc, note=f"installed mini-swe-agent {version or 'unknown'}")
    except Exception as exc:
        return _fail(exc)

    try:
        out = run_turn(mini, payload)
    except SessionBusy:
        _emit({"exit_status": "SessionBusy", "error": "another runner holds this session"})
        return 1
    except StateUnreadable as exc:
        return _fail(exc)
    except Exception as exc:
        return _fail(exc)

    _emit(out)
    return 0 if out.get("exit_status") == "Submitted" else 1


if __name__ == "__main__":
    sys.exit(main())
