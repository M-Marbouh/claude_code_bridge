# pyright: reportMissingImports=false
# ruff: noqa: B023
from __future__ import annotations

import importlib.util
import json
import os
import shlex
import subprocess
import sys
import time
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import SimpleNamespace

import pytest

from pane_registry import upsert_registry

ROOT = Path(__file__).resolve().parents[1]
REAL_REQ_ID = "20261217-112434-424-26440"
REAL_REPLY = (
    "mini-SWE-agent ended without completing (RepeatedFormatError).\n"
    f"A final reply may still arrive; check with: pend {REAL_REQ_ID}"
)


def _load_hook_module(name: str = "ccb_completion_delivery_hook"):
    path = ROOT / "bin" / "ccb-completion-hook"
    loader = SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _load_ccb_module():
    path = ROOT / "ccb"
    loader = SourceFileLoader("ccb_completion_delivery_script", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _register_legacy(launch: str, pane: str, work_dir: Path) -> None:
    assert upsert_registry(
        {
            "ccb_session_id": launch,
            "work_dir": str(work_dir),
            "providers": {"claude": {"pane_id": pane, "terminal": "tmux"}},
        }
    )


def _register_inventory(launch: str, pane: str, work_dir: Path, *, provider: str = "claude") -> None:
    assert upsert_registry(
        {
            "ccb_session_id": launch,
            "work_dir": str(work_dir),
            "live_sessions": [
                {
                    "live_id": f"{provider}-1",
                    "provider": provider,
                    "pane_id": pane,
                    "terminal": "tmux",
                    "active": True,
                }
            ],
        }
    )


def _run_hook(monkeypatch, hook, *, env: dict[str, str], caller: str = "claude", provider: str = "mswea", req_id: str = REAL_REQ_ID):
    for key in (
        "CCB_CALLER_PANE_ID",
        "CCB_CALLER_TERMINAL",
        "CCB_ROUTE_LAUNCH_ID",
        "CCB_CALLER_LIVE_ID",
        "CCB_CALLER_SESSION_ID",
        "CCB_CALLER_LAUNCH_ID",
        "CCB_WORK_DIR",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(hook.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(
        hook.sys,
        "argv",
        [
            "ccb-completion-hook",
            "--provider", provider,
            "--caller", caller,
            "--req-id", req_id,
            "--reply", REAL_REPLY,
        ],
    )


def _no_subprocess(monkeypatch, hook):
    calls: list = []

    def _record(*args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="", stderr=b"")

    monkeypatch.setattr(hook.subprocess, "run", _record)
    monkeypatch.setattr(hook, "find_ask_command", lambda: "/fake/ask")
    return calls


def test_real_event_fixture_suppressed_when_launch_ended_on_unrouted_path(monkeypatch, tmp_path):
    from pane_registry import mark_launch_ending

    hook = _load_hook_module()
    _register_legacy("ai-1", "%0", tmp_path)
    assert mark_launch_ending("ai-1", work_dir=str(tmp_path), terminal="tmux")

    sent: list = []
    monkeypatch.setattr(hook, "send_via_tmux", lambda pane, msg: sent.append(pane) or True)
    calls = _no_subprocess(monkeypatch, hook)
    _run_hook(
        monkeypatch,
        hook,
        env={
            "CCB_CALLER_PANE_ID": "%0",
            "CCB_CALLER_TERMINAL": "tmux",
            "CCB_CALLER_SESSION_ID": "ai-1",
            "CCB_COMPLETION_STATUS": "incomplete",
            "CCB_DONE_SEEN": "0",
        },
    )

    assert hook.main() == 0
    assert sent == []
    assert calls == []


def test_real_event_fixture_negative_control_delivers_when_mark_absent(monkeypatch, tmp_path):
    hook = _load_hook_module()
    _register_legacy("ai-1", "%0", tmp_path)
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(hook, "send_via_tmux", lambda pane, msg: sent.append((pane, msg)) or True)
    calls = _no_subprocess(monkeypatch, hook)
    _run_hook(
        monkeypatch,
        hook,
        env={
            "CCB_CALLER_PANE_ID": "%0",
            "CCB_CALLER_TERMINAL": "tmux",
            "CCB_CALLER_SESSION_ID": "ai-1",
            "CCB_COMPLETION_STATUS": "incomplete",
            "CCB_DONE_SEEN": "0",
        },
    )

    assert hook.main() == 0
    assert [pane for pane, _ in sent] == ["%0"]
    assert REAL_REQ_ID in sent[0][1]
    assert "mini-SWE-agent ended without completing" in sent[0][1]
    assert calls == []


def test_ended_mark_suppresses_routed_path_too(monkeypatch, tmp_path):
    from pane_registry import mark_launch_ending

    hook = _load_hook_module()
    _register_inventory("ai-1", "%0", tmp_path)
    assert mark_launch_ending("ai-1", work_dir=str(tmp_path), terminal="tmux")
    sent: list = []
    monkeypatch.setattr(hook, "send_via_tmux", lambda pane, msg: sent.append(pane) or True)
    calls = _no_subprocess(monkeypatch, hook)
    _run_hook(
        monkeypatch,
        hook,
        env={
            "CCB_CALLER_PANE_ID": "%0",
            "CCB_CALLER_TERMINAL": "tmux",
            "CCB_ROUTE_LAUNCH_ID": "ai-1",
            "CCB_CALLER_LIVE_ID": "claude-1",
            "CCB_CALLER_SESSION_ID": "ai-1",
            "CCB_COMPLETION_STATUS": "incomplete",
            "CCB_DONE_SEEN": "0",
        },
    )

    assert hook.main() == 0
    assert sent == []
    assert calls == []


def test_both_inventory_shapes_suppress_when_ended(monkeypatch, tmp_path):
    from pane_registry import mark_launch_ending

    for shape in ("legacy", "inventory"):
        hook = _load_hook_module(f"ccb_hook_shape_{shape}")
        launch = f"ai-{shape}"
        if shape == "legacy":
            _register_legacy(launch, "%0", tmp_path)
        else:
            _register_inventory(launch, "%0", tmp_path)
        assert mark_launch_ending(launch)
        sent: list = []
        monkeypatch.setattr(hook, "send_via_tmux", lambda pane, msg: sent.append(pane) or True)
        calls = _no_subprocess(monkeypatch, hook)
        _run_hook(
            monkeypatch,
            hook,
            env={
                "CCB_CALLER_PANE_ID": "%0",
                "CCB_CALLER_TERMINAL": "tmux",
                "CCB_CALLER_SESSION_ID": launch,
                "CCB_COMPLETION_STATUS": "incomplete",
                "CCB_DONE_SEEN": "0",
            },
        )
        assert hook.main() == 0
        assert sent == []
        assert calls == []


def test_same_pane_relaunch_old_suppressed_new_delivered(monkeypatch, tmp_path):
    from pane_registry import mark_launch_ending

    hook = _load_hook_module()
    _register_legacy("ai-old", "%0", tmp_path)
    assert mark_launch_ending("ai-old")
    _register_legacy("ai-new", "%0", tmp_path)
    sent: list[str] = []
    monkeypatch.setattr(hook, "send_via_tmux", lambda pane, msg: sent.append(pane) or True)
    calls = _no_subprocess(monkeypatch, hook)

    _run_hook(
        monkeypatch,
        hook,
        env={
            "CCB_CALLER_PANE_ID": "%0",
            "CCB_CALLER_TERMINAL": "tmux",
            "CCB_CALLER_SESSION_ID": "ai-old",
        },
    )
    assert hook.main() == 0
    assert sent == []

    _run_hook(
        monkeypatch,
        hook,
        env={
            "CCB_CALLER_PANE_ID": "%0",
            "CCB_CALLER_TERMINAL": "tmux",
            "CCB_CALLER_SESSION_ID": "ai-new",
        },
    )
    assert hook.main() == 0
    assert sent == ["%0"]
    assert calls == []


def test_missing_caller_launch_evidence_suppresses(monkeypatch, tmp_path):
    hook = _load_hook_module()
    _register_legacy("ai-1", "%0", tmp_path)
    sent: list = []
    monkeypatch.setattr(hook, "send_via_tmux", lambda pane, msg: sent.append(pane) or True)
    calls = _no_subprocess(monkeypatch, hook)
    _run_hook(
        monkeypatch,
        hook,
        env={"CCB_CALLER_PANE_ID": "%0", "CCB_CALLER_TERMINAL": "tmux"},
    )
    assert hook.main() == 0
    assert sent == []
    assert calls == []


def test_f2_tmux_shell_foreground_refused_agents_delivered(monkeypatch):
    hook = _load_hook_module()

    def make_fake(command: str):
        paste_calls: list = []
        key_calls: list = []

        def _fake_run(cmd, **kwargs):
            if cmd[:2] == ["tmux", "display-message"] and "#{pane_current_command}" in cmd:
                return SimpleNamespace(returncode=0, stdout=command, stderr="")
            if cmd[:2] == ["tmux", "display-message"]:
                return SimpleNamespace(returncode=0, stdout="0", stderr="")
            if cmd[:2] == ["tmux", "load-buffer"]:
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if cmd[:2] == ["tmux", "paste-buffer"]:
                paste_calls.append(cmd)
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if cmd[:2] == ["tmux", "send-keys"]:
                key_calls.append(cmd)
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if cmd[:2] == ["tmux", "delete-buffer"]:
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(hook.subprocess, "run", _fake_run)
        monkeypatch.setenv("CCB_TMUX_ENTER_DELAY", "0")
        monkeypatch.setenv("CCB_TMUX_ENTER_RETRY_DELAY", "0")
        return paste_calls, key_calls

    for shell in ("bash", "-bash", "/bin/zsh", "fish", "pwsh"):
        paste, keys = make_fake(shell)
        result = hook.send_via_tmux("%0", "notice")
        assert result == hook.DELIVERY_SUPPRESSED, shell
        assert paste == [] and keys == []

    for agent in ("claude", "node", "python3"):
        paste, keys = make_fake(agent)
        result = hook.send_via_tmux("%0", "notice")
        assert result is True, agent
        assert len(paste) == 1 and len(keys) == 1


def test_f2_wezterm_shell_refused_and_absent_field_skips_check(monkeypatch):
    hook = _load_hook_module()
    monkeypatch.setattr(hook, "find_wezterm_cli", lambda: "wezterm")

    sent: list = []

    def _run_with_list(entries):
        def _fake_run(cmd, **kwargs):
            if cmd[:3] == ["wezterm", "cli", "list"]:
                return SimpleNamespace(returncode=0, stdout=json.dumps(entries), stderr="")
            if "send-text" in cmd:
                sent.append(cmd)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return _fake_run

    monkeypatch.setattr(
        hook.subprocess,
        "run",
        _run_with_list([{"pane_id": "0", "foreground_process_name": "bash"}]),
    )
    assert hook.send_via_wezterm("0", "notice", {}) == hook.DELIVERY_SUPPRESSED
    assert sent == []

    # Field absent: F2 skipped on WezTerm, delivery proceeds (F1 still applies).
    monkeypatch.setattr(
        hook.subprocess,
        "run",
        _run_with_list([{"pane_id": "0"}]),
    )
    assert hook.send_via_wezterm("0", "notice", {}) is True
    assert sent


def test_f4_legacy_session_file_active_parsing(monkeypatch, tmp_path):
    hook = _load_hook_module()
    project = tmp_path / "project"
    config = project / ".ccb"
    config.mkdir(parents=True)
    _register_legacy("ai-1", "7", project)
    session_file = config / ".claude-session"

    def write_active(value):
        payload = {"pane_id": "7", "terminal": "tmux", "work_dir": str(project), "session_id": "ai-1"}
        if value is not None:
            payload["active"] = value
        session_file.write_text(json.dumps(payload), encoding="utf-8")

    for value in (False, "false", "0", "no"):
        write_active(value)
        sent: list = []
        monkeypatch.setattr(hook, "send_via_tmux", lambda pane, msg: sent.append(pane) or True)
        calls = _no_subprocess(monkeypatch, hook)
        _run_hook(
            monkeypatch,
            hook,
            env={"CCB_CALLER_SESSION_ID": "ai-1", "CCB_WORK_DIR": str(project)},
        )
        assert hook.main() == 0
        assert sent == []
        assert calls == []

    for value in (True, "true", "1", "yes", None):
        write_active(value)
        sent: list = []
        monkeypatch.setattr(hook, "send_via_tmux", lambda pane, msg: sent.append(pane) or True)
        calls = _no_subprocess(monkeypatch, hook)
        _run_hook(
            monkeypatch,
            hook,
            env={"CCB_CALLER_SESSION_ID": "ai-1", "CCB_WORK_DIR": str(project)},
        )
        assert hook.main() == 0
        assert sent == ["7"]
        assert calls == []


def test_late_binding_write_does_not_resurrect_ended_launch(monkeypatch, tmp_path):
    from pane_registry import mark_launch_ending
    import laskd_session

    hook = _load_hook_module()
    project = tmp_path / "project"
    config = project / ".ccb"
    config.mkdir(parents=True)
    _register_legacy("ai-1", "7", project)
    assert mark_launch_ending("ai-1")
    session_file = config / ".claude-session"
    session_file.write_text(
        json.dumps(
            {
                "pane_id": "7",
                "terminal": "tmux",
                "work_dir": str(project),
                "session_id": "ai-1",
                "active": False,
            }
        ),
        encoding="utf-8",
    )
    # Late binding write sets active=True in the session file.
    session = laskd_session.ClaudeProjectSession(session_file=session_file, data=json.loads(session_file.read_text()))
    session.update_claude_binding(session_path=tmp_path / "claude.jsonl", session_id="claude-session-id")
    assert json.loads(session_file.read_text())["active"] is True

    sent: list = []
    monkeypatch.setattr(hook, "send_via_tmux", lambda pane, msg: sent.append(pane) or True)
    calls = _no_subprocess(monkeypatch, hook)
    _run_hook(
        monkeypatch,
        hook,
        env={"CCB_CALLER_SESSION_ID": "ai-1", "CCB_WORK_DIR": str(project)},
    )
    assert hook.main() == 0
    assert sent == []
    assert calls == []


def test_shutdown_between_confirmation_and_paste_suppresses(monkeypatch, tmp_path):
    from pane_registry import mark_launch_ending

    hook = _load_hook_module()
    _register_legacy("ai-1", "%0", tmp_path)
    pasted: list = []
    keyed: list = []
    deleted: list = []
    all_calls: list = []

    def _fake_run(cmd, **kwargs):
        all_calls.append(cmd)
        if cmd[:2] == ["tmux", "display-message"] and "#{pane_current_command}" in cmd:
            return SimpleNamespace(returncode=0, stdout="python3", stderr="")
        if cmd[:2] == ["tmux", "display-message"]:
            return SimpleNamespace(returncode=0, stdout="0", stderr="")
        if cmd[:2] == ["tmux", "load-buffer"]:
            mark_launch_ending("ai-1")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:2] == ["tmux", "paste-buffer"]:
            pasted.append(cmd)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:2] == ["tmux", "send-keys"]:
            keyed.append(cmd)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:2] == ["tmux", "delete-buffer"]:
            deleted.append(cmd)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(hook.subprocess, "run", _fake_run)
    monkeypatch.setattr(hook, "find_ask_command", lambda: "/fake/ask")
    monkeypatch.setenv("CCB_TMUX_ENTER_DELAY", "0")
    monkeypatch.setenv("CCB_TMUX_ENTER_RETRY_DELAY", "0")
    _run_hook(
        monkeypatch,
        hook,
        env={
            "CCB_CALLER_PANE_ID": "%0",
            "CCB_CALLER_TERMINAL": "tmux",
            "CCB_CALLER_SESSION_ID": "ai-1",
            "CCB_COMPLETION_STATUS": "incomplete",
            "CCB_DONE_SEEN": "0",
        },
    )
    assert hook.main() == 0
    assert pasted == []
    assert keyed == []
    assert not any("/fake/ask" in str(cmd) for cmd in all_calls)


