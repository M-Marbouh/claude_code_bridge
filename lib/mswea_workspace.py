"""Snapshot workspace and patch capture for the `mswea` provider.

The `snapshot` workspace mode gives the agent a copy of the project's COMMITTED
files instead of a read-write mount of the owner's checkout. This module builds
that copy, keeps it in sync with the project HEAD, and records everything the
agent changed as a patch the owner can review before applying.

Layout under the per-session runtime directory `<home>/.ccb/mswea/<session_id>/`
(created by the caller with mode 0700):

    ws/                    the directory mounted into the container
    base.git/              host-only bare repository (never inside ws/)
    ws.meta.json           project HEAD, baseline tree, policy id (0600)
    patch/changes.patch    cumulative patch since the baseline (0600)
    patch/changes.meta.json
    tmp/                   private index files and an empty HOME for git

Trust model: the container-writable tree is untrusted. Every git invocation
runs with a caller-free environment (`GIT_CONFIG_NOSYSTEM`, `GIT_CONFIG_GLOBAL`
and `HOME` all neutralised), so neither the owner's gitconfig nor a
`.gitattributes` inside the mounted tree can make git run a program on the
host. Object content is read straight from the project's object database and
hashed with `--no-filters`; nothing is extracted through attributes, filters,
eol conversion or `export-subst`.

Filename screening is a floor, not a guarantee: a sensitive file under an
ordinary tracked name still reaches the gateway.
"""
from __future__ import annotations

import contextlib
import errno
import fnmatch
import hashlib
import json
import os
import posixpath
import select
import shutil
import stat
import subprocess
import time
import zlib
from collections import OrderedDict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

#: Bumped whenever the built-in withhold table changes; feeds `policy_id`.
POLICY_TABLE_VERSION = 1

#: `.env`-family names that are documentation, not secrets.
_ENV_KEEP = frozenset({".env.example", ".env.sample", ".env.template"})

#: Exact basenames that are always withheld.
_WITHHELD_BASENAMES = frozenset(
    {
        "auth.json",
        "secrets.json",
        ".npmrc",
        ".netrc",
        ".pgpass",
    }
)

#: Case-insensitive suffixes that are always withheld.
_WITHHELD_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".kdbx", ".tfvars")

#: File-level execution-surface rules (plan 2A). Directory patterns end with a
#: slash and match any path component; the others match the basename.
_SURFACE_RULES: tuple[tuple[str, str], ...] = (
    (".githooks/", "git-hooks"),
    (".husky/", "git-hooks"),
    (".git*", "git-config"),
    (".github/", "ci-config"),
    ("package.json", "package-scripts"),
    ("package-lock.json", "package-scripts"),
    ("Makefile", "build-scripts"),
    ("Dockerfile*", "container-build"),
    ("scripts/", "build-scripts"),
    ("*.sh", "shell-script"),
    ("pyproject.toml", "python-build"),
    ("setup.py", "python-build"),
    (".mcp.json*", "agent-config"),
    (".pi/", "agent-config"),
    (".codex/", "agent-config"),
    (".claude/", "agent-config"),
    (".opencode/", "agent-config"),
    ("AGENTS.md", "agent-instructions"),
    ("CLAUDE.md", "agent-instructions"),
)

#: Flags added by `capture_patch` from the raw diff, in this order.
_CHANGE_FLAGS = (
    "new-executable",
    "executable-bit-change",
    "new-symlink",
    "type-change",
    "binary-file",
)

#: How many directory fds the snapshot writer may keep open at once.
_DIR_FD_CACHE = 16

_ERROR_NOT_A_DIRECTORY = "the mswea project folder does not exist or is not a directory"
_ERROR_NOT_TOP_LEVEL = (
    'mswea snapshot mode needs the project folder to be the top level of a git '
    'repository; set workspace.mode to "live" to mount the folder directly.'
)
_ERROR_NOT_GIT = (
    'mswea snapshot mode needs the project folder to be a git repository; set '
    'workspace.mode to "live" to mount the folder directly.'
)
_ERROR_EMPTY_REPO = (
    'mswea snapshot mode needs at least one commit in the project repository; '
    'set workspace.mode to "live" to mount the folder directly.'
)
_ERROR_SHA256_REPO = (
    'mswea snapshot mode does not support sha256 object-format repositories; '
    'set workspace.mode to "live" to mount the folder directly.'
)
_ERROR_SESSION_DIR = (
    "the mswea session directory is missing, is not a directory, or is not "
    "private to the owner"
)
_ERROR_WORKSPACE_MISSING = (
    "the mswea snapshot workspace is missing; ask again to rebuild it"
)
_ERROR_POLICY_CHANGED = (
    "the mswea snapshot was built with a different withhold policy; remove the "
    "ws folder to rebuild it"
)
_ERROR_SNAPSHOT_TOO_LARGE = (
    "the mswea snapshot exceeds the configured size limit; raise "
    'workspace.max_mb or set workspace.mode to "live"'
)
_ERROR_CAPTURE_TOO_LARGE = (
    "the mswea workspace is larger than the configured patch size limit; raise "
    'workspace.max_mb or set workspace.mode to "live"'
)
_ERROR_TOO_MANY_ENTRIES = (
    "the mswea workspace has more files than snapshot mode can capture"
)
_ERROR_TIMEOUT = "building the mswea snapshot timed out"
_ERROR_GIT = (
    "the mswea workspace could not be prepared because a git command failed; "
    'try again, or set workspace.mode to "live"'
)
_ERROR_BAD_MOUNT = (
    "the mswea snapshot mount is not the session workspace directory; refusing "
    "to mount it"
)
_ERROR_BAD_MAX_MB = "the mswea workspace size limit is not a positive number"
_ERROR_GIT_NOT_FOUND = (
    "the git executable could not be found on an absolute PATH entry outside the "
    "mswea session directory; set PATH to include git"
)
_ERROR_WRITE_FAILED = (
    "the mswea snapshot could not be written to disk safely; no snapshot was kept"
)
_ERROR_READ_FAILED = (
    "the mswea workspace could not be read safely; the workspace patch was not updated"
)
_ERROR_PATCH_TOO_LARGE = (
    "the mswea workspace patch exceeds the configured size limit; raise "
    'workspace.max_mb or set workspace.mode to "live"'
)
_ERROR_STALE = (
    "the project moved to a new commit while the mswea snapshot has changes; "
    "review what you need and remove the ws folder to discard it"
)
_ERROR_CONFIG_PROBE = (
    "the mswea workspace could not verify the project's git configuration; "
    "no snapshot was made"
)
_ERROR_PARTIAL_CLONE = (
    "mswea snapshot mode does not support partial or promisor clones; "
    'disable the partial clone filter for this repository or set '
    'workspace.mode to "live"'
)
_ERROR_STALE_OLD_POLICY = (
    "the workspace was built under an older secret-name policy and holds edits; "
    "copy what you need out of ws/ by hand, then remove the ws folder"
)

class WorkspaceError(ValueError):
    """A snapshot/workspace failure whose message is safe to show a user."""


class StaleWorkspaceError(WorkspaceError):
    """HEAD or policy moved while the workspace holds uncommitted changes."""


@dataclass(frozen=True)
class SnapshotInfo:
    ws: Path
    base_git: Path
    project_head: str
    base_commit: str
    base_tree: str
    policy: str
    files: int
    bytes: int
    withheld: int
    skipped_submodules: int
    created_new: bool


@dataclass(frozen=True)
class PatchResult:
    patch_path: Path | None
    sha256: str
    files_changed: int
    additions: int
    deletions: int
    omitted: int
    flags: list[str]
    has_changes: bool
    changed_paths: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Withhold policy (plan 2A / 9.2 / 9.4)
# ---------------------------------------------------------------------------


