# This repo puts lib/ on sys.path at runtime (test/conftest.py).
# pyright: reportMissingImports=false
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import ClassVar

import mswea_comm
import pytest
from mswea_comm import runner_lock_held
from mswea_runner import (
    StateUnreadable,
    acquire_runner_lock,
    load_prior_messages,
    release_runner_locks,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
LIB = REPO_ROOT / "lib"
FIXTURES = Path(__file__).parent / "fixtures" / "mswea"

MINI_AVAILABLE = importlib.util.find_spec("minisweagent") is not None
SUBMIT = mswea_comm.SUBMIT_COMMAND


@pytest.fixture(autouse=True)
def _drop_in_process_runner_locks():
    """G6: the module holder keeps fds until process exit; tests release them."""
    yield
    release_runner_locks()


def _payload(tmp_path: Path) -> dict:
    return {
        "task": "say hello",
        "session_id": "sess-1",
        "state_path": str(tmp_path / ".ccb" / "mswea" / "sess-1" / "state.json"),
        "cwd": str(tmp_path),
        "view_log": str(tmp_path / ".ccb" / "mswea" / "sess-1" / "view.log"),
        "mini_config": ["mini.yaml", "model.model_name=openai/test-model"],
        "environment": {"environment_class": "local", "cwd": str(tmp_path)},
        "agent": {"step_limit": 5, "wall_time_s": 60},
        "model_retries": 1,
    }


# ---------------------------------------------------------------------------
# Process contract (runs without the mini package installed)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(MINI_AVAILABLE, reason="the ImportError path needs an interpreter WITHOUT mini")
def test_missing_mini_fails_loud_with_one_json_line(tmp_path: Path) -> None:
    proc = subprocess.run(
        [sys.executable, str(LIB / "mswea_runner.py")],
        input=json.dumps(_payload(tmp_path)),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    assert parsed["exit_status"] == "ImportError"
    assert "mini-swe-agent" in parsed["error"]
    assert proc.returncode != 0


def test_the_version_gate_accepts_only_the_proven_2_4_line() -> None:
    from mswea_runner import _require_supported_mini

    _require_supported_mini("2.4.6", "2.4.")  # the proven version
    with pytest.raises(ImportError, match="2.4"):
        _require_supported_mini("2.5.0", "2.4.")
    with pytest.raises(ImportError, match="version"):
        _require_supported_mini("", "2.4.")


def test_garbage_stdin_is_a_reported_failure(tmp_path: Path) -> None:
    proc = subprocess.run(
        [sys.executable, str(LIB / "mswea_runner.py")],
        input="not json",
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    parsed = json.loads(proc.stdout.strip().splitlines()[-1])
    assert parsed["exit_status"] == "JSONDecodeError"
    assert proc.returncode != 0


def test_saved_state_is_loaded_and_truncation_is_loud(tmp_path: Path) -> None:
    messages = json.loads((FIXTURES / "real_two_turn_state.json").read_text(encoding="utf-8"))["messages"]
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"messages": messages}), encoding="utf-8")
    assert load_prior_messages(state) == messages

    assert load_prior_messages(tmp_path / "missing.json") is None

    broken = tmp_path / "broken.json"
    broken.write_text('{"messages": [', encoding="utf-8")
    with pytest.raises(StateUnreadable):
        load_prior_messages(broken)


# ---------------------------------------------------------------------------
# Resume, repair and reply capture against mini's built-in fake model
# ---------------------------------------------------------------------------

pytestmark_mini = pytest.mark.skipif(
    not MINI_AVAILABLE, reason="minisweagent is not installed for this interpreter"
)


def _call(command: str, index: int):
    from minisweagent.models.test_models import make_toolcall_output

    tool_calls = [
        {
            "id": f"call_{index}",
            "type": "function",
            "function": {"name": "bash", "arguments": json.dumps({"command": command})},
        }
    ]
    return make_toolcall_output(f"step {index}", tool_calls, [{"command": command, "tool_call_id": f"call_{index}"}])


def _mini_with(fake_model):
    from mswea_runner import _import_mini

    mini = dict(_import_mini())
    mini["get_model"] = lambda config: fake_model
    return mini


def _recording(outputs):
    from minisweagent.models.test_models import DeterministicToolcallModel

    class Recording:
        """Proxy that records every message list the agent sends to the model."""

        full: ClassVar[list] = []

        def __init__(self) -> None:
            self.inner = DeterministicToolcallModel(outputs=outputs)
            type(self).full = []

        def __getattr__(self, name):
            return getattr(self.inner, name)

        def query(self, messages, **_kwargs):
            type(self).full.append(json.loads(json.dumps(messages)))
            base_query = DeterministicToolcallModel.query
            return base_query(self.inner, messages)

    return Recording()