def test_shutdown_between_paste_and_enter_does_not_press_enter(monkeypatch, tmp_path):
    from pane_registry import mark_launch_ending

    hook = _load_hook_module()
    _register_legacy("ai-1", "%0", tmp_path)
    pasted: list = []
    keyed: list = []
    deleted: list = []
    all_calls: list = []

    def _fake_run(cmd, **kwargs):
        all_calls.append(cmd)
        if cmd[:2] == ["tmux", "display-message"] and "#{pane_current_command}" in cmd:
            return SimpleNamespace(returncode=0, stdout="python3", stderr="")
        if cmd[:2] == ["tmux", "display-message"]:
            return SimpleNamespace(returncode=0, stdout="0", stderr="")
        if cmd[:2] == ["tmux", "load-buffer"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:2] == ["tmux", "paste-buffer"]:
            pasted.append(cmd)
            mark_launch_ending("ai-1")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:2] == ["tmux", "send-keys"]:
            keyed.append(cmd)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:2] == ["tmux", "delete-buffer"]:
            deleted.append(cmd)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(hook.subprocess, "run", _fake_run)
    monkeypatch.setattr(hook, "find_ask_command", lambda: "/fake/ask")
    monkeypatch.setenv("CCB_TMUX_ENTER_DELAY", "0")
    monkeypatch.setenv("CCB_TMUX_ENTER_RETRY_DELAY", "0")
    _run_hook(
        monkeypatch,
        hook,
        env={
            "CCB_CALLER_PANE_ID": "%0",
            "CCB_CALLER_TERMINAL": "tmux",
            "CCB_CALLER_SESSION_ID": "ai-1",
            "CCB_COMPLETION_STATUS": "incomplete",
            "CCB_DONE_SEEN": "0",
        },
    )
    assert hook.main() == 0
    assert len(pasted) == 1
    assert keyed == []
    assert len(deleted) == 1
    assert not any("/fake/ask" in str(cmd) for cmd in all_calls)


