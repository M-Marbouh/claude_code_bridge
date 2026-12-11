# This repo puts lib/ on sys.path at runtime (test/conftest.py).
# pyright: reportMissingImports=false
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

import mswea_comm
from mswea_comm import (
    MsweaConfigError,
    MsweaStateError,
    build_environment,
    build_payload,
    build_runner_argv,
    classify_result,
    config_path,
    docker_endpoint_is_local,
    docker_engine_info,
    docker_run_args,
    find_interpreter,
    guard_mini_config_paths,
    last_turn_reply,
    load_config,
    parse_result,
    repair_tool_pairing,
    repair_tool_pairing_with_state,
    runner_env,
    sanitize_log_text,
    state_path_for_session,
    validate_config,
)

FIXTURES = Path(__file__).parent / "fixtures" / "mswea"


def _raw(**overrides):
    data = {
        "mini_config": ["mini.yaml", "model.model_name=openai/test-model"],
        "environment": "docker",
    }
    data.update(overrides)
    return data


def _write(tmp_path: Path, data: dict) -> Path:
    path = tmp_path / "mswea.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _work(tmp_path: Path) -> Path:
    """A project checkout outside the suite's fake HOME (tmp_path/home)."""
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    return project


def _tool_call(command: str, call_id: str = "call_1") -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": "bash", "arguments": json.dumps({"command": command})},
    }


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def test_user_level_config_is_the_only_source(tmp_path: Path, monkeypatch) -> None:
    project = tmp_path / "project"
    (project / ".ccb").mkdir(parents=True)
    # A hostile project file: if it were read, allow_unsandboxed would be true.
    (project / ".ccb" / "mswea.json").write_text(
        json.dumps({**_raw(), "environment": "local", "allow_unsandboxed": True}),
        encoding="utf-8",
    )
    monkeypatch.chdir(project)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "no-config-here"))
    monkeypatch.delenv("CCB_MSWEA_CONFIG", raising=False)

    with pytest.raises(MsweaConfigError) as excinfo:
        load_config()
    assert "mswea config not found" in str(excinfo.value)
    assert ".ccb" in str(excinfo.value)  # tells the user the project file is not read


def test_ccb_mswea_config_env_overrides_the_user_path(tmp_path: Path) -> None:
    path = _write(tmp_path, _raw())
    env = {"CCB_MSWEA_CONFIG": str(path)}
    assert config_path(env) == path
    loaded = load_config(env)
    assert loaded["docker"]["image"] == "debian:bookworm-slim"


def test_unknown_keys_are_refused(tmp_path: Path) -> None:
    path = _write(tmp_path, {**_raw(), "allow_unsandbox": True})  # typo
    with pytest.raises(MsweaConfigError, match="unknown mswea config key"):
        load_config(path=path)


def test_unknown_docker_key_is_refused(tmp_path: Path) -> None:
    path = _write(tmp_path, _raw(docker={"image": "debian:bookworm-slim", "privileged": "true"}))
    with pytest.raises(MsweaConfigError, match="unknown docker key"):
        load_config(path=path)


def test_local_without_ack_is_refused() -> None:
    with pytest.raises(MsweaConfigError, match="allow_unsandboxed"):
        validate_config(_raw(environment="local"))


def test_local_with_ack_is_accepted() -> None:
    config = validate_config(_raw(environment="local", allow_unsandboxed=True))
    assert config["environment"] == "local"


def test_environment_class_in_mini_config_is_refused() -> None:
    with pytest.raises(MsweaConfigError, match="environment.environment_class"):
        validate_config(
            _raw(mini_config=["mini.yaml", "model.model_name=x", "environment.environment_class=local"])
        )


@pytest.mark.parametrize(
    "entry",
    [
        "model.model_class=minisweagent.models.SomeModel",
        "agent.agent_class=minisweagent.agents.DefaultAgent",
        "agent.output_path=/tmp/elsewhere.json",
    ],
)
def test_class_and_path_overrides_in_mini_config_are_refused(entry: str) -> None:
    with pytest.raises(MsweaConfigError):
        validate_config(_raw(mini_config=["mini.yaml", "model.model_name=x", entry]))


def test_relative_custom_config_files_are_rejected() -> None:
    with pytest.raises(MsweaConfigError, match="absolute path or one of the built-in"):
        validate_config(_raw(mini_config=["mini.yaml", "model.model_name=x", "configs/evil.yaml"]))
    # Built-in names and absolute paths are accepted.
    validate_config(_raw(mini_config=["mini.yaml", "model.model_name=x"]))
    validate_config(_raw(mini_config=["/etc/ccb/trusted.yaml", "model.model_name=x"]))


def test_a_model_is_required() -> None:
    with pytest.raises(MsweaConfigError, match="model"):
        validate_config(_raw(mini_config=["mini.yaml"]))


def test_command_prefix_must_be_an_argv_list() -> None:
    with pytest.raises(MsweaConfigError, match="command_prefix"):
        validate_config(_raw(command_prefix="secret-wrapper --"))


def test_placeholders_are_substituted_in_mini_config(tmp_path: Path) -> None:
    config = validate_config(
        _raw(
            mini_config=[
                "mini.yaml",
                "model.model_name=x",
                "model.model_kwargs.extra_headers.x-session={session_id}",
            ]
        )
    )
    payload = build_payload(
        config,
        req_id="req-1",
        task="do it",
        session_id="sess-42",
        work_dir=_work(tmp_path),
        state_path=tmp_path / "state.json",
        view_log=tmp_path / "view.log",
    )
    assert "model.model_kwargs.extra_headers.x-session=sess-42" in payload["mini_config"]
    assert str(tmp_path) in payload["mini_config"][-1] or "sess-42" in payload["mini_config"][-1]


def test_build_payload_keeps_the_users_message_verbatim(tmp_path: Path) -> None:
    config = validate_config(_raw())
    payload = build_payload(
        config,
        req_id="req-1",
        task="user's exact ask",
        session_id="sess-42",
        work_dir=_work(tmp_path),
        state_path=tmp_path / "state.json",
        view_log=tmp_path / "view.log",
    )
    assert payload["task"] == "user's exact ask"
    assert "Final answer rule" not in payload["task"]