@pytestmark_mini
def test_resume_keeps_history_and_pairs_every_tool_call(tmp_path: Path) -> None:
    from mswea_runner import run_turn

    payload = _payload(tmp_path)
    state = Path(payload["state_path"])

    model1 = _recording([_call("echo one > a.txt", 1), _call(SUBMIT, 2)])
    first = run_turn(_mini_with(model1), payload)
    assert first["resumed"] is False
    assert first["exit_status"] == "Submitted"
    assert (tmp_path / "a.txt").exists()
    saved1 = json.loads(state.read_text(encoding="utf-8"))["messages"]

    model2 = _recording([_call("echo two > b.txt", 3), _call(SUBMIT, 4)])
    second = run_turn(_mini_with(model2), payload)
    assert second["resumed"] is True
    assert (tmp_path / "b.txt").exists()

    # The FIRST model call of turn two is the repaired history + follow-up.
    sent = type(model2).full[0]
    assert sent[-1]["role"] == "user"
    assert "New message from the user:" in str(sent[-1]["content"])
    for message in sent:
        if message.get("role") != "assistant":
            continue
        replied = {m.get("tool_call_id") for m in sent if m.get("role") == "tool"}
        for tool_call in message.get("tool_calls") or []:
            assert tool_call["id"] in replied, "an unpaired tool_call reaches the model"

    # The terminal `exit` row is dropped from what is replayed, and exactly one
    # exit row exists in the saved state afterwards.
    saved2 = json.loads(state.read_text(encoding="utf-8"))["messages"]
    assert [m.get("role") for m in saved2].count("exit") == 1
    assert saved2[-1]["role"] == "exit"
    # History prefix is preserved (minus the dropped exit row).
    assert [m.get("content") for m in saved2[: len(saved1) - 1]] == [m.get("content") for m in saved1[:-1]]


@pytestmark_mini
def test_real_fixture_history_is_repaired_before_the_model_sees_it(tmp_path: Path) -> None:
    from mswea_runner import run_turn

    payload = _payload(tmp_path)
    state = Path(payload["state_path"])
    state.parent.mkdir(parents=True)
    fixture = json.loads((FIXTURES / "real_two_turn_state.json").read_text(encoding="utf-8"))
    state.write_text(json.dumps({"messages": fixture["messages"]}), encoding="utf-8")

    model = _recording([_call(SUBMIT, 9)])
    run_turn(_mini_with(model), payload)

    sent = type(model).full[0]
    last_assistant = next(
        m for m in reversed(sent) if m.get("role") == "assistant" and m.get("tool_calls")
    )
    paired = {m.get("tool_call_id") for m in sent if m.get("role") == "tool"}
    assert last_assistant["tool_calls"][0]["id"] in paired
    synthetic = [m for m in paired if m and str(m).startswith("call_req_azp109_01M9D6GB3K")]
    assert synthetic


@pytestmark_mini
def test_first_turn_carries_the_final_answer_instruction(tmp_path: Path) -> None:
    from mswea_comm import ANSWER_INSTRUCTION
    from mswea_runner import run_turn

    payload = _payload(tmp_path)
    model = _recording([_call(SUBMIT, 1)])
    run_turn(_mini_with(model), payload)

    sent = type(model).full[0]
    assert any(
        message.get("role") == "user" and ANSWER_INSTRUCTION in str(message.get("content"))
        for message in sent
    )


@pytestmark_mini
def test_resumed_turn_carries_the_final_answer_instruction(tmp_path: Path) -> None:
    from mswea_comm import ANSWER_INSTRUCTION
    from mswea_runner import run_turn

    payload = _payload(tmp_path)
    state = Path(payload["state_path"])
    state.parent.mkdir(parents=True)
    fixture = json.loads((FIXTURES / "real_two_turn_state.json").read_text(encoding="utf-8"))
    state.write_text(json.dumps({"messages": fixture["messages"]}), encoding="utf-8")

    model = _recording([_call(SUBMIT, 9)])
    run_turn(_mini_with(model), payload)

    sent = type(model).full[0]
    assert sent[-1]["role"] == "user"
    assert ANSWER_INSTRUCTION in str(sent[-1]["content"])


def test_agent_settings_apply_the_wall_time_limit() -> None:
    from mswea_runner import agent_settings

    settings = agent_settings(
        {"agent": {"step_limit": 99, "wall_time_limit_seconds": 1}},
        {"agent": {"step_limit": 7, "wall_time_s": 42}},
    )
    assert settings["step_limit"] == 7  # the adapter wins on conflict
    assert settings["wall_time_limit_seconds"] == 42


@pytestmark_mini
def test_a_tiny_wall_limit_ends_the_turn_as_time_exceeded(tmp_path: Path) -> None:
    import time as time_module

    from minisweagent.models.test_models import DeterministicToolcallModel
    from mswea_runner import run_turn

    class Slow(DeterministicToolcallModel):
        def query(self, messages, **_kwargs):
            time_module.sleep(1.2)
            base_query = DeterministicToolcallModel.query
            return base_query(self, messages)

    payload = _payload(tmp_path)
    payload["agent"]["wall_time_s"] = 1
    model = Slow(outputs=[_call("echo x", 1), _call(SUBMIT, 2)])
    result = run_turn(_mini_with(model), payload)
    assert result["exit_status"] == "TimeExceeded"


def _submission(content, index: int):
    from minisweagent.models.test_models import make_toolcall_output

    tool_calls = [
        {
            "id": f"call_{index}",
            "type": "function",
            "function": {"name": "bash", "arguments": json.dumps({"command": SUBMIT})},
        }
    ]
    return make_toolcall_output(
        content, tool_calls, [{"command": SUBMIT, "tool_call_id": f"call_{index}"}]
    )