def test_wezterm_shutdown_between_paste_and_enter_does_not_submit(monkeypatch, tmp_path):
    from pane_registry import mark_launch_ending

    hook = _load_hook_module()
    assert upsert_registry(
        {
            "ccb_session_id": "ai-1",
            "work_dir": str(tmp_path),
            "providers": {"claude": {"pane_id": "%0", "terminal": "wezterm"}},
        }
    )
    calls: list = []

    def _fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[:3] == ["wezterm", "cli", "list"]:
            return SimpleNamespace(returncode=0, stdout="[]", stderr="")
        if "send-text" in cmd and "--pane-id" in cmd and "--no-paste" not in cmd:
            mark_launch_ending("ai-1")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(hook, "find_wezterm_cli", lambda: "wezterm")
    monkeypatch.setattr(hook.subprocess, "run", _fake_run)
    monkeypatch.setattr(hook, "find_ask_command", lambda: "/fake/ask")
    _run_hook(
        monkeypatch,
        hook,
        env={
            "CCB_CALLER_PANE_ID": "%0",
            "CCB_CALLER_TERMINAL": "wezterm",
            "CCB_CALLER_SESSION_ID": "ai-1",
            "CCB_COMPLETION_STATUS": "incomplete",
            "CCB_DONE_SEEN": "0",
        },
    )
    assert hook.main() == 0
    assert not any("send-key" in cmd for cmd in calls)
    assert not any("--no-paste" in cmd for cmd in calls)
    assert not any("/fake/ask" in str(cmd) for cmd in calls)


def test_cleanup_marks_launch_ended_before_kill_panes(monkeypatch, tmp_path):
    ccb = _load_ccb_module()
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".ccb").mkdir()
    launcher = ccb.AILauncher(providers=["codex"])
    order: list[str] = []

    real_mark = ccb.mark_launch_ending

    def fake_mark(session_id, **kwargs):
        order.append("mark")
        return real_mark(session_id, **kwargs)

    class FakeBackend:
        def kill_pane(self, pane_id):
            order.append("kill")

    monkeypatch.setattr(ccb, "mark_launch_ending", fake_mark)
    monkeypatch.setattr(ccb, "TmuxBackend", lambda: FakeBackend())
    monkeypatch.setattr(launcher, "_stop_daemon_watchdog", lambda: None)
    monkeypatch.setattr(launcher, "_set_tmux_ui_active", lambda *_: None)
    monkeypatch.setattr(ccb, "_cleanup_tmpclaude_artifacts", lambda: None)
    monkeypatch.setattr(ccb, "_cleanup_stale_runtime_dirs", lambda **_: None)
    monkeypatch.setattr(ccb, "_shrink_ccb_logs", lambda: None)
    monkeypatch.setattr(ccb, "_stop_codex_bridges", lambda *_: None)
    monkeypatch.setattr(ccb, "_should_shutdown_shared_askd", lambda *a, **k: (False, "test"))
    monkeypatch.setattr(ccb, "invalidate_roles_for_launch", lambda *_: None, raising=False)
    launcher.tmux_panes = {"codex": "%99"}
    launcher.extra_panes = {}
    launcher.terminal_type = "tmux"

    launcher.cleanup(kill_panes=True, clear_sessions=False, remove_runtime=False, quiet=True)

    assert order == ["mark", "kill"]


def test_cleanup_deactivates_only_owned_session_files_including_pi(monkeypatch, tmp_path):
    ccb = _load_ccb_module()
    monkeypatch.chdir(tmp_path)
    config = tmp_path / ".ccb"
    config.mkdir()
    launcher = ccb.AILauncher(providers=["codex", "pi"])
    launcher.session_id = "ai-own"
    launcher._live_slots = []
    launcher.providers = ["codex", "pi"]
    launcher.terminal_type = "tmux"
    for name, owner, active in (
        (".pi-session", "ai-own", True),
        (".codex-session", "ai-own", True),
        (".claude-session", "ai-other", True),
    ):
        (config / name).write_text(
            json.dumps({"session_id": owner, "active": active, "pane_id": "1"}),
            encoding="utf-8",
        )
    monkeypatch.setattr(launcher, "_stop_daemon_watchdog", lambda: None)
    monkeypatch.setattr(launcher, "_set_tmux_ui_active", lambda *_: None)
    monkeypatch.setattr(ccb, "_cleanup_tmpclaude_artifacts", lambda: None)
    monkeypatch.setattr(ccb, "_cleanup_stale_runtime_dirs", lambda **_: None)
    monkeypatch.setattr(ccb, "_shrink_ccb_logs", lambda: None)
    monkeypatch.setattr(ccb, "_stop_codex_bridges", lambda *_: None)
    monkeypatch.setattr(ccb, "_should_shutdown_shared_askd", lambda *a, **k: (False, "test"))
    monkeypatch.setattr(ccb, "invalidate_roles_for_launch", lambda *_: None, raising=False)

    launcher.cleanup(kill_panes=False, clear_sessions=True, remove_runtime=False, quiet=True)

    assert json.loads((config / ".pi-session").read_text())["active"] is False
    assert json.loads((config / ".codex-session").read_text())["active"] is False
    assert json.loads((config / ".claude-session").read_text())["active"] is True
    record = json.loads((Path.home() / ".ccb" / "run" / "ccb-session-ai-own.json").read_text())
    assert record["accepting_deliveries"] is False
    assert record.get("ending_at")


def _wait_until(predicate, timeout_s: float = 8.0, interval_s: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval_s)
    return False