def is_withheld(relpath: str, extra_globs: Sequence[str] = ()) -> bool:
    """True when a project-relative path must never be copied into the snapshot.

    Matching is on the BASENAME (plus the `.auth` directory rule and top-level
    `.ccb`/`.ccb_config`), so a directory literally named `.env` does not by
    itself hide the files inside it. `extra_globs` are fnmatch patterns matched
    case-sensitively against the whole posix relative path.
    """
    rel = str(relpath or "").strip("/")
    parts = rel.split("/")
    if not rel or any(part in ("", ".", "..") for part in parts):
        return True
    if ".git" in parts:
        return True
    if parts[0] in (".ccb", ".ccb_config"):
        return True
    if ".auth" in parts[:-1]:
        return True
    base = parts[-1]
    low = base.lower()
    if base not in _ENV_KEEP and (base == ".env" or base.startswith(".env.")):
        return True
    if base.startswith(".mcp.json"):
        return True
    if low.endswith(_WITHHELD_SUFFIXES):
        return True
    if base.startswith(("id_rsa", "id_ed25519")):
        return True
    if base in _WITHHELD_BASENAMES:
        return True
    if "credentials" in low:
        return True
    if base.startswith("storage-state"):
        return True
    if base.startswith("settings.local.json"):
        return True
    if base.startswith("terraform.tfstate"):
        return True
    for pattern in extra_globs:
        text = str(pattern or "").strip()
        if text and fnmatch.fnmatchcase(rel, text):
            return True
    return False


def _normalised_globs(extra_globs: Sequence[str]) -> tuple[str, ...]:
    return tuple(sorted({str(g).strip() for g in extra_globs if str(g or "").strip()}))


def policy_id(extra_globs: Sequence[str] = ()) -> str:
    """Stable identity of the effective withhold policy (table + globs)."""
    material = {
        "version": POLICY_TABLE_VERSION,
        "globs": list(_normalised_globs(extra_globs)),
    }
    payload = json.dumps(material, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def execution_surface_flags(paths: Iterable[str]) -> list[str]:
    """File-level execution-surface flags for a set of project-relative paths."""
    found: set[str] = set()
    for raw in paths:
        rel = str(raw or "").strip("/")
        if not rel:
            continue
        parts = rel.split("/")
        base = parts[-1]
        for pattern, label in _SURFACE_RULES:
            if pattern.endswith("/"):
                name = pattern[:-1]
                if any(fnmatch.fnmatchcase(part, name) for part in parts[:-1]):
                    found.add(label)
            elif fnmatch.fnmatchcase(base, pattern):
                found.add(label)
    ordered: list[str] = []
    for _, label in _SURFACE_RULES:
        if label in found and label not in ordered:
            ordered.append(label)
    return ordered


# ---------------------------------------------------------------------------
# Path validation (plan 9.2)
# ---------------------------------------------------------------------------


def _is_pruned_directory(relpath: str) -> bool:
    """Directories whose entire subtree the policy withholds.

    A directory merely named `.env` (or `my-credentials`) is NOT pruned: the
    policy matches basenames of FILES, so files inside keep their own names and
    are judged individually -- the same way extraction judges them.
    """
    parts = relpath.split("/")
    if ".auth" in parts:
        return True
    return parts[0] in (".ccb", ".ccb_config")


def validate_entry_path(name: str) -> str | None:
    """Return the normalised posix relative path, or None when it is unsafe.

    Rejects absolute names and empty/`.`/`..`/`.git` components. Newlines are
    legal in a git tree and flow through the NUL-delimited plumbing.
    """
    if not name or "\x00" in name:
        return None
    if name.startswith("/"):
        return None
    parts = name.split("/")
    for part in parts:
        if part in ("", ".", "..", ".git"):
            return None
    return "/".join(parts)


def safe_symlink_target(relpath: str, target_bytes: bytes) -> str | None:
    """The link text when it is relative and stays inside the snapshot tree."""
    try:
        target = os.fsdecode(target_bytes)
    except (UnicodeDecodeError, TypeError):
        return None
    if not target or "\x00" in target or target.startswith("/"):
        return None
    joined = posixpath.normpath(posixpath.join(posixpath.dirname(relpath), target))
    if joined == ".." or joined.startswith("../"):
        return None
    return target


# ---------------------------------------------------------------------------
# Session layout and sanitized environment
# ---------------------------------------------------------------------------


def _owner_uid() -> int:
    return os.getuid() if hasattr(os, "getuid") else 0


def _assert_session_dir(session_dir: str | Path) -> Path:
    path = Path(session_dir).expanduser()
    try:
        st = os.lstat(path)
    except OSError:
        raise WorkspaceError(_ERROR_SESSION_DIR) from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise WorkspaceError(_ERROR_SESSION_DIR)
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise WorkspaceError(_ERROR_SESSION_DIR)
    return path


def _mkdir_private(path: Path) -> Path:
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        if not _is_real_dir(path):
            raise WorkspaceError(_ERROR_SESSION_DIR) from None
    except OSError:
        raise WorkspaceError(_ERROR_SESSION_DIR) from None
    with contextlib.suppress(OSError):
        os.chmod(path, 0o700)
    return path


def _session_tmp(session_dir: Path) -> tuple[Path, Path]:
    tmp = _mkdir_private(session_dir / "tmp")
    home = _mkdir_private(tmp / "home")
    return tmp, home


def _run_dir(session_dir: Path) -> Path:
    """Every git call runs here: private, empty and never the mounted tree."""
    return _mkdir_private(_session_tmp(session_dir)[0] / "run")


def _resolve_git(session_dir: Path, ws: Path) -> Path:
    """ONE absolute git path from the caller's PATH, outside ws/session (11.1).

    Empty and relative PATH entries are ignored, and an executable that
    resolves inside the mounted workspace or the session directory is refused
    (a container-writable `git` must never run on the host).
    """
    roots: list[Path] = []
    for candidate in (ws, session_dir):
        try:
            roots.append(candidate.resolve())
        except OSError:
            roots.append(candidate.absolute())
    for entry in str(os.environ.get("PATH") or "").split(os.pathsep):
        if not entry or not os.path.isabs(entry):
            continue
        candidate = Path(entry) / "git"
        try:
            if not candidate.is_file() or not os.access(candidate, os.X_OK):
                continue
            resolved = candidate.resolve(strict=True)
        except OSError:
            continue
        if any(resolved == root or resolved.is_relative_to(root) for root in roots):
            continue
        return resolved
    raise WorkspaceError(_ERROR_GIT_NOT_FOUND)


def _git_env(session_dir: Path, git_path: Path) -> dict[str, str]:
    """A caller-free environment for EVERY git call in this module.

    Nothing from the caller's environment is inherited except the directory of
    the ONE resolved git executable; PATH itself is rebuilt from it. No
    `GIT_*`, no user `HOME`, no global/system config, no attributes file.
    """
    _, home = _session_tmp(session_dir)
    return {
        "PATH": f"{git_path.parent}:/usr/bin:/bin",
        "LC_ALL": "C",
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_PAGER": "cat",
        "GIT_ASKPASS": "true",
        "GIT_NO_LAZY_FETCH": "1",
    }


def _project_git(git_path: Path, project_dir: Path, *args: str) -> list[str]:
    return [
        str(git_path),
        "-C",
        str(project_dir),
        "-c",
        "safe.directory=*",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.attributesFile=/dev/null",
        *args,
    ]


def _base_git(git_path: Path, base_git: Path, *args: str) -> list[str]:
    return [
        str(git_path),
        "--git-dir",
        str(base_git),
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.attributesFile=/dev/null",
        *args,
    ]


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise WorkspaceError(_ERROR_TIMEOUT)
    return left


def _stop_process(proc: subprocess.Popen) -> None:
    """Bounded terminate-then-kill for a git child (11.4)."""
    try:
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=1.0)
    except (OSError, subprocess.TimeoutExpired):
        pass
    if proc.poll() is None:
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=1.0)