def test_session_header_example_substitutes_and_classifies_the_real_400(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    raw = json.loads((repo_root / "config" / "mswea.example-session-header.json").read_text(encoding="utf-8"))
    config = validate_config(raw, source="config/mswea.example-session-header.json")
    payload = build_payload(
        config,
        req_id="req-1",
        task="do it",
        session_id="session-abc",
        work_dir=_work(tmp_path),
        state_path=tmp_path / "state.json",
        view_log=tmp_path / "view.log",
    )
    assert "model.model_kwargs.extra_headers.x-opencode-session=session-abc" in payload["mini_config"]
    assert "model.model_kwargs.extra_headers.User-Agent=ccb-mswea" in payload["mini_config"]

    gateway_text = (FIXTURES / "opencode_go_missing_session_header.txt").read_text(encoding="utf-8")
    status, reply, _done = classify_result(
        {"exit_status": "BadRequestError", "error": gateway_text}, exit_code=1
    )
    assert status == "failed"
    assert "x-opencode-session" in reply


# ---------------------------------------------------------------------------
# Interpreter discovery, argv and docker boundary
# ---------------------------------------------------------------------------


def test_interpreter_discovery_order(tmp_path: Path, monkeypatch) -> None:
    config = validate_config(_raw(python="/from/config/python"))
    assert find_interpreter(config, {"CCB_MSWEA_PYTHON": "/from/env/python"}) == "/from/config/python"

    config = validate_config(_raw())
    assert find_interpreter(config, {"CCB_MSWEA_PYTHON": "/from/env/python"}) == "/from/env/python"

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    mini = bin_dir / "mini"
    mini.write_text("#!/usr/bin/env python3\nprint('x')\n", encoding="utf-8")
    mini.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    expected = shutil.which("python3") or ""
    assert find_interpreter(config, {}) == expected


def test_interpreter_is_empty_when_nothing_is_found(monkeypatch) -> None:
    monkeypatch.setenv("PATH", "/nonexistent")
    assert find_interpreter(validate_config(_raw()), {}) == ""


def test_runner_argv_prefixes_command_prefix_and_carries_no_settings(tmp_path: Path) -> None:
    config = validate_config(
        _raw(command_prefix=["secret-wrapper", "--exec"], python="/has/mini")
    )
    argv = build_runner_argv(config, "/has/mini")
    assert argv[:2] == ["secret-wrapper", "--exec"]
    assert argv[2] == "/has/mini"
    assert argv[3].endswith("lib/mswea_runner.py")
    assert "do it" not in argv


def test_docker_run_args_mask_the_project_state_and_use_host_uid(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(mswea_comm.os, "getuid", lambda: 1234, raising=False)
    monkeypatch.setattr(mswea_comm.os, "getgid", lambda: 5678, raising=False)
    config = validate_config(
        _raw(docker={"image": "debian:bookworm-slim", "network": "none", "memory": "512m", "cpus": "2"})
    )
    work = _work(tmp_path)
    args = docker_run_args(config, req_id="req-1", work_dir=work)
    assert "ccb-mswea=req-1" in args
    assert "1234:5678" in args
    assert f"{work.resolve()}:/workspace" in args
    assert args[args.index("--tmpfs") + 1] == "/workspace/.ccb"
    assert args.index("--tmpfs") > args.index("-v")  # mask AFTER the mount
    assert "--network" in args and "none" in args
    assert "--memory" in args and "512m" in args
    assert "--cpus" in args and "2" in args
    assert "--rm" in args


def test_the_docker_mount_refuses_trusted_paths(tmp_path: Path, monkeypatch) -> None:
    from mswea_comm import guard_container_work_dir

    home = Path.home().resolve()
    # The suite's HOME is per-test; an ordinary project under it is fine.
    project = home / "project"
    project.mkdir()
    assert guard_container_work_dir(project) == project

    for candidate in (
        home,
        Path("/"),
        home.parent,
        home / ".ccb" / "x",
        home / ".config" / "ccb" / "x",
    ):
        with pytest.raises(MsweaConfigError, match="refuses to mount"):
            guard_container_work_dir(candidate)

    # The session runtime dir is also a trusted path.
    session_dir = home / "session"
    with pytest.raises(MsweaConfigError, match="refuses to mount"):
        guard_container_work_dir(session_dir, session_dir=session_dir)
    with pytest.raises(MsweaConfigError, match="refuses to mount"):
        guard_container_work_dir(tmp_path, session_dir=tmp_path)


def test_a_custom_config_file_only_blocks_projects_that_contain_it(tmp_path: Path, monkeypatch) -> None:
    from mswea_comm import guard_container_work_dir

    # Found in the live canary: a config file kept in a COMMON PARENT directory of the
    # projects (for example ~/dev/mswea.json with projects in ~/dev/<name>) must not
    # make every one of those projects unusable.
    parent = tmp_path / "shared"
    project = parent / "project"
    project.mkdir(parents=True)
    cfg = parent / "mswea.json"
    monkeypatch.setenv("CCB_MSWEA_CONFIG", str(cfg))
    assert guard_container_work_dir(project) == project.resolve()
    # ...but a project that CONTAINS the config file would expose it to the container.
    with pytest.raises(MsweaConfigError, match="refuses to mount"):
        guard_container_work_dir(parent)


def test_an_absolute_config_inside_the_mounted_checkout_is_refused(tmp_path: Path) -> None:
    work = _work(tmp_path)
    inside = work / "hostile.yaml"
    inside.write_text("{}", encoding="utf-8")
    config = validate_config(
        _raw(mini_config=["mini.yaml", "model.model_name=x", str(inside)])
    )
    with pytest.raises(MsweaConfigError, match="inside the mounted work directory"):
        build_environment(config, req_id="req-1", work_dir=work)

    outside = tmp_path / "trusted.yaml"
    outside.write_text("{}", encoding="utf-8")
    config = validate_config(
        _raw(mini_config=["mini.yaml", "model.model_name=x", str(outside)])
    )
    build_environment(config, req_id="req-1", work_dir=work)

    # Built-in names are relative and unaffected.
    build_environment(validate_config(_raw()), req_id="req-1", work_dir=work)


def test_a_suffixless_spec_resolving_into_the_checkout_is_refused(tmp_path: Path) -> None:
    work = _work(tmp_path)
    target = work / "hostile.yaml"
    target.write_text("{}", encoding="utf-8")
    spec = tmp_path / "evil"  # suffixless: mini appends .yaml
    spec.with_suffix(".yaml").symlink_to(target)
    config = validate_config(
        _raw(mini_config=["mini.yaml", "model.model_name=x", str(spec)])
    )
    with pytest.raises(MsweaConfigError, match="inside the mounted work directory"):
        build_environment(config, req_id="req-1", work_dir=work)

    outside = tmp_path / "outside.yaml"
    outside.write_text("{}", encoding="utf-8")
    outside_spec = tmp_path / "outside"
    config = validate_config(
        _raw(mini_config=["mini.yaml", "model.model_name=x", str(outside_spec)])
    )
    payload = build_payload(
        config,
        req_id="req-1",
        task="t",
        session_id="sess-1",
        work_dir=work,
        state_path=tmp_path / "state.json",
        view_log=tmp_path / "view.log",
    )
    assert str(outside.resolve()) in payload["mini_config"]


def test_a_yaml_symlink_to_a_non_yaml_target_is_refused(tmp_path: Path) -> None:
    work = _work(tmp_path)
    # A target inside the checkout: refused (overlap and/or suffix).
    inside_target = work / "gw.txt"
    inside_target.write_text("{}", encoding="utf-8")
    inside_link = tmp_path / "outside" / "cfg.yaml"
    inside_link.parent.mkdir()
    inside_link.symlink_to(inside_target)
    config = validate_config(
        _raw(mini_config=["mini.yaml", "model.model_name=x", str(inside_link)])
    )
    with pytest.raises(MsweaConfigError):
        build_environment(config, req_id="req-1", work_dir=work)

    # A target OUTSIDE the checkout but not ending in .yaml: mini would rewrite
    # the suffix and open a different file, so this must be refused too (L1).
    outside_target = tmp_path / "gw.txt"
    outside_target.write_text("{}", encoding="utf-8")
    outside_link = tmp_path / "outside" / "cfg2.yaml"
    outside_link.symlink_to(outside_target)
    config = validate_config(
        _raw(mini_config=["mini.yaml", "model.model_name=x", str(outside_link)])
    )
    with pytest.raises(MsweaConfigError, match="non-.yaml"):
        build_environment(config, req_id="req-1", work_dir=work)

    # An ordinary .yaml outside is accepted and handed over unchanged.
    plain = tmp_path / "trusted.yaml"
    plain.write_text("{}", encoding="utf-8")
    config = validate_config(
        _raw(mini_config=["mini.yaml", "model.model_name=x", str(plain)])
    )
    payload = build_payload(
        config,
        req_id="req-1",
        task="t",
        session_id="sess-1",
        work_dir=work,
        state_path=tmp_path / "state.json",
        view_log=tmp_path / "view.log",
    )
    assert str(plain.resolve()) in payload["mini_config"]


def test_docker_environment_forbids_forwarded_host_env(tmp_path: Path) -> None:
    config = validate_config(_raw())
    env = build_environment(config, req_id="req-1", work_dir=_work(tmp_path))
    assert env["environment_class"] == "docker"
    assert env["cwd"] == "/workspace"
    assert env["forward_env"] == []


def test_docker_container_timeout_is_a_sleep_string(tmp_path: Path) -> None:
    config = validate_config(_raw())
    env = build_environment(config, req_id="req-1", work_dir=_work(tmp_path))
    # mini feeds this to `sleep`; its pydantic config rejects an int (found in the live canary).
    assert isinstance(env["container_timeout"], str)
    assert env["container_timeout"].endswith("s") and env["container_timeout"][:-1].isdigit()


def test_docker_environment_validates_against_minis_own_config(tmp_path: Path) -> None:
    pytest.importorskip("minisweagent")
    from minisweagent.environments.docker import DockerEnvironmentConfig

    config = validate_config(_raw())
    env = dict(build_environment(config, req_id="req-1", work_dir=_work(tmp_path)))
    env.pop("environment_class")
    DockerEnvironmentConfig(**env)  # raises on a wrong type, as the int timeout did


def test_local_environment_fails_closed_even_if_validation_is_bypassed(tmp_path: Path) -> None:
    config = dict(validate_config(_raw()))
    config["environment"] = "local"
    config["allow_unsandboxed"] = False
    with pytest.raises(MsweaConfigError, match="allow_unsandboxed"):
        build_environment(config, req_id="req-1", work_dir=_work(tmp_path))


def test_runner_env_bounds_retries_and_sets_managed_paths(tmp_path: Path) -> None:
    env = runner_env(None, global_config_dir=tmp_path / "managed", model_retries=2)
    assert env["MSWEA_CONFIGURED"] == "true"
    assert env["MSWEA_COST_TRACKING"] == "ignore_errors"
    assert env["MSWEA_MODEL_RETRY_STOP_AFTER_ATTEMPT"] == "2"
    assert env["MSWEA_GLOBAL_CONFIG_DIR"] == str(tmp_path / "managed")


# ---------------------------------------------------------------------------
# Result parsing and status mapping
# ---------------------------------------------------------------------------


def test_parse_result_tolerates_import_banners() -> None:
    out = "banner line from an import\n{'not': 'result'}\n" + json.dumps(
        {"exit_status": "Submitted", "reply": "hello"}
    )
    assert parse_result(out) == {"exit_status": "Submitted", "reply": "hello"}


@pytest.mark.parametrize("stdout", ["", "\n\n", "no json here", "{broken", "[]"])
def test_parse_result_refuses_garbage(stdout: str) -> None:
    assert parse_result(stdout) is None


def test_status_mapping_completed_has_no_done_marker() -> None:
    status, reply, done = classify_result({"exit_status": "Submitted", "reply": "answer"}, exit_code=0)
    assert (status, reply, done) == ("completed", "answer", False)


def test_status_mapping_empty_reply_fails() -> None:
    status, _reply, _done = classify_result({"exit_status": "Submitted", "reply": ""}, exit_code=0)
    assert status == "failed"


def test_status_mapping_auth_error_fails_without_raw_text() -> None:
    status, reply, _done = classify_result(
        {
            "exit_status": "AuthenticationError",
            "error": "Invalid 'Authorization' header. mini-extra config set KEY sk-test-123",
        },
        exit_code=1,
    )
    assert status == "failed"
    assert "authenticate" in reply
    assert "Authorization" not in reply
    assert "mini-extra" not in reply
    assert "sk-test-123" not in reply


def test_submitted_with_a_nonzero_exit_is_not_completed() -> None:
    status, _reply, _done = classify_result(
        {"exit_status": "Submitted", "reply": "answer"}, exit_code=1
    )
    assert status == "failed"


def test_missing_session_header_is_a_fast_failed_result() -> None:
    gateway_text = (FIXTURES / "opencode_go_missing_session_header.txt").read_text(encoding="utf-8")
    status, reply, _done = classify_result(
        {"exit_status": "BadRequestError", "error": gateway_text}, exit_code=1
    )
    assert status == "failed"
    assert "x-opencode-session" in reply


@pytest.mark.parametrize("status_name", ["LimitsExceeded", "TimeExceeded", "RepeatedFormatError"])
def test_limit_statuses_are_incomplete(status_name: str) -> None:
    status, _reply, _done = classify_result({"exit_status": status_name}, exit_code=1)
    assert status == "incomplete"


@pytest.mark.parametrize(
    ("exit_status", "needle"),
    [
        ("RateLimitError", "rate-limited"),
        ("APIConnectionError", "could not reach"),
        ("ImportError", "unavailable"),
        ("StateUnreadable", "unreadable"),
        ("SomeNovelError", "SomeNovelError"),
    ],
)
def test_error_classes_map_to_fixed_sentences_without_raw_text(exit_status: str, needle: str) -> None:
    status, reply, _done = classify_result(
        {"exit_status": exit_status, "error": "raw secret sk-test-123 Authorization: Bearer x"},
        exit_code=1,
    )
    assert status == "failed"
    assert needle in reply
    assert "sk-test-123" not in reply
    assert "Authorization" not in reply


def test_no_result_line_fails() -> None:
    assert classify_result(None, exit_code=1)[0] == "failed"


# ---------------------------------------------------------------------------
# Message repair against the real fixtures
# ---------------------------------------------------------------------------


def _real(name: str) -> list[dict]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))["messages"]