@pytest.mark.skipif(not os.path.exists("/usr/bin/tmux"), reason="real tmux not available")
def test_real_isolated_tmux_canary_no_shell_notice_and_live_control(monkeypatch, tmp_path):
    """Real isolated tmux server (-L socket, never the user's server):
    an ended-launch notice must not reach a shell after a simulated launcher
    exit, while a live caller pane still receives one."""
    real_tmux = "/usr/bin/tmux"
    socket = f"ccb-canary-{os.getpid()}-{int(time.time() * 1000)}"
    tmux_base = [real_tmux, "-L", socket]

    def tmux(*args, **kwargs):
        return subprocess.run([*tmux_base, *args], capture_output=True, text=True, timeout=5, **kwargs)

    try:
        # Live-delivery control pane: foreground python3 reader.
        reader = tmp_path / "reader.py"
        out_file = tmp_path / "received.txt"
        reader.write_text(
            "import sys\n"
            f"out = open({str(out_file)!r}, 'w', encoding='utf-8')\n"
            "for line in sys.stdin:\n"
            "    out.write(line)\n"
            "    out.flush()\n",
            encoding="utf-8",
        )
        live_cmd = f"exec python3 {shlex.quote(str(reader))}"
        assert tmux("new-session", "-d", "-s", "live", "-x", "160", "-y", "40", live_cmd).returncode == 0
        live_pane = tmux("display-message", "-p", "-t", "live", "#{pane_id}").stdout.strip()
        assert live_pane

        # Simulated launcher-exit pane: foreground python3, synchronized
        # handshake, then exec bash.
        launcher_script = tmp_path / "exiting_launcher.py"
        ready_file = tmp_path / "launcher-ready"
        release_file = tmp_path / "launcher-release"
        launcher_script.write_text(
            "import os, sys, time\n"
            "from pathlib import Path\n"
            "Path(sys.argv[1]).write_text('ready')\n"
            "deadline = time.monotonic() + 15\n"
            "while not Path(sys.argv[2]).exists() and time.monotonic() < deadline:\n"
            "    time.sleep(0.02)\n"
            "os.execvp('bash', ['bash', '--norc', '--noprofile'])\n",
            encoding="utf-8",
        )
        assert tmux(
            "new-session", "-d", "-s", "exiting", "-x", "160", "-y", "40",
            f"exec python3 {shlex.quote(str(launcher_script))} "
            f"{shlex.quote(str(ready_file))} {shlex.quote(str(release_file))}",
        ).returncode == 0
        assert _wait_until(lambda: ready_file.exists()), "stand-in launcher did not signal readiness"
        exiting_pane = tmux("display-message", "-p", "-t", "exiting", "#{pane_id}").stdout.strip()
        assert exiting_pane

        # Hook subprocess PATH shim injects the isolated -L socket.
        shim_dir = tmp_path / "tmux-shim"
        shim_dir.mkdir()
        shim = shim_dir / "tmux"
        shim.write_text(
            f"#!/bin/sh\nexec {real_tmux} -L {socket} \"$@\"\n",
            encoding="utf-8",
        )
        shim.chmod(0o755)

        _register_legacy("ai-live", live_pane, tmp_path)
        _register_legacy("ai-exit", exiting_pane, tmp_path)
        from pane_registry import mark_launch_ending

        assert mark_launch_ending("ai-exit", terminal="tmux")

        env = os.environ.copy()
        env["PATH"] = str(shim_dir) + os.pathsep + env.get("PATH", "")
        env["CCB_CALLER_TERMINAL"] = "tmux"
        env["CCB_COMPLETION_HOOK_DEBUG"] = "0"
        hook_script = str(ROOT / "bin" / "ccb-completion-hook")

        def run_hook(launch: str, pane: str, message: str) -> subprocess.CompletedProcess:
            hook_env = env.copy()
            hook_env["CCB_CALLER_SESSION_ID"] = launch
            hook_env["CCB_CALLER_PANE_ID"] = pane
            hook_env["CCB_CALLER_TERMINAL"] = "tmux"
            return subprocess.run(
                [
                    sys.executable, hook_script,
                    "--provider", "mswea",
                    "--caller", "claude",
                    "--req-id", "canary-req",
                    "--reply", message,
                ],
                capture_output=True,
                text=True,
                timeout=15,
                env=hook_env,
            )

        # Live control: allowed delivery reaches the python reader.
        live_marker = "CANARY-LIVE-DELIVERED"
        result = run_hook("ai-live", live_pane, live_marker)
        assert result.returncode == 0, result.stderr
        assert _wait_until(lambda: out_file.exists() and live_marker in out_file.read_text(encoding="utf-8")), (
            "live control delivery did not reach the pane; "
            f"stderr={result.stderr!r} pane={tmux('capture-pane', '-p', '-t', live_pane).stdout!r}"
        )

        # Prove the stand-in launcher still owns the foreground when
        # delivery starts.
        foreground = tmux(
            "display-message", "-p", "-t", exiting_pane, "#{pane_current_command}"
        ).stdout.strip()
        assert foreground == "python3", foreground

        # Ended launch notice fired while the foreground is the exiting
        # python3 launcher (not a shell, so F2 alone would not catch it).
        result = run_hook("ai-exit", exiting_pane, "CANARY-MUST-NOT-RUN")
        assert result.returncode == 0, result.stderr
        assert tmux(
            "display-message", "-p", "-t", exiting_pane, "#{pane_current_command}"
        ).stdout.strip() == "python3"

        release_file.write_text("go", encoding="utf-8")
        # Wait for the simulated launcher to exit and bash to take over.
        assert _wait_until(
            lambda: "bash" in tmux("display-message", "-p", "-t", exiting_pane, "#{pane_current_command}").stdout
        ), "simulated launcher did not exit into bash"
        time.sleep(0.3)
        captured = tmux("capture-pane", "-p", "-t", exiting_pane).stdout
        assert "CANARY-MUST-NOT-RUN" not in captured
        assert "CCB_REQ_ID" not in captured
        assert "CCB_TASK_INCOMPLETE" not in captured
    finally:
        subprocess.run([*tmux_base, "kill-server"], capture_output=True, timeout=5)


def test_debug_start_line_reports_route_presence_and_suppression_reason(monkeypatch, tmp_path):
    hook = _load_hook_module()
    _register_legacy("ai-1", "%0", tmp_path)
    log_file = tmp_path / "hook-debug.log"
    sent: list = []
    monkeypatch.setattr(hook, "send_via_tmux", lambda pane, msg: sent.append(pane) or True)
    calls = _no_subprocess(monkeypatch, hook)

    _run_hook(
        monkeypatch,
        hook,
        env={
            "CCB_CALLER_PANE_ID": "%0",
            "CCB_CALLER_TERMINAL": "tmux",
            "CCB_CALLER_SESSION_ID": "ai-1",
            "CCB_COMPLETION_HOOK_DEBUG_LOG": str(log_file),
        },
    )
    assert hook.main() == 0
    text = log_file.read_text(encoding="utf-8")
    assert "route=absent" in text
    assert "delivery suppressed" not in text

    _run_hook(
        monkeypatch,
        hook,
        env={
            "CCB_CALLER_PANE_ID": "%0",
            "CCB_CALLER_TERMINAL": "tmux",
            "CCB_CALLER_SESSION_ID": "ai-1",
            "CCB_ROUTE_LAUNCH_ID": "ai-1",
            "CCB_CALLER_LIVE_ID": "",
            "CCB_COMPLETION_HOOK_DEBUG_LOG": str(log_file),
        },
    )
    assert hook.main() == 0
    text = log_file.read_text(encoding="utf-8")
    assert "route=present" in text
    assert calls == []