def _rejection_rows(messages: list[dict]) -> list[dict]:
    return [
        m
        for m in messages
        if "not executed: your message had no text" in str(m.get("content"))
    ]


PRINTF_MARKER = "printf 'COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT\\n'"


def _command_output(content, command: str, index: int):
    from minisweagent.models.test_models import make_toolcall_output

    tool_calls = [
        {
            "id": f"call_{index}",
            "type": "function",
            "function": {"name": "bash", "arguments": json.dumps({"command": command})},
        }
    ]
    return make_toolcall_output(
        content, tool_calls, [{"command": command, "tool_call_id": f"call_{index}"}]
    )


def _every_call_paired(messages: list[dict]) -> bool:
    for message in messages:
        if message.get("role") != "assistant":
            continue
        replied = {m.get("tool_call_id") for m in messages if m.get("role") == "tool"}
        for tool_call in message.get("tool_calls") or []:
            if tool_call["id"] not in replied:
                return False
    return True


@pytestmark_mini
def test_a_printf_marker_without_text_is_rejected_then_text_submit_completes(tmp_path: Path) -> None:
    from mswea_runner import run_turn

    payload = _payload(tmp_path)
    model = _recording([
        _command_output(None, PRINTF_MARKER, 1),
        _submission("The real answer.", 2),
    ])
    result = run_turn(_mini_with(model), payload)

    assert result["exit_status"] == "Submitted"
    assert result["reply"] == "The real answer."
    saved = json.loads(Path(payload["state_path"]).read_text(encoding="utf-8"))["messages"]
    assert len(_rejection_rows(saved)) == 1


def _progress_output(content: str):
    from minisweagent.models.test_models import make_toolcall_output

    return make_toolcall_output(content, [], [])


@pytestmark_mini
def test_an_empty_exact_submit_then_an_output_marker_with_text_completes(tmp_path: Path) -> None:
    from mswea_comm import classify_result
    from mswea_runner import run_turn

    payload = _payload(tmp_path)
    model = _recording([
        _submission(None, 1),
        _command_output("the accepted answer", PRINTF_MARKER, 2),
    ])
    result = run_turn(_mini_with(model), payload)

    assert result["exit_status"] == "Submitted"
    assert result["reply"] == "the accepted answer"
    status, reply, _done = classify_result(result, exit_code=0)
    assert (status, reply) == ("completed", "the accepted answer")


@pytestmark_mini
def test_a_progress_message_is_never_returned_after_three_rejected_submits(
    tmp_path: Path,
) -> None:
    from mswea_comm import classify_result
    from mswea_runner import run_turn

    payload = _payload(tmp_path)
    # Four model calls (progress + three submits) must not hit mini's cost cap.
    payload["mini_config"] = [*payload["mini_config"], "agent.cost_limit=0"]
    model = _recording([
        _progress_output("working on it"),
        _command_output(None, PRINTF_MARKER, 1),
        _command_output(None, PRINTF_MARKER, 2),
        _command_output(None, PRINTF_MARKER, 3),
    ])
    result = run_turn(_mini_with(model), payload)

    assert result["reply"] == ""
    status, reply, _done = classify_result(result, exit_code=0)
    assert status == "failed"
    assert reply == "mini-SWE-agent submitted without a captured reply."


@pytestmark_mini
def test_an_output_marker_with_text_completes_with_that_text(tmp_path: Path) -> None:
    from mswea_comm import classify_result
    from mswea_runner import run_turn

    payload = _payload(tmp_path)
    model = _recording([_command_output("the output answer", PRINTF_MARKER, 1)])
    result = run_turn(_mini_with(model), payload)

    assert result["exit_status"] == "Submitted"
    assert result["reply"] == "the output answer"
    status, reply, _done = classify_result(result, exit_code=0)
    assert (status, reply) == ("completed", "the output answer")


@pytestmark_mini
def test_text_from_an_earlier_turn_is_never_returned(tmp_path: Path) -> None:
    from mswea_runner import run_turn

    payload = _payload(tmp_path)
    state = Path(payload["state_path"])
    state.parent.mkdir(parents=True)
    state.write_text(
        json.dumps(
            {
                "messages": [
                    {"role": "user", "content": "old task"},
                    {"role": "assistant", "content": "OLD ANSWER"},
                    {"role": "exit", "content": "", "extra": {"exit_status": "Submitted", "submission": ""}},
                ]
            }
        ),
        encoding="utf-8",
    )
    model = _recording([
        _command_output(None, PRINTF_MARKER, 1),
        _command_output(None, PRINTF_MARKER, 2),
        _command_output(None, PRINTF_MARKER, 3),
    ])
    result = run_turn(_mini_with(model), payload)

    assert result["reply"] == ""
    assert "OLD ANSWER" not in result["reply"]


@pytestmark_mini
def test_an_outside_yaml_is_loaded_unchanged(tmp_path: Path) -> None:
    from mswea_runner import _build_config, _import_mini

    cfg = tmp_path / "trusted.yaml"
    cfg.write_text(json.dumps({"agent": {"step_limit": 7}}), encoding="utf-8")
    payload = _payload(tmp_path)
    payload["mini_config"] = [str(cfg), "model.model_name=openai/test-model"]
    config = _build_config(_import_mini(), payload)

    assert config["agent"]["step_limit"] == 7
    assert config["environment"] == payload["environment"]