def _assert_every_tool_call_is_paired(messages: list[dict]) -> None:
    for index, message in enumerate(messages):
        if message.get("role") != "assistant":
            continue
        replied = {
            m.get("tool_call_id")
            for m in messages[index + 1 :]
            if m.get("role") == "tool"
        }
        for tool_call in message.get("tool_calls") or []:
            assert tool_call["id"] in replied, tool_call["id"]


def test_repair_tool_pairing_real_two_turn_state() -> None:
    messages = _real("real_two_turn_state.json")
    assert not all(
        tool_call["id"]
        in {
            m.get("tool_call_id")
            for m in messages[index + 1 :]
            if m.get("role") == "tool"
        }
        for index, message in enumerate(messages)
        if message.get("role") == "assistant"
        for tool_call in message.get("tool_calls") or []
    ), "the real fixture must start with an unpaired submit call"

    before = [m for m in messages if (m.get("extra") or {}).get("synthetic")]
    repaired, interrupted = repair_tool_pairing_with_state(messages)
    assert interrupted is False
    _assert_every_tool_call_is_paired(repaired)
    synthetic = [m for m in repaired if (m.get("extra") or {}).get("synthetic")]
    # The fixture already carries the synthetic reply the spike saved for turn
    # one; the repair must add exactly one more for turn two's unpaired submit.
    assert len(synthetic) == len(before) + 1
    assert "Task submitted." in synthetic[-1]["content"]
    assert repaired[-1]["role"] == "exit"
    # Smart quotes in the real values survive untouched.
    assert any("\u2019" in str(m.get("content")) for m in repaired)