def test_c1_launch_ended_during_slow_tmux_probe_suppresses(monkeypatch, tmp_path):
    from pane_registry import mark_launch_ending

    hook = _load_hook_module()
    _register_legacy("ai-1", "%0", tmp_path)
    pasted: list = []
    keyed: list = []
    all_calls: list = []

    def _fake_run(cmd, **kwargs):
        all_calls.append(cmd)
        if cmd[:2] == ["tmux", "display-message"] and "#{pane_current_command}" in cmd:
            mark_launch_ending("ai-1")
            return SimpleNamespace(returncode=0, stdout="python3", stderr="")
        if cmd[:2] == ["tmux", "display-message"]:
            return SimpleNamespace(returncode=0, stdout="0", stderr="")
        if cmd[:2] == ["tmux", "load-buffer"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:2] == ["tmux", "paste-buffer"]:
            pasted.append(cmd)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:2] == ["tmux", "send-keys"]:
            keyed.append(cmd)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:2] == ["tmux", "delete-buffer"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(hook.subprocess, "run", _fake_run)
    monkeypatch.setattr(hook, "find_ask_command", lambda: "/fake/ask")
    monkeypatch.setenv("CCB_TMUX_ENTER_DELAY", "0")
    monkeypatch.setenv("CCB_TMUX_ENTER_RETRY_DELAY", "0")
    _run_hook(
        monkeypatch,
        hook,
        env={
            "CCB_CALLER_PANE_ID": "%0",
            "CCB_CALLER_TERMINAL": "tmux",
            "CCB_CALLER_SESSION_ID": "ai-1",
            "CCB_COMPLETION_STATUS": "incomplete",
            "CCB_DONE_SEEN": "0",
        },
    )

    assert hook.main() == 0
    assert pasted == []
    assert keyed == []
    assert not any("/fake/ask" in str(cmd) for cmd in all_calls)


def test_c1_launch_ended_during_enter_probe_and_retry_suppresses(monkeypatch, tmp_path):
    from pane_registry import mark_launch_ending

    for trigger_probe, fail_first_key in ((4, False), (5, True)):
        hook = _load_hook_module(f"ccb_hook_c1_enter_{trigger_probe}")
        launch = f"ai-c1-{trigger_probe}"
        _register_legacy(launch, "%0", tmp_path)
        probes = {"n": 0}
        pasted: list = []
        keyed: list = []
        all_calls: list = []

        def _fake_run(cmd, **kwargs):
            all_calls.append(cmd)
            probes["n"] += 1
            if cmd[:2] == ["tmux", "display-message"] and "#{pane_current_command}" in cmd:
                # Count only foreground probes separately, not the mode query.
                probes["n"] -= 1  # undo for non-foreground? handled below
                return SimpleNamespace(returncode=0, stdout="python3", stderr="")
            if cmd[:2] == ["tmux", "display-message"]:
                return SimpleNamespace(returncode=0, stdout="0", stderr="")
            if cmd[:2] == ["tmux", "load-buffer"]:
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if cmd[:2] == ["tmux", "paste-buffer"]:
                pasted.append(cmd)
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if cmd[:2] == ["tmux", "send-keys"]:
                keyed.append(cmd)
                rc = 1 if fail_first_key and len(keyed) == 1 else 0
                return SimpleNamespace(returncode=rc, stdout="", stderr="")
            if cmd[:2] == ["tmux", "delete-buffer"]:
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        probe_counter = {"n": 0}

        def _counting_run(cmd, **kwargs):
            if cmd[:2] == ["tmux", "display-message"] and "#{pane_current_command}" in cmd:
                probe_counter["n"] += 1
                if probe_counter["n"] == trigger_probe:
                    mark_launch_ending(launch)
            return _fake_run(cmd, **kwargs)

        monkeypatch.setattr(hook.subprocess, "run", _counting_run)
        monkeypatch.setattr(hook, "find_ask_command", lambda: "/fake/ask")
        monkeypatch.setenv("CCB_TMUX_ENTER_DELAY", "0")
        monkeypatch.setenv("CCB_TMUX_ENTER_RETRY_DELAY", "0")
        _run_hook(
            monkeypatch,
            hook,
            env={
                "CCB_CALLER_PANE_ID": "%0",
                "CCB_CALLER_TERMINAL": "tmux",
                "CCB_CALLER_SESSION_ID": launch,
                "CCB_COMPLETION_STATUS": "incomplete",
                "CCB_DONE_SEEN": "0",
            },
        )

        assert hook.main() == 0
        assert len(pasted) == 1
        if fail_first_key:
            assert len(keyed) == 1, keyed
        else:
            assert keyed == [], keyed
        assert not any("/fake/ask" in str(cmd) for cmd in all_calls)


def test_c1_launch_ended_during_wezterm_probe_and_enter_probe_suppresses(monkeypatch, tmp_path):
    from pane_registry import mark_launch_ending

    for trigger_list, expect_send_text in ((1, False), (2, True)):
        hook = _load_hook_module(f"ccb_hook_c1_wez_{trigger_list}")
        launch = f"ai-c1-wez-{trigger_list}"
        assert upsert_registry(
            {
                "ccb_session_id": launch,
                "work_dir": str(tmp_path),
                "providers": {"claude": {"pane_id": "%0", "terminal": "wezterm"}},
            }
        )
        lists = {"n": 0}
        sent_text: list = []
        sent_keys: list = []
        no_paste: list = []
        all_calls: list = []

        def _fake_run(cmd, **kwargs):
            all_calls.append(cmd)
            if cmd[:3] == ["wezterm", "cli", "list"]:
                lists["n"] += 1
                if lists["n"] == trigger_list:
                    mark_launch_ending(launch)
                return SimpleNamespace(returncode=0, stdout='[{"pane_id": "%0"}]', stderr="")
            if "send-key" in cmd:
                sent_keys.append(cmd)
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if "send-text" in cmd and "--no-paste" in cmd:
                no_paste.append(cmd)
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if "send-text" in cmd:
                sent_text.append(cmd)
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(hook, "find_wezterm_cli", lambda: "wezterm")
        monkeypatch.setattr(hook.subprocess, "run", _fake_run)
        monkeypatch.setattr(hook, "find_ask_command", lambda: "/fake/ask")
        monkeypatch.setattr("time.sleep", lambda _s: None)
        _run_hook(
            monkeypatch,
            hook,
            env={
                "CCB_CALLER_PANE_ID": "%0",
                "CCB_CALLER_TERMINAL": "wezterm",
                "CCB_CALLER_SESSION_ID": launch,
                "CCB_COMPLETION_STATUS": "incomplete",
                "CCB_DONE_SEEN": "0",
            },
        )

        assert hook.main() == 0
        assert len(sent_text) == (1 if expect_send_text else 0)
        assert sent_keys == []
        assert no_paste == []
        assert not any("/fake/ask" in str(cmd) for cmd in all_calls)


def test_c1_failed_probes_suppress_not_allow(monkeypatch, tmp_path):
    hook = _load_hook_module()
    _register_legacy("ai-1", "%0", tmp_path)
    pasted: list = []
    all_calls: list = []

    def _fake_tmux(cmd, **kwargs):
        all_calls.append(cmd)
        if cmd[:2] == ["tmux", "display-message"] and "#{pane_current_command}" in cmd:
            raise subprocess.TimeoutExpired(cmd=["tmux"], timeout=2)
        if cmd[:2] == ["tmux", "paste-buffer"]:
            pasted.append(cmd)
        return SimpleNamespace(returncode=0, stdout="0", stderr="")

    monkeypatch.setattr(hook.subprocess, "run", _fake_tmux)
    monkeypatch.setattr(hook, "find_ask_command", lambda: "/fake/ask")
    _run_hook(
        monkeypatch,
        hook,
        env={
            "CCB_CALLER_PANE_ID": "%0",
            "CCB_CALLER_TERMINAL": "tmux",
            "CCB_CALLER_SESSION_ID": "ai-1",
        },
    )
    assert hook.main() == 0
    assert pasted == []
    assert not any("/fake/ask" in str(cmd) for cmd in all_calls)

    hook2 = _load_hook_module("ccb_hook_c1_wez_fail")
    assert upsert_registry(
        {
            "ccb_session_id": "ai-wez-fail",
            "work_dir": str(tmp_path),
            "providers": {"claude": {"pane_id": "%0", "terminal": "wezterm"}},
        }
    )
    sent_text: list = []
    wez_calls: list = []

    def _fake_wez(cmd, **kwargs):
        wez_calls.append(cmd)
        if cmd[:3] == ["wezterm", "cli", "list"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="timeout")
        if "send-text" in cmd:
            sent_text.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(hook2, "find_wezterm_cli", lambda: "wezterm")
    monkeypatch.setattr(hook2.subprocess, "run", _fake_wez)
    monkeypatch.setattr(hook2, "find_ask_command", lambda: "/fake/ask")
    _run_hook(
        monkeypatch,
        hook2,
        env={
            "CCB_CALLER_PANE_ID": "%0",
            "CCB_CALLER_TERMINAL": "wezterm",
            "CCB_CALLER_SESSION_ID": "ai-wez-fail",
        },
    )
    assert hook2.main() == 0
    assert sent_text == []
    assert not any("/fake/ask" in str(cmd) for cmd in wez_calls)


def test_c2_marker_survives_overlapping_writers_and_claude_completion_writer(
    monkeypatch, tmp_path
):
    from pane_registry import (
        launch_ending_marker_path,
        launch_record_ended,
        load_registry_by_session_id,
        mark_launch_ending,
        registry_path_for_session,
        upsert_registry,
    )

    hook = _load_hook_module()
    _register_legacy("ai-1", "%0", tmp_path)
    record_path = registry_path_for_session("ai-1")
    snapshot_text = record_path.read_text(encoding="utf-8")
    snapshot = load_registry_by_session_id("ai-1")
    assert snapshot is not None
    assert mark_launch_ending("ai-1")
    assert launch_ending_marker_path("ai-1").exists()

    # Real interleaving: an older registry snapshot read BEFORE the mark is
    # written AFTER it (the unlocked read-modify-write race). The JSON loses
    # the in-record ended fields; the independent marker must still suppress.
    record_path.write_text(snapshot_text, encoding="utf-8")
    record = load_registry_by_session_id("ai-1")
    assert record is not None
    assert "accepting_deliveries" not in record
    assert "ending_at" not in record
    assert launch_ending_marker_path("ai-1").exists()
    assert launch_record_ended(record)

    sent: list = []
    monkeypatch.setattr(hook, "send_via_tmux", lambda pane, msg: sent.append(pane) or True)
    calls = _no_subprocess(monkeypatch, hook)
    _run_hook(
        monkeypatch,
        hook,
        env={
            "CCB_CALLER_PANE_ID": "%0",
            "CCB_CALLER_TERMINAL": "tmux",
            "CCB_CALLER_SESSION_ID": "ai-1",
        },
    )
    assert hook.main() == 0
    assert sent == []
    assert calls == []

    # Same write shape as the Claude completion writer at claude.py:1127.
    assert upsert_registry(
        {
            "ccb_session_id": "ai-1",
            "ccb_project_id": snapshot.get("ccb_project_id"),
            "work_dir": str(tmp_path),
            "terminal": "tmux",
            "providers": {
                "claude": {
                    "pane_id": "%0",
                    "pane_title_marker": "CCB-Claude-test",
                    "session_file": str(tmp_path / ".claude-session"),
                    "claude_session_id": "claude-1",
                    "claude_session_path": str(tmp_path / "claude.jsonl"),
                    "active": True,
                }
            },
        }
    )
    record = load_registry_by_session_id("ai-1")
    assert record is not None and launch_record_ended(record)
    assert hook.main() == 0
    assert sent == []
    assert calls == []


def test_c3_delete_buffer_error_preserves_suppressed_result(monkeypatch):
    hook = _load_hook_module()
    allow = {"value": True}
    pasted: list = []
    keyed: list = []

    def _gate():
        return (True, "") if allow["value"] else (False, "launch ended")

    def _fake_run(cmd, **kwargs):
        if cmd[:2] == ["tmux", "display-message"] and "#{pane_current_command}" in cmd:
            return SimpleNamespace(returncode=0, stdout="python3", stderr="")
        if cmd[:2] == ["tmux", "display-message"]:
            return SimpleNamespace(returncode=0, stdout="0", stderr="")
        if cmd[:2] == ["tmux", "load-buffer"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:2] == ["tmux", "paste-buffer"]:
            pasted.append(cmd)
            allow["value"] = False
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:2] == ["tmux", "send-keys"]:
            keyed.append(cmd)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:2] == ["tmux", "delete-buffer"]:
            raise subprocess.TimeoutExpired(cmd=["tmux"], timeout=2)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(hook.subprocess, "run", _fake_run)
    monkeypatch.setenv("CCB_TMUX_ENTER_DELAY", "0")
    monkeypatch.setenv("CCB_TMUX_ENTER_RETRY_DELAY", "0")
    setattr(hook, "_ACTIVE_GATE", _gate)
    try:
        result = hook.send_via_tmux("%0", "notice")
    finally:
        setattr(hook, "_ACTIVE_GATE", None)
    assert result == hook.DELIVERY_SUPPRESSED
    assert len(pasted) == 1
    assert keyed == []


