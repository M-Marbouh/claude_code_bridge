"""Tests for ensure_pane() title marker verification in the fast path.

Verifies that when a cached pane_id is alive but the title marker resolves
to a different pane (tmux ID recycling), ensure_pane() updates to the
correct pane instead of routing messages to the wrong process.
"""
# This repo puts lib/ on sys.path at runtime (test/conftest.py) and ships no pyright
# configuration, so the workspace-rooted analyzer cannot see these flat imports.
# pyright: reportMissingImports=false
from __future__ import annotations

import json
from pathlib import Path

import pytest
from caskd_session import CodexProjectSession
from gaskd_session import GeminiProjectSession
from laskd_session import ClaudeProjectSession
from oaskd_session import OpenCodeProjectSession


class _FakeBackend:
    """Fake terminal backend for testing ensure_pane()."""

    def __init__(
        self,
        alive_panes: set[str],
        marker_map: dict[str, str] | None = None,
    ):
        self.alive_panes = alive_panes
        self.marker_map = marker_map or {}
        self.attached: list[str] = []

    def is_alive(self, pane_id: str) -> bool:
        return pane_id in self.alive_panes

    def find_pane_by_title_marker(self, marker: str, cwd_hint: str = "") -> str | None:
        return self.marker_map.get(marker)

    def ensure_pane_log(self, pane_id: str) -> None:
        self.attached.append(pane_id)