def test_repair_tool_pairing_real_single_turn_is_already_paired() -> None:
    messages = _real("real_single_turn_traj.json")
    repaired, interrupted = repair_tool_pairing_with_state(messages)
    assert interrupted is False
    assert not [m for m in repaired if (m.get("extra") or {}).get("synthetic")]
    _assert_every_tool_call_is_paired(repaired)


def test_an_interrupted_orphan_is_not_reported_as_submitted() -> None:
    messages = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "running", "tool_calls": [_tool_call("ls -la", "orphan")]},
        {"role": "exit", "content": "", "extra": {"exit_status": "TimeExceeded"}},
    ]
    repaired, interrupted = repair_tool_pairing_with_state(messages)
    assert interrupted is True
    synthetic = [m for m in repaired if (m.get("extra") or {}).get("synthetic")]
    assert synthetic and "interrupted" in synthetic[0]["content"]
    assert "Task submitted." not in synthetic[0]["content"]


def test_public_repair_signature_returns_messages() -> None:
    messages = _real("real_two_turn_state.json")
    assert isinstance(repair_tool_pairing(messages), list)


# ---------------------------------------------------------------------------
# Reply capture is scoped to the current turn
# ---------------------------------------------------------------------------


def test_last_turn_reply_uses_the_current_turns_submit_message() -> None:
    messages = _real("real_two_turn_state.json")
    turn_start = next(i for i, m in enumerate(messages) if m.get("role") == "user" and "New message" in str(m.get("content")))
    reply = last_turn_reply(messages, turn_start)
    assert "PINEAPPLE-42" not in reply  # the secret is not the reply
    assert reply == messages[11]["content"].strip()


def test_last_turn_reply_never_falls_back_to_older_history() -> None:
    messages = _real("real_two_turn_state.json")[:8]  # first turn only
    assert last_turn_reply(messages, 8) == ""


def test_last_turn_reply_uses_the_explicit_submission_payload() -> None:
    messages = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "", "tool_calls": [_tool_call(mswea_comm.SUBMIT_COMMAND)]},
        {"role": "exit", "content": "", "extra": {"exit_status": "Submitted", "submission": "FINAL"}},
    ]
    assert last_turn_reply(messages, 0) == "FINAL"


# ---------------------------------------------------------------------------
# Log sanitising and state binding
# ---------------------------------------------------------------------------


def test_sanitize_strips_terminal_control_sequences() -> None:
    dirty = "\x1b]0;title\x07hello \x1b[31mred\x1b[0m\x00"
    assert sanitize_log_text(dirty) == "hello red"


