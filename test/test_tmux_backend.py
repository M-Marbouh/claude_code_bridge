# This repo puts lib/ on sys.path at runtime (test/conftest.py) and ships no pyright
# configuration, so the workspace-rooted analyzer cannot see these flat imports.
# pyright: reportMissingImports=false
from __future__ import annotations

import subprocess
from typing import Any

import pytest
import terminal


def _cp(*, stdout: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["tmux"], returncode=returncode, stdout=stdout, stderr="")


def test_tmux_split_pane_builds_command_and_parses_pane_id(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    def fake_tmux_run(self: terminal.TmuxBackend, args: list[str], *, check: bool = False, capture: bool = False,
                      input_bytes: bytes | None = None, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        calls.append(
            {"args": args, "check": check, "capture": capture, "input_bytes": input_bytes, "timeout": timeout}
        )
        if args == ["display-message", "-p", "-t", "%1", "#{pane_dead}"]:
            return _cp(stdout="0\n")
        if args == ["display-message", "-p", "-t", "%1", "#{pane_width}x#{pane_height}"]:
            return _cp(stdout="80x24\n")
        return _cp(stdout="%42\n")

    backend = terminal.TmuxBackend()
    monkeypatch.setattr(backend, "_tmux_run", fake_tmux_run.__get__(backend, terminal.TmuxBackend))

    pane_id = backend.split_pane("%1", "right", 50)
    assert pane_id == "%42"
    assert calls
    call = calls[-1]
    assert call["check"] is True
    assert call["capture"] is True
    argv = call["args"]
    assert argv[:2] == ["split-window", "-h"]
    assert not any(a.startswith("-p") for a in argv)
    assert "-t" in argv and "%1" in argv
    assert "-P" in argv
    assert "-F" in argv and "#{pane_id}" in argv


def test_tmux_find_pane_by_title_marker_parses_list_panes(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_tmux_run(self: terminal.TmuxBackend, args: list[str], *, check: bool = False, capture: bool = False,
                      input_bytes: bytes | None = None, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        assert args == ["list-panes", "-a", "-F", "#{pane_id}\t#{pane_title}\t#{@ccb_marker}"]
        assert capture is True
        return _cp(stdout="%1\tCCB-opencode-abc\t\n%2\tOTHER\tCCB-stable\n")

    backend = terminal.TmuxBackend()
    monkeypatch.setattr(backend, "_tmux_run", fake_tmux_run.__get__(backend, terminal.TmuxBackend))

    assert backend.find_pane_by_title_marker("CCB-opencode") == "%1"
    assert backend.find_pane_by_title_marker("CCB-stable") == "%2"
    assert backend.find_pane_by_title_marker("NOPE") is None


def test_tmux_pane_shares_window_compares_session_and_window(monkeypatch: pytest.MonkeyPatch) -> None:
    identities = {"%1": "$1:@2\n", "%2": "$1:@2\n", "%3": "$1:@3\n"}

    def fake_tmux_run(self: terminal.TmuxBackend, args: list[str], *, check: bool = False, capture: bool = False,
                      input_bytes: bytes | None = None, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        assert args[:4] == ["display-message", "-p", "-t", args[3]]
        assert args[4] == "#{session_id}:#{window_id}"
        return _cp(stdout=identities[args[3]])

    backend = terminal.TmuxBackend()
    monkeypatch.setattr(backend, "_tmux_run", fake_tmux_run.__get__(backend, terminal.TmuxBackend))

    assert backend.pane_shares_window("%1", "%2") is True
    assert backend.pane_shares_window("%1", "%3") is False


def test_tmux_pane_belongs_to_cwd_compares_current_path(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_tmux_run(self: terminal.TmuxBackend, args: list[str], *, check: bool = False, capture: bool = False,
                      input_bytes: bytes | None = None, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        assert args == ["display-message", "-p", "-t", "%1", "#{pane_current_path}"]
        return _cp(stdout="/home/user/dev/project\n")

    backend = terminal.TmuxBackend()
    monkeypatch.setattr(backend, "_tmux_run", fake_tmux_run.__get__(backend, terminal.TmuxBackend))

    assert backend.pane_belongs_to_cwd("%1", "/home/user/dev/project") is True
    assert backend.pane_belongs_to_cwd("%1", "/home/user/dev/other") is False


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        ("0\n", True),
        ("1\n", False),
        ("", False),
    ],
)
def test_tmux_is_pane_alive_uses_pane_dead(monkeypatch: pytest.MonkeyPatch, stdout: str, expected: bool) -> None:
    def fake_tmux_run(self: terminal.TmuxBackend, args: list[str], *, check: bool = False, capture: bool = False,
                      input_bytes: bytes | None = None, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        assert args == ["display-message", "-p", "-t", "%9", "#{pane_dead}"]
        assert capture is True
        return _cp(stdout=stdout)

    backend = terminal.TmuxBackend()
    monkeypatch.setattr(backend, "_tmux_run", fake_tmux_run.__get__(backend, terminal.TmuxBackend))
    assert backend.is_pane_alive("%9") is expected


@pytest.mark.parametrize(("stdout", "returncode", "expected"), [("1\n", 0, True), ("0\n", 0, False), ("", 0, False), ("1\n", 1, False)])
def test_tmux_is_pane_dead_requires_positive_dead_read(
    monkeypatch: pytest.MonkeyPatch, stdout: str, returncode: int, expected: bool
) -> None:
    def fake_tmux_run(self: terminal.TmuxBackend, args: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
        assert args == ["display-message", "-p", "-t", "%9", "#{pane_dead}"]
        return _cp(stdout=stdout, returncode=returncode)

    backend = terminal.TmuxBackend()
    monkeypatch.setattr(backend, "_tmux_run", fake_tmux_run.__get__(backend, terminal.TmuxBackend))

    assert backend.is_pane_dead("%9") is expected


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        ("CCB-Other-session\t\n", True),
        ("OpenCode\tCCB-Other-session\n", True),
        ("CCB-This-session\tCCB-This-session\n", False),
        ("OpenCode\t\n", False),
    ],
)
def test_tmux_detects_conflicting_ccb_marker(
    monkeypatch: pytest.MonkeyPatch, stdout: str, expected: bool
) -> None:
    def fake_tmux_run(self: terminal.TmuxBackend, args: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
        assert args == ["display-message", "-p", "-t", "%9", "#{pane_title}\t#{@ccb_marker}"]
        return _cp(stdout=stdout)

    backend = terminal.TmuxBackend()
    monkeypatch.setattr(backend, "_tmux_run", fake_tmux_run.__get__(backend, terminal.TmuxBackend))

    assert backend.pane_has_different_ccb_marker("%9", "CCB-This-session") is expected


@pytest.mark.parametrize(
    ("marker", "stdout", "returncode", "raises"),
    [
        ("CCB-This-session", "", 1, False),
        ("CCB-This-session", "", 0, True),
        ("", "OpenCode\tCCB-Other-session\n", 0, False),
        ("", "CCB-Other-session\t\n", 0, False),
    ],
    ids=["probe-nonzero", "probe-raises", "empty-marker-stable", "empty-marker-title"],
)
def test_tmux_marker_check_fails_closed(
    monkeypatch: pytest.MonkeyPatch, marker: str, stdout: str, returncode: int, raises: bool
) -> None:
    def fake_tmux_run(self: terminal.TmuxBackend, args: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
        if raises:
            raise subprocess.TimeoutExpired(args, 1)
        return subprocess.CompletedProcess(args, returncode, stdout=stdout, stderr="")

    backend = terminal.TmuxBackend()
    monkeypatch.setattr(backend, "_tmux_run", fake_tmux_run.__get__(backend, terminal.TmuxBackend))

    assert backend.pane_has_different_ccb_marker("%9", marker) is True


def test_tmux_send_text_always_deletes_buffer(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_tmux_run(self: terminal.TmuxBackend, args: list[str], *, check: bool = False, capture: bool = False,
                      input_bytes: bytes | None = None, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        # The pane-injection lock resolves its key through the same runner.
        if args and args[0] == "display-message":
            return _cp(stdout="/tmp/tmux-1000/default %1\n")
        if args and args[0] == "paste-buffer":
            raise subprocess.CalledProcessError(1, ["tmux", *args])
        return _cp(stdout="")

    backend = terminal.TmuxBackend()
    monkeypatch.setattr(backend, "_tmux_run", fake_tmux_run.__get__(backend, terminal.TmuxBackend))

    with pytest.raises(subprocess.CalledProcessError):
        backend.send_text("%1", "hello")

    assert any(cmd[:2] == ["load-buffer", "-b"] for cmd in calls)
    assert any(cmd and cmd[0] == "paste-buffer" and "-p" in cmd for cmd in calls)
    assert any(cmd[:2] == ["delete-buffer", "-b"] for cmd in calls)


def test_create_auto_layout_topologies(monkeypatch: pytest.MonkeyPatch) -> None:
    split_calls: list[tuple[str, str]] = []
    title_calls: list[tuple[str, str]] = []
    seq = iter(["%r1", "%r2", "%r3", "%r4", "%r5", "%r6"])

    def fake_get_current(self: terminal.TmuxBackend) -> str:
        return "%root"

    def fake_split(self: terminal.TmuxBackend, parent: str, direction: str, percent: int) -> str:
        split_calls.append((parent, direction))
        return next(seq)

    def fake_title(self: terminal.TmuxBackend, pane_id: str, title: str) -> None:
        title_calls.append((pane_id, title))

    monkeypatch.setattr(terminal.TmuxBackend, "get_current_pane_id", fake_get_current)
    monkeypatch.setattr(terminal.TmuxBackend, "split_pane", fake_split)
    monkeypatch.setattr(terminal.TmuxBackend, "set_pane_title", fake_title)

    split_calls.clear()
    title_calls.clear()
    r2 = terminal.create_auto_layout(["codex", "gemini"], cwd="/tmp", marker_prefix="M")
    assert r2.panes == {"codex": "%root", "gemini": "%r1"}
    assert split_calls == [("%root", "right")]
    assert ("M-codex" in [t for _, t in title_calls]) and ("M-gemini" in [t for _, t in title_calls])

    split_calls.clear()
    title_calls.clear()
    r3 = terminal.create_auto_layout(["codex", "gemini", "opencode"], cwd="/tmp", marker_prefix="M")
    assert r3.panes == {"codex": "%root", "gemini": "%r2", "opencode": "%r3"}
    assert split_calls == [("%root", "right"), ("%r2", "bottom")]

    split_calls.clear()
    title_calls.clear()
    r4 = terminal.create_auto_layout(["codex", "gemini", "opencode", "x"], cwd="/tmp", marker_prefix="M")
    assert r4.panes == {"codex": "%root", "gemini": "%r4", "opencode": "%r5", "x": "%r6"}
    assert split_calls == [("%root", "right"), ("%root", "bottom"), ("%r4", "bottom")]


@pytest.mark.parametrize(
    ("stdout", "returncode", "stderr", "expected"),
    [
        ("0\n", 0, "", "alive"),
        ("1\n", 0, "", "gone"),
        ("", 1, "can't find pane %9\n", "gone"),
        ("", 1, "no such pane\n", "gone"),
        ("", 1, "some other tmux server error\n", "unknown"),
        ("", 0, "", "unknown"),
        ("garbage\n", 0, "", "unknown"),
    ],
)
def test_tmux_pane_liveness_pane_target(
    monkeypatch: pytest.MonkeyPatch, stdout: str, returncode: int, stderr: str, expected: str
) -> None:
    def fake_tmux_run(self: terminal.TmuxBackend, args: list[str], *, check: bool = False, capture: bool = False,
                      input_bytes: bytes | None = None, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        assert args == ["display-message", "-p", "-t", "%9", "#{pane_dead}"]
        assert capture is True
        return subprocess.CompletedProcess(args=["tmux"], returncode=returncode, stdout=stdout, stderr=stderr)

    backend = terminal.TmuxBackend()
    monkeypatch.setattr(backend, "_tmux_run", fake_tmux_run.__get__(backend, terminal.TmuxBackend))
    assert backend.pane_liveness("%9") == expected


def test_tmux_pane_liveness_timeout_is_unknown_not_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_tmux_run(self: terminal.TmuxBackend, args: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=["tmux", *args], timeout=3.0)

    backend = terminal.TmuxBackend()
    monkeypatch.setattr(backend, "_tmux_run", fake_tmux_run.__get__(backend, terminal.TmuxBackend))
    assert backend.pane_liveness("%9") == "unknown"


@pytest.mark.parametrize(
    ("returncode", "stderr", "expected"),
    [
        (0, "", "alive"),
        (1, "can't find session: mysession\n", "gone"),
        (1, "some other tmux server error\n", "unknown"),
    ],
)
def test_tmux_pane_liveness_legacy_session_name(
    monkeypatch: pytest.MonkeyPatch, returncode: int, stderr: str, expected: str
) -> None:
    def fake_tmux_run(self: terminal.TmuxBackend, args: list[str], *, check: bool = False, capture: bool = False,
                      input_bytes: bytes | None = None, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        assert args == ["has-session", "-t", "mysession"]
        return subprocess.CompletedProcess(args=["tmux"], returncode=returncode, stdout="", stderr=stderr)

    backend = terminal.TmuxBackend()
    monkeypatch.setattr(backend, "_tmux_run", fake_tmux_run.__get__(backend, terminal.TmuxBackend))
    assert backend.pane_liveness("mysession") == expected


def test_tmux_kill_pane_prefers_pane_id_over_session(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_tmux_run(self: terminal.TmuxBackend, args: list[str], *, check: bool = False, capture: bool = False,
                      input_bytes: bytes | None = None, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return _cp(stdout="")

    backend = terminal.TmuxBackend()
    monkeypatch.setattr(backend, "_tmux_run", fake_tmux_run.__get__(backend, terminal.TmuxBackend))

    calls.clear()
    backend.kill_pane("%1")
    assert calls == [["kill-pane", "-t", "%1"]]

    calls.clear()
    backend.kill_pane("mysession")
    assert calls == [["kill-session", "-t", "mysession"]]


# --- stale pane marker: claim and lookup -------------------------------

#: The real shape from the Lenovo incident (hash neutralised): a stale shell pane with an EMPTY title
#: that kept a finished launch's marker, and the live pane that owns that marker now, listed in that
#: order (`list-panes -a` puts %46 first, which is why the old first-match lookup returned it).
_MARKER = "CCB-Claude-0a1b2c3d"
_STALE_THEN_LIVE = f"%46\t\t{_MARKER}\n%54\t✳ Claude Code\t{_MARKER}\n"
_STALE_CLAIMED = f"%46\t\t\n%54\t✳ Claude Code\t{_MARKER}\n"
_SLOT = "0123456789abcdef0123456789abcdef"


class _TmuxScript:
    """A fake `_tmux_run` that records every args list and answers from one pane listing.

    A test changes `listing` between calls to model tmux state moving on between a listing and
    the writes that follow it.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, listing: str, *, returncode: int = 0):
        self.calls: list[list[str]] = []
        self._listing = listing
        self._returncode = returncode
        backend = terminal.TmuxBackend()
        monkeypatch.setattr(backend, "_tmux_run", self._run.__get__(backend, terminal.TmuxBackend))
        self.backend = backend

    def _run(self, args, **kwargs) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        if args[:2] == ["list-panes", "-a"]:
            return _cp(stdout=self._listing, returncode=self._returncode)
        return _cp(stdout="")

    def list_panes_calls(self) -> list[list[str]]:
        return [c for c in self.calls if c[:2] == ["list-panes", "-a"]]

    def unset_calls(self) -> list[list[str]]:
        return [c for c in self.calls if c[:4] == ["set-option", "-p", "-u", "-t"]]

    def title_resets(self) -> list[list[str]]:
        return [c for c in self.calls if c[:1] == ["select-pane"] and c[-1] == ""]


def test_tmux_lookup_refuses_two_stale_marker_owners_and_then_finds_the_live_pane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = _TmuxScript(monkeypatch, _STALE_THEN_LIVE)
    # Two panes carry the exact marker: refusing is the only safe answer, never "first listing wins".
    assert script.backend.find_pane_by_title_marker(_MARKER) is None

    script._listing = _STALE_CLAIMED
    assert script.backend.find_pane_by_title_marker(_MARKER) == "%54"


def test_tmux_claim_clears_another_panes_marker_but_never_the_panes_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = _TmuxScript(monkeypatch, _STALE_THEN_LIVE)
    script.backend.set_pane_title("%54", _MARKER)

    unset = script.unset_calls()
    assert ["set-option", "-p", "-u", "-t", "%46", "@ccb_marker"] in unset
    assert ["set-option", "-p", "-u", "-t", "%46", "@ccb_agent"] in unset
    assert not any(c[4] == "%54" for c in unset)
    # %46's title is empty, not the marker: nothing about its title is touched.
    assert script.title_resets() == []


def test_tmux_claim_resets_a_stale_panes_title_left_as_the_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = _TmuxScript(monkeypatch, f"%7\t{_MARKER}\t\n%9\t✳ Claude Code\t{_MARKER}\n")
    script.backend.set_pane_title("%9", _MARKER)

    assert ["select-pane", "-t", "%7", "-T", ""] in script.calls
    # %7 has no marker to unset: only its title was stale.
    assert script.unset_calls() == []


def test_tmux_claim_never_touches_a_paired_slot_pane(monkeypatch: pytest.MonkeyPatch) -> None:
    paired = f"CCB-Codex-0a1b2c3d-{_SLOT}"
    listing = f"%3\t{paired}\t{paired}\n%9\t✳ Codex\tCCB-Codex-0a1b2c3d\n"
    script = _TmuxScript(monkeypatch, listing)
    script.backend.set_pane_title("%9", "CCB-Codex-0a1b2c3d")

    # The unpaired claim is a strict prefix of the paired name: the slot pane survives untouched.
    assert script.unset_calls() == []
    assert script.title_resets() == []

    # And the reverse: claiming a slot clears nothing on the sibling slot or the unpaired pane.
    other = f"CCB-Codex-0a1b2c3d-{'f' * 32}"
    listing = f"%3\t{paired}\t{paired}\n%4\t{other}\t{other}\n%9\t✳ Codex\tCCB-Codex-0a1b2c3d\n"
    script = _TmuxScript(monkeypatch, listing)
    script.backend.set_pane_title("%4", other)
    assert script.unset_calls() == []
    assert script.title_resets() == []


def test_tmux_lookup_prefers_the_exact_marker_over_a_stale_slot_title(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paired = f"CCB-Codex-0a1b2c3d-{_SLOT}"
    # After a paired->unpaired relaunch the stale slot pane still prefix-matches the unpaired marker;
    # only the live pane carries it exactly, so the exact owner must win.
    listing = f"%3\t{paired}\t{paired}\n%9\tCCB-Codex-0a1b2c3d\tCCB-Codex-0a1b2c3d\n"
    script = _TmuxScript(monkeypatch, listing)

    assert script.backend.find_pane_by_title_marker("CCB-Codex-0a1b2c3d") == "%9"


def test_tmux_marking_a_title_with_a_trailing_newline_claims_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = _TmuxScript(monkeypatch, _STALE_THEN_LIVE)
    script.backend.set_pane_title("%54", _MARKER + "\n")

    # A title only has to FULLY match the marker shape: a trailing newline is not a project marker.
    assert script.list_panes_calls() == []
    assert script.unset_calls() == []


def test_tmux_lookup_counts_a_window_linked_into_two_sessions_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `list-panes -a` lists a window linked into two sessions once PER SESSION: the same pane id
    # appears twice. That is one claimant, not two -- counting rows would refuse a unique owner.
    script = _TmuxScript(
        monkeypatch, f"%54\t✳ Claude Code\t{_MARKER}\n%54\t✳ Claude Code\t{_MARKER}\n"
    )
    assert script.backend.find_pane_by_title_marker(_MARKER) == "%54"
    assert script.backend.resolve_title_marker(_MARKER) == ("owner", "%54")


def test_tmux_resolve_counts_a_title_only_pane_listed_twice_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = _TmuxScript(
        monkeypatch, "%54\tCCB-opencode-abc\t\n%54\tCCB-opencode-abc\t\n"
    )
    assert script.backend.resolve_title_marker("CCB-opencode") == ("owner", "%54")


def test_tmux_resolve_reports_owner_absent_ambiguous_and_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The four outcomes, kept apart because callers act differently on each.

    "absent" lets a kill fall back to its recorded pane; "ambiguous" must refuse; "unreadable"
    concludes nothing either way. A lookup alone cannot tell the first two apart.
    """
    exclusive = _TmuxScript(monkeypatch, _STALE_CLAIMED)
    assert exclusive.backend.resolve_title_marker(_MARKER) == ("owner", "%54")

    # Title-prefix only, one match: still a proven owner.
    prefixed_only = _TmuxScript(monkeypatch, "%7\tCCB-Claude-0a1b2c3d-beta\t\n")
    assert prefixed_only.backend.resolve_title_marker(_MARKER) == ("owner", "%7")

    absent = _TmuxScript(monkeypatch, "%46\t\t\n")
    assert absent.backend.resolve_title_marker(_MARKER) == ("absent", "")
    # A lookup alone cannot tell that apart from a contested marker.
    assert absent.backend.find_pane_by_title_marker(_MARKER) is None

    two_exact = _TmuxScript(monkeypatch, _STALE_THEN_LIVE)
    assert two_exact.backend.resolve_title_marker(_MARKER) == ("ambiguous", "")
    assert two_exact.backend.find_pane_by_title_marker(_MARKER) is None

    two_prefixes = _TmuxScript(monkeypatch, "%1\tCCB-opencode-a\t\n%2\tCCB-opencode-b\t\n")
    assert two_prefixes.backend.resolve_title_marker("CCB-opencode") == ("ambiguous", "")

    failed = _TmuxScript(monkeypatch, _STALE_THEN_LIVE, returncode=1)
    assert failed.backend.resolve_title_marker(_MARKER) == ("unreadable", "")

    empty = _TmuxScript(monkeypatch, _STALE_THEN_LIVE)
    assert empty.backend.resolve_title_marker("") == ("unreadable", "")
    # No listing is even attempted for an empty marker.
    assert empty.list_panes_calls() == []


def test_tmux_resolve_treats_a_raising_listing_as_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def exploding(self, args, **kwargs):
        raise subprocess.TimeoutExpired(args, 5)

    backend = terminal.TmuxBackend()
    monkeypatch.setattr(backend, "_tmux_run", exploding.__get__(backend, terminal.TmuxBackend))

    # Never raises: an unreadable listing is a verdict, and callers keep their own fallback.
    assert backend.resolve_title_marker(_MARKER) == ("unreadable", "")
    assert backend.find_pane_by_title_marker(_MARKER) is None


@pytest.mark.parametrize("title", ["CCB-Cmd", "", "CCB-claude"])
def test_tmux_marking_a_non_project_title_claims_nothing(
    monkeypatch: pytest.MonkeyPatch, title: str
) -> None:
    script = _TmuxScript(monkeypatch, _STALE_THEN_LIVE)
    script.backend.set_pane_title("%54", title)

    # Exactly today's two writes, and no listing: a shared or hashless title names no project.
    assert script.list_panes_calls() == []
    assert [c[:2] for c in script.calls] == [["select-pane", "-t"], ["set-option", "-p"]]


def test_tmux_claim_clears_nothing_when_the_listing_fails_or_the_write_did_not_land(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failed = _TmuxScript(monkeypatch, _STALE_THEN_LIVE, returncode=1)
    failed.backend.set_pane_title("%54", _MARKER)
    assert failed.unset_calls() == []
    assert failed.title_resets() == []

    # The target's own row still shows the OLD marker: the write was not verified, so nothing is
    # claimed and no other pane can lose its marker on the strength of an unproven write.
    unverified = _TmuxScript(monkeypatch, f"%46\t\t{_MARKER}\n%54\t✳ Claude Code\t\n")
    unverified.backend.set_pane_title("%54", _MARKER)
    assert unverified.unset_calls() == []
    assert unverified.title_resets() == []


def test_tmux_claim_never_raises_when_the_listing_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def exploding(self, args, **kwargs):
        if args[:2] == ["list-panes", "-a"]:
            raise subprocess.TimeoutExpired(args, 5)
        return _cp(stdout="")

    backend = terminal.TmuxBackend()
    monkeypatch.setattr(backend, "_tmux_run", exploding.__get__(backend, terminal.TmuxBackend))

    # Best effort by contract: the launch that asked for the marker is never failed by the claim.
    backend.set_pane_title("%54", _MARKER)


def test_tmux_lookup_refuses_two_title_prefix_matches_with_no_stable_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = _TmuxScript(monkeypatch, "%1\tCCB-opencode-a\t\n%2\tCCB-opencode-b\t\n")
    assert script.backend.find_pane_by_title_marker("CCB-opencode") is None