def _write_session(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _make_session(cls, tmp_path: Path, pane_id: str, marker: str, backend: _FakeBackend):
    """Create a session object with a fake backend."""
    session_file = tmp_path / ".session"
    data = {
        "pane_id": pane_id,
        "pane_title_marker": marker,
        "terminal": "tmux",
        "work_dir": str(tmp_path),
    }
    _write_session(session_file, data)
    session = cls.__new__(cls)
    session.data = data
    session.session_file = session_file
    session._backend = backend

    # Override backend() to return our fake
    session.backend = lambda: backend
    # Override _attach_pane_log to be a no-op
    session._attach_pane_log = lambda b, pid: None
    # Override _write_back to update the file
    session._write_back = lambda: _write_session(session_file, session.data)
    return session


# All session classes to test
SESSION_CLASSES = [
    GeminiProjectSession,
    CodexProjectSession,
    OpenCodeProjectSession,
    ClaudeProjectSession,
]


@pytest.mark.parametrize("cls", SESSION_CLASSES, ids=lambda c: c.__name__)
def test_fast_path_returns_correct_pane_when_marker_matches(cls, tmp_path: Path) -> None:
    """When pane_id is alive AND marker resolves to the same pane, return it."""
    backend = _FakeBackend(
        alive_panes={"%10"},
        marker_map={"CCB-Gemini-abc": "%10"},
    )
    session = _make_session(cls, tmp_path, "%10", "CCB-Gemini-abc", backend)

    ok, pane = session.ensure_pane()

    assert ok is True
    assert pane == "%10"
    # pane_id should NOT change
    assert session.data["pane_id"] == "%10"


@pytest.mark.parametrize("cls", SESSION_CLASSES, ids=lambda c: c.__name__)
def test_fast_path_switches_to_marker_pane_when_id_stale(cls, tmp_path: Path) -> None:
    """When cached pane_id is alive but marker resolves to a DIFFERENT alive
    pane, ensure_pane() should switch to the marker's pane."""
    backend = _FakeBackend(
        alive_panes={"%10", "%20"},
        marker_map={"CCB-Gemini-abc": "%20"},
    )
    session = _make_session(cls, tmp_path, "%10", "CCB-Gemini-abc", backend)

    ok, pane = session.ensure_pane()

    assert ok is True
    assert pane == "%20"
    assert session.data["pane_id"] == "%20"


@pytest.mark.parametrize("cls", SESSION_CLASSES, ids=lambda c: c.__name__)
def test_fast_path_keeps_pane_when_no_marker(cls, tmp_path: Path) -> None:
    """When no title marker is set, fast path should return the alive pane."""
    backend = _FakeBackend(alive_panes={"%10"})
    session = _make_session(cls, tmp_path, "%10", "", backend)

    ok, pane = session.ensure_pane()

    assert ok is True
    assert pane == "%10"


@pytest.mark.parametrize("cls", SESSION_CLASSES, ids=lambda c: c.__name__)
def test_fallback_resolves_by_marker_when_pane_dead(cls, tmp_path: Path) -> None:
    """When cached pane_id is dead, fall through to marker resolution."""
    backend = _FakeBackend(
        alive_panes={"%20"},
        marker_map={"CCB-Gemini-abc": "%20"},
    )
    session = _make_session(cls, tmp_path, "%10", "CCB-Gemini-abc", backend)

    ok, pane = session.ensure_pane()

    assert ok is True
    assert pane == "%20"
    assert session.data["pane_id"] == "%20"


@pytest.mark.parametrize("cls", SESSION_CLASSES, ids=lambda c: c.__name__)
def test_fast_path_keeps_pane_when_resolver_raises(cls, tmp_path: Path) -> None:
    """If find_pane_by_title_marker raises, fast path should still work."""
    class _BrokenBackend(_FakeBackend):
        def find_pane_by_title_marker(self, marker: str, cwd_hint: str = "") -> str | None:
            raise RuntimeError("tmux error")

    backend = _BrokenBackend(alive_panes={"%10"})
    session = _make_session(cls, tmp_path, "%10", "CCB-Gemini-abc", backend)

    ok, pane = session.ensure_pane()

    assert ok is True
    assert pane == "%10"


@pytest.mark.parametrize("cls", SESSION_CLASSES, ids=lambda c: c.__name__)
def test_an_ambiguous_marker_stops_recovery_before_anything_is_sent(
    cls, tmp_path: Path
) -> None:
    """A confirmed-ambiguous marker refuses; owner/absent/unreadable keep today's flow.

    Two panes claiming one marker means the recorded pane is no longer provably this project's (a
    stale pane from a finished launch keeps the marker). Rebinding would type into a guess, so
    recovery reports it and the binding stays exactly as recorded.
    """

    class _AmbiguousBackend(_FakeBackend):
        def resolve_title_marker(self, _marker: str) -> tuple[str, str]:
            return "ambiguous", ""

    backend = _AmbiguousBackend(alive_panes={"%10"})
    session = _make_session(cls, tmp_path, "%10", "CCB-Gemini-abc", backend)

    ok, message = session.ensure_pane()

    assert ok is False
    assert message == "Pane marker CCB-Gemini-abc is claimed by more than one pane"
    assert session.data["pane_id"] == "%10"
    assert backend.attached == []


class _CountingBackend(_FakeBackend):
    """Fake backend that offers `resolve_title_marker` and counts which lookup each path used."""

    def __init__(self, alive_panes, *, status: str, owner: str = "") -> None:
        super().__init__(alive_panes)
        self.status = status
        self.owner = owner
        self.resolve_calls = 0
        self.find_calls = 0

    def resolve_title_marker(self, _marker: str) -> tuple[str, str]:
        self.resolve_calls += 1
        return self.status, self.owner

    def find_pane_by_title_marker(self, marker: str, cwd_hint: str = "") -> str | None:
        self.find_calls += 1
        return super().find_pane_by_title_marker(marker, cwd_hint)


class _RespawningBackend(_FakeBackend):
    """Fake backend able to respawn a dead pane, so a missing guard would actually respawn."""

    def __init__(self, alive_panes, *, status: str) -> None:
        super().__init__(alive_panes)
        self.status = status
        self.respawned: list[str] = []

    def resolve_title_marker(self, _marker: str) -> tuple[str, str]:
        return self.status, ""

    def is_pane_dead(self, _pane_id: str) -> bool:
        return True

    def pane_belongs_to_cwd(self, _pane_id: str, _work_dir: str) -> bool:
        return True

    def pane_has_different_ccb_marker(self, _pane_id: str, _marker: str) -> bool:
        return False

    def respawn_pane(self, pane_id: str, **_kwargs) -> None:
        self.respawned.append(pane_id)
        self.alive_panes.add(pane_id)


#: The three classes whose ensure_pane has its own respawn path.
RESPAWNING_CLASSES = [GeminiProjectSession, CodexProjectSession, OpenCodeProjectSession]


@pytest.mark.parametrize("cls", RESPAWNING_CLASSES, ids=lambda c: c.__name__)
def test_a_dead_pane_with_an_ambiguous_marker_refuses_instead_of_respawning(
    cls, tmp_path: Path
) -> None:
    """Ambiguity is decided before the respawn path, so a dead pane is never revived on a guess.

    Respawning would hand the marker back to one of two panes that both claim it, which is exactly
    the state that made the identity checks fail in the first place.
    """
    backend = _RespawningBackend(set(), status="ambiguous")
    session = _make_session(cls, tmp_path, "%10", "CCB-Gemini-abc", backend)
    session.data["start_cmd"] = "test-agent-cmd"

    ok, message = session.ensure_pane()

    assert ok is False
    assert message == "Pane marker CCB-Gemini-abc is claimed by more than one pane"
    assert backend.respawned == []
    assert session.data["pane_id"] == "%10"


@pytest.mark.parametrize("cls", SESSION_CLASSES, ids=lambda c: c.__name__)
def test_the_listing_is_read_exactly_once_per_attempt(cls, tmp_path: Path) -> None:
    """One listing answers both the verdict and the rebind: the fallback lookup is never consulted.

    Asking twice could see two different servers states, and the second answer could contradict the
    ambiguity check that already passed.
    """
    backend = _CountingBackend({"%10"}, status="owner", owner="%10")
    session = _make_session(cls, tmp_path, "%10", "CCB-Gemini-abc", backend)

    ok, pane = session.ensure_pane()

    assert ok is True
    assert pane == "%10"
    assert backend.resolve_calls == 1
    assert backend.find_calls == 0


@pytest.mark.parametrize("cls", SESSION_CLASSES, ids=lambda c: c.__name__)
def test_the_listing_is_read_once_on_the_dead_pane_path_too(cls, tmp_path: Path) -> None:
    """The dead-pane path reuses the same single verdict instead of asking again."""
    backend = _CountingBackend(set(), status="absent")
    session = _make_session(cls, tmp_path, "%10", "CCB-Gemini-abc", backend)

    ok, message = session.ensure_pane()

    assert ok is False
    assert message == "Pane not alive: %10"
    assert backend.resolve_calls == 1
    assert backend.find_calls == 0