def test_c3_transport_failure_has_no_ask_notify_fallback(monkeypatch, tmp_path):
    hook = _load_hook_module()
    _register_legacy("ai-1", "%0", tmp_path)
    all_calls: list = []

    def _fake_run(cmd, **kwargs):
        all_calls.append(cmd)
        if cmd[:2] == ["tmux", "display-message"] and "#{pane_current_command}" in cmd:
            return SimpleNamespace(returncode=0, stdout="python3", stderr="")
        if cmd[:2] == ["tmux", "display-message"]:
            return SimpleNamespace(returncode=0, stdout="0", stderr="")
        if cmd[:2] == ["tmux", "load-buffer"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="failed")
        if cmd[:2] == ["tmux", "delete-buffer"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr(hook.subprocess, "run", _fake_run)
    monkeypatch.setattr(hook, "find_ask_command", lambda: "/fake/ask")
    _run_hook(
        monkeypatch,
        hook,
        env={
            "CCB_CALLER_PANE_ID": "%0",
            "CCB_CALLER_TERMINAL": "tmux",
            "CCB_CALLER_SESSION_ID": "ai-1",
        },
    )
    assert hook.main() == 0
    assert not any("/fake/ask" in str(cmd) for cmd in all_calls)


def test_c4_second_claimant_between_load_and_paste_suppresses(monkeypatch, tmp_path):
    from pane_registry import mark_launch_ending  # noqa: F401

    for inject_second, expect_delivery in ((True, False), (False, True)):
        hook = _load_hook_module(f"ccb_hook_c4_second_{inject_second}")
        launch = f"ai-c4-second-{inject_second}"
        _register_legacy(launch, "%0", tmp_path)
        pasted: list = []
        keyed: list = []
        all_calls: list = []

        def _fake_run(cmd, **kwargs):
            all_calls.append(cmd)
            if cmd[:2] == ["tmux", "display-message"] and "#{pane_current_command}" in cmd:
                return SimpleNamespace(returncode=0, stdout="python3", stderr="")
            if cmd[:2] == ["tmux", "display-message"]:
                return SimpleNamespace(returncode=0, stdout="0", stderr="")
            if cmd[:2] == ["tmux", "load-buffer"]:
                if inject_second:
                    upsert_registry(
                        {
                            "ccb_session_id": launch,
                            "work_dir": str(tmp_path),
                            "live_sessions": [
                                {
                                    "live_id": "claude-1",
                                    "provider": "claude",
                                    "pane_id": "%0",
                                    "terminal": "tmux",
                                    "active": True,
                                },
                                {
                                    "live_id": "claude-2",
                                    "provider": "claude",
                                    "pane_id": "%0",
                                    "terminal": "tmux",
                                    "active": True,
                                },
                            ],
                        }
                    )
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if cmd[:2] == ["tmux", "paste-buffer"]:
                pasted.append(cmd)
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if cmd[:2] == ["tmux", "send-keys"]:
                keyed.append(cmd)
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if cmd[:2] == ["tmux", "delete-buffer"]:
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(hook.subprocess, "run", _fake_run)
        monkeypatch.setattr(hook, "find_ask_command", lambda: "/fake/ask")
        monkeypatch.setenv("CCB_TMUX_ENTER_DELAY", "0")
        monkeypatch.setenv("CCB_TMUX_ENTER_RETRY_DELAY", "0")
        _run_hook(
            monkeypatch,
            hook,
            env={
                "CCB_CALLER_PANE_ID": "%0",
                "CCB_CALLER_TERMINAL": "tmux",
                "CCB_CALLER_SESSION_ID": launch,
                "CCB_COMPLETION_STATUS": "incomplete",
                "CCB_DONE_SEEN": "0",
            },
        )
        assert hook.main() == 0
        if expect_delivery:
            assert len(pasted) == 1
            assert len(keyed) == 1
        else:
            assert pasted == []
            assert keyed == []
        assert not any("/fake/ask" in str(cmd) for cmd in all_calls)


def test_c4_contradictory_caller_and_route_launch_ids_suppress(monkeypatch, tmp_path):
    hook = _load_hook_module()
    _register_legacy("ai-1", "%0", tmp_path)
    _register_legacy("ai-2", "%0", tmp_path)
    sent: list = []
    monkeypatch.setattr(hook, "send_via_tmux", lambda pane, msg: sent.append(pane) or True)
    calls = _no_subprocess(monkeypatch, hook)

    _run_hook(
        monkeypatch,
        hook,
        env={
            "CCB_CALLER_PANE_ID": "%0",
            "CCB_CALLER_TERMINAL": "tmux",
            "CCB_CALLER_SESSION_ID": "ai-1",
            "CCB_ROUTE_LAUNCH_ID": "ai-2",
        },
    )
    assert hook.main() == 0
    assert sent == []
    assert calls == []

    _run_hook(
        monkeypatch,
        hook,
        env={
            "CCB_CALLER_PANE_ID": "%0",
            "CCB_CALLER_TERMINAL": "tmux",
            "CCB_CALLER_SESSION_ID": "ai-1",
            "CCB_ROUTE_LAUNCH_ID": "ai-1",
        },
    )
    assert hook.main() == 0
    assert sent == ["%0"]
    assert calls == []


def test_l2_marker_failure_with_dead_launcher_suppresses(monkeypatch, tmp_path):
    import pane_registry

    hook = _load_hook_module()
    assert upsert_registry(
        {
            "ccb_session_id": "ai-dead",
            "ccb_pid": 999999,
            "work_dir": str(tmp_path),
            "providers": {"claude": {"pane_id": "%0", "terminal": "tmux"}},
        }
    )
    monkeypatch.setattr(
        pane_registry,
        "atomic_write_text",
        lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")),
    )
    assert pane_registry.mark_launch_ending("ai-dead") is False
    assert not pane_registry.launch_ending_marker_path("ai-dead").exists()

    sent: list = []
    monkeypatch.setattr(hook, "send_via_tmux", lambda pane, msg: sent.append(pane) or True)
    calls = _no_subprocess(monkeypatch, hook)
    _run_hook(
        monkeypatch,
        hook,
        env={
            "CCB_CALLER_PANE_ID": "%0",
            "CCB_CALLER_TERMINAL": "tmux",
            "CCB_CALLER_SESSION_ID": "ai-dead",
        },
    )
    assert hook.main() == 0
    assert sent == []
    assert calls == []


def test_l2_marker_failure_with_alive_launcher_is_documented_residual(monkeypatch, tmp_path):
    import os
    import pane_registry
    import launcher_identity

    hook = _load_hook_module()
    pid = os.getpid()
    identity = launcher_identity.process_identity(pid)
    assert identity
    assert upsert_registry(
        {
            "ccb_session_id": "ai-alive",
            "ccb_pid": pid,
            "work_dir": str(tmp_path),
            "providers": {"claude": {"pane_id": "%0", "terminal": "tmux"}},
            **identity,
        }
    )
    monkeypatch.setattr(
        pane_registry,
        "atomic_write_text",
        lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")),
    )
    assert pane_registry.mark_launch_ending("ai-alive") is False
    sent: list = []
    monkeypatch.setattr(hook, "send_via_tmux", lambda pane, msg: sent.append(pane) or True)
    calls = _no_subprocess(monkeypatch, hook)
    _run_hook(
        monkeypatch,
        hook,
        env={
            "CCB_CALLER_PANE_ID": "%0",
            "CCB_CALLER_TERMINAL": "tmux",
            "CCB_CALLER_SESSION_ID": "ai-alive",
        },
    )
    # Known residual: marker write fails while the launcher is alive, so the
    # hook cannot prove the launch ended. A5 reduces the shutdown window only
    # on a POSIX foreground tty -- not after the flush, not on Windows, not
    # with non-tty stdin; single-provider OpenCode's execvpe handoff bypasses
    # launcher cleanup entirely.
    assert hook.main() == 0
    assert sent == ["%0"]
    assert calls == []


def test_cleanup_retries_marker_once_and_logs_failure(monkeypatch, tmp_path, capsys):
    ccb = _load_ccb_module()
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".ccb").mkdir()
    launcher = ccb.AILauncher(providers=["codex"])
    calls: list = []

    def _fail_mark(*args, **kwargs):
        calls.append(args)
        return False

    monkeypatch.setattr(ccb, "mark_launch_ending", _fail_mark)
    monkeypatch.setattr(launcher, "_stop_daemon_watchdog", lambda: None)
    monkeypatch.setattr(launcher, "_set_tmux_ui_active", lambda *_: None)
    monkeypatch.setattr(ccb, "_cleanup_tmpclaude_artifacts", lambda: None)
    monkeypatch.setattr(ccb, "_cleanup_stale_runtime_dirs", lambda **_: None)
    monkeypatch.setattr(ccb, "_shrink_ccb_logs", lambda: None)
    monkeypatch.setattr(ccb, "_stop_codex_bridges", lambda *_: None)
    monkeypatch.setattr(ccb, "_should_shutdown_shared_askd", lambda *a, **k: (False, "test"))
    monkeypatch.setattr(ccb, "invalidate_roles_for_launch", lambda *_: None, raising=False)

    launcher.cleanup(kill_panes=False, clear_sessions=False, remove_runtime=False, quiet=True)

    assert len(calls) == 2
    assert "Failed to record launch ending marker" in capsys.readouterr().err