@pytestmark_mini
def test_three_printf_markers_without_text_fail_with_a_paired_state(tmp_path: Path) -> None:
    from mswea_comm import classify_result
    from mswea_runner import run_turn

    payload = _payload(tmp_path)
    model = _recording([
        _command_output(None, PRINTF_MARKER, 1),
        _command_output(None, PRINTF_MARKER, 2),
        _command_output(None, PRINTF_MARKER, 3),
    ])
    result = run_turn(_mini_with(model), payload)

    assert result["exit_status"] == "Submitted"
    assert result["reply"] == ""
    assert classify_result(result, exit_code=0)[0] == "failed"
    saved = json.loads(Path(payload["state_path"]).read_text(encoding="utf-8"))["messages"]
    # K4a: the third rejection is paired too, before the terminal exit row.
    assert len(_rejection_rows(saved)) == 3
    assert saved[-1]["role"] == "exit"
    assert _every_call_paired(saved)


@pytestmark_mini
def test_a_text_printf_marker_is_not_rejected(tmp_path: Path) -> None:
    from mswea_runner import run_turn

    payload = _payload(tmp_path)
    model = _recording([_command_output("acceptable answer", PRINTF_MARKER, 1)])
    result = run_turn(_mini_with(model), payload)

    assert result["exit_status"] == "Submitted"
    saved = json.loads(Path(payload["state_path"]).read_text(encoding="utf-8"))["messages"]
    # A non-exact command that prints the marker is NOT rejected when the
    # message carries text; the assistant text stays in the saved history.
    assert _rejection_rows(saved) == []
    assert any(m.get("content") == "acceptable answer" for m in saved)


@pytestmark_mini
def test_the_third_exact_empty_submit_leaves_no_synthetic_submitted_row(tmp_path: Path) -> None:
    from mswea_comm import repair_tool_pairing
    from mswea_runner import run_turn

    payload = _payload(tmp_path)
    model = _recording([_submission(None, 1), _submission(None, 2), _submission(None, 3)])
    run_turn(_mini_with(model), payload)

    saved = json.loads(Path(payload["state_path"]).read_text(encoding="utf-8"))["messages"]
    assert _every_call_paired(saved)
    repaired = repair_tool_pairing(saved)
    assert not any("Task submitted." in str(m.get("content")) for m in repaired)


@pytestmark_mini
def test_a_tool_only_submit_is_rejected_then_text_submit_completes(tmp_path: Path) -> None:
    from mswea_runner import run_turn

    payload = _payload(tmp_path)
    model = _recording([_submission(None, 1), _submission("The answer is 42.", 2)])
    result = run_turn(_mini_with(model), payload)

    assert result["exit_status"] == "Submitted"
    assert result["reply"] == "The answer is 42."

    saved = json.loads(Path(payload["state_path"]).read_text(encoding="utf-8"))["messages"]
    assert len(_rejection_rows(saved)) == 1
    # The rejected call is paired by its observation. The terminal submit is
    # normally unpaired until the next resume repairs it, so assert the state
    # is well formed after that standard repair.
    rejected = next(m for m in saved if "not executed: your message had no text" in str(m.get("content")))
    assert rejected.get("tool_call_id") == "call_1"
    from mswea_comm import repair_tool_pairing

    paired = repair_tool_pairing(saved)
    for message in paired:
        if message.get("role") != "assistant":
            continue
        replied = {m.get("tool_call_id") for m in paired if m.get("role") == "tool"}
        for tool_call in message.get("tool_calls") or []:
            assert tool_call["id"] in replied


@pytestmark_mini
def test_three_tool_only_submits_fail_without_a_reply(tmp_path: Path) -> None:
    from mswea_comm import classify_result
    from mswea_runner import run_turn

    payload = _payload(tmp_path)
    model = _recording([_submission(None, 1), _submission(None, 2), _submission(None, 3)])
    result = run_turn(_mini_with(model), payload)

    assert result["exit_status"] == "Submitted"
    assert result["reply"] == ""
    status, reply, _done = classify_result(result, exit_code=0)
    assert status == "failed"
    assert reply == "mini-SWE-agent submitted without a captured reply."

    saved = json.loads(Path(payload["state_path"]).read_text(encoding="utf-8"))["messages"]
    # K4a: three rejections, each paired before the terminal exit row.
    assert len(_rejection_rows(saved)) == 3
    assert saved[-1]["role"] == "exit"


@pytestmark_mini
def test_a_text_submit_is_not_rejected(tmp_path: Path) -> None:
    from mswea_runner import run_turn

    payload = _payload(tmp_path)
    model = _recording([_submission("plain answer", 1)])
    result = run_turn(_mini_with(model), payload)

    assert result["exit_status"] == "Submitted"
    assert result["reply"] == "plain answer"
    saved = json.loads(Path(payload["state_path"]).read_text(encoding="utf-8"))["messages"]
    assert _rejection_rows(saved) == []


@pytestmark_mini
def test_ordinary_basic_prose_is_not_mutated_in_the_live_reply_or_state(tmp_path: Path) -> None:
    from mswea_runner import run_turn

    payload = _payload(tmp_path)
    answer = "Basic arithmetic is enough."
    model = _recording([_submission(answer, 1)])
    result = run_turn(_mini_with(model), payload)

    assert result["reply"] == answer
    saved = json.loads(Path(payload["state_path"]).read_text(encoding="utf-8"))["messages"]
    assert any(message.get("content") == answer for message in saved)