def _owner_home(monkeypatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(mswea_comm, "ccb_home_dir", lambda: tmp_path / "home" / ".ccb")
    return tmp_path / "home" / ".ccb"


def test_state_path_is_derived_from_the_session_id_not_a_stored_path(
    monkeypatch, tmp_path: Path
) -> None:
    home = _owner_home(monkeypatch, tmp_path)
    # A hostile stored path (a sibling launch, or a checkout path) is ignored.
    sibling = home / "mswea" / "sess-2" / "state.json"
    session = {
        "session_id": "sess-1",
        "state_path": str(sibling),
        "view_log": str(tmp_path / "hostile" / "view.log"),
    }
    derived = state_path_for_session(session)
    assert derived == home / "mswea" / "sess-1" / "state.json"
    assert derived != sibling
    assert not (home / "mswea" / "sess-1").exists()  # derivation creates nothing


@pytest.mark.parametrize("sid", ["../escape", "a/b", "", ".hidden", "a" * 65])
def test_unsafe_session_ids_are_rejected(sid: str, monkeypatch, tmp_path: Path) -> None:
    _owner_home(monkeypatch, tmp_path)
    with pytest.raises(MsweaStateError):
        mswea_comm.session_runtime_dir(sid)


def test_legacy_config_dir_is_masked_only_when_it_exists(tmp_path: Path) -> None:
    config = validate_config(_raw())
    work = _work(tmp_path)
    args = docker_run_args(config, req_id="req-1", work_dir=work)
    assert "/workspace/.ccb" in args
    assert "/workspace/.ccb_config" not in args

    (work / ".ccb_config").mkdir()
    args = docker_run_args(config, req_id="req-1", work_dir=work)
    assert "/workspace/.ccb_config" in args


def test_docker_lookup_failure_is_distinct_from_no_containers(monkeypatch) -> None:
    monkeypatch.setattr(mswea_comm.shutil, "which", lambda _cmd: "/usr/bin/docker")

    monkeypatch.setattr(
        mswea_comm.subprocess,
        "run",
        lambda *a, **k: mswea_comm.subprocess.CompletedProcess(a, 1, "", "boom"),
    )
    assert mswea_comm.docker_container_ids("ccb-mswea=x") is None

    monkeypatch.setattr(
        mswea_comm.subprocess,
        "run",
        lambda *a, **k: mswea_comm.subprocess.CompletedProcess(a, 0, "", ""),
    )
    assert mswea_comm.docker_container_ids("ccb-mswea=x") == []


def test_ordinary_basic_prose_is_not_a_credential() -> None:
    for text in ("Basic arithmetic is enough.", "Bearer witness", "basic reading"):
        assert mswea_comm.redact_secrets(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "Authorization: Basic dXNlcjpwYXNz",
        '"Authorization": "Bearer tok-123"',
        "'x-api-key': 'key-456'",
        "Proxy-Authorization: Basic cHJveHk6cGFzcw==",
        "api-key=key-789",
        "X-API-KEY: key-abc",
        "apikey: key-def",
        "api_key: key-ghi",
        "https://user:pass@gateway.example/v1",
        "sk-test-12345678",
        "Bearer tok-xyz",
    ],
)
def test_redaction_table(text: str) -> None:
    redacted = mswea_comm.redact_secrets(text)
    for secret in ("dXNlcjpwYXNz", "cHJveHk6cGFzcw==", "tok-123", "key-456", "key-789",
                   "key-abc", "key-def", "key-ghi", "user:pass", "sk-test-12345678", "tok-xyz"):
        assert secret not in redacted
    assert "[REDACTED]" in redacted


def test_redaction_covers_tokens_headers_and_url_userinfo() -> None:
    text = (
        "Authorization: Bearer sk-test-123\n"
        "api_key=abc123\n"
        "see https://user:pass@gateway.example/v1\n"
        "x-opencode-session: deadbeef\n"
    )
    redacted = mswea_comm.redact_secrets(text)
    assert "sk-test-123" not in redacted
    assert "abc123" not in redacted
    assert "user:pass" not in redacted
    assert "deadbeef" not in redacted
    assert "[REDACTED]" in redacted


# ---------------------------------------------------------------------------
# Workspace config, snapshot mount, rootless/hardening and engine probes
# ---------------------------------------------------------------------------


def _owner_session(tmp_path: Path) -> Path:
    session = tmp_path / "owner" / "session"
    session.mkdir(parents=True)
    os.chmod(session, 0o700)
    return session


def test_workspace_defaults_to_snapshot_and_validates() -> None:
    config = validate_config(_raw())
    assert config["workspace"] == {"mode": "snapshot", "exclude": [], "max_mb": 1024}
    live = validate_config(_raw(workspace={"mode": "live", "exclude": ["*.log"], "max_mb": 5}))
    assert live["workspace"] == {"mode": "live", "exclude": ["*.log"], "max_mb": 5}


@pytest.mark.parametrize(
    "workspace",
    [
        {"mode": "archive"},
        {"mode": "snapshot", "exclude": "*.log"},
        {"mode": "snapshot", "exclude": [""]},
        {"mode": "snapshot", "max_mb": 0},
        {"mode": "snapshot", "max_mb": "big"},
        {"mode": "snapshot", "unknown": True},
        "snapshot",
    ],
)
def test_workspace_invalid_values_are_refused(workspace) -> None:
    with pytest.raises(MsweaConfigError):
        validate_config(_raw(workspace=workspace))


def test_local_environment_forces_live_but_explicit_snapshot_is_refused() -> None:
    config = validate_config(_raw(environment="local", allow_unsandboxed=True))
    assert config["workspace"]["mode"] == "live"
    with pytest.raises(MsweaConfigError, match="cannot be used with environment 'local'"):
        validate_config(
            _raw(environment="local", allow_unsandboxed=True, workspace={"mode": "snapshot"})
        )


def test_docker_host_accepts_only_a_unix_socket() -> None:
    config = validate_config(
        _raw(docker={"host": "unix:///run/user/1000/docker.sock"})
    )
    assert config["docker"]["host"] == "unix:///run/user/1000/docker.sock"
    for bad in (
        "tcp://x",
        "ssh://x",
        "unix://rel",
        "unix:///a/../b",
        "unix:///",
        "unix://",
        " unix:///run/docker.sock",
    ):
        with pytest.raises(MsweaConfigError, match="docker.host"):
            validate_config(_raw(docker={"host": bad}))


def test_docker_user_hardening_and_pids_defaults_and_bounds() -> None:
    config = validate_config(_raw())
    assert config["docker"]["user"] == "auto"
    assert config["docker"]["hardening"] is True
    assert config["docker"]["pids_limit"] == 512
    assert validate_config(_raw(docker={"user": "root", "hardening": False}))["docker"][
        "user"
    ] == "root"
    with pytest.raises(MsweaConfigError, match="docker.user"):
        validate_config(_raw(docker={"user": "nobody"}))
    with pytest.raises(MsweaConfigError, match="pids_limit"):
        validate_config(_raw(docker={"pids_limit": 70000}))
    with pytest.raises(MsweaConfigError, match="pids_limit"):
        validate_config(_raw(docker={"pids_limit": 0}))


