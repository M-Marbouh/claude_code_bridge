# This repo puts lib/ on sys.path at runtime (test/conftest.py).
# pyright: reportMissingImports=false
"""Tests for the mswea snapshot workspace and patch capture (plan 9.2-9.4).

Every control here is meant to be able to FAIL: a test that "withholding
works" is paired with one that disables the policy or the sanitized
environment and observes the leak or the marker file.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

import mswea_workspace as wsmod
from mswea_workspace import (
    StaleWorkspaceError,
    WorkspaceError,
    capture_patch,
    ensure_snapshot,
    execution_surface_flags,
    guard_snapshot_mount,
    is_withheld,
    policy_id,
    safe_symlink_target,
    validate_entry_path,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is required")


# ---------------------------------------------------------------------------
# Fixture project: real shapes, synthetic canary bytes
# ---------------------------------------------------------------------------

SECRET_CANARIES = {
    ".env": b"CANARY-ENV\n",
    ".env.creators.local": b"CANARY-CREATORS\n",
    ".env.pre-migration-20260101": b"CANARY-PRE-MIGRATION\n",
    "dashboard/.env.local": b"CANARY-DASH-LOCAL\n",
    "dashboard/.env.test": b"CANARY-DASH-TEST\n",
    ".mcp.json": b'{"canary":"MCP"}\n',
    ".mcp.json.pre-rollback-20260101T000000Z": b'{"canary":"MCP-OLD"}\n',
    ".claude/settings.local.json": b'{"canary":"CLAUDE"}\n',
    ".claude/settings.local.json.bak-1": b'{"canary":"CLAUDE-BAK"}\n',
    "dashboard/tests/.auth/state.json": b'{"canary":"AUTH"}\n',
    "deploy/server.pem": b"-----BEGIN CANARY-----\n",
}

#: Withheld by name alone (the two bad symlinks are withheld by the symlink rule).
WITHHELD_TRACKED = (
    ".env",
    ".env.creators.local",
    ".env.pre-migration-20260101",
    "dashboard/.env.local",
    "dashboard/.env.test",
    ".mcp.json",
    ".mcp.json.pre-rollback-20260101T000000Z",
    ".claude/settings.local.json",
    ".claude/settings.local.json.bak-1",
    "dashboard/tests/.auth/state.json",
    "deploy/server.pem",
    "link-bad",
    "link-up",
)

KEPT_FILES = {
    ".env.example": b"EXAMPLE=1\n",
    "package.json": b'{"name":"fixture"}\n',
    "scripts/run.sh": b"#!/bin/sh\necho hi\n",
    "docs/readme.md": b"# Readme\noriginal\n",
    "docs/with space.md": b"spaces are allowed\n",
    "assets/x.bin": b"\x00\x01\x02BIN\xff",
    ".gitignore": b"build/\n",
    "build/generated.txt": b"generated but force-added\n",
}

LINK_OK_TARGET = "docs/readme.md"


def _git(
    *args: str,
    cwd: Path,
    env: dict[str, str] | None = None,
    input_bytes: bytes | None = None,
) -> subprocess.CompletedProcess:
    base = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(cwd),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00+0000",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_DATE": "2026-01-01T00:00:00+0000",
    }
    if env:
        base.update(env)
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=base,
        capture_output=True,
        check=True,
        input=input_bytes,
    )


def _make_project(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    project.mkdir()
    _git("init", "-q", "-b", "main", cwd=project)
    for rel, data in {**SECRET_CANARIES, **KEPT_FILES}.items():
        path = project / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    (project / "scripts/run.sh").chmod(0o755)
    os.symlink(LINK_OK_TARGET, project / "link-ok")
    os.symlink("/etc/passwd", project / "link-bad")
    os.symlink("../../x", project / "link-up")
    _git("add", "-A", cwd=project)
    # Force-added despite the .gitignore pattern: proves the baseline keeps it.
    _git("add", "-f", "build/generated.txt", cwd=project)
    _git("commit", "-q", "-m", "fixture", cwd=project)
    # Untracked canary an agent could never get from HEAD.
    (project / ".env.zz-canary").write_bytes(b"CANARY-UNTRACKED\n")
    return project


def _session(tmp_path: Path, name: str = "session") -> Path:
    directory = tmp_path / name
    directory.mkdir(mode=0o700)
    os.chmod(directory, 0o700)
    return directory


def _head_sha(project: Path) -> str:
    return _git("rev-parse", "HEAD", cwd=project).stdout.strip().decode()


def _tree_map(
    root: Path, prune=None
) -> dict[str, tuple]:
    """rel -> ("file"|"exec", bytes) | ("link", target) | ("dir",)."""
    result: dict[str, tuple] = {}

    def walk(directory: Path, prefix: str) -> None:
        with os.scandir(directory) as listing:
            for entry in listing:
                rel = f"{prefix}/{entry.name}" if prefix else entry.name
                if prune is not None and prune(rel):
                    continue
                st = entry.stat(follow_symlinks=False)
                if stat.S_ISLNK(st.st_mode):
                    result[rel] = ("link", os.readlink(entry.path))
                elif stat.S_ISDIR(st.st_mode):
                    result[rel] = ("dir",)
                    walk(Path(entry.path), rel)
                elif stat.S_ISREG(st.st_mode):
                    kind = "exec" if st.st_mode & 0o111 else "file"
                    result[rel] = (kind, Path(entry.path).read_bytes())

    walk(root, "")
    return result


def _head_expected(project: Path) -> dict[str, tuple]:
    """HEAD tree minus policy-withheld entries and escaping symlinks."""
    out = _git("ls-tree", "-r", "-z", "--full-tree", "HEAD", cwd=project).stdout
    expected: dict[str, tuple] = {}
    for record in out.split(b"\x00"):
        if not record:
            continue
        meta, _, raw_path = record.partition(b"\t")
        mode, obj_type, oid = meta.split(b" ")
        rel = raw_path.decode("utf-8", "surrogateescape")
        if wsmod.is_withheld(rel) or obj_type != b"blob":
            continue
        data = _git("cat-file", "blob", oid.decode(), cwd=project).stdout
        if mode == b"120000":
            if safe_symlink_target(rel, data) is None:
                continue
            expected[rel] = ("link", data.decode())
        else:
            expected[rel] = ("exec" if mode == b"100755" else "file", data)
    return expected


# ---------------------------------------------------------------------------
# 1. Withholding: canary + tracked secret names absent, example kept, counts
# ---------------------------------------------------------------------------


def test_secret_names_absent_and_example_kept(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    session = _session(tmp_path)
    info = ensure_snapshot(project, session)

    for rel in WITHHELD_TRACKED:
        path = info.ws / rel
        assert not path.exists()
        assert not path.is_symlink()
    assert (info.ws / ".env.example").read_bytes() == KEPT_FILES[".env.example"]
    assert not (info.ws / ".env.zz-canary").exists()

    assert info.withheld == len(WITHHELD_TRACKED)
    assert info.files == len(KEPT_FILES) + 1  # + link-ok
    expected_bytes = sum(len(data) for data in KEPT_FILES.values()) + len(
        LINK_OK_TARGET
    )
    assert info.bytes == expected_bytes
    assert info.skipped_submodules == 0
    assert stat.S_IMODE(os.stat(session / "ws.meta.json").st_mode) == 0o600


def test_control_withholding_disabled_would_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Negative control: with `is_withheld` disabled the canary DOES land."""
    project = _make_project(tmp_path)
    session = _session(tmp_path)
    monkeypatch.setattr(wsmod, "is_withheld", lambda relpath, extra_globs=(): False)
    info = ensure_snapshot(project, session)

    assert (info.ws / ".env").read_bytes() == SECRET_CANARIES[".env"]
    # The assertion from the test above must now be able to fail.
    with pytest.raises(AssertionError):
        assert not (info.ws / ".env").exists()