def test_cleanup_retries_marker_after_exception_and_succeeds(monkeypatch, tmp_path, capsys):
    ccb = _load_ccb_module()
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".ccb").mkdir()
    launcher = ccb.AILauncher(providers=["codex"])
    calls: list = []

    def _flaky_mark(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise OSError("transient")
        return True

    monkeypatch.setattr(ccb, "mark_launch_ending", _flaky_mark)
    monkeypatch.setattr(launcher, "_stop_daemon_watchdog", lambda: None)
    monkeypatch.setattr(launcher, "_set_tmux_ui_active", lambda *_: None)
    monkeypatch.setattr(ccb, "_cleanup_tmpclaude_artifacts", lambda: None)
    monkeypatch.setattr(ccb, "_cleanup_stale_runtime_dirs", lambda **_: None)
    monkeypatch.setattr(ccb, "_shrink_ccb_logs", lambda: None)
    monkeypatch.setattr(ccb, "_stop_codex_bridges", lambda *_: None)
    monkeypatch.setattr(ccb, "_should_shutdown_shared_askd", lambda *a, **k: (False, "test"))
    monkeypatch.setattr(ccb, "invalidate_roles_for_launch", lambda *_: None, raising=False)

    launcher.cleanup(kill_panes=False, clear_sessions=False, remove_runtime=False, quiet=True)

    assert len(calls) == 2
    assert "Failed to record launch ending marker" not in capsys.readouterr().err


def _run_a5_pty_scenario(ccb, tmp_path, scenario):
    import fcntl
    import select
    import signal
    import termios
    import time

    def _write_tty(fd, payload):
        def _side_effect(*_a, **_k):
            os.write(fd, payload)

        return _side_effect

    if scenario in ("flush", "no_flush"):
        master_fd, slave_fd = os.openpty()
        os.setsid()
        fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)
        try:
            os.tcsetpgrp(slave_fd, os.getpgrp())
        except Exception:
            pass
        assert os.tcgetpgrp(slave_fd) == os.getpgrp()
        stdin_file = os.fdopen(os.dup(slave_fd), "r")
        ccb.sys.stdin = stdin_file
        payload = b"TYPED-DURING-CLEANUP\n"
        project = tmp_path / f"a5-project-{scenario}"
        project.mkdir(parents=True, exist_ok=True)
        (project / ".ccb").mkdir(exist_ok=True)
        os.chdir(project)
        launcher = ccb.AILauncher(providers=["codex"])
        launcher._stop_daemon_watchdog = lambda: None
        launcher._set_tmux_ui_active = lambda *_: None
        ccb._cleanup_tmpclaude_artifacts = _write_tty(master_fd, payload)
        ccb._cleanup_stale_runtime_dirs = lambda **_: None
        ccb._shrink_ccb_logs = lambda: None
        ccb._stop_codex_bridges = lambda *_: None
        ccb._should_shutdown_shared_askd = lambda *a, **k: (False, "test")
        try:
            import live_roles

            live_roles.invalidate_roles_for_launch = lambda *_: None
        except Exception:
            pass
        if scenario == "no_flush":
            ccb._discard_pending_tty_input = lambda: None
        launcher.cleanup(
            kill_panes=False, clear_sessions=False, remove_runtime=False, quiet=True
        )
        ready, _, _ = select.select([slave_fd], [], [], 0.05)
        if scenario == "flush":
            assert not ready, "foreground-owned cleanup did not flush"
        else:
            assert ready, "no-flush control lost pending bytes"
            assert os.read(slave_fd, 64) == payload

    elif scenario == "background":
        master_fd, slave_fd = os.openpty()
        os.setsid()
        fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)
        try:
            os.tcsetpgrp(slave_fd, os.getpgrp())
        except Exception:
            pass
        stdin_file = os.fdopen(os.dup(slave_fd), "r")
        ccb.sys.stdin = stdin_file
        payload = b"BACKGROUND-BYTES\n"
        other = os.fork()
        if other == 0:
            try:
                os.setpgid(0, 0)
                time.sleep(3)
            finally:
                os._exit(0)
        try:
            os.setpgid(other, other)
        except Exception:
            pass
        assert os.tcsetpgrp(slave_fd, other) is None
        assert os.tcgetpgrp(slave_fd) == other
        sig_seen: list[str] = []
        signal.signal(signal.SIGTTOU, lambda *_: sig_seen.append("SIGTTOU"))
        project = tmp_path / "a5-project-background"
        project.mkdir(parents=True, exist_ok=True)
        (project / ".ccb").mkdir(exist_ok=True)
        os.chdir(project)
        launcher = ccb.AILauncher(providers=["codex"])
        launcher._stop_daemon_watchdog = lambda: None
        launcher._set_tmux_ui_active = lambda *_: None
        ccb._cleanup_tmpclaude_artifacts = _write_tty(master_fd, payload)
        ccb._cleanup_stale_runtime_dirs = lambda **_: None
        ccb._shrink_ccb_logs = lambda: None
        ccb._stop_codex_bridges = lambda *_: None
        ccb._should_shutdown_shared_askd = lambda *a, **k: (False, "test")
        try:
            import live_roles

            live_roles.invalidate_roles_for_launch = lambda *_: None
        except Exception:
            pass
        launcher.cleanup(
            kill_panes=False, clear_sessions=False, remove_runtime=False, quiet=True
        )
        assert sig_seen == [], sig_seen
        signal.signal(signal.SIGTTOU, signal.SIG_IGN)
        try:
            os.tcsetpgrp(slave_fd, os.getpgrp())
        except Exception:
            pass
        ready, _, _ = select.select([slave_fd], [], [], 0.05)
        assert ready, "background cleanup unexpectedly flushed"
        assert os.read(slave_fd, 64) == payload
        try:
            os.kill(other, signal.SIGTERM)
        except Exception:
            pass
        try:
            os.waitpid(other, 0)
        except Exception:
            pass

    elif scenario == "unrelated_pty":
        master_a, slave_a = os.openpty()
        os.setsid()
        fcntl.ioctl(slave_a, termios.TIOCSCTTY, 0)
        try:
            os.tcsetpgrp(slave_a, os.getpgrp())
        except Exception:
            pass
        assert os.tcgetpgrp(slave_a) == os.getpgrp()
        ccb.sys.stdin = os.fdopen(os.dup(slave_a), "r")
        master_b, slave_b = os.openpty()
        payload = b"UNRELATED-PTY-BYTES\n"
        os.write(master_b, payload)
        ccb.sys.stdin = os.fdopen(os.dup(slave_b), "r")
        project = tmp_path / "a5-project-unrelated"
        project.mkdir(parents=True, exist_ok=True)
        (project / ".ccb").mkdir(exist_ok=True)
        os.chdir(project)
        launcher = ccb.AILauncher(providers=["codex"])
        launcher._stop_daemon_watchdog = lambda: None
        launcher._set_tmux_ui_active = lambda *_: None
        ccb._cleanup_tmpclaude_artifacts = lambda *a, **k: None
        ccb._cleanup_stale_runtime_dirs = lambda **_: None
        ccb._shrink_ccb_logs = lambda: None
        ccb._stop_codex_bridges = lambda *_: None
        ccb._should_shutdown_shared_askd = lambda *a, **k: (False, "test")
        try:
            import live_roles

            live_roles.invalidate_roles_for_launch = lambda *_: None
        except Exception:
            pass
        launcher.cleanup(
            kill_panes=False, clear_sessions=False, remove_runtime=False, quiet=True
        )
        ready, _, _ = select.select([slave_b], [], [], 0.05)
        assert ready, "unrelated pty stdin was flushed"
        assert os.read(slave_b, 64) == payload

    elif scenario == "raising_kill_pane":
        master_fd, slave_fd = os.openpty()
        os.setsid()
        fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)
        try:
            os.tcsetpgrp(slave_fd, os.getpgrp())
        except Exception:
            pass
        assert os.tcgetpgrp(slave_fd) == os.getpgrp()
        ccb.sys.stdin = os.fdopen(os.dup(slave_fd), "r")
        payload = b"KILL-PANE-RAISES\n"
        project = tmp_path / "a5-project-raising"
        project.mkdir(parents=True, exist_ok=True)
        (project / ".ccb").mkdir(exist_ok=True)
        os.chdir(project)
        launcher = ccb.AILauncher(providers=["codex"])
        launcher._stop_daemon_watchdog = lambda: None
        launcher._set_tmux_ui_active = lambda *_: None
        ccb._cleanup_tmpclaude_artifacts = _write_tty(master_fd, payload)
        ccb._cleanup_stale_runtime_dirs = lambda **_: None
        ccb._shrink_ccb_logs = lambda: None
        ccb._stop_codex_bridges = lambda *_: None
        ccb._should_shutdown_shared_askd = lambda *a, **k: (False, "test")
        try:
            import live_roles

            live_roles.invalidate_roles_for_launch = lambda *_: None
        except Exception:
            pass

        class _RaisingBackend:
            def kill_pane(self, pane_id):
                raise RuntimeError("kill_pane exploded")

        ccb.TmuxBackend = lambda: _RaisingBackend()
        launcher.terminal_type = "tmux"
        launcher.tmux_panes = {"codex": "%99"}
        launcher.extra_panes = {}
        raised = False
        try:
            launcher.cleanup(
                kill_panes=True, clear_sessions=False, remove_runtime=False, quiet=True
            )
        except RuntimeError:
            raised = True
        assert raised, "kill_pane exception was not propagated"
        ready, _, _ = select.select([slave_fd], [], [], 0.05)
        assert not ready, "finally flush did not run after kill_pane raised"
    else:
        raise AssertionError(scenario)
    return {"scenario": scenario}


def test_a5_pty_scenarios(tmp_path):
    ccb = _load_ccb_module()
    for scenario in (
        "flush",
        "no_flush",
        "background",
        "unrelated_pty",
        "raising_kill_pane",
    ):
        result_path = tmp_path / f"a5-result-{scenario}.json"
        pid = os.fork()
        if pid == 0:
            try:
                payload = _run_a5_pty_scenario(ccb, tmp_path, scenario)
            except BaseException as exc:
                try:
                    result_path.write_text(
                        json.dumps({"error": f"{type(exc).__name__}: {exc}"}),
                        encoding="utf-8",
                    )
                finally:
                    os._exit(2)
            try:
                result_path.write_text(json.dumps(payload), encoding="utf-8")
            finally:
                os._exit(0)
        _, status = os.waitpid(pid, 0)
        assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, (
            result_path.read_text(encoding="utf-8") if result_path.exists() else f"status={status}"
        )