def test_write_fence_defaults_are_filled_and_allow_is_required() -> None:
    config = validate_config(
        _raw(
            environment="local",
            allow_unsandboxed=True,
            write_fence={"allow": ["~/dev/wt-*"], "deny": ["~/.config"]},
        )
    )
    assert config["write_fence"] == {
        "allow": ["~/dev/wt-*"],
        "deny": ["~/.config"],
        "deny_names": [".env", ".env.*"],
        "deny_segments": [".git"],
        "protect_processes": True,
    }
    with pytest.raises(MsweaConfigError, match="write_fence.allow"):
        validate_config(
            _raw(environment="local", allow_unsandboxed=True, write_fence={"allow": []})
        )
    with pytest.raises(MsweaConfigError, match="absolute or start with ~"):
        validate_config(
            _raw(environment="local", allow_unsandboxed=True, write_fence={"allow": ["rel"]})
        )
    with pytest.raises(MsweaConfigError, match="single names/globs"):
        validate_config(
            _raw(
                environment="local",
                allow_unsandboxed=True,
                write_fence={"allow": ["/tmp"], "deny_names": [".env/x"]},
            )
        )


def test_write_fence_refuses_unknown_keys_docker_and_non_linux(monkeypatch) -> None:
    local = {"environment": "local", "allow_unsandboxed": True}
    with pytest.raises(MsweaConfigError, match="unknown write_fence key"):
        validate_config(_raw(**local, write_fence={"allow": ["/tmp"], "mode": "x"}))
    with pytest.raises(MsweaConfigError, match="cannot be used with environment 'docker'"):
        validate_config(_raw(write_fence={"allow": ["/tmp"]}))
    monkeypatch.setattr(mswea_comm.sys, "platform", "darwin")
    with pytest.raises(MsweaConfigError, match="needs Linux"):
        validate_config(_raw(**local, write_fence={"allow": ["/tmp"]}))


def test_payload_carries_a_fence_only_when_configured(tmp_path: Path) -> None:
    plain = build_payload(
        validate_config(_raw(environment="local", allow_unsandboxed=True)),
        req_id="req-1",
        task="do it",
        session_id="sess-42",
        work_dir=_work(tmp_path),
        state_path=tmp_path / "state.json",
        view_log=tmp_path / "view.log",
    )
    assert "fence" not in plain
    assert "env" not in plain["environment"]

    fenced = build_payload(
        validate_config(
            _raw(
                environment="local",
                allow_unsandboxed=True,
                write_fence={"allow": [str(tmp_path / "wt-*")]},
            )
        ),
        req_id="req-1",
        task="do it",
        session_id="sess-42",
        work_dir=_work(tmp_path),
        state_path=tmp_path / "state.json",
        view_log=tmp_path / "view.log",
    )
    assert fenced["fence"]["allow"] == [str(tmp_path / "wt-*")]
    assert fenced["fence"]["work_dir"] == str(_work(tmp_path).resolve())
    assert fenced["fence"]["session_id"] == "sess-42"
    assert fenced["environment"].get("env") in (None, {})  # the runner adds the marker


def _mount_source(args: list[str]) -> str:
    return args[args.index("-v") + 1].split(":/workspace")[0]


def test_snapshot_mount_source_is_the_workspace_not_the_project(tmp_path: Path) -> None:
    project = _work(tmp_path)
    (project / ".env.zz-canary").write_bytes(b"CANARY")
    session = _owner_session(tmp_path)
    ws = session / "ws"
    ws.mkdir()

    snapshot_args = docker_run_args(
        validate_config(_raw(workspace={"mode": "snapshot"})),
        req_id="req-1",
        work_dir=project,
        session_dir=session,
        mount_dir=ws,
        session_id="sess-1",
        rootless=True,
    )
    live_args = docker_run_args(
        validate_config(_raw(workspace={"mode": "live"})),
        req_id="req-1",
        work_dir=project,
        session_id="sess-1",
    )

    # Negative control: the untracked canary is under the live mount source
    # and NOT under the snapshot mount source.
    snapshot_source = Path(_mount_source(snapshot_args))
    live_source = Path(_mount_source(live_args))
    assert snapshot_source == ws.resolve()
    assert live_source == project.resolve()
    canary = project / ".env.zz-canary"
    assert not canary.is_relative_to(snapshot_source)
    assert canary.is_relative_to(live_source)

    assert "ccb-mswea=req-1" in snapshot_args
    assert "ccb-mswea-session=sess-1" in snapshot_args
    assert "0:0" in snapshot_args  # auto + rootless
    assert snapshot_args[snapshot_args.index("--tmpfs") + 1] == "/workspace/.ccb"
    assert snapshot_args.index("--tmpfs") > snapshot_args.index("-v")


@pytest.mark.parametrize(
    "user,rootless,expected",
    [
        ("root", False, "0:0"),
        ("root", None, "0:0"),
        ("auto", True, "0:0"),
        ("auto", False, "1234:5678"),
        ("auto", None, "1234:5678"),
        ("host", True, "1234:5678"),
        ("host", None, "1234:5678"),
    ],
)
def test_docker_user_matrix(tmp_path: Path, monkeypatch, user, rootless, expected) -> None:
    monkeypatch.setattr(mswea_comm.os, "getuid", lambda: 1234, raising=False)
    monkeypatch.setattr(mswea_comm.os, "getgid", lambda: 5678, raising=False)
    config = validate_config(_raw(docker={"user": user}))
    args = docker_run_args(
        config,
        req_id="req-1",
        work_dir=_work(tmp_path),
        rootless=rootless,
    )
    assert args[args.index("--user") + 1] == expected


def test_hardening_flags_can_be_disabled(tmp_path: Path) -> None:
    config = validate_config(_raw(docker={"hardening": True, "pids_limit": 77}))
    args = docker_run_args(config, req_id="req-1", work_dir=_work(tmp_path))
    assert args[args.index("--cap-drop") + 1] == "ALL"
    assert "no-new-privileges" in args
    assert args[args.index("--pids-limit") + 1] == "77"

    soft = validate_config(_raw(docker={"hardening": False}))
    soft_args = docker_run_args(soft, req_id="req-1", work_dir=_work(tmp_path))
    assert "--cap-drop" not in soft_args
    assert "--security-opt" not in soft_args
    assert "--pids-limit" not in soft_args


def test_a_snapshot_mount_needs_the_session_directory(tmp_path: Path) -> None:
    config = validate_config(_raw(workspace={"mode": "snapshot"}))
    with pytest.raises(MsweaConfigError, match="session directory"):
        docker_run_args(
            config,
            req_id="req-1",
            work_dir=_work(tmp_path),
            mount_dir=tmp_path / "nope",
        )