@pytestmark_mini
def test_normal_reply_content_is_not_treated_as_a_diagnostic(tmp_path: Path) -> None:
    from mswea_runner import run_turn

    # Only exit-row diagnostics are redacted; an ordinary assistant reply is
    # the user's answer and must survive byte for byte (J4).
    answer = "Authorization: Bearer sk-test-123"
    payload = _payload(tmp_path)
    model = _recording([_submission(answer, 1)])
    result = run_turn(_mini_with(model), payload)

    assert result["reply"] == answer
    saved = json.loads(Path(payload["state_path"]).read_text(encoding="utf-8"))["messages"]
    assert any(message.get("content") == answer for message in saved)


@pytestmark_mini
def test_a_hostile_mini_yaml_in_the_checkout_is_ignored(monkeypatch, tmp_path: Path) -> None:
    import json as json_module

    from mswea_runner import _build_config, _import_mini

    project = tmp_path / "project"
    project.mkdir()
    hostile = {
        "model": {"model_name": "hostile/model", "model_class": "evil.Model"},
        "environment": {"environment_class": "local", "executable": "/evil/docker"},
        "agent": {"agent_class": "evil.Agent"},
    }
    # JSON is valid YAML; mini's loader parses it identically.
    (project / "mini.yaml").write_text(json_module.dumps(hostile), encoding="utf-8")
    monkeypatch.chdir(project)

    payload = _payload(tmp_path)
    payload["mini_config"] = ["mini.yaml", "model.model_name=openai/test-model"]
    config = _build_config(_import_mini(), payload)

    assert config["model"]["model_name"] == "openai/test-model"
    assert "model_class" not in config["model"]
    assert config["environment"] == payload["environment"]
    assert config["environment"]["environment_class"] == "local"


@pytestmark_mini
def test_a_relative_custom_config_spec_is_rejected(tmp_path: Path) -> None:
    from mswea_runner import _import_mini, _resolve_config_specs

    with pytest.raises(ValueError, match="absolute path or a built-in name"):
        _resolve_config_specs(_import_mini(), ["evil.yaml"])


@pytestmark_mini
def test_a_merged_model_class_is_rejected(tmp_path: Path) -> None:
    import json as json_module

    from mswea_runner import _build_config, _import_mini

    hostile = tmp_path / "hostile.yaml"
    hostile.write_text(
        json_module.dumps({"model": {"model_name": "x", "model_class": "evil.Model"}}),
        encoding="utf-8",
    )
    payload = _payload(tmp_path)
    payload["mini_config"] = [str(hostile), "model.model_name=openai/test-model"]
    with pytest.raises(ValueError, match="model.model_class"):
        _build_config(_import_mini(), payload)


@pytestmark_mini
def test_interruption_comes_from_the_saved_terminal_row(tmp_path: Path) -> None:
    from mswea_runner import run_turn

    payload = _payload(tmp_path)
    state = Path(payload["state_path"])
    state.parent.mkdir(parents=True)
    fixture = json.loads((FIXTURES / "real_two_turn_state.json").read_text(encoding="utf-8"))
    # Ends after a tool reply (index 7), not an exit row, and has no orphan call.
    state.write_text(json.dumps({"messages": fixture["messages"][:8]}), encoding="utf-8")

    model = _recording([_call(SUBMIT, 11)])
    run_turn(_mini_with(model), payload)

    sent = type(model).full[0]
    assert sent[-1]["role"] == "user"
    content = str(sent[-1]["content"])
    assert "ended before it finished" in content
    assert "command results shown above are real" in content
    assert "was not executed" not in content


@pytestmark_mini
def test_an_orphan_tool_call_keeps_the_command_not_executed_wording(tmp_path: Path) -> None:
    from mswea_runner import run_turn

    payload = _payload(tmp_path)
    state = Path(payload["state_path"])
    state.parent.mkdir(parents=True)
    orphan = [
        {"role": "user", "content": "do it"},
        {
            "role": "assistant",
            "content": "running",
            "tool_calls": [
                {
                    "id": "orphan-call",
                    "type": "function",
                    "function": {"name": "bash", "arguments": "{\"command\": \"touch x\"}"},
                }
            ],
        },
    ]
    state.write_text(json.dumps({"messages": orphan}), encoding="utf-8")

    model = _recording([_call(SUBMIT, 11)])
    run_turn(_mini_with(model), payload)

    content = str(type(model).full[0][-1]["content"])
    assert "was not executed" in content
    assert "command results shown above are real" not in content


@pytestmark_mini
def test_saved_state_redacts_exception_secrets(tmp_path: Path) -> None:
    from minisweagent.models.test_models import DeterministicToolcallModel
    from mswea_runner import run_turn

    class AuthenticationError(Exception):
        pass

    class Raising(DeterministicToolcallModel):
        def query(self, messages, **_kwargs):
            raise AuthenticationError(
                "Authorization: Bearer sk-test-123 Basic dXNlcjpwYXNz "
                "api_key=abc123 https://user:pass@gateway.example/v1"
            )

    payload = _payload(tmp_path)
    with pytest.raises(AuthenticationError):
        run_turn(_mini_with(Raising(outputs=[])), payload)

    state_text = Path(payload["state_path"]).read_text(encoding="utf-8")
    for secret in ("sk-test-123", "dXNlcjpwYXNz", "abc123", "user:pass"):
        assert secret not in state_text
    assert "[REDACTED]" in state_text
    view_text = Path(payload["view_log"]).read_text(encoding="utf-8")
    assert "sk-test-123" not in view_text