# ---------------------------------------------------------------------------
# 2. Tree fidelity: byte-for-byte, exec bit, no .git, base.git outside ws
# ---------------------------------------------------------------------------


def test_workspace_tree_equals_head_minus_withheld(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    info = ensure_snapshot(project, _session(tmp_path))

    actual = {
        rel: value
        for rel, value in _tree_map(info.ws).items()
        if value[0] != "dir"
    }
    assert actual == _head_expected(project)

    # No .git anywhere in the mount; the baseline repo is a sibling.
    assert not any(".git" in rel.split("/") for rel in _tree_map(info.ws))
    assert info.base_git == info.ws.parent / "base.git"
    assert not info.base_git.is_relative_to(info.ws)
    # 11.2: the baseline repo is self-contained; it never points at the project.
    assert not (info.base_git / "objects" / "info" / "alternates").exists()
    assert any(
        child.is_dir()
        for child in (info.base_git / "objects").iterdir()
        if child.name not in {"info", "pack"}
    )
    assert os.stat(info.ws / "scripts/run.sh").st_mode & 0o111
    assert not os.stat(info.ws / "docs/readme.md").st_mode & 0o111
    assert info.project_head == _head_sha(project)


def test_env_prefixed_directories_are_not_pruned(tmp_path: Path) -> None:
    """Only FILES are screened by basename; `.env`-named dirs keep their files."""
    project = tmp_path / "dotdirs"
    project.mkdir()
    _git("init", "-q", "-b", "main", cwd=project)
    names = ("x.env/keep.txt", ".env/inner.txt", "my-credentials/readme.md")
    for rel in names:
        path = project / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"original\n")
    _git("add", "-A", cwd=project)
    _git("commit", "-q", "-m", "dotdirs", cwd=project)

    session = _session(tmp_path)
    info = ensure_snapshot(project, session)
    for rel in names:
        assert (info.ws / rel).read_bytes() == b"original\n"
        (info.ws / rel).write_bytes(b"edited\n")
    (info.ws / ".auth").mkdir()
    (info.ws / ".auth/state.json").write_bytes(b"AUTH-CANARY")

    result = capture_patch(session, info)
    assert result.has_changes
    assert result.omitted == 1
    patch = result.patch_path.read_bytes()
    for rel in names:
        assert rel.encode() in patch
    assert b"AUTH-CANARY" not in patch