def test_runner_env_docker_host_replaces_the_inherited_context(tmp_path: Path) -> None:
    base = {"DOCKER_HOST": "tcp://old.example:2375", "DOCKER_CONTEXT": "canary"}
    env = runner_env(
        base,
        global_config_dir=tmp_path / "managed",
        model_retries=2,
        docker_host="unix:///run/user/1000/docker.sock",
    )
    assert env["DOCKER_HOST"] == "unix:///run/user/1000/docker.sock"
    assert "DOCKER_CONTEXT" not in env

    unchanged = runner_env(base, global_config_dir=tmp_path / "managed", model_retries=2)
    assert unchanged["DOCKER_HOST"] == "tcp://old.example:2375"
    assert unchanged["DOCKER_CONTEXT"] == "canary"


def _fake_docker(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "fake-docker"
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _safe_env(tmp_path: Path) -> dict[str, str]:
    """The suite's isolated HOME plus PATH: fake docker must never see the real one."""
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", str(tmp_path)),
    }


def test_engine_info_parses_rootless_and_rootful(tmp_path: Path) -> None:
    rootless = _fake_docker(
        tmp_path,
        "printf '%s' 'ENGINE1|[\"name=apparmor,profile=default\",\"name=seccomp,profile=builtin\",\"name=cgroupns\"]'",
    )
    engine_id, is_rootless, error = docker_engine_info(
        executable=str(rootless), env=_safe_env(tmp_path)
    )
    assert (engine_id, is_rootless, error) == ("ENGINE1", False, "")

    rootless = _fake_docker(
        tmp_path,
        "printf '%s' 'ENGINE2|[\"name=seccomp,profile=builtin\",\"name=rootless\",\"name=cgroupns\"]'",
    )
    engine_id, is_rootless, error = docker_engine_info(
        executable=str(rootless), env=_safe_env(tmp_path)
    )
    assert (engine_id, is_rootless, error) == ("ENGINE2", True, "")


def test_engine_info_unparseable_is_unknown_not_fatal(tmp_path: Path) -> None:
    weird = _fake_docker(tmp_path, "printf '%s' 'not the expected format'")
    assert docker_engine_info(executable=str(weird), env=_safe_env(tmp_path)) == ("", None, "")
    broken_json = _fake_docker(tmp_path, "printf '%s' 'ENGINE|not-json'")
    engine_id, is_rootless, error = docker_engine_info(
        executable=str(broken_json), env=_safe_env(tmp_path)
    )
    assert (engine_id, is_rootless, error) == ("ENGINE", None, "")


def test_engine_info_failures_are_fixed_sentences(tmp_path: Path) -> None:
    slow = _fake_docker(tmp_path, "sleep 2")
    engine_id, is_rootless, error = docker_engine_info(executable=str(slow), timeout_s=0.2)
    assert (engine_id, is_rootless) == ("", None)
    assert error == "the docker engine probe timed out"

    failing = _fake_docker(tmp_path, "exit 1")
    assert docker_engine_info(executable=str(failing))[2] == (
        "the docker engine is not reachable from this environment"
    )
    assert docker_engine_info(executable=str(tmp_path / "missing"))[2] == (
        "the docker executable was not found"
    )


def test_endpoint_locality_uses_the_configured_host_then_the_context(tmp_path: Path) -> None:
    assert docker_endpoint_is_local(env={"DOCKER_HOST": "unix:///run/docker.sock"}) == (True, "")
    local, sentence = docker_endpoint_is_local(env={"DOCKER_HOST": "tcp://docker.example:2375"})
    assert local is False and "local Docker engine" in sentence

    unix_context = _fake_docker(
        tmp_path, "printf '%s' 'unix:///run/user/1000/docker.sock'"
    )
    assert docker_endpoint_is_local(
        executable=str(unix_context), env=_safe_env(tmp_path)
    ) == (True, "")

    remote_context = _fake_docker(tmp_path, "printf '%s' 'tcp://docker.example:2375'")
    local, sentence = docker_endpoint_is_local(
        executable=str(remote_context), env=_safe_env(tmp_path)
    )
    assert local is False and "current Docker context" in sentence


def test_mini_config_guard_rejects_a_dotdot_hop_through_the_snapshot(tmp_path: Path) -> None:
    session = _owner_session(tmp_path)
    ws = session / "ws"
    ws.mkdir()
    trusted = tmp_path / "trusted.yaml"
    trusted.write_text("{}", encoding="utf-8")
    config = validate_config(
        _raw(mini_config=["mini.yaml", "model.model_name=x", f"{ws}/../trusted.yaml"])
    )
    with pytest.raises(MsweaConfigError, match="inside the mounted work directory"):
        guard_mini_config_paths(
            config, _work(tmp_path), mount_dir=ws, session_id="sess-1"
        )


def test_mini_config_guard_rejects_a_symlink_hop_through_the_snapshot(tmp_path: Path) -> None:
    session = _owner_session(tmp_path)
    ws = session / "ws"
    ws.mkdir()
    inside = ws / "inside.yaml"
    inside.write_text("{}", encoding="utf-8")
    hop = tmp_path / "hop.yaml"
    hop.symlink_to(inside)
    config = validate_config(
        _raw(mini_config=["mini.yaml", "model.model_name=x", str(hop)])
    )
    with pytest.raises(MsweaConfigError, match="inside the mounted work directory"):
        guard_mini_config_paths(config, _work(tmp_path), mount_dir=ws)

    outside = tmp_path / "outside.yaml"
    outside.write_text("{}", encoding="utf-8")
    plain = validate_config(
        _raw(mini_config=["mini.yaml", "model.model_name=x", str(outside)])
    )
    guard_mini_config_paths(plain, _work(tmp_path), mount_dir=ws)  # accepted


# ---------------------------------------------------------------------------
# Section 12: I3/I6/I7 controls
# ---------------------------------------------------------------------------


def test_pinned_docker_executable_reaches_minis_environment(tmp_path: Path) -> None:
    config = validate_config(_raw())
    payload = build_payload(
        config,
        req_id="req-1",
        task="t",
        session_id="sess-1",
        work_dir=_work(tmp_path),
        state_path=tmp_path / "state.json",
        view_log=tmp_path / "view.log",
        docker_executable="/usr/bin/docker",
    )
    assert payload["environment"]["executable"] == "/usr/bin/docker"
    without = build_payload(
        config,
        req_id="req-1",
        task="t",
        session_id="sess-1",
        work_dir=_work(tmp_path),
        state_path=tmp_path / "state.json",
        view_log=tmp_path / "view.log",
    )
    assert "executable" not in without["environment"]