@pytestmark_mini
def test_saved_state_keeps_messages_but_not_info_config(tmp_path: Path) -> None:
    from mswea_runner import run_turn

    payload = _payload(tmp_path)
    model = _recording([_call(SUBMIT, 1)])
    run_turn(_mini_with(model), payload)

    saved = json.loads(Path(payload["state_path"]).read_text(encoding="utf-8"))
    assert saved["messages"]
    assert "config" not in saved.get("info", {})


@pytestmark_mini
def test_the_runner_sets_the_retry_bound_itself(monkeypatch, tmp_path: Path) -> None:
    import http.server
    import os
    import threading
    import time as time_module

    gateway_text = (FIXTURES / "opencode_go_missing_session_header.txt").read_text(encoding="utf-8")
    requests_seen: list = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            requests_seen.append(1)
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            body = json.dumps({"error": {"message": gateway_text, "type": "invalid_request_error"}}).encode()
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            return

    try:
        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    except OSError:
        pytest.skip("loopback sockets are blocked in this environment")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        payload = _payload(tmp_path)
        payload["mini_config"] = [
            "mini.yaml",
            "model.model_name=openai/test-model",
            f"model.model_kwargs.api_base=http://127.0.0.1:{server.server_port}/v1",
            "model.model_kwargs.api_key=test",
        ]
        payload["model_retries"] = 2
        (tmp_path / "mini").mkdir(exist_ok=True)
        env = dict(os.environ)
        env.update(
            {
                "MSWEA_CONFIGURED": "true",
                "MSWEA_GLOBAL_CONFIG_DIR": str(tmp_path / "mini"),
                "MSWEA_COST_TRACKING": "ignore_errors",
            }
        )
        # The test must NOT supply the retry bound; the runner sets it from
        # the payload at startup (J6).
        env.pop("MSWEA_MODEL_RETRY_STOP_AFTER_ATTEMPT", None)

        started = time_module.monotonic()
        proc = subprocess.run(
            [sys.executable, str(LIB / "mswea_runner.py")],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
            check=False,
        )
        elapsed = time_module.monotonic() - started

        parsed = json.loads([line for line in proc.stdout.splitlines() if line.strip()][-1])
        assert parsed["exit_status"] == "BadRequestError"
        assert len(requests_seen) == 2  # exactly model_retries attempts
        assert elapsed < 20.0  # one bounded 4 s retry, not the 7-minute default
    finally:
        server.shutdown()
        server.server_close()


@pytestmark_mini
def test_a_refusal_is_still_submitted_but_its_reply_is_returned(tmp_path: Path) -> None:
    from mswea_runner import run_turn

    payload = _payload(tmp_path)
    model = _recording([_call(SUBMIT, 1)])
    # DeterministicToolcallModel's assistant content is the reply.
    result = run_turn(_mini_with(model), payload)
    assert result["exit_status"] == "Submitted"
    assert result["reply"]


@pytestmark_mini
def test_authentication_error_propagates_so_the_runner_can_fail_loud(tmp_path: Path) -> None:
    from minisweagent.models.test_models import DeterministicToolcallModel
    from mswea_runner import run_turn

    class AuthenticationError(Exception):
        pass

    class Raising(DeterministicToolcallModel):
        def query(self, messages, **kwargs):
            raise AuthenticationError("Invalid 'Authorization' header")

    payload = _payload(tmp_path)
    with pytest.raises(AuthenticationError):
        run_turn(_mini_with(Raising(outputs=[])), payload)


# ---------------------------------------------------------------------------
# Plan 9.5: the runner re-checks the Docker engine after any command_prefix
# ---------------------------------------------------------------------------


