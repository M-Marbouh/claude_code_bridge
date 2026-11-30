# This repo puts lib/ on sys.path at runtime (test/conftest.py) and ships no pyright
# configuration, so the workspace-rooted analyzer cannot see these flat imports.
# pyright: reportMissingImports=false
from __future__ import annotations

import json
from pathlib import Path

import gaskd_session
import pytest


class FakeTmuxBackend:
    def __init__(self) -> None:
        self.alive: dict[str, bool] = {}
        self.crash_logs: list[tuple[str, str]] = []
        self.respawned: list[str] = []
        self.marker_map: dict[str, str] = {}

    def is_alive(self, pane_id: str) -> bool:
        return bool(self.alive.get(pane_id, False))

    def is_pane_dead(self, pane_id: str) -> bool:
        return pane_id in self.alive and not self.alive[pane_id]

    def pane_belongs_to_cwd(self, pane_id: str, work_dir: str) -> bool:
        return True

    def pane_has_different_ccb_marker(self, pane_id: str, marker: str) -> bool:
        return False

    def find_pane_by_title_marker(self, marker: str, cwd_hint: str = "") -> str | None:
        for prefix, pane in self.marker_map.items():
            if marker.startswith(prefix) or prefix.startswith(marker):
                return pane
        return None

    def save_crash_log(self, pane_id: str, crash_log_path: str, *, lines: int = 1000) -> None:
        self.crash_logs.append((pane_id, crash_log_path))

    def respawn_pane(self, pane_id: str, *, cmd: str, cwd: str | None = None,
                     stderr_log_path: str | None = None, remain_on_exit: bool = True,
                     kill_live: bool = True) -> None:
        self.respawned.append(pane_id)
        self.alive[pane_id] = True


def test_gaskd_ensure_pane_respawns_dead_pane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """When pane is dead, ensure_pane should respawn it and update session file."""
    session_path = tmp_path / ".gemini-session"
    session_path.write_text(
        json.dumps({
            "session_id": "test-session",
            "terminal": "tmux",
            "pane_id": "%1",
            "pane_title_marker": "CCB-gemini-test",
            "runtime_dir": str(tmp_path),
            "work_dir": str(tmp_path),
            "active": True,
            "start_cmd": "gemini-cli",
        }),
        encoding="utf-8",
    )

    backend = FakeTmuxBackend()
    backend.alive = {"%1": False, "%2": False}
    backend.marker_map = {"CCB-gemini": "%2"}
    monkeypatch.setattr(gaskd_session, "get_backend_for_session", lambda data: backend)

    sess = gaskd_session.load_project_session(tmp_path)
    assert sess is not None

    ok, pane = sess.ensure_pane()
    assert ok is True
    assert pane == "%2"
    assert "%2" in backend.respawned

    data = json.loads(session_path.read_text(encoding="utf-8"))
    assert data["pane_id"] == "%2"


def test_gaskd_ensure_pane_already_alive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """When pane is already alive, ensure_pane should return success immediately."""
    session_path = tmp_path / ".gemini-session"
    session_path.write_text(
        json.dumps({
            "session_id": "test-session",
            "terminal": "tmux",
            "pane_id": "%1",
            "pane_title_marker": "CCB-gemini-test",
            "work_dir": str(tmp_path),
            "active": True,
        }),
        encoding="utf-8",
    )

    backend = FakeTmuxBackend()
    backend.alive = {"%1": True}
    monkeypatch.setattr(gaskd_session, "get_backend_for_session", lambda data: backend)

    sess = gaskd_session.load_project_session(tmp_path)
    assert sess is not None

    ok, pane = sess.ensure_pane()
    assert ok is True
    assert pane == "%1"
    assert backend.respawned == []


def test_gaskd_ensure_pane_marker_rediscover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """When original pane is dead but marker finds alive pane, should update pane_id."""
    session_path = tmp_path / ".gemini-session"
    session_path.write_text(
        json.dumps({
            "session_id": "test-session",
            "terminal": "tmux",
            "pane_id": "%1",
            "pane_title_marker": "CCB-gemini-test",
            "work_dir": str(tmp_path),
            "active": True,
        }),
        encoding="utf-8",
    )

    backend = FakeTmuxBackend()
    backend.alive = {"%1": False, "%2": True}
    backend.marker_map = {"CCB-gemini": "%2"}
    monkeypatch.setattr(gaskd_session, "get_backend_for_session", lambda data: backend)

    sess = gaskd_session.load_project_session(tmp_path)
    assert sess is not None

    ok, pane = sess.ensure_pane()
    assert ok is True
    assert pane == "%2"
    assert backend.respawned == []

    data = json.loads(session_path.read_text(encoding="utf-8"))
    assert data["pane_id"] == "%2"


def test_gaskd_ensure_pane_refuses_a_marker_claimed_by_more_than_one_pane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ambiguous marker stops recovery instead of sending to a guessed pane."""
    session_path = tmp_path / ".gemini-session"
    session_path.write_text(
        json.dumps({
            "session_id": "test-session",
            "terminal": "tmux",
            "pane_id": "%1",
            "pane_title_marker": "CCB-gemini-test",
            "work_dir": str(tmp_path),
            "active": True,
        }),
        encoding="utf-8",
    )

    class AmbiguousBackend(FakeTmuxBackend):
        def resolve_title_marker(self, _marker: str) -> tuple[str, str]:
            return "ambiguous", ""

    backend = AmbiguousBackend()
    backend.alive = {"%1": True}
    monkeypatch.setattr(gaskd_session, "get_backend_for_session", lambda data: backend)

    sess = gaskd_session.load_project_session(tmp_path)
    assert sess is not None

    ok, message = sess.ensure_pane()
    assert ok is False
    assert message == "Pane marker CCB-gemini-test is claimed by more than one pane"
    assert backend.respawned == []

    data = json.loads(session_path.read_text(encoding="utf-8"))
    assert data["pane_id"] == "%1"