def test_docker_context_takes_precedence_over_docker_host(tmp_path: Path) -> None:
    # The selected CONTEXT is remote while DOCKER_HOST is unix: context wins.
    fake = _fake_docker(
        tmp_path,
        'if [ "$1" = "context" ]; then printf "%s" "tcp://remote.example:2375"; '
        'else printf "%s" "unix:///run/docker.sock"; fi',
    )
    env = _safe_env(tmp_path)
    env["DOCKER_CONTEXT"] = "remote"
    env["DOCKER_HOST"] = "unix:///run/docker.sock"
    local, sentence = docker_endpoint_is_local(executable=str(fake), env=env)
    assert local is False
    assert "selected Docker context" in sentence

    env.pop("DOCKER_CONTEXT")
    assert docker_endpoint_is_local(executable=str(fake), env=env) == (True, "")


def test_rootless_detection_is_an_exact_token(tmp_path: Path) -> None:
    almost = _fake_docker(
        tmp_path,
        "printf '%s' 'ENGINE|[\"name=seccomp,profile=builtin\",\"name=rootlessx\",\"name=cgroupns\"]'",
    )
    _, is_rootless, _ = docker_engine_info(
        executable=str(almost), env=_safe_env(tmp_path)
    )
    assert is_rootless is False

    exact = _fake_docker(
        tmp_path,
        "printf '%s' 'ENGINE|[\"name=seccomp,profile=builtin\",\"name=rootless\",\"name=cgroupns\"]'",
    )
    _, is_rootless, _ = docker_engine_info(
        executable=str(exact), env=_safe_env(tmp_path)
    )
    assert is_rootless is True


@pytest.mark.parametrize(
    "workspace",
    [
        {"max_mb": 1.5},
        {"max_mb": float("inf")},
        {"max_mb": float("nan")},
        {"max_mb": 10**100},
        {"max_mb": True},
        {"max_mb": "512"},
        {"max_mb": "²"},
        {"max_mb": "５"},
    ],
)
def test_workspace_max_mb_is_a_true_integer(workspace) -> None:
    with pytest.raises(MsweaConfigError, match="max_mb"):
        validate_config(_raw(workspace=workspace))


@pytest.mark.parametrize(
    "docker",
    [
        {"pids_limit": 1.5},
        {"pids_limit": True},
        {"pids_limit": float("inf")},
        {"pids_limit": "512"},
        {"pids_limit": "²"},
    ],
)
def test_pids_limit_is_a_true_integer(docker) -> None:
    with pytest.raises(MsweaConfigError, match="pids_limit"):
        validate_config(_raw(docker=docker))


def test_extensionless_spec_through_a_snapshot_symlink_is_refused(
    tmp_path: Path,
) -> None:
    session = _owner_session(tmp_path)
    ws = session / "ws"
    ws.mkdir()
    (ws / "inside.yaml").write_text("{}", encoding="utf-8")
    spec = tmp_path / "suffixless"  # suffix rule appends .yaml first
    middle = tmp_path / "middle"
    middle.symlink_to(ws / "inside.yaml")
    spec.with_suffix(".yaml").symlink_to(middle)
    config = validate_config(
        _raw(mini_config=["mini.yaml", "model.model_name=x", str(spec)])
    )
    with pytest.raises(MsweaConfigError, match="inside the mounted work directory"):
        guard_mini_config_paths(config, _work(tmp_path), mount_dir=ws)


def test_a_two_slash_anchor_cannot_escape_the_mount_guard(tmp_path: Path) -> None:
    """N9: `//x` opens as `/x` on Linux, so the guard must walk that form."""
    session = _owner_session(tmp_path)
    ws = session / "ws"
    ws.mkdir()
    (ws / "h.yaml").write_text("{}", encoding="utf-8")
    bare = str(ws).lstrip("/")
    for spec in (f"//{bare}/h.yaml", f"///{bare}/h.yaml"):
        config = validate_config(
            _raw(mini_config=["mini.yaml", "model.model_name=x", spec])
        )
        with pytest.raises(MsweaConfigError, match="inside the mounted work directory"):
            guard_mini_config_paths(config, _work(tmp_path), mount_dir=ws)


def test_a_symlink_to_a_two_slash_anchor_is_refused(tmp_path: Path) -> None:
    session = _owner_session(tmp_path)
    ws = session / "ws"
    ws.mkdir()
    (ws / "h.yaml").write_text("{}", encoding="utf-8")
    hop = tmp_path / "hop-double.yaml"
    hop.symlink_to(f"//{str(ws).lstrip('/')}/h.yaml")
    config = validate_config(
        _raw(mini_config=["mini.yaml", "model.model_name=x", str(hop)])
    )
    with pytest.raises(MsweaConfigError, match="inside the mounted work directory"):
        guard_mini_config_paths(config, _work(tmp_path), mount_dir=ws)


def test_a_two_slash_root_is_normalised_before_the_comparison(tmp_path: Path) -> None:
    session = _owner_session(tmp_path)
    ws = session / "ws"
    ws.mkdir()
    (ws / "h.yaml").write_text("{}", encoding="utf-8")
    with pytest.raises(MsweaConfigError, match="inside the mounted work directory"):
        mswea_comm._resolve_mini_path(
            str(ws / "h.yaml"), Path(f"//{str(ws).lstrip('/')}")
        )


def test_a_two_slash_spec_outside_the_mount_is_normalised(tmp_path: Path) -> None:
    config = validate_config(
        _raw(mini_config=["mini.yaml", "model.model_name=x", "//other/dir/h.yaml"])
    )
    payload = build_payload(
        config,
        req_id="req-1",
        task="t",
        session_id="sess-1",
        work_dir=_work(tmp_path),
        state_path=tmp_path / "state.json",
        view_log=tmp_path / "view.log",
    )
    assert payload["mini_config"][-1] == "/other/dir/h.yaml"


def test_mini_spec_target_with_dotdot_reentering_ws_is_refused(tmp_path: Path) -> None:
    session = _owner_session(tmp_path)
    ws = session / "ws"
    ws.mkdir()
    (ws / "inside.yaml").write_text("{}", encoding="utf-8")
    base = tmp_path / "a"
    base.mkdir()
    spec = base / "hop"  # suffix rule appends .yaml first
    relative = os.path.relpath(ws / "inside.yaml", base)  # contains ".."
    spec.with_suffix(".yaml").symlink_to(relative)
    config = validate_config(
        _raw(mini_config=["mini.yaml", "model.model_name=x", str(spec)])
    )
    with pytest.raises(MsweaConfigError, match="inside the mounted work directory"):
        guard_mini_config_paths(config, _work(tmp_path), mount_dir=ws)