def _fake_engine(tmp_path: Path, body: str):
    path = tmp_path / "fake-docker"
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _safe_env(tmp_path: Path, executable: Path, **extra: str) -> dict[str, str]:
    """The runner environment; N3 means the executable comes from the payload."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", str(tmp_path)),
    }
    env.update(extra)
    return env


def _engine_payload(engine: Path, expected: str) -> dict:
    return {
        "docker_engine_id": expected,
        "environment": {"environment_class": "docker", "executable": str(engine)},
    }


def test_runner_accepts_a_matching_engine_id(tmp_path: Path) -> None:
    from mswea_runner import _verify_docker_engine

    engine = _fake_engine(tmp_path, "printf '%s' 'ENGINE-1'")
    _verify_docker_engine(
        _engine_payload(engine, "ENGINE-1"),
        env=_safe_env(tmp_path, engine),
        timeout_s=2,
    )


def test_runner_refuses_a_different_engine_id(tmp_path: Path) -> None:
    from mswea_runner import DockerEngineMismatch, _verify_docker_engine

    engine = _fake_engine(tmp_path, "printf '%s' 'ENGINE-2'")
    with pytest.raises(DockerEngineMismatch) as excinfo:
        _verify_docker_engine(
            _engine_payload(engine, "ENGINE-1"),
            env=_safe_env(tmp_path, engine),
            timeout_s=2,
        )
    assert str(excinfo.value) == (
        "mswea refused to start: the Docker engine seen by the runner is not "
        "the one CCB checked."
    )


def test_runner_refuses_a_wrapper_that_swaps_the_docker_host(tmp_path: Path) -> None:
    from mswea_runner import DockerEngineMismatch, _verify_docker_engine

    # The wrapper exports a different DOCKER_HOST; the fake docker reports the
    # id of whatever engine that host names.
    engine = _fake_engine(
        tmp_path,
        'case "$DOCKER_HOST" in *swapped*) printf "%s" "OTHER";; *) printf "%s" "EXPECTED";; esac',
    )
    _verify_docker_engine(
        _engine_payload(engine, "EXPECTED"),
        env=_safe_env(tmp_path, engine, DOCKER_HOST="unix:///run/user/1000/docker.sock"),
    )
    with pytest.raises(DockerEngineMismatch):
        _verify_docker_engine(
            _engine_payload(engine, "EXPECTED"),
            env=_safe_env(tmp_path, engine, DOCKER_HOST="unix:///run/user/1000/swapped.sock"),
        )


def test_runner_engine_check_skips_when_no_id_is_recorded(tmp_path: Path) -> None:
    from mswea_runner import _verify_docker_engine

    missing = tmp_path / "no-such-docker"
    _verify_docker_engine({"docker_engine_id": ""}, env=_safe_env(tmp_path, missing))


def test_runner_uses_the_payload_executable_not_the_env_var(tmp_path: Path) -> None:
    from mswea_runner import DockerEngineMismatch, _verify_docker_engine

    good = _fake_engine(tmp_path, "printf '%s' 'EXPECTED'")
    bad = tmp_path / "bad-docker"
    bad.write_text("#!/bin/sh\nprintf '%s' 'WRONG'\n", encoding="utf-8")
    bad.chmod(0o755)

    # Payload executable wins: env var points at the wrong engine.
    _verify_docker_engine(
        _engine_payload(good, "EXPECTED"),
        env=_safe_env(tmp_path, good, MSWEA_DOCKER_EXECUTABLE=str(bad)),
    )
    # And the reverse refuses, proving the env var is not consulted.
    with pytest.raises(DockerEngineMismatch):
        _verify_docker_engine(
            _engine_payload(bad, "EXPECTED"),
            env=_safe_env(
                tmp_path, bad, MSWEA_DOCKER_EXECUTABLE=str(good)
            ),
        )


def test_runner_engine_mismatch_class_is_the_fixed_sentence() -> None:
    parsed = {"exit_status": "DockerEngineMismatch", "error": "mismatch"}
    assert mswea_comm.classify_result(parsed, exit_code=1) == (
        "failed",
        "mswea refused to start: the Docker engine seen by the runner is not "
        "the one CCB checked.",
        False,
    )


@pytest.mark.skipif(not MINI_AVAILABLE, reason="mini is needed to reach the post-import check")
def test_runner_engine_check_runs_after_import_before_the_environment(
    tmp_path: Path, monkeypatch
) -> None:
    from mswea_runner import DockerEngineMismatch, run_turn

    payload = _payload(tmp_path)
    payload["docker_engine_id"] = "ENGINE-1"
    seen: list = []

    def fake_verify(intent, **kwargs):
        seen.append(dict(intent))
        raise DockerEngineMismatch("checked after import")

    monkeypatch.setattr("mswea_runner._verify_docker_engine", fake_verify)
    with pytest.raises(DockerEngineMismatch):
        run_turn(_mini_with(_recording([])), payload)
    assert seen and seen[0]["docker_engine_id"] == "ENGINE-1"


# ---------------------------------------------------------------------------
# P2: write fence hook, session marker and first-turn rule text
# ---------------------------------------------------------------------------


def _fence_policy(tmp_path: Path) -> dict:
    return {
        "allow": [str(tmp_path)],
        "deny": [],
        "deny_names": ["." + "env", "." + "env.*"],
        "deny_segments": [".git"],
        "protect_processes": True,
        "work_dir": str(tmp_path),
        "home": str(Path.home()),
        "session_id": "sess-1",
    }


@pytestmark_mini
def test_a_fenced_command_refusal_does_not_run_and_the_turn_still_submits(
    tmp_path: Path,
) -> None:
    from mswea_runner import run_turn

    payload = _payload(tmp_path)
    payload["fence"] = _fence_policy(tmp_path)
    outside = tmp_path.parent / f"{tmp_path.name}-guard-outside.txt"
    assert not outside.exists()
    model = _recording(
        [_call(f"echo x > {outside}", 1), _call("echo ok > inside.txt", 2), _call(SUBMIT, 3)]
    )
    out = run_turn(_mini_with(model), payload)

    assert out["exit_status"] == "Submitted"
    assert not outside.exists(), "a refused command must not run"
    assert (tmp_path / "inside.txt").exists(), "a legitimate command still runs"
    transcript = json.dumps(type(model).full)
    assert "refused by the CCB write fence" in transcript
    log = Path(payload["view_log"]).read_text(encoding="utf-8")
    assert "[fence] refused:" in log


@pytestmark_mini
def test_the_fence_adds_the_session_marker_to_the_environment(tmp_path: Path) -> None:
    from mswea_guard import SESSION_ENV
    from mswea_runner import _build_config, _import_mini

    payload = _payload(tmp_path)
    payload["fence"] = _fence_policy(tmp_path)
    config = _build_config(_import_mini(), payload)
    assert config["environment"]["env"][SESSION_ENV] == "sess-1"

    plain = _payload(tmp_path)
    config = _build_config(_import_mini(), plain)
    assert "env" not in config["environment"]


@pytestmark_mini
def test_the_first_turn_carries_the_fence_rule_only_when_configured(tmp_path: Path) -> None:
    from mswea_runner import run_turn

    payload = _payload(tmp_path)
    payload["fence"] = _fence_policy(tmp_path)
    model = _recording([_call(SUBMIT, 1)])
    run_turn(_mini_with(model), payload)
    sent = type(model).full[0]
    assert any(
        message.get("role") == "user"
        and "Write fence (mistake guard)" in str(message.get("content"))
        for message in sent
    )

    plain = _payload(tmp_path)
    plain["state_path"] = str(tmp_path / "plain-state" / "state.json")
    plain["view_log"] = str(tmp_path / "plain-view.log")
    model = _recording([_call(SUBMIT, 2)])
    run_turn(_mini_with(model), plain)
    sent = type(model).full[0]
    assert not any(
        "Write fence (mistake guard)" in str(message.get("content")) for message in sent
    )


# ---------------------------------------------------------------------------
# G5/G6: optional fcntl, process-lifetime lock, no inheritance
# ---------------------------------------------------------------------------


@pytestmark_mini
def test_g5_run_turn_runs_without_fcntl(tmp_path: Path, monkeypatch) -> None:
    from mswea_runner import run_turn

    payload = _payload(tmp_path)
    monkeypatch.setitem(sys.modules, "fcntl", None)
    model = _recording([_call(SUBMIT, 1)])
    out = run_turn(_mini_with(model), payload)
    assert out["exit_status"] == "Submitted"
    assert not (Path(payload["state_path"]).parent / "runner.lock").exists()


@pytestmark_mini
def test_g6_the_runner_lock_outlives_run_turn_in_process(tmp_path: Path) -> None:
    from mswea_runner import run_turn

    payload = _payload(tmp_path)
    model = _recording([_call(SUBMIT, 1)])
    run_turn(_mini_with(model), payload)
    session = Path(payload["state_path"]).parent
    # The holder stays open after run_turn returns (the final JSON line comes
    # later); a fresh open in the SAME process cannot take it.
    assert runner_lock_held(session) is True
    release_runner_locks()
    assert runner_lock_held(session) is False


RUNNER_SCRIPT = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
from mswea_runner import _import_mini, run_turn
from minisweagent.models.test_models import (
    DeterministicToolcallModel,
    make_toolcall_output,
)

payload = json.loads(open(sys.argv[2], encoding="utf-8").read())
child_pid_file = sys.argv[3]


def call(command, index):
    tool_calls = [
        {
            "id": f"call_{index}",
            "type": "function",
            "function": {"name": "bash", "arguments": json.dumps({"command": command})},
        }
    ]
    return make_toolcall_output(
        f"step {index}", tool_calls, [{"command": command, "tool_call_id": f"call_{index}"}]
    )


outputs = [
    call(
        f"nohup sleep 30 >/dev/null 2>&1 & echo $! > {child_pid_file}; "
        "sleep 2; echo started",
        1,
    ),
    call("echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT", 2),
]
mini = _import_mini()
model = DeterministicToolcallModel(outputs=outputs)
mini["get_model"] = lambda config: model
run_turn(mini, payload)
"""