def _run_git(
    argv: list[str],
    *,
    env: dict[str, str],
    cwd: Path,
    deadline: float,
    input_bytes: bytes | None = None,
    allow_fail: bool = False,
) -> tuple[int, bytes]:
    """Run git from the private run dir with stderr discarded."""
    try:
        proc = subprocess.run(
            argv,
            input=input_bytes,
            cwd=str(cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=_remaining(deadline),
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise WorkspaceError(_ERROR_TIMEOUT) from None
    except OSError:
        raise WorkspaceError(_ERROR_GIT) from None
    if proc.returncode != 0 and not allow_fail:
        raise WorkspaceError(_ERROR_GIT)
    return proc.returncode, proc.stdout or b""


def _run_git_capped(
    argv: list[str],
    *,
    env: dict[str, str],
    cwd: Path,
    deadline: float,
    cap: int,
) -> bytes:
    """Capture git output up to `cap` bytes; kill the child on overflow (11.4)."""
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
    except OSError:
        raise WorkspaceError(_ERROR_GIT) from None
    stdout = proc.stdout
    if stdout is None:
        _stop_process(proc)
        raise WorkspaceError(_ERROR_GIT)
    chunks: list[bytes] = []
    total = 0
    try:
        while True:
            timeout = _remaining(deadline)
            ready, _, _ = select.select([stdout], [], [], timeout)
            if not ready:
                raise WorkspaceError(_ERROR_TIMEOUT)
            chunk = os.read(stdout.fileno(), 1 << 20)
            if not chunk:
                break
            total += len(chunk)
            if total > cap:
                raise WorkspaceError(_ERROR_PATCH_TOO_LARGE)
            chunks.append(chunk)
        try:
            code = proc.wait(timeout=_remaining(deadline))
        except subprocess.TimeoutExpired:
            raise WorkspaceError(_ERROR_TIMEOUT) from None
    finally:
        if proc.poll() is None:
            _stop_process(proc)
        if stdout is not None:
            with contextlib.suppress(OSError):
                stdout.close()
    if code != 0:
        raise WorkspaceError(_ERROR_GIT)
    return b"".join(chunks)


def _decode(data: bytes) -> str:
    return data.decode("utf-8", "surrogateescape")


def _encode(text: str) -> bytes:
    return text.encode("utf-8", "surrogateescape")


# ---------------------------------------------------------------------------
# Snapshot build (plan 9.2)
# ---------------------------------------------------------------------------


def _remove_path(path: Path) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError:
        return
    if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
        shutil.rmtree(path, ignore_errors=True)
        return
    with contextlib.suppress(OSError):
        os.unlink(path)


def _remove_build_children(session_dir: Path) -> None:
    """Remove only the build products this module owns under `session_dir`."""
    for name in ("ws", "base.git", "ws.meta.json"):
        _remove_path(session_dir / name)


def _remove_patch(session_dir: Path) -> None:
    """Remove the published patch (and a legacy meta file from older builds).

    Fail closed when the patch survives: a snapshot whose metadata points at a
    different baseline must never advertise the old patch as current.
    """
    for name in ("changes.patch", "changes.meta.json"):
        _remove_path(session_dir / "patch" / name)
    if (session_dir / "patch" / "changes.patch").exists():
        raise WorkspaceError(_ERROR_WRITE_FAILED)


def _is_real_dir(path: str | Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write")
        view = view[written:]


def _write_atomic_staged(path: Path, data: bytes, mode: int) -> Path:
    """Create a private temp file beside `path`; the caller publishes it."""
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{time.time_ns()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        _write_all(fd, data)
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        _remove_path(tmp)
        raise
    os.close(fd)
    return tmp


def _publish(staged: Path, path: Path, mode: int) -> None:
    """Set the final mode, then rename. NOTHING after the replace may raise (M1)."""
    try:
        os.chmod(staged, mode)
    except OSError:
        _remove_path(staged)
        raise WorkspaceError(_ERROR_WRITE_FAILED) from None
    try:
        os.replace(staged, path)
    except OSError:
        _remove_path(staged)
        raise WorkspaceError(_ERROR_WRITE_FAILED) from None


def _write_meta(session_dir: Path, meta: dict[str, object]) -> None:
    data = json.dumps(meta, sort_keys=True, indent=2).encode("utf-8") + b"\n"
    staged = _write_atomic_staged(session_dir / "ws.meta.json", data, 0o600)
    _publish(staged, session_dir / "ws.meta.json", 0o600)


def _load_meta(session_dir: Path) -> dict[str, object] | None:
    path = session_dir / "ws.meta.json"
    try:
        raw = path.read_bytes()
        meta = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None
    required_str = ("project_head", "base_commit", "base_tree", "policy")
    required_int = (
        "files",
        "bytes",
        "withheld",
        "skipped_submodules",
        "policy_table_version",
    )
    for key in required_str:
        if not isinstance(meta.get(key), str) or not meta.get(key):
            return None
    for key in required_int:
        if not isinstance(meta.get(key), int) or isinstance(meta.get(key), bool):
            return None
    if not isinstance(meta.get("exclude", []), list):
        return None
    return meta


def _info_from_meta(session_dir: Path, meta: dict[str, object]) -> SnapshotInfo:
    return SnapshotInfo(
        ws=session_dir / "ws",
        base_git=session_dir / "base.git",
        project_head=str(meta["project_head"]),
        base_commit=str(meta["base_commit"]),
        base_tree=str(meta["base_tree"]),
        policy=str(meta["policy"]),
        files=int(meta["files"]),  # type: ignore[arg-type]
        bytes=int(meta["bytes"]),  # type: ignore[arg-type]
        withheld=int(meta["withheld"]),  # type: ignore[arg-type]
        skipped_submodules=int(meta["skipped_submodules"]),  # type: ignore[arg-type]
        created_new=False,
    )


class _TreeWriter:
    """Create files with fd-relative, no-follow operations only.

    At most `_DIR_FD_CACHE` directory fds are kept open; a deeper path is
    re-walked from the root with a `dir_fd` chain instead of holding one fd per
    directory (11.4).
    """

    def __init__(self, ws: Path) -> None:
        self.ws = ws
        self.root_fd = os.open(ws, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        self._dirs: OrderedDict[str, int] = OrderedDict({"": self.root_fd})
        self._blocked: set[str] = set()

    def _remember(self, rel_dir: str, fd: int) -> int:
        self._dirs[rel_dir] = fd
        self._dirs.move_to_end(rel_dir)
        while len(self._dirs) > _DIR_FD_CACHE:
            name, old = next(iter(self._dirs.items()))
            if name == "":
                self._dirs.move_to_end(name)
                continue
            self._dirs.pop(name)
            with contextlib.suppress(OSError):
                os.close(old)
        return fd

    def dir(self, rel_dir: str) -> int:
        if not rel_dir:
            return self.root_fd
        if rel_dir in self._blocked:
            raise OSError(errno.ELOOP, "blocked path")
        if rel_dir in self._dirs:
            self._dirs.move_to_end(rel_dir)
            return self._dirs[rel_dir]
        parts = rel_dir.split("/")
        current_fd = self.root_fd
        prefix = ""
        try:
            for part in parts:
                prefix = f"{prefix}/{part}" if prefix else part
                if prefix in self._dirs:
                    self._dirs.move_to_end(prefix)
                    current_fd = self._dirs[prefix]
                    continue
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, 0o755, dir_fd=current_fd)
                child_fd = os.open(
                    part,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=current_fd,
                )
                try:
                    os.fchmod(child_fd, 0o755)
                except BaseException:
                    with contextlib.suppress(OSError):
                        os.close(child_fd)
                    raise
                current_fd = self._remember(prefix, child_fd)
        except OSError:
            self._blocked.add(rel_dir)
            raise
        return current_fd

    def write_file(self, relpath: str, data: bytes, executable: bool) -> None:
        parent_fd = self.dir(posixpath.dirname(relpath))
        name = posixpath.basename(relpath)
        fd = os.open(
            name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=parent_fd,
        )
        try:
            _write_all(fd, data)
            os.fchmod(fd, 0o755 if executable else 0o644)
        finally:
            os.close(fd)

    def write_symlink(self, relpath: str, target: str) -> None:
        parent_fd = self.dir(posixpath.dirname(relpath))
        os.symlink(target, posixpath.basename(relpath), dir_fd=parent_fd)

    def close(self) -> None:
        for fd in set(self._dirs.values()):
            with contextlib.suppress(OSError):
                os.close(fd)
        self._dirs.clear()


class _ObjectWriter:
    """Write git blob objects into `base.git` from bytes we already hold (11.2).

    No alternates and no project writes: the baseline repository is fully
    self-contained, so reading the project can never freshen its objects.
    """

    def __init__(self, base_git: Path) -> None:
        self.objects = base_git / "objects"
        self.objects.mkdir(parents=True, exist_ok=True)
        self._counter = 0

    def _target(self, oid: str) -> Path:
        return self.objects / oid[:2] / oid[2:]

    def _temp(self) -> Path:
        self._counter += 1
        return self.objects / f"tmp-obj-{os.getpid()}-{time.time_ns()}-{self._counter}"

    def _publish(self, oid: str, temp: Path) -> None:
        target = self._target(oid)
        if target.exists():
            _remove_path(temp)
            return
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(temp, target)
        except OSError:
            _remove_path(temp)
            raise WorkspaceError(_ERROR_WRITE_FAILED) from None
        with contextlib.suppress(OSError):
            os.chmod(target, 0o444)

    def put_bytes(self, data: bytes) -> str:
        header = b"blob %d\x00" % len(data)
        oid = hashlib.sha1(header + data).hexdigest()
        if self._target(oid).exists():
            return oid
        temp = self._temp()
        try:
            with open(temp, "wb") as handle:
                handle.write(zlib.compress(header + data))
        except OSError:
            _remove_path(temp)
            raise WorkspaceError(_ERROR_WRITE_FAILED) from None
        self._publish(oid, temp)
        return oid

    def put_fd(self, fd: int, limit: int, deadline: float) -> tuple[str, int]:
        """Hash+store one regular file from a no-follow fd; returns (oid, bytes).

        Reads are bounded by the remaining budget DURING the read: at most
        `limit + 1` bytes are ever read from the fd (M2).
        """
        try:
            st = os.fstat(fd)
        except OSError:
            raise WorkspaceError(_ERROR_READ_FAILED) from None
        if not stat.S_ISREG(st.st_mode):
            raise WorkspaceError(_ERROR_READ_FAILED)
        size = int(st.st_size)
        if size < 0:
            raise WorkspaceError(_ERROR_READ_FAILED)
        if size > limit:
            raise WorkspaceError(_ERROR_CAPTURE_TOO_LARGE)
        header = b"blob %d\x00" % size
        hasher = hashlib.sha1(header)
        compressor = zlib.compressobj()
        temp = self._temp()
        read_total = 0
        try:
            with open(temp, "wb") as handle:
                handle.write(compressor.compress(header))
                while read_total < size:
                    if time.monotonic() > deadline:
                        raise WorkspaceError(_ERROR_TIMEOUT)
                    chunk = os.read(
                        fd,
                        min(
                            1 << 20,
                            size - read_total,
                            limit - read_total + 1,
                        ),
                    )
                    if not chunk:
                        raise WorkspaceError(_ERROR_READ_FAILED)
                    read_total += len(chunk)
                    if read_total > limit:
                        raise WorkspaceError(_ERROR_CAPTURE_TOO_LARGE)
                    hasher.update(chunk)
                    handle.write(compressor.compress(chunk))
                if os.read(fd, 1):
                    # The file grew while it was being read: never trust it.
                    if read_total >= limit:
                        raise WorkspaceError(_ERROR_CAPTURE_TOO_LARGE)
                    raise WorkspaceError(_ERROR_READ_FAILED)
                handle.write(compressor.flush())
        except WorkspaceError:
            _remove_path(temp)
            raise
        except OSError:
            _remove_path(temp)
            raise WorkspaceError(_ERROR_READ_FAILED) from None
        oid = hasher.hexdigest()
        self._publish(oid, temp)
        return oid, read_total


class _CatFileBatch:
    """Sequential `git cat-file --batch` reader over the PROJECT repo (read-only)."""

    def __init__(
        self,
        project: Path,
        git_path: Path,
        env: dict[str, str],
        run_dir: Path,
        deadline: float,
    ) -> None:
        self._deadline = deadline
        self.proc = subprocess.Popen(
            _project_git(git_path, project, "cat-file", "--batch"),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            cwd=str(run_dir),
            bufsize=0,
        )

    def _read_exact(self, count: int) -> bytes:
        stdout = self.proc.stdout
        if stdout is None:
            raise WorkspaceError(_ERROR_GIT)
        chunks: list[bytes] = []
        remaining = count
        while remaining > 0:
            timeout = _remaining(self._deadline)
            ready, _, _ = select.select([stdout], [], [], timeout)
            if not ready:
                raise WorkspaceError(_ERROR_TIMEOUT)
            chunk = os.read(stdout.fileno(), min(remaining, 1 << 20))
            if not chunk:
                raise WorkspaceError(_ERROR_GIT)
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _read_line(self) -> bytes:
        buf = bytearray()
        while True:
            char = self._read_exact(1)
            if char == b"\n":
                return bytes(buf)
            buf.extend(char)
            if len(buf) > 4096:
                raise WorkspaceError(_ERROR_GIT)

    def blob(self, oid: str, limit: int | None = None) -> bytes:
        stdin = self.proc.stdin
        if stdin is None:
            raise WorkspaceError(_ERROR_GIT)
        try:
            stdin.write(oid.encode("ascii") + b"\n")
            stdin.flush()
        except OSError:
            raise WorkspaceError(_ERROR_GIT) from None
        header = self._read_line().split()
        if len(header) != 3 or header[1] != b"blob":
            raise WorkspaceError(_ERROR_GIT)
        try:
            size = int(header[2])
        except ValueError:
            raise WorkspaceError(_ERROR_GIT) from None
        if limit is not None and size > limit:
            raise WorkspaceError(_ERROR_SNAPSHOT_TOO_LARGE)
        data = self._read_exact(size)
        self._read_exact(1)  # trailing LF after the body
        return data

    def close(self) -> None:
        """Deadline-bounded termination (terminate, wait, kill) (M2, N7).

        Both pipes are closed first so no shutdown path can leak an fd.
        """
        for pipe in (self.proc.stdin, self.proc.stdout):
            if pipe is not None:
                with contextlib.suppress(OSError):
                    pipe.close()
        if self.proc.poll() is not None:
            return
        end = time.monotonic() + max(
            0.05, min(1.0, self._deadline - time.monotonic())
        )
        with contextlib.suppress(OSError):
            self.proc.terminate()
        try:
            self.proc.wait(timeout=max(0.01, end - time.monotonic()))
            return
        except subprocess.TimeoutExpired:
            pass
        with contextlib.suppress(OSError):
            self.proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.proc.wait(timeout=max(0.01, end - time.monotonic()))


def _read_tree_entries(
    project: Path,
    git_path: Path,
    sha: str,
    env: dict[str, str],
    run_dir: Path,
    deadline: float,
) -> list[tuple[str, str, str]]:
    _, out = _run_git(
        _project_git(git_path, project, "ls-tree", "-r", "-z", "--full-tree", sha),
        env=env,
        cwd=run_dir,
        deadline=deadline,
    )
    entries: list[tuple[str, str, str]] = []
    for record in out.split(b"\x00"):
        if not record:
            continue
        meta, sep, path = record.partition(b"\t")
        if not sep:
            raise WorkspaceError(_ERROR_GIT)
        parts = meta.split(b" ")
        if len(parts) != 3:
            raise WorkspaceError(_ERROR_GIT)
        entries.append((_decode(parts[0]), _decode(parts[2]), _decode(path)))
    return entries


def _init_base(
    base_git: Path,
    git_path: Path,
    tmp: Path,
    env: dict[str, str],
    run_dir: Path,
    deadline: float,
) -> None:
    """A self-contained bare repo: empty template, hooks off, NO alternates."""
    template = _mkdir_private(tmp / "template")
    _run_git(
        [
            str(git_path),
            "init",
            "--bare",
            "--quiet",
            "--object-format=sha1",
            f"--template={template}",
            str(base_git),
        ],
        env=env,
        cwd=run_dir,
        deadline=deadline,
    )


def _extract_tree(
    project: Path,
    git_path: Path,
    base_git: Path,
    objects: _ObjectWriter,
    ws: Path,
    entries: list[tuple[str, str, str]],
    excludes: tuple[str, ...],
    max_bytes: int,
    deadline: float,
    env: dict[str, str],
    run_dir: Path,
) -> tuple[list[tuple[str, str, str]], int, int, int, int]:
    """Write the filtered HEAD tree into `ws` and its blobs into `base.git`.

    Returns (included entries, files, bytes, withheld, skipped submodules).
    Only policy decisions and ELOOP/EEXIST count as withheld; any other
    filesystem error aborts with a fixed sentence (11.4).
    """
    included: list[tuple[str, str, str]] = []
    files = 0
    total = 0
    withheld = 0
    submodules = 0
    writer = _TreeWriter(ws)
    batch = _CatFileBatch(project, git_path, env, run_dir, deadline)
    try:
        for mode, oid, path in entries:
            rel = validate_entry_path(path)
            if rel is None or is_withheld(rel, excludes):
                withheld += 1
                continue
            if mode == "160000":
                submodules += 1
                continue
            if mode not in ("100644", "100755", "120000"):
                withheld += 1
                continue
            data = batch.blob(oid, limit=max_bytes - total)
            stored = objects.put_bytes(data)
            if mode == "120000":
                target = safe_symlink_target(rel, data)
                if target is None:
                    withheld += 1
                    continue
                try:
                    writer.write_symlink(rel, target)
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.EEXIST):
                        withheld += 1
                        continue
                    raise WorkspaceError(_ERROR_WRITE_FAILED) from None
            else:
                try:
                    writer.write_file(rel, data, executable=mode == "100755")
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.EEXIST):
                        withheld += 1
                        continue
                    raise WorkspaceError(_ERROR_WRITE_FAILED) from None
            total += len(data)
            files += 1
            included.append((mode, stored, rel))
    finally:
        batch.close()
        writer.close()
    return included, files, total, withheld, submodules


def _index_and_tree(
    git_path: Path,
    base_git: Path,
    index_path: Path,
    entries: Iterable[tuple[str, str, str]],
    env: dict[str, str],
    run_dir: Path,
    deadline: float,
) -> str:
    index_env = dict(env)
    index_env["GIT_INDEX_FILE"] = str(index_path)
    _remove_path(index_path)
    _run_git(
        [str(git_path), "--git-dir", str(base_git), "read-tree", "--empty"],
        env=index_env,
        cwd=run_dir,
        deadline=deadline,
    )
    payload = bytearray()
    for mode, oid, path in entries:
        payload.extend(_encode(f"{mode} {oid}\t{path}"))
        payload.append(0)
    if payload:
        _run_git(
            [str(git_path), "--git-dir", str(base_git), "update-index", "-z", "--index-info"],
            env=index_env,
            cwd=run_dir,
            deadline=deadline,
            input_bytes=bytes(payload),
        )
    _, out = _run_git(
        [str(git_path), "--git-dir", str(base_git), "write-tree"],
        env=index_env,
        cwd=run_dir,
        deadline=deadline,
    )
    tree = _decode(out).strip()
    if not tree:
        raise WorkspaceError(_ERROR_GIT)
    return tree


def _commit_tree(
    git_path: Path,
    base_git: Path,
    tree: str,
    env: dict[str, str],
    run_dir: Path,
    deadline: float,
) -> str:
    commit_env = dict(env)
    commit_env.update(
        {
            "GIT_AUTHOR_NAME": "CCB mswea snapshot",
            "GIT_AUTHOR_EMAIL": "mswea@invalid",
            "GIT_AUTHOR_DATE": "1970-01-01T00:00:00+0000",
            "GIT_COMMITTER_NAME": "CCB mswea snapshot",
            "GIT_COMMITTER_EMAIL": "mswea@invalid",
            "GIT_COMMITTER_DATE": "1970-01-01T00:00:00+0000",
        }
    )
    _, out = _run_git(
        _base_git(git_path, base_git, "commit-tree", tree, "-m", "mswea snapshot baseline"),
        env=commit_env,
        cwd=run_dir,
        deadline=deadline,
    )
    commit = _decode(out).strip()
    if not commit:
        raise WorkspaceError(_ERROR_GIT)
    return commit


def _bytes_limit(max_mb: object) -> int:
    if isinstance(max_mb, bool) or not isinstance(max_mb, (int, float)) or max_mb <= 0:
        raise WorkspaceError(_ERROR_BAD_MAX_MB)
    return int(float(max_mb) * 1024 * 1024)


def _build_snapshot(
    project: Path,
    session_dir: Path,
    sha: str,
    policy: str,
    excludes: tuple[str, ...],
    max_bytes: int,
    deadline: float,
    git_path: Path,
    env: dict[str, str],
    run_dir: Path,
) -> SnapshotInfo:
    tmp, _ = _session_tmp(session_dir)
    base_git = session_dir / "base.git"
    ws = session_dir / "ws"
    os.mkdir(ws, 0o700)
    with contextlib.suppress(OSError):
        os.chmod(ws, 0o700)
    _init_base(base_git, git_path, tmp, env, run_dir, deadline)
    objects = _ObjectWriter(base_git)
    entries = _read_tree_entries(project, git_path, sha, env, run_dir, deadline)
    included, files, total, withheld, submodules = _extract_tree(
        project,
        git_path,
        base_git,
        objects,
        ws,
        entries,
        excludes,
        max_bytes,
        deadline,
        env,
        run_dir,
    )
    tree = _index_and_tree(
        git_path, base_git, tmp / "base.index", included, env, run_dir, deadline
    )
    commit = _commit_tree(git_path, base_git, tree, env, run_dir, deadline)
    meta = {
        "version": 2,
        "project_head": sha,
        "base_commit": commit,
        "base_tree": tree,
        "policy": policy,
        "policy_table_version": POLICY_TABLE_VERSION,
        "exclude": list(excludes),
        "files": files,
        "bytes": total,
        "withheld": withheld,
        "skipped_submodules": submodules,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    # Publish the new metadata LAST; only then invalidate the old patch, which
    # referred to the discarded baseline (11.3).
    _write_meta(session_dir, meta)
    _remove_patch(session_dir)
    return SnapshotInfo(
        ws=ws,
        base_git=base_git,
        project_head=sha,
        base_commit=commit,
        base_tree=tree,
        policy=policy,
        files=files,
        bytes=total,
        withheld=withheld,
        skipped_submodules=submodules,
        created_new=True,
    )


# ---------------------------------------------------------------------------
# Patch capture (plan 9.3)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Scanned:
    rel: str
    mode: str
    oid: str


def _scan_workspace(
    ws: Path,
    objects: _ObjectWriter,
    excludes: tuple[str, ...],
    max_bytes: int,
    max_entries: int,
    deadline: float,
) -> tuple[list[_Scanned], int]:
    """No-follow walk of `ws`, hashing/storing each blob into `base.git`.

    Only policy decisions and unsafe link text are omitted. Any filesystem
    error aborts: an unreadable subtree must never become a set of deletions
    in the patch (11.4).
    """
    entries: list[_Scanned] = []
    state = {"count": 0, "total": 0, "omitted": 0}
    root_fd = os.open(ws, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)

    def walk(dir_fd: int, prefix: str) -> None:
        try:
            listing = os.scandir(dir_fd)
        except OSError:
            raise WorkspaceError(_ERROR_READ_FAILED) from None
        with listing:
            for dirent in listing:
                state["count"] += 1
                if state["count"] > max_entries:
                    raise WorkspaceError(_ERROR_TOO_MANY_ENTRIES)
                if time.monotonic() > deadline:
                    raise WorkspaceError(_ERROR_TIMEOUT)
                name = dirent.name
                rel = f"{prefix}/{name}" if prefix else name
                if validate_entry_path(rel) is None:
                    state["omitted"] += 1
                    continue
                try:
                    st = dirent.stat(follow_symlinks=False)
                except OSError:
                    raise WorkspaceError(_ERROR_READ_FAILED) from None
                mode = st.st_mode
                if stat.S_ISDIR(mode):
                    if rel in (".ccb", ".ccb_config"):
                        # Docker creates this tmpfs mount point on every ask;
                        # it is not an agent-created path (M4).
                        continue
                    if _is_pruned_directory(rel):
                        state["omitted"] += 1
                        continue
                    try:
                        child_fd = os.open(
                            name,
                            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                            dir_fd=dir_fd,
                        )
                    except OSError:
                        raise WorkspaceError(_ERROR_READ_FAILED) from None
                    try:
                        walk(child_fd, rel)
                    finally:
                        with contextlib.suppress(OSError):
                            os.close(child_fd)
                    continue
                if is_withheld(rel, excludes):
                    state["omitted"] += 1
                    continue
                if stat.S_ISLNK(mode):
                    try:
                        target = os.readlink(name, dir_fd=dir_fd)
                    except OSError:
                        raise WorkspaceError(_ERROR_READ_FAILED) from None
                    target_bytes = os.fsencode(target)
                    if safe_symlink_target(rel, target_bytes) is None:
                        state["omitted"] += 1
                        continue
                    state["total"] += len(target_bytes)
                    if state["total"] > max_bytes:
                        raise WorkspaceError(_ERROR_CAPTURE_TOO_LARGE)
                    entries.append(
                        _Scanned(rel, "120000", objects.put_bytes(target_bytes))
                    )
                elif stat.S_ISREG(mode):
                    if st.st_size > max_bytes - state["total"]:
                        raise WorkspaceError(_ERROR_CAPTURE_TOO_LARGE)
                    try:
                        fd = os.open(
                            name,
                            os.O_RDONLY | os.O_NOFOLLOW,
                            dir_fd=dir_fd,
                        )
                    except OSError:
                        raise WorkspaceError(_ERROR_READ_FAILED) from None
                    try:
                        oid, read_total = objects.put_fd(
                            fd, max_bytes - state["total"], deadline
                        )
                    finally:
                        with contextlib.suppress(OSError):
                            os.close(fd)
                    state["total"] += read_total
                    if state["total"] > max_bytes:
                        raise WorkspaceError(_ERROR_CAPTURE_TOO_LARGE)
                    mode_text = "100755" if mode & 0o111 else "100644"
                    entries.append(_Scanned(rel, mode_text, oid))
                else:
                    state["omitted"] += 1

    try:
        walk(root_fd, "")
    finally:
        with contextlib.suppress(OSError):
            os.close(root_fd)
    return entries, int(state["omitted"])


def _read_base_tree(
    git_path: Path,
    base_git: Path,
    tree: str,
    env: dict[str, str],
    run_dir: Path,
    deadline: float,
) -> dict[str, tuple[str, str]]:
    _, out = _run_git(
        _base_git(git_path, base_git, "ls-tree", "-r", "-z", tree),
        env=env,
        cwd=run_dir,
        deadline=deadline,
    )
    result: dict[str, tuple[str, str]] = {}
    for record in out.split(b"\x00"):
        if not record:
            continue
        meta, sep, path = record.partition(b"\t")
        if not sep:
            raise WorkspaceError(_ERROR_GIT)
        parts = meta.split(b" ")
        if len(parts) != 3:
            raise WorkspaceError(_ERROR_GIT)
        result[_decode(path)] = (_decode(parts[0]), _decode(parts[2]))
    return result


_NUMSTAT_CAP = 8 << 20


def _diff_cap(max_bytes: int) -> int:
    return max_bytes * 2 + (1 << 20)


def _numstat(
    git_path: Path,
    base_git: Path,
    base_tree: str,
    new_tree: str,
    env: dict[str, str],
    run_dir: Path,
    deadline: float,
) -> tuple[int, int, int, set[str]]:
    out = _run_git_capped(
        _base_git(
            git_path,
            base_git,
            "diff-tree",
            "--numstat",
            "-z",
            "--no-renames",
            "-r",
            base_tree,
            new_tree,
        ),
        env=env,
        cwd=run_dir,
        deadline=deadline,
        cap=_NUMSTAT_CAP,
    )
    files = 0
    additions = 0
    deletions = 0
    binary: set[str] = set()
    for record in out.split(b"\x00"):
        if not record:
            continue
        added, sep1, rest = record.partition(b"\t")
        deleted, sep2, path = rest.partition(b"\t")
        if not sep1 or not sep2:
            raise WorkspaceError(_ERROR_GIT)
        files += 1
        if added == b"-" or deleted == b"-":
            binary.add(_decode(path))
            continue
        try:
            additions += int(added)
            deletions += int(deleted)
        except ValueError:
            raise WorkspaceError(_ERROR_GIT) from None
    return files, additions, deletions, binary


def _raw_changes(
    git_path: Path,
    base_git: Path,
    base_tree: str,
    new_tree: str,
    env: dict[str, str],
    run_dir: Path,
    deadline: float,
) -> list[tuple[str, str, str]]:
    """(old mode, new mode, path) for every changed entry (11.6)."""
    out = _run_git_capped(
        _base_git(
            git_path,
            base_git,
            "diff-tree",
            "--raw",
            "-z",
            "--no-renames",
            "-r",
            base_tree,
            new_tree,
        ),
        env=env,
        cwd=run_dir,
        deadline=deadline,
        cap=_NUMSTAT_CAP,
    )
    records = out.split(b"\x00")
    changes: list[tuple[str, str, str]] = []
    index = 0
    while index < len(records):
        record = records[index]
        if not record:
            index += 1
            continue
        if not record.startswith(b":"):
            raise WorkspaceError(_ERROR_GIT)
        meta = record[1:].split(b" ")
        if len(meta) != 5 or index + 1 >= len(records):
            raise WorkspaceError(_ERROR_GIT)
        changes.append(
            (_decode(meta[0]), _decode(meta[1]), _decode(records[index + 1]))
        )
        index += 2
    return changes


def _diff_patch(
    git_path: Path,
    base_git: Path,
    base_tree: str,
    new_tree: str,
    env: dict[str, str],
    run_dir: Path,
    deadline: float,
    cap: int,
) -> bytes:
    return _run_git_capped(
        _base_git(
            git_path,
            base_git,
            "diff-tree",
            "-p",
            "--binary",
            "--full-index",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "-r",
            base_tree,
            new_tree,
        ),
        env=env,
        cwd=run_dir,
        deadline=deadline,
        cap=cap,
    )


def _change_flags(
    changes: list[tuple[str, str, str]], binary: set[str]
) -> list[str]:
    regular = ("100644", "100755")
    present = {
        "new-executable": any(
            old == "000000" and new == "100755" for old, new, _ in changes
        ),
        "executable-bit-change": any(
            {old, new} == set(regular) for old, new, _ in changes
        ),
        "new-symlink": any(
            old == "000000" and new == "120000" for old, new, _ in changes
        ),
        "type-change": any(
            (old in regular and new == "120000")
            or (old == "120000" and new in regular)
            for old, new, _ in changes
        ),
        "binary-file": bool(binary),
    }
    surface = execution_surface_flags(
        [path for _, _, path in changes] + sorted(binary)
    )
    for label in _CHANGE_FLAGS:
        if present[label]:
            surface.append(label)
    return surface


def _capture(
    session_dir: Path,
    info: SnapshotInfo,
    excludes: tuple[str, ...],
    max_mb: object,
    max_entries: int,
    deadline: float,
    *,
    publish: bool,
) -> PatchResult:
    if not _is_real_dir(info.ws) or not _is_real_dir(info.base_git):
        raise WorkspaceError(_ERROR_WORKSPACE_MISSING)
    max_bytes = _bytes_limit(max_mb)
    git_path = _resolve_git(session_dir, info.ws)
    env = _git_env(session_dir, git_path)
    run_dir = _run_dir(session_dir)
    tmp, _ = _session_tmp(session_dir)
    objects = _ObjectWriter(info.base_git)
    scanned, omitted = _scan_workspace(
        info.ws, objects, excludes, max_bytes, max_entries, deadline
    )
    new = {entry.rel: (entry.mode, entry.oid) for entry in scanned}
    new_tree = _index_and_tree(
        git_path,
        info.base_git,
        tmp / "capture.index",
        [(mode, oid, rel) for rel, (mode, oid) in new.items()],
        env,
        run_dir,
        deadline,
    )
    if new_tree == info.base_tree:
        return PatchResult(
            patch_path=None,
            sha256="",
            files_changed=0,
            additions=0,
            deletions=0,
            omitted=omitted,
            flags=[],
            has_changes=False,
            changed_paths=(),
        )
    changes = _raw_changes(
        git_path, info.base_git, info.base_tree, new_tree, env, run_dir, deadline
    )
    files_changed, additions, deletions, binary = _numstat(
        git_path, info.base_git, info.base_tree, new_tree, env, run_dir, deadline
    )
    changed_paths = tuple(path for _, _, path in changes[:500])
    flags = _change_flags(changes, binary)
    patch_bytes = _diff_patch(
        git_path,
        info.base_git,
        info.base_tree,
        new_tree,
        env,
        run_dir,
        deadline,
        _diff_cap(max_bytes),
    )
    sha256 = hashlib.sha256(patch_bytes).hexdigest()
    patch_path = session_dir / "patch" / "changes.patch"
    if not publish:
        return PatchResult(
            patch_path=patch_path if patch_bytes else None,
            sha256=sha256,
            files_changed=files_changed,
            additions=additions,
            deletions=deletions,
            omitted=omitted,
            flags=flags,
            has_changes=bool(patch_bytes.strip()),
            changed_paths=changed_paths,
        )
    patch_dir = _mkdir_private(session_dir / "patch")
    try:
        staged = _write_atomic_staged(patch_path, patch_bytes, 0o600)
    except OSError:
        raise WorkspaceError(_ERROR_GIT) from None
    _publish(staged, patch_path, 0o600)
    # Older builds published a second file; it must never be authoritative.
    _remove_path(patch_dir / "changes.meta.json")
    return PatchResult(
        patch_path=patch_path,
        sha256=sha256,
        files_changed=files_changed,
        additions=additions,
        deletions=deletions,
        omitted=omitted,
        flags=flags,
        has_changes=True,
        changed_paths=changed_paths,
    )


def capture_patch(
    session_dir: str | Path,
    info: SnapshotInfo,
    *,
    exclude: Sequence[str] = (),
    max_mb: object = 1024,
    max_entries: int = 200000,
    timeout_s: float = 60.0,
) -> PatchResult:
    """Record the cumulative diff between `ws` and the snapshot baseline.

    Never applies anything and never reads a withheld file. With no changes the
    last known-good patch is left untouched.
    """
    session = _assert_session_dir(session_dir)
    excludes = _normalised_globs(exclude)
    if policy_id(excludes) != info.policy:
        raise WorkspaceError(_ERROR_POLICY_CHANGED)
    if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries <= 0:
        raise WorkspaceError(_ERROR_TOO_MANY_ENTRIES)
    deadline = time.monotonic() + _positive_timeout(timeout_s)
    try:
        return _capture(
            session, info, excludes, max_mb, max_entries, deadline, publish=True
        )
    except WorkspaceError:
        raise
    except OSError:
        raise WorkspaceError(_ERROR_READ_FAILED) from None


def _positive_timeout(timeout_s: object) -> float:
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or timeout_s <= 0:
        raise WorkspaceError(_ERROR_TIMEOUT)
    return float(timeout_s)


# ---------------------------------------------------------------------------
# Snapshot entry point (plan 9.2 / 9.4)
# ---------------------------------------------------------------------------


_CONFIG_FALSE = frozenset({"", "no", "off", "false", "0"})


def _is_partial_remote_key(key: str) -> bool:
    if not key.startswith("remote."):
        return False
    return key.endswith(".promisor") or key.endswith(".partialclonefilter")


def _refuse_partial_clone(
    project: Path,
    git_path: Path,
    env: dict[str, str],
    run_dir: Path,
    deadline: float,
) -> None:
    """Parse `git config --list -z` in Python; fail closed on anything odd (N8)."""
    rc, out = _run_git(
        _project_git(git_path, project, "config", "--list", "-z"),
        env=env,
        cwd=run_dir,
        deadline=deadline,
        allow_fail=True,
    )
    if rc != 0:
        raise WorkspaceError(_ERROR_CONFIG_PROBE)
    for record in out.split(b"\x00"):
        if not record:
            continue
        key_bytes, sep, value_bytes = record.partition(b"\n")
        key = _decode(key_bytes).strip().lower()
        if not sep:
            # N8: `git config --list -z` prints a valueless key (git's boolean
            # shorthand, e.g. `[advice] detachedHead`) as the key alone with NO
            # newline, while `key =` (empty value) carries the newline. A
            # valueless key means true.
            value = "true"
        else:
            value = _decode(value_bytes).strip().lower()
        if key == "extensions.partialclone":
            raise WorkspaceError(_ERROR_PARTIAL_CLONE)
        if _is_partial_remote_key(key) and value not in _CONFIG_FALSE:
            # Any non-false value, including a garbage boolean, is refused.
            raise WorkspaceError(_ERROR_PARTIAL_CLONE)


def _resolve_project_head(
    project: Path,
    git_path: Path,
    env: dict[str, str],
    run_dir: Path,
    deadline: float,
) -> str:
    if not project.is_dir():
        raise WorkspaceError(_ERROR_NOT_A_DIRECTORY)
    rc, out = _run_git(
        _project_git(git_path, project, "rev-parse", "--show-toplevel"),
        env=env,
        cwd=run_dir,
        deadline=deadline,
        allow_fail=True,
    )
    if rc != 0 or not out.strip():
        raise WorkspaceError(_ERROR_NOT_GIT)
    top = Path(_decode(out).strip())
    if top.resolve() != project.resolve():
        raise WorkspaceError(_ERROR_NOT_TOP_LEVEL)
    _refuse_partial_clone(project, git_path, env, run_dir, deadline)
    rc, out = _run_git(
        _project_git(git_path, project, "rev-parse", "--show-object-format"),
        env=env,
        cwd=run_dir,
        deadline=deadline,
        allow_fail=True,
    )
    obj_format = _decode(out).strip() or "sha1"
    if rc != 0:
        obj_format = "sha1"
    if obj_format != "sha1":
        raise WorkspaceError(_ERROR_SHA256_REPO)
    rc, out = _run_git(
        _project_git(git_path, project, "rev-parse", "--verify", "--quiet", "HEAD^{commit}"),
        env=env,
        cwd=run_dir,
        deadline=deadline,
        allow_fail=True,
    )
    sha = _decode(out).strip()
    if rc != 0 or not sha:
        raise WorkspaceError(_ERROR_EMPTY_REPO)
    return sha


def _workspace_clean_against_baseline(
    session_dir: Path,
    info: SnapshotInfo,
    git_path: Path,
    env: dict[str, str],
    run_dir: Path,
    deadline: float,
    max_bytes: int,
) -> bool:
    """Policy-independent clean/dirty decision for a moved HEAD or policy (11.5).

    Compares the no-follow walk of `ws` with the baseline tree: the path set
    must match, and every baseline path must keep its mode and content id. A
    path that is not in the baseline makes the workspace dirty WITHOUT reading
    its bytes. Only the `.git` component rule is ignored.
    """
    baseline = _read_base_tree(
        git_path, info.base_git, info.base_tree, env, run_dir, deadline
    )
    seen: set[str] = set()
    state = {"total": 0}
    try:
        root_fd = os.open(
            info.ws, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        )
    except OSError:
        raise WorkspaceError(_ERROR_READ_FAILED) from None

    def digest_regular(
        dirent_name: str,
        dir_fd: int,
        expected_size: int,
        limit: int,
        chunk_deadline: float,
    ) -> str:
        try:
            fd = os.open(
                dirent_name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd
            )
        except OSError:
            raise WorkspaceError(_ERROR_READ_FAILED) from None
        try:
            if expected_size > limit:
                raise WorkspaceError(_ERROR_CAPTURE_TOO_LARGE)
            hasher = hashlib.sha1(b"blob %d\x00" % expected_size)
            read_total = 0
            while read_total < expected_size:
                if time.monotonic() > chunk_deadline:
                    raise WorkspaceError(_ERROR_TIMEOUT)
                chunk = os.read(
                    fd,
                    min(
                        1 << 20,
                        expected_size - read_total,
                        limit - read_total + 1,
                    ),
                )
                if not chunk:
                    raise WorkspaceError(_ERROR_READ_FAILED)
                read_total += len(chunk)
                if read_total > limit:
                    raise WorkspaceError(_ERROR_CAPTURE_TOO_LARGE)
                hasher.update(chunk)
            if os.read(fd, 1):
                if read_total >= limit:
                    raise WorkspaceError(_ERROR_CAPTURE_TOO_LARGE)
                raise WorkspaceError(_ERROR_READ_FAILED)
            return hasher.hexdigest()
        except WorkspaceError:
            raise
        except OSError:
            raise WorkspaceError(_ERROR_READ_FAILED) from None
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)

    def walk(dir_fd: int, prefix: str) -> bool:
        try:
            listing = os.scandir(dir_fd)
        except OSError:
            raise WorkspaceError(_ERROR_READ_FAILED) from None
        with listing:
            for dirent in listing:
                if time.monotonic() > deadline:
                    raise WorkspaceError(_ERROR_TIMEOUT)
                name = dirent.name
                rel = f"{prefix}/{name}" if prefix else name
                if ".git" in rel.split("/"):
                    continue
                if validate_entry_path(rel) is None:
                    return False
                try:
                    st = dirent.stat(follow_symlinks=False)
                except OSError:
                    raise WorkspaceError(_ERROR_READ_FAILED) from None
                if stat.S_ISDIR(st.st_mode):
                    try:
                        child_fd = os.open(
                            name,
                            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                            dir_fd=dir_fd,
                        )
                    except OSError:
                        raise WorkspaceError(_ERROR_READ_FAILED) from None
                    try:
                        if not walk(child_fd, rel):
                            return False
                    finally:
                        with contextlib.suppress(OSError):
                            os.close(child_fd)
                    continue
                if rel not in baseline:
                    return False  # do not read bytes of a path we never built
                expected_mode, expected_oid = baseline[rel]
                if stat.S_ISLNK(st.st_mode):
                    actual_mode = "120000"
                    try:
                        target_bytes = os.fsencode(
                            os.readlink(name, dir_fd=dir_fd)
                        )
                    except OSError:
                        raise WorkspaceError(_ERROR_READ_FAILED) from None
                    oid = hashlib.sha1(
                        b"blob %d\x00" % len(target_bytes) + target_bytes
                    ).hexdigest()
                    state["total"] += len(target_bytes)
                elif stat.S_ISREG(st.st_mode):
                    actual_mode = "100755" if st.st_mode & 0o111 else "100644"
                    if st.st_size > max_bytes - state["total"]:
                        raise WorkspaceError(_ERROR_CAPTURE_TOO_LARGE)
                    oid = digest_regular(
                        name,
                        dir_fd,
                        int(st.st_size),
                        max_bytes - state["total"],
                        deadline,
                    )
                    state["total"] += int(st.st_size)
                else:
                    return False
                if actual_mode != expected_mode or oid != expected_oid:
                    return False
                seen.add(rel)
        return True

    try:
        if not walk(root_fd, ""):
            return False
    finally:
        with contextlib.suppress(OSError):
            os.close(root_fd)
    return seen == set(baseline)


def _refuse_stale(
    session: Path,
    info: SnapshotInfo,
    stored_excludes: tuple[str, ...],
    meta: dict[str, object],
    max_mb: object,
    deadline: float,
) -> None:
    """Refuse without discarding edits (11.5).

    A same-generation policy change is captured under the STORED globs first,
    so the owner gets a patch and the refusal can name it. A policy-table
    upgrade cannot be captured safely; it refuses with its own sentence.
    """
    if meta.get("policy_table_version") != POLICY_TABLE_VERSION:
        raise StaleWorkspaceError(_ERROR_STALE_OLD_POLICY)
    result = _capture(
        session, info, stored_excludes, max_mb, 200000, deadline, publish=True
    )
    if not result.has_changes:
        # Everything that made the walk dirty was dropped by the policy, so
        # there is no fresh patch to point at.
        raise StaleWorkspaceError(_ERROR_STALE)
    raise StaleWorkspaceError(
        "the project moved to a new commit while the mswea snapshot has changes; "
        f"copy the patch at {session / 'patch' / 'changes.patch'} and remove the "
        "ws folder to discard it"
    )


def ensure_snapshot(
    project_dir: str | Path,
    session_dir: str | Path,
    *,
    exclude: Sequence[str] = (),
    max_mb: object = 1024,
    timeout_s: float = 60.0,
) -> SnapshotInfo:
    """Create or reuse the snapshot workspace for one ask.

    Reuse needs the recorded project HEAD and policy to match. When either moved
    the workspace is compared with its baseline using a policy-independent
    check: clean is rebuilt, dirty is refused (with a fresh patch when the
    stored policy is still capturable) so the agent's work is never discarded.
    """
    session = _assert_session_dir(session_dir)
    project = Path(project_dir).expanduser()
    excludes = _normalised_globs(exclude)
    policy = policy_id(excludes)
    max_bytes = _bytes_limit(max_mb)
    deadline = time.monotonic() + _positive_timeout(timeout_s)
    ws = session / "ws"
    git_path = _resolve_git(session, ws)
    env = _git_env(session, git_path)
    run_dir = _run_dir(session)
    sha = _resolve_project_head(project, git_path, env, run_dir, deadline)

    meta = _load_meta(session)
    if meta is not None and _is_real_dir(ws) and _is_real_dir(session / "base.git"):
        if meta.get("project_head") == sha and meta.get("policy") == policy:
            return _info_from_meta(session, meta)
        old_info = _info_from_meta(session, meta)
        raw_exclude = meta.get("exclude")
        stored_excludes = _normalised_globs(
            [str(item) for item in raw_exclude]
            if isinstance(raw_exclude, list)
            else []
        )
        if not _workspace_clean_against_baseline(
            session, old_info, git_path, env, run_dir, deadline, max_bytes
        ):
            _refuse_stale(
                session, old_info, stored_excludes, meta, max_mb, deadline
            )

    _remove_build_children(session)
    try:
        return _build_snapshot(
            project,
            session,
            sha,
            policy,
            excludes,
            max_bytes,
            deadline,
            git_path,
            env,
            run_dir,
        )
    except WorkspaceError:
        _remove_build_children(session)
        raise
    except OSError:
        _remove_build_children(session)
        raise WorkspaceError(_ERROR_WRITE_FAILED) from None


# ---------------------------------------------------------------------------
# Mount guard (plan 2A, last bullet)
# ---------------------------------------------------------------------------


def guard_snapshot_mount(ws: str | Path, session_dir: str | Path) -> Path:
    """Refuse to mount anything except `<session_dir>/ws`, owned by this user."""
    session = Path(session_dir).expanduser()
    if session.is_symlink():
        raise WorkspaceError(_ERROR_BAD_MOUNT)
    try:
        session = session.resolve(strict=True)
    except OSError:
        raise WorkspaceError(_ERROR_BAD_MOUNT) from None
    candidate = Path(ws).expanduser()
    if candidate.is_symlink():
        raise WorkspaceError(_ERROR_BAD_MOUNT)
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        raise WorkspaceError(_ERROR_BAD_MOUNT) from None
    if resolved != session / "ws":
        raise WorkspaceError(_ERROR_BAD_MOUNT)
    try:
        st = os.stat(resolved)
    except OSError:
        raise WorkspaceError(_ERROR_BAD_MOUNT) from None
    if not stat.S_ISDIR(st.st_mode):
        raise WorkspaceError(_ERROR_BAD_MOUNT)
    if st.st_uid != _owner_uid():
        raise WorkspaceError(_ERROR_BAD_MOUNT)
    return resolved