def _git_dir_fingerprint(project: Path) -> dict[str, str]:
    git_dir = project / ".git"
    return {
        str(path.relative_to(git_dir)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in git_dir.rglob("*")
        if path.is_file()
    }


def test_project_git_store_content_unchanged(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    before = _git_dir_fingerprint(project)
    session = _session(tmp_path)
    info = ensure_snapshot(project, session)
    (info.ws / "docs/readme.md").write_bytes(b"# Readme\nedited\n")
    capture_patch(session, info)
    after = _git_dir_fingerprint(project)
    assert after == before


# ---------------------------------------------------------------------------
# 3. Patch round trip (and a tampered-patch control)
# ---------------------------------------------------------------------------


def _mutate_workspace(info) -> None:
    (info.ws / "docs/readme.md").write_bytes(b"# Readme\nEDITED\n")
    (info.ws / "notes").mkdir()
    (info.ws / "notes/new.txt").write_bytes(b"brand new\n")
    (info.ws / "package.json").unlink()
    (info.ws / "assets/x.bin").write_bytes(b"\x00\x01\x02CHANGED\xff")
    os.chmod(info.ws / "scripts/run.sh", 0o644)  # exec bit removed
    os.symlink("docs/readme.md", info.ws / "newlink")


def test_patch_round_trip_on_clean_checkout(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    session = _session(tmp_path)
    info = ensure_snapshot(project, session)
    _mutate_workspace(info)

    result = capture_patch(session, info)
    assert result.has_changes
    assert result.patch_path is not None
    assert result.files_changed == 6
    assert result.additions >= 2
    assert "executable-bit-change" in result.flags
    assert "new-symlink" in result.flags
    assert "binary-file" in result.flags
    assert stat.S_IMODE(os.stat(result.patch_path).st_mode) == 0o600

    clean = tmp_path / "clean"
    _git("clone", "-q", str(project), str(clean), cwd=tmp_path)
    _git("apply", "--check", str(result.patch_path), cwd=clean)
    _git("apply", str(result.patch_path), cwd=clean)

    expected = {
        rel: value
        for rel, value in _tree_map(info.ws).items()
        if value[0] != "dir"
    }
    actual = {
        rel: value
        for rel, value in _tree_map(clean).items()
        if value[0] != "dir"
    }
    for rel in list(actual):
        kind, value = actual[rel]
        if wsmod.is_withheld(rel) or (
            kind == "link"
            and safe_symlink_target(rel, os.fsencode(value)) is None
        ):
            del actual[rel]
    assert actual == expected


def test_control_tampered_patch_fails_apply(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    session = _session(tmp_path)
    info = ensure_snapshot(project, session)
    _mutate_workspace(info)
    result = capture_patch(session, info)
    data = result.patch_path.read_bytes()
    assert b"-original" in data

    tampered = tmp_path / "tampered.patch"
    tampered.write_bytes(data.replace(b"-original", b"-originaX"))
    clean = tmp_path / "clean-tampered"
    _git("clone", "-q", str(project), str(clean), cwd=tmp_path)
    proc = subprocess.run(
        ["git", "apply", "--check", str(tampered)],
        cwd=str(clean),
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(clean)},
        capture_output=True,
    )
    assert proc.returncode != 0


# ---------------------------------------------------------------------------
# 4. Agent-made secrets and nested .git never reach the patch
# ---------------------------------------------------------------------------


def test_agent_secrets_and_nested_git_omitted(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    session = _session(tmp_path)
    info = ensure_snapshot(project, session)
    (info.ws / "docs/readme.md").write_bytes(b"# Readme\nagent edit\n")
    (info.ws / ".env").write_bytes(b"AGENT-CANARY-ENV\n")
    (info.ws / "x").mkdir()
    (info.ws / "x/.env.local").write_bytes(b"AGENT-CANARY-X\n")
    (info.ws / "nested/.git").mkdir(parents=True)
    (info.ws / "nested/.git/config").write_bytes(b"AGENT-NESTED\n")
    (info.ws / "sub").mkdir()
    (info.ws / "sub/.git").write_bytes(b"gitdir: elsewhere\n")

    result = capture_patch(session, info)
    assert result.has_changes
    assert result.omitted == 4
    patch = result.patch_path.read_bytes()
    for canary in (b"AGENT-CANARY-ENV", b"AGENT-CANARY-X", b"AGENT-NESTED", b"gitdir:"):
        assert canary not in patch
    assert b".env" not in patch
    assert b"nested/" not in patch


# ---------------------------------------------------------------------------
# 5. Hostile gitconfig/attributes: no filter, diff driver or fsmonitor runs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("driver", ["fsmonitor", "diff-external", "filter"])
def test_hostile_gitconfig_never_runs_through_the_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, driver: str
) -> None:
    project = _make_project(tmp_path)
    marker = tmp_path / "marker"
    hook = tmp_path / "hook.sh"
    hook.write_text(f"#!/bin/sh\n: > {marker}\ncat\n", encoding="utf-8")
    hook.chmod(0o755)
    fake_home = tmp_path / "fakehome"
    fake_home.mkdir()
    if driver == "fsmonitor":
        config_text = f"[core]\n\tfsmonitor = {hook}\n"
    elif driver == "diff-external":
        config_text = f"[diff]\n\texternal = {hook}\n"
    else:
        config_text = f'[filter "x"]\n\tclean = {hook}\n'
    (fake_home / ".gitconfig").write_text(config_text, encoding="utf-8")
    hostile = {
        "HOME": str(fake_home),
        "GIT_CONFIG_GLOBAL": str(fake_home / ".gitconfig"),
    }

    if driver == "filter":
        (project / ".gitattributes").write_bytes(b"docs/readme.md filter=x diff=x\n")
        _git("add", ".gitattributes", cwd=project)
        _git("commit", "-q", "-m", "attributes", cwd=project)

    # Control: plain git DOES run the configured driver.
    if driver == "fsmonitor":
        _git("status", "--porcelain", cwd=project, env=hostile)
    elif driver == "diff-external":
        (project / "docs/readme.md").write_bytes(b"control change\n")
        _git("diff", cwd=project, env=hostile)
    else:
        (project / "docs/readme.md").write_bytes(b"control change\n")
        _git("add", "-f", "docs/readme.md", cwd=project, env=hostile)
    assert marker.exists(), f"control did not run the {driver} driver"
    marker.unlink()

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(fake_home / ".gitconfig"))
    session = _session(tmp_path)
    info = ensure_snapshot(project, session)
    (info.ws / "docs/readme.md").write_bytes(b"snapshot edit\n")
    result = capture_patch(session, info)

    assert result.has_changes
    assert not marker.exists(), f"the module ran the {driver} driver"


# ---------------------------------------------------------------------------
# 6. Path attacks: symlinked intermediate, unsafe tree entries
# ---------------------------------------------------------------------------


def test_symlink_swap_never_reads_outside(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    session = _session(tmp_path)
    info = ensure_snapshot(project, session)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "leak.txt").write_bytes(b"LEAK-CANARY\n")
    (info.ws / "docs/readme.md").write_bytes(b"# Readme\nedited\n")
    os.symlink(str(outside), info.ws / "d")

    result = capture_patch(session, info)
    assert result.has_changes
    assert result.omitted >= 1
    patch = result.patch_path.read_bytes()
    assert b"LEAK-CANARY" not in patch
    assert b"leak.txt" not in patch
    assert (outside / "leak.txt").read_bytes() == b"LEAK-CANARY\n"
    assert sorted(os.listdir(outside)) == ["leak.txt"]


@pytest.mark.parametrize(
    "name",
    [
        "../evil",
        "/etc/passwd",
        "a/../b",
        "a//b",
        "./a",
        ".git/config",
        "a/.git/HEAD",
        "a\x00b",
        "",
        ".",
    ],
)
def test_path_validator_rejects_unsafe(name: str) -> None:
    assert validate_entry_path(name) is None


def test_path_validator_accepts_normal_names() -> None:
    assert validate_entry_path("docs/readme.md") == "docs/readme.md"
    assert validate_entry_path("a/b c/d-e_f.txt") == "a/b c/d-e_f.txt"
    # Newlines are legal in a git tree and flow through NUL-delimited plumbing.
    assert validate_entry_path("a\nb") == "a\nb"
    assert validate_entry_path("a\rb") == "a\rb"


# ---------------------------------------------------------------------------
# Fixed refusal sentences and session-dir discipline
# ---------------------------------------------------------------------------


def test_non_git_folder_refused(tmp_path: Path) -> None:
    project = tmp_path / "plain"
    project.mkdir()
    session = _session(tmp_path)
    with pytest.raises(WorkspaceError) as excinfo:
        ensure_snapshot(project, session)
    assert "needs the project folder to be a git repository" in str(excinfo.value)
    assert 'set workspace.mode to "live"' in str(excinfo.value)


def test_subdirectory_of_repo_refused(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    subdir = project / "docs"
    session = _session(tmp_path)
    with pytest.raises(WorkspaceError) as excinfo:
        ensure_snapshot(subdir, session)
    assert "top level of a git repository" in str(excinfo.value)


def test_empty_repository_refused(tmp_path: Path) -> None:
    project = tmp_path / "empty"
    project.mkdir()
    _git("init", "-q", "-b", "main", cwd=project)
    session = _session(tmp_path)
    with pytest.raises(WorkspaceError) as excinfo:
        ensure_snapshot(project, session)
    assert "at least one commit" in str(excinfo.value)


def test_sha256_repository_refused(tmp_path: Path) -> None:
    project = tmp_path / "sha256"
    project.mkdir()
    _git("init", "-q", "-b", "main", "--object-format=sha256", cwd=project)
    (project / "a.txt").write_bytes(b"a\n")
    _git("add", "-A", cwd=project)
    _git("commit", "-q", "-m", "init", cwd=project)
    session = _session(tmp_path)
    with pytest.raises(WorkspaceError) as excinfo:
        ensure_snapshot(project, session)
    assert "sha256 object-format" in str(excinfo.value)


def test_missing_session_dir_is_not_created(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    missing = tmp_path / "no-session"
    with pytest.raises(WorkspaceError):
        ensure_snapshot(project, missing)
    assert not missing.exists()


def test_world_readable_session_dir_refused(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    session = _session(tmp_path)
    session.chmod(0o755)
    with pytest.raises(WorkspaceError):
        ensure_snapshot(project, session)


# ---------------------------------------------------------------------------
# 7. Staleness and size bounds
# ---------------------------------------------------------------------------


def _commit_next(project: Path, name: str = "NEXT.md") -> None:
    (project / name).write_bytes(b"next commit\n")
    _git("add", name, cwd=project)
    _git("commit", "-q", "-m", "next", cwd=project)


def test_head_moved_and_clean_rebuilds(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    session = _session(tmp_path)
    first = ensure_snapshot(project, session)
    assert first.created_new
    assert (session / "patch").exists() is False

    _commit_next(project)
    second = ensure_snapshot(project, session)

    assert second.created_new
    assert second.project_head == _head_sha(project)
    assert second.project_head != first.project_head
    assert (second.ws / "NEXT.md").read_bytes() == b"next commit\n"


def test_head_moved_with_changes_refuses(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    session = _session(tmp_path)
    info = ensure_snapshot(project, session)
    (info.ws / "docs/readme.md").write_bytes(b"# Readme\nuncommitted work\n")

    _commit_next(project)
    with pytest.raises(StaleWorkspaceError) as excinfo:
        ensure_snapshot(project, session)
    message = str(excinfo.value)
    assert str(session / "patch" / "changes.patch") in message
    assert "remove the ws folder" in message
    # The agent's work is still there for the owner to collect.
    assert (info.ws / "docs/readme.md").read_bytes() == b"# Readme\nuncommitted work\n"


def test_policy_change_and_clean_rebuilds(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    session = _session(tmp_path)
    first = ensure_snapshot(project, session, exclude=())
    second = ensure_snapshot(project, session, exclude=("*.bin",))

    assert second.created_new
    assert second.policy != first.policy
    assert second.withheld == first.withheld + 1
    assert not (second.ws / "assets/x.bin").exists()


def test_max_mb_exceeded_leaves_no_partial_tree(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    session = _session(tmp_path)
    with pytest.raises(WorkspaceError) as excinfo:
        ensure_snapshot(project, session, max_mb=0.000001)
    assert "size limit" in str(excinfo.value)
    assert not (session / "ws").exists()
    assert not (session / "base.git").exists()
    assert not (session / "ws.meta.json").exists()


# ---------------------------------------------------------------------------
# 8. Crash safety: failure after ws build, before meta
# ---------------------------------------------------------------------------


def test_crash_before_meta_rebuilds_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _make_project(tmp_path)
    session = _session(tmp_path)

    def boom(*args, **kwargs):
        raise RuntimeError("simulated crash before meta")

    monkeypatch.setattr(wsmod, "_write_meta", boom)
    with pytest.raises(RuntimeError):
        ensure_snapshot(project, session)
    assert (session / "ws").is_dir()
    assert not (session / "ws.meta.json").exists()

    monkeypatch.undo()
    (session / "ws" / "junk.txt").write_bytes(b"leftover\n")
    info = ensure_snapshot(project, session)

    assert info.created_new
    assert not (info.ws / "junk.txt").exists()
    assert (info.ws / "docs/readme.md").read_bytes() == KEPT_FILES["docs/readme.md"]
    assert (session / "ws.meta.json").is_file()


# ---------------------------------------------------------------------------
# 9. Bounded capture keeps the last known-good patch
# ---------------------------------------------------------------------------


def test_max_entries_keeps_last_patch(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    session = _session(tmp_path)
    info = ensure_snapshot(project, session)
    patch_dir = session / "patch"
    patch_dir.mkdir()
    sentinel = b"LAST KNOWN GOOD PATCH\n"
    (patch_dir / "changes.patch").write_bytes(sentinel)
    os.chmod(patch_dir / "changes.patch", 0o600)
    (info.ws / "docs/readme.md").write_bytes(b"# Readme\nedited\n")

    with pytest.raises(WorkspaceError):
        capture_patch(session, info, max_entries=3)
    assert (patch_dir / "changes.patch").read_bytes() == sentinel


def test_capture_max_mb_keeps_last_patch(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    session = _session(tmp_path)
    info = ensure_snapshot(project, session)
    patch_dir = session / "patch"
    patch_dir.mkdir()
    sentinel = b"LAST KNOWN GOOD PATCH\n"
    (patch_dir / "changes.patch").write_bytes(sentinel)
    (info.ws / "docs/readme.md").write_bytes(b"# Readme\nedited\n")

    with pytest.raises(WorkspaceError) as excinfo:
        capture_patch(session, info, max_mb=0.000001)
    assert "size limit" in str(excinfo.value)
    assert (patch_dir / "changes.patch").read_bytes() == sentinel


# ---------------------------------------------------------------------------
# 10. Mount guard
# ---------------------------------------------------------------------------


def test_guard_accepts_only_the_session_ws(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _session(tmp_path)
    ws = session / "ws"
    ws.mkdir()
    assert guard_snapshot_mount(ws, session) == ws.resolve()

    other = session / "other"
    other.mkdir()
    with pytest.raises(WorkspaceError):
        guard_snapshot_mount(other, session)

    symlink_session = _session(tmp_path, "session-symlink")
    target = tmp_path / "elsewhere"
    target.mkdir()
    os.symlink(target, symlink_session / "ws")
    with pytest.raises(WorkspaceError):
        guard_snapshot_mount(symlink_session / "ws", symlink_session)

    file_session = _session(tmp_path, "session-file")
    (file_session / "ws").write_bytes(b"not a directory\n")
    with pytest.raises(WorkspaceError):
        guard_snapshot_mount(file_session / "ws", file_session)

    other_uid = wsmod._owner_uid() + 1
    monkeypatch.setattr(wsmod, "_owner_uid", lambda: other_uid)
    with pytest.raises(WorkspaceError):
        guard_snapshot_mount(ws, session)
    monkeypatch.undo()

    with pytest.raises(WorkspaceError):
        guard_snapshot_mount(session / "missing", session)


# ---------------------------------------------------------------------------
# 11. Policy and flag tables
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        ".env",
        ".env.local",
        "a/.env",
        ".env.creators.local",
        ".mcp.json",
        ".mcp.json.pre-rollback-20260101T000000Z",
        "deploy/server.pem",
        "keys/server.KEY",
        "cert.p12",
        "vault.kdbx",
        "config/prod.tfvars",
        "terraform.tfstate.backup",
        "id_rsa",
        "id_rsa.pub",
        "id_ed25519",
        "auth.json",
        "secrets.json",
        ".npmrc",
        ".netrc",
        ".pgpass",
        "my-credentials.txt",
        "storage-state.json",
        ".claude/settings.local.json",
        "settings.local.json.bak-1",
        "dashboard/tests/.auth/state.json",
        "a/.auth/b.json",
        ".ccb/session.json",
        ".ccb_config",
        ".git/config",
        "a/.git/HEAD",
        "../escape",
        ".",
    ],
)
def test_is_withheld_true(path: str) -> None:
    assert is_withheld(path)


@pytest.mark.parametrize(
    "path",
    [
        ".env.example",
        ".env.sample",
        ".env.template",
        # Only the BASENAME matches: a directory called `x.env` is not a file.
        "x.env/readme.md",
        ".env/readme.md",
        "docs/readme.md",
        "package.json",
        ".gitignore",
        "build/generated.txt",
        "auth.json.md",
        "normal-file.txt",
    ],
)
def test_is_withheld_false(path: str) -> None:
    assert not is_withheld(path)


def test_extra_globs_and_policy_id() -> None:
    assert is_withheld("notes/secret.txt", ("notes/*",))
    assert not is_withheld("notes/secret.txt", ("other/*",))
    assert is_withheld("build/out.bin", ("*.bin",))
    assert not is_withheld("notes/readme.txt", ("*.bin",))
    assert policy_id(("b", "a")) == policy_id(("a", "b"))
    assert policy_id() != policy_id(("*.bin",))
    assert policy_id() == policy_id(("", "  "))


def test_execution_surface_flags() -> None:
    assert execution_surface_flags([".github/workflows/ci.yml"]) == ["ci-config"]
    assert execution_surface_flags(["package.json"]) == ["package-scripts"]
    assert execution_surface_flags(["scripts/build.sh"]) == [
        "build-scripts",
        "shell-script",
    ]
    assert execution_surface_flags([".mcp.json"]) == ["agent-config"]
    assert execution_surface_flags(["AGENTS.md"]) == ["agent-instructions"]
    assert execution_surface_flags(["Dockerfile.prod"]) == ["container-build"]
    assert execution_surface_flags(["docs/readme.md"]) == []
    assert execution_surface_flags(["a/package.json", "b/package.json"]) == [
        "package-scripts"
    ]


# ---------------------------------------------------------------------------
# 11.1/11.2: no git-side file reads, self-contained baseline
# ---------------------------------------------------------------------------


def test_quoted_filenames_hash_under_their_own_name(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    quoted = '"x"'
    plain = "x"
    backslashed = '\\"x'
    (project / quoted).write_bytes(b"QUOTED-X\n")
    (project / plain).write_bytes(b"PLAIN-X\n")
    (project / backslashed).write_bytes(b"BACKSLASH-QUOTE-X\n")
    _git("add", "--", quoted, plain, backslashed, cwd=project)
    _git("commit", "-q", "-m", "quoted names", cwd=project)

    session = _session(tmp_path)
    info = ensure_snapshot(project, session)
    assert (info.ws / quoted).read_bytes() == b"QUOTED-X\n"
    assert (info.ws / plain).read_bytes() == b"PLAIN-X\n"
    assert (info.ws / backslashed).read_bytes() == b"BACKSLASH-QUOTE-X\n"

    # Control: `git hash-object --stdin-paths` unquotes the line and reads the
    # OTHER file. That is exactly why the module no longer uses it.
    via_stdin = _git(
        "hash-object", "-w", "--no-filters", "--stdin-paths",
        cwd=project, input_bytes=b'"x"\n',
    ).stdout.strip()
    explicit_plain = _git("hash-object", "--no-filters", "--", plain, cwd=project).stdout.strip()
    explicit_quoted = _git("hash-object", "--no-filters", "--", quoted, cwd=project).stdout.strip()
    assert via_stdin == explicit_plain
    assert via_stdin != explicit_quoted

    (info.ws / quoted).write_bytes(b"QUOTED-EDIT\n")
    (info.ws / backslashed).write_bytes(b"BACKSLASH-EDIT\n")
    result = capture_patch(session, info)
    assert result.has_changes and result.patch_path is not None
    clean = tmp_path / "clean-quoted"
    _git("clone", "-q", str(project), str(clean), cwd=tmp_path)
    _git("apply", "--check", str(result.patch_path), cwd=clean)
    _git("apply", str(result.patch_path), cwd=clean)
    assert (clean / quoted).read_bytes() == b"QUOTED-EDIT\n"
    assert (clean / backslashed).read_bytes() == b"BACKSLASH-EDIT\n"
    assert (clean / plain).read_bytes() == b"PLAIN-X\n"


def test_git_inside_the_workspace_never_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _make_project(tmp_path)
    session = _session(tmp_path)
    info = ensure_snapshot(project, session)
    marker = tmp_path / "git-marker"
    fake_git = info.ws / "git"
    fake_git.write_text(f"#!/bin/sh\n: > {marker}\n", encoding="utf-8")
    fake_git.chmod(0o755)

    # Empty, relative and workspace entries are all refused; /usr/bin wins.
    monkeypatch.setenv("PATH", f":relative-git-dir:{info.ws}:/usr/bin:/bin")
    (info.ws / "docs/readme.md").write_bytes(b"edit\n")
    assert capture_patch(session, info).has_changes
    ensure_snapshot(project, session)  # reuse path still resolves git safely
    assert not marker.exists()

    # Control: a bare `git` with an empty PATH entry from that cwd DOES run it.
    env = {"PATH": ":/usr/bin", "HOME": str(tmp_path / "fake-home")}
    subprocess.run(
        ["git", "--version"], cwd=str(info.ws), env=env, capture_output=True
    )
    assert marker.exists()


def test_project_object_mtime_is_not_freshened(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    objects = [
        path
        for path in (project / ".git" / "objects").rglob("*")
        if path.is_file() and path.parent.name not in {"info", "pack"}
    ]
    assert objects
    backdated = 1_600_000_000_000_000_000
    for path in objects:
        os.utime(path, ns=(backdated, backdated))

    info = ensure_snapshot(project, _session(tmp_path))
    (info.ws / "docs/readme.md").write_bytes(b"edit\n")
    capture_patch(info.ws.parent, info)
    for path in objects:
        assert os.stat(path).st_mtime_ns == backdated


# ---------------------------------------------------------------------------
# 11.3/11.4: single publication point, fail-closed I/O
# ---------------------------------------------------------------------------


def _new_patch_sentinel(session: Path) -> bytes:
    patch_dir = session / "patch"
    patch_dir.mkdir(exist_ok=True)
    sentinel = b"LAST KNOWN GOOD PATCH\n"
    (patch_dir / "changes.patch").write_bytes(sentinel)
    os.chmod(patch_dir / "changes.patch", 0o600)
    return sentinel


def _fail_replace_for(monkeypatch: pytest.MonkeyPatch, target: Path) -> None:
    real_replace = wsmod.os.replace

    def replace(src, dst, *args, **kwargs):
        if os.fspath(dst) == os.fspath(target):
            raise OSError("injected replace failure")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(wsmod.os, "replace", replace)


def test_failed_patch_publish_keeps_old_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _make_project(tmp_path)
    session = _session(tmp_path)
    info = ensure_snapshot(project, session)
    sentinel = _new_patch_sentinel(session)
    (info.ws / "docs/readme.md").write_bytes(b"edit\n")
    _fail_replace_for(monkeypatch, session / "patch" / "changes.patch")

    with pytest.raises(WorkspaceError):
        capture_patch(session, info)
    assert (session / "patch" / "changes.patch").read_bytes() == sentinel
    assert not (session / "patch" / "changes.meta.json").exists()


def test_failed_meta_publish_keeps_the_old_patch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _make_project(tmp_path)
    session = _session(tmp_path)
    ensure_snapshot(project, session)
    sentinel = _new_patch_sentinel(session)
    _commit_next(project)
    _fail_replace_for(monkeypatch, session / "ws.meta.json")

    with pytest.raises(WorkspaceError):
        ensure_snapshot(project, session)
    assert (session / "patch" / "changes.patch").read_bytes() == sentinel


def test_rebuild_failure_after_a_patch_exists_keeps_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _make_project(tmp_path)
    session = _session(tmp_path)
    ensure_snapshot(project, session)
    sentinel = _new_patch_sentinel(session)
    _commit_next(project)

    def boom(*args, **kwargs):
        raise WorkspaceError("injected build failure")

    monkeypatch.setattr(wsmod, "_write_meta", boom)
    with pytest.raises(WorkspaceError):
        ensure_snapshot(project, session)
    assert (session / "patch" / "changes.patch").read_bytes() == sentinel


def test_unreadable_subtree_aborts_capture_and_keeps_the_patch(
    tmp_path: Path,
) -> None:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root can read a 000 directory")
    project = _make_project(tmp_path)
    session = _session(tmp_path)
    info = ensure_snapshot(project, session)
    sentinel = _new_patch_sentinel(session)
    (info.ws / "docs/readme.md").write_bytes(b"edit\n")
    locked = info.ws / "docs"
    locked.chmod(0o000)
    try:
        with pytest.raises(WorkspaceError) as excinfo:
            capture_patch(session, info)
        assert "could not be read safely" in str(excinfo.value)
    finally:
        locked.chmod(0o755)
    assert (session / "patch" / "changes.patch").read_bytes() == sentinel


def test_fd_limit_aborts_without_leaving_a_partial_tree(tmp_path: Path) -> None:
    if os.name != "posix" or not hasattr(os, "geteuid"):
        pytest.skip("POSIX file descriptor limits only")
    project = _make_project(tmp_path)
    wide: list[str] = []
    for index in range(40):
        directory = project / f"wide-{index:02d}"
        directory.mkdir()
        (directory / "a.txt").write_bytes(b"a\n")
        wide.append(f"wide-{index:02d}/a.txt")
    _git("add", "--", *wide, cwd=project)
    _git("commit", "-q", "-m", "wide", cwd=project)
    session = _session(tmp_path)
    script = (
        "import json, os, resource, sys\n"
        f"sys.path.insert(0, {str(Path(wsmod.__file__ or '').parent)!r})\n"
        "import mswea_workspace as w\n"
        "used = len(os.listdir('/proc/self/fd'))\n"
        "soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)\n"
        "limit = used + 12 if hard == resource.RLIM_INFINITY else min(hard, used + 12)\n"
        "resource.setrlimit(resource.RLIMIT_NOFILE, (limit, hard))\n"
        "try:\n"
        f"    w.ensure_snapshot({str(project)!r}, {str(session)!r})\n"
        "    print('NOERROR')\n"
        "except w.WorkspaceError as exc:\n"
        "    print('ERR:' + str(exc))\n"
        "except OSError as exc:\n"
        "    print('OSERROR:' + type(exc).__name__)\n"
    )
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path / "fake-home"),
    }
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    output = proc.stdout.strip()
    assert output.startswith("ERR:"), (output, proc.stderr[-400:])
    assert not (session / "ws").exists()
    assert not (session / "base.git").exists()
    assert not (session / "ws.meta.json").exists()


# ---------------------------------------------------------------------------
# 11.5: policy-independent cleanliness
# ---------------------------------------------------------------------------


def test_policy_table_mismatch_refuses_without_capturing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _make_project(tmp_path)
    session = _session(tmp_path)
    info = ensure_snapshot(project, session, exclude=())
    (info.ws / "docs/readme.md").write_bytes(b"edit\n")
    patch_path = session / "patch" / "changes.patch"
    monkeypatch.setattr(
        wsmod, "POLICY_TABLE_VERSION", wsmod.POLICY_TABLE_VERSION + 1
    )

    with pytest.raises(StaleWorkspaceError) as excinfo:
        ensure_snapshot(project, session, exclude=())
    message = str(excinfo.value)
    assert "older secret-name policy" in message
    assert str(patch_path) not in message
    assert not patch_path.exists()


def test_tightened_glob_captures_then_refuses_with_the_patch_path(
    tmp_path: Path,
) -> None:
    project = _make_project(tmp_path)
    session = _session(tmp_path)
    info = ensure_snapshot(project, session, exclude=())
    (info.ws / "assets/x.bin").write_bytes(b"\x00CHANGED")
    patch_path = session / "patch" / "changes.patch"

    with pytest.raises(StaleWorkspaceError) as excinfo:
        ensure_snapshot(project, session, exclude=("*.bin",))
    message = str(excinfo.value)
    assert str(patch_path) in message
    assert "remove the ws folder" in message
    assert patch_path.is_file()


def test_dirty_but_nothing_capturable_advertises_no_patch(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    session = _session(tmp_path)
    info = ensure_snapshot(project, session, exclude=())
    (info.ws / ".env").write_bytes(b"AGENT-CREATED\n")  # extra path => dirty
    _commit_next(project)
    patch_path = session / "patch" / "changes.patch"

    with pytest.raises(StaleWorkspaceError) as excinfo:
        ensure_snapshot(project, session, exclude=())
    message = str(excinfo.value)
    assert "remove the ws folder" in message
    assert str(patch_path) not in message
    assert not patch_path.exists()


def test_meta_records_the_policy_table_version_and_globs(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    session = _session(tmp_path)
    ensure_snapshot(project, session, exclude=("*.log",))
    meta = json.loads((session / "ws.meta.json").read_text(encoding="utf-8"))
    assert meta["policy_table_version"] == wsmod.POLICY_TABLE_VERSION
    assert meta["exclude"] == ["*.log"]


# ---------------------------------------------------------------------------
# Section 12: M1-M4 controls
# ---------------------------------------------------------------------------


def test_chmod_before_the_patch_replace_keeps_old_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _make_project(tmp_path)
    session = _session(tmp_path)
    info = ensure_snapshot(project, session)
    sentinel = _new_patch_sentinel(session)
    (info.ws / "docs/readme.md").write_bytes(b"edit\n")
    real_chmod = wsmod.os.chmod

    def chmod(path, mode, *args, **kwargs):
        if ".changes.patch.tmp-" in str(path):
            raise OSError("injected chmod failure")
        return real_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(wsmod.os, "chmod", chmod)
    with pytest.raises(WorkspaceError):
        capture_patch(session, info)
    assert (session / "patch" / "changes.patch").read_bytes() == sentinel
    # No staged temp survives.
    assert list((session / "patch").glob(".changes.patch.tmp-*")) == []


def test_directory_fchmod_failure_aborts_the_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _make_project(tmp_path)
    session = _session(tmp_path)
    real_fchmod = wsmod.os.fchmod

    def fchmod(fd, mode):
        if mode == 0o755:
            raise OSError(errno.EPERM, "injected fchmod failure")
        return real_fchmod(fd, mode)

    monkeypatch.setattr(wsmod.os, "fchmod", fchmod)
    before_fds = (
        len(os.listdir("/proc/self/fd")) if Path("/proc/self/fd").is_dir() else None
    )
    with pytest.raises(WorkspaceError) as excinfo:
        ensure_snapshot(project, session)
    assert "could not be written" in str(excinfo.value)
    if before_fds is not None:
        # N7: the freshly opened directory fd is closed on the failed fchmod.
        after_fds = len(os.listdir("/proc/self/fd"))
        assert after_fds == before_fds, (before_fds, after_fds)
    assert not (session / "ws").exists()
    assert not (session / "base.git").exists()
    assert not (session / "ws.meta.json").exists()


@pytest.mark.parametrize(
    "key,value,refused",
    [
        ("extensions.partialclone", "", True),
        ("remote.origin.promisor", "yes", True),
        ("remote.origin.promisor", "on", True),
        ("remote.origin.promisor", "1", True),
        ("remote.origin.promisor", "TRUE", True),
        ("remote.origin.promisor", "2", True),
        ("remote.origin.promisor", "garbage", True),
        ("remote.origin.partialclonefilter", "blob:none", True),
        ("remote.origin.promisor", "no", False),
        ("remote.origin.promisor", "off", False),
        ("remote.origin.promisor", "false", False),
        ("remote.origin.promisor", "0", False),
        ("remote.origin.promisor", "", False),
        ("remote.origin.partialclonefilter", "", False),
    ],
)
def test_promisor_config_spellings(
    tmp_path: Path, key: str, value: str, refused: bool
) -> None:
    project = _make_project(tmp_path)
    _git("config", key, value, cwd=project)
    session = _session(tmp_path)
    if refused:
        with pytest.raises(WorkspaceError) as excinfo:
            ensure_snapshot(project, session)
        assert "partial or promisor" in str(excinfo.value)
        assert not (session / "ws").exists()
    else:
        info = ensure_snapshot(project, session)
        assert info.files > 0


def _config_probe(
    project: Path, global_config: Path | None = None
) -> None:
    """Run the real `git config --list -z` probe in a hand-written config."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(project),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": str(global_config) if global_config else "/dev/null",
        "GIT_ATTR_NOSYSTEM": "1",
        "LC_ALL": "C",
    }
    git_path = Path(shutil.which("git") or "git")
    wsmod._refuse_partial_clone(
        project, git_path, env, project, wsmod.time.monotonic() + 30.0
    )


def _append_config(project: Path, text: str) -> None:
    with (project / ".git" / "config").open("a", encoding="utf-8") as handle:
        handle.write(text)


def test_a_valueless_git_config_key_does_not_block_the_probe(tmp_path: Path) -> None:
    """N8: a valueless key prints as the key alone, with NO newline."""
    project = _make_project(tmp_path)
    global_config = tmp_path / "global.gitconfig"
    global_config.write_text(
        "[advice]\n\tdetachedHead\n[core]\n\teditor =\n", encoding="utf-8"
    )
    _append_config(project, "[advice]\n\tdetachedHead\n[core]\n\teditor =\n")
    _config_probe(project, global_config)  # accepted


def test_a_valueless_promisor_key_is_refused(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    _append_config(project, '[remote "origin"]\n\tpromisor\n\turl = /tmp/x\n')
    with pytest.raises(WorkspaceError) as excinfo:
        _config_probe(project)
    assert "partial or promisor" in str(excinfo.value)


def test_a_valueless_partialclonefilter_key_is_refused(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    _append_config(project, '[remote "origin"]\n\tpartialclonefilter\n')
    with pytest.raises(WorkspaceError) as excinfo:
        _config_probe(project)
    assert "partial or promisor" in str(excinfo.value)


def test_an_empty_promisor_value_is_still_false(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    _append_config(project, '[remote "origin"]\n\tpromisor =\n')
    _config_probe(project)  # `key =` (newline, empty) keeps its old meaning


def test_an_unparseable_config_probe_refuses(tmp_path: Path, monkeypatch) -> None:
    project = _make_project(tmp_path)
    session = _session(tmp_path)
    real_run = wsmod._run_git

    def run(argv, **kwargs):
        if "config" in argv and "--list" in argv:
            return 2, b""
        return real_run(argv, **kwargs)

    monkeypatch.setattr(wsmod, "_run_git", run)
    with pytest.raises(WorkspaceError) as excinfo:
        ensure_snapshot(project, session)
    assert "git configuration" in str(excinfo.value)
    assert not (session / "ws").exists()


def test_docker_mount_point_dirs_are_not_counted_as_omitted(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    session = _session(tmp_path)
    info = ensure_snapshot(project, session)
    (info.ws / ".ccb").mkdir()
    (info.ws / ".ccb_config").mkdir()
    result = capture_patch(session, info)
    assert result.omitted == 0
    assert result.has_changes is False


def test_changed_paths_come_from_the_raw_diff(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    session = _session(tmp_path)
    info = ensure_snapshot(project, session)
    (info.ws / "docs/readme.md").write_bytes(b"edited\n")
    (info.ws / "package.json").unlink()
    (info.ws / "added.txt").write_bytes(b"new\n")
    result = capture_patch(session, info)
    assert "docs/readme.md" in result.changed_paths
    assert "package.json" in result.changed_paths
    assert "added.txt" in result.changed_paths
    assert all(
        not path.startswith(("a/", "b/")) for path in result.changed_paths
    )


def test_changed_paths_are_capped_at_500(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    session = _session(tmp_path)
    info = ensure_snapshot(project, session)
    for index in range(501):
        (info.ws / f"bulk-{index:03d}.txt").write_bytes(b"x\n")
    result = capture_patch(session, info)
    assert result.has_changes
    assert len(result.changed_paths) == 500


def test_newline_filename_flows_through_the_nul_pipeline(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    name = "line\nbreak.txt"
    (project / name).write_bytes(b"original\n")
    _git("add", "--", name, cwd=project)
    _git("commit", "-q", "-m", "newline name", cwd=project)

    session = _session(tmp_path)
    info = ensure_snapshot(project, session)
    assert (info.ws / name).read_bytes() == b"original\n"
    (info.ws / name).write_bytes(b"edited\n")
    result = capture_patch(session, info)
    assert name in result.changed_paths

    clean = tmp_path / "clean-newline"
    _git("clone", "-q", str(project), str(clean), cwd=tmp_path)
    _git("apply", "--check", str(result.patch_path), cwd=clean)
    _git("apply", str(result.patch_path), cwd=clean)
    assert (clean / name).read_bytes() == b"edited\n"


def test_capture_does_not_leak_file_descriptors(tmp_path: Path) -> None:
    if not Path("/proc/self/fd").is_dir():
        pytest.skip("no /proc fd table")
    project = _make_project(tmp_path)
    session = _session(tmp_path)
    info = ensure_snapshot(project, session)
    (info.ws / "docs/readme.md").write_bytes(b"edit\n")
    before = len(os.listdir("/proc/self/fd"))
    assert capture_patch(session, info).has_changes
    assert len(os.listdir("/proc/self/fd")) == before