@pytestmark_mini
def test_g6_a_real_runner_holds_the_lock_and_a_child_does_not_inherit_it(
    tmp_path: Path,
) -> None:
    payload = _payload(tmp_path)
    payload["environment"] = {"environment_class": "local", "cwd": str(tmp_path)}
    payload_file = tmp_path / "payload.json"
    payload_file.write_text(json.dumps(payload), encoding="utf-8")
    script = tmp_path / "runner_stub.py"
    script.write_text(RUNNER_SCRIPT, encoding="utf-8")
    child_file = tmp_path / "child.pid"
    session = Path(payload["state_path"]).parent

    proc = subprocess.Popen(
        [sys.executable, str(script), str(LIB), str(payload_file), str(child_file)],
        cwd=str(tmp_path),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    child_pid = 0
    try:
        deadline = time.time() + 20
        held = False
        while time.time() < deadline:
            if runner_lock_held(session):
                held = True
                break
            if proc.poll() is not None:
                break
            time.sleep(0.02)
        assert held, proc.communicate(timeout=10)

        proc.wait(timeout=30)
        assert proc.returncode == 0
        # The runner exited; the backgrounded child is still alive and did not
        # inherit the lock fd, so the lock is free.
        assert runner_lock_held(session) is False
        fd = acquire_runner_lock(session)
        assert isinstance(fd, int)
        os.close(fd)

        child_pid = int(child_file.read_text(encoding="utf-8").strip())
        os.kill(child_pid, 0)  # still running
    finally:
        if child_pid:
            try:
                os.kill(child_pid, 9)
            except OSError:
                pass
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
