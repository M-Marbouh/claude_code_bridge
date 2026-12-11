"""Command-level write fence and process-ownership rule for `mswea`.

This is a MISTAKE GUARD, not a security boundary. Every write mswea makes is a
shell command, so the equivalent of Pi's protected-path write check is a check
on the command text before mini executes it. It recognises the common write
verbs and redirections; scripts the model runs from files (`python x.py`,
`npm test`, `make`) are not inspected, and shell features outside the grammar
below can hide a write.

Configuration (all optional) reaches this module as a resolved `policy` dict
built by `mswea_comm.build_payload`. Absent `write_fence` means no wrapping at
all.

The kill rule is part of the same policy: mswea may signal only processes that
carry this session's marker (`CCB_MSWEA_SESSION=<session_id>` in
`/proc/<pid>/environ`). Signal 0 (a liveness probe) is always allowed.

Known residuals (documented, not boundaries): a script run from a file is not
inspected; inline-code path detection is literal/substring based; a symlink or
hardlink created and used in the SAME command line is caught only because every
`ln` operand is deny-checked (a link made by an earlier command is resolved by
the normal path rules when it is written through).
"""
from __future__ import annotations

import fnmatch
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SESSION_ENV = "CCB_MSWEA_SESSION"
ALWAYS_ALLOWED_SINKS = frozenset(
    {"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/stdin", "/dev/tty"}
)
SCAN_MAX_ENTRIES = 20_000
SCAN_MAX_DEPTH = 6
SCAN_SKIP_DIRS = frozenset({"node_modules"})

_HOME = "\x00HOME\x00"
_PWD = "\x00PWD\x00"

_REDIRECTS = (
    "&>>",
    "&>",
    ">>",
    ">|",
    "<<<",
    "<<-",
    "<<",
    "<>",
    ">&",
    "<&",
    ">",
    "<",
)
_OPERATORS = ("&&", "||", ";;", "|", "&", ";", "(", ")")
_SEPARATORS = frozenset({";", ";;", "&&", "||", "|", "&", "(", ")"})
_HEREDOCS = frozenset({"<<", "<<-"})
_NO_OP_COMMANDS = frozenset({"true", "false", ":", "echo", "printf", "test", "["})
_SHELL_KEYWORDS = frozenset(
    {
        "if", "then", "else", "elif", "fi", "while", "until", "do", "done",
        "for", "in", "case", "esac", "function", "!", "{", "}", "time",
    }
)


class GuardParseError(ValueError):
    """The command cannot be parsed; the fence fails closed."""


# ---------------------------------------------------------------------------
# Lexer
# ---------------------------------------------------------------------------


@dataclass
class _Word:
    text: str = ""
    dynamic: bool = False
    glob: bool = False
    quoted: bool = False
    op: str = ""
    fd: str = ""

    def add(self, value: str) -> None:
        self.text += value

    def add_dynamic(self, value: str) -> None:
        self.text += value
        self.dynamic = True


def _consume_paren(command: str, start: int) -> int:
    """Index just past the `)` matching the opener at `start` (a `$(`)."""
    depth = 0
    i = start
    quote = ""
    while i < len(command):
        char = command[i]
        if quote:
            if char == "\\" and quote == '"':
                i += 2
                continue
            if char == quote:
                quote = ""
            i += 1
            continue
        if char in "'\"":
            quote = char
        elif char == "\\":
            i += 2
            continue
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise GuardParseError("unterminated command substitution")


def _consume_brace(command: str, start: int) -> tuple[str, int]:
    end = command.find("}", start + 2)
    if end < 0:
        raise GuardParseError("unterminated variable expansion")
    return command[start + 2:end], end + 1


def _add_dollar(word: _Word, command: str, i: int) -> int:
    if i + 1 >= len(command):
        word.add("$")
        return i + 1
    following = command[i + 1]
    if following == "(":
        end = _consume_paren(command, i + 1)
        word.add_dynamic(command[i:end])
        return end
    if following == "{":
        name, end = _consume_brace(command, i)
        if name == "HOME":
            word.add(_HOME)
        elif name == "PWD":
            word.add(_PWD)
        else:
            word.add_dynamic(command[i:end])
        return end
    if following.isalpha() or following == "_":
        end = i + 1
        while end < len(command) and (command[end].isalnum() or command[end] == "_"):
            end += 1
        name = command[i + 1:end]
        if name == "HOME":
            word.add(_HOME)
        elif name == "PWD":
            word.add(_PWD)
        else:
            word.add_dynamic(command[i:end])
        return end
    word.add_dynamic(command[i:i + 2])
    return i + 2


def _lex(command: str) -> list[_Word]:
    tokens: list[_Word] = []
    word: _Word | None = None
    i = 0
    n = len(command)

    def start() -> _Word:
        nonlocal word
        if word is None:
            word = _Word()
        return word

    def flush() -> None:
        nonlocal word
        if word is not None and word.text != "":
            tokens.append(word)
        word = None

    while i < n:
        char = command[i]
        if char == "\\":
            start()
            if i + 1 < n:
                word.add(command[i + 1])  # type: ignore[union-attr]
                i += 2
            else:
                i += 1
            continue
        if char == "'":
            start()
            end = command.find("'", i + 1)
            if end < 0:
                raise GuardParseError("unterminated single quote")
            word.add(command[i + 1:end])  # type: ignore[union-attr]
            word.quoted = True  # type: ignore[union-attr]
            i = end + 1
            continue
        if char == '"':
            start()
            word.quoted = True  # type: ignore[union-attr]
            i += 1
            closed = False
            while i < n:
                inner = command[i]
                if inner == "\\" and i + 1 < n and command[i + 1] in '"\\$`\n':
                    word.add(command[i + 1])  # type: ignore[union-attr]
                    i += 2
                    continue
                if inner == '"':
                    i += 1
                    closed = True
                    break
                if inner == "$":
                    i = _add_dollar(word, command, i)  # type: ignore[arg-type]
                    continue
                if inner == "`":
                    end = command.find("`", i + 1)
                    if end < 0:
                        raise GuardParseError("unterminated backtick")
                    word.add_dynamic(command[i:end + 1])  # type: ignore[union-attr]
                    i = end + 1
                    continue
                word.add(inner)  # type: ignore[union-attr]
                i += 1
            if not closed:
                raise GuardParseError("unterminated double quote")
            continue
        if char == "$":
            start()
            i = _add_dollar(word, command, i)  # type: ignore[arg-type]
            continue
        if char == "`":
            start()
            end = command.find("`", i + 1)
            if end < 0:
                raise GuardParseError("unterminated backtick")
            word.add_dynamic(command[i:end + 1])  # type: ignore[union-attr]
            i = end + 1
            continue
        if char == "#" and word is None:
            end = command.find("\n", i)
            i = n if end < 0 else end
            continue
        if char in " \t\r":
            flush()
            i += 1
            continue
        if char == "\n":
            flush()
            tokens.append(_Word(op=";"))
            i += 1
            continue
        if char in ("~",) and word is None and (
            i + 1 >= n or command[i + 1] in "/ \t\r\n;|&)"
        ):
            start()
            word.add(_HOME)  # type: ignore[union-attr]
            i += 1
            continue

        matched = ""
        for operator in _REDIRECTS + _OPERATORS:
            if command.startswith(operator, i):
                matched = operator
                break
        if matched:
            flush()
            token = _Word(op=matched)
            if word is not None:  # pragma: no cover - flush cleared it
                token.fd = word.text
            tokens.append(token)
            i += len(matched)
            continue

        start()
        if char in "*?[":
            word.glob = True  # type: ignore[union-attr]
        word.add(char)  # type: ignore[union-attr]
        i += 1

    flush()
    return tokens


def _heredoc_openers(line: str) -> list[tuple[str, bool]]:
    """Delimiters opened on one line (`<<'X'`, `<<-X`), quote aware."""
    openers: list[tuple[str, bool]] = []
    i = 0
    quote = ""
    while i < len(line):
        char = line[i]
        if quote:
            if char == "\\" and quote == '"':
                i += 2
                continue
            if char == quote:
                quote = ""
            i += 1
            continue
        if char in "'\"":
            quote = char
            i += 1
            continue
        if char == "\\":
            i += 2
            continue
        if line.startswith("<<<", i):
            i += 3
            continue
        if line.startswith("<<", i):
            strip_tabs = line.startswith("<<-", i)
            j = i + (3 if strip_tabs else 2)
            while j < len(line) and line[j] in " \t":
                j += 1
            if j < len(line) and line[j] in "'\"":
                closer = line.find(line[j], j + 1)
                if closer < 0:
                    break
                delimiter = line[j + 1:closer]
                j = closer + 1
            else:
                end = j
                while end < len(line) and line[end] not in " \t;&|<>()":
                    end += 1
                delimiter = line[j:end]
                j = end
            if delimiter:
                openers.append((delimiter, strip_tabs))
            i = j
            continue
        i += 1
    return openers


@dataclass
class _Heredoc:
    delimiter: str
    body: str


def _strip_heredocs(command: str) -> tuple[str, list[_Heredoc]]:
    """Remove heredoc bodies from the command stream, keeping their text.

    A heredoc body is DATA for a normal command (`cat > f <<EOF`) and must never
    be parsed as commands. An inline interpreter's body is scanned separately
    as code.
    """
    lines = command.splitlines(keepends=True)
    kept: list[str] = []
    bodies: list[_Heredoc] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        kept.append(line)
        i += 1
        for delimiter, strip_tabs in _heredoc_openers(line):
            collected: list[str] = []
            while i < len(lines):
                body_line = lines[i]
                i += 1
                candidate = body_line.rstrip("\n")
                if strip_tabs:
                    candidate = candidate.lstrip("\t")
                if candidate == delimiter:
                    break
                collected.append(body_line)
            bodies.append(_Heredoc(delimiter, "".join(collected)))
    return "".join(kept), bodies


# ---------------------------------------------------------------------------
# Policy
# ---------------------------------------------------------------------------


def build_policy(
    fence: dict[str, Any], work_dir: str | Path, session_id: str
) -> dict[str, Any]:
    """Resolve the configured fence into the payload's plain-data policy."""
    return {
        "allow": [str(item) for item in fence.get("allow") or []],
        "deny": [str(item) for item in fence.get("deny") or []],
        "deny_names": [str(item) for item in fence.get("deny_names") or []],
        "deny_segments": [str(item) for item in fence.get("deny_segments") or []],
        "protect_processes": bool(fence.get("protect_processes", True)),
        "work_dir": str(Path(work_dir).expanduser().resolve()),
        "home": str(Path.home()),
        "session_id": str(session_id or ""),
    }


def _expand_pattern(pattern: str, policy: dict[str, Any]) -> str:
    text = pattern.replace(_HOME, policy["home"]).replace(_PWD, policy["work_dir"])
    # H3: validation accepts these forms, so matching must expand them too.
    text = text.replace("$HOME", policy["home"]).replace(
        "${HOME}", policy["home"]
    )
    if text.startswith("~"):
        text = policy["home"] + text[1:]
    return text


def _has_glob(text: str) -> bool:
    return any(char in text for char in "*?[")


def _under(path: Path, root: Path) -> bool:
    try:
        return path == root or path.is_relative_to(root)
    except (OSError, ValueError):
        return False


def _resolved(path: Path) -> Path:
    try:
        return Path(os.path.realpath(path))
    except (OSError, ValueError):
        return path


def _deny_reason(path: Path, policy: dict[str, Any]) -> str:
    for name in policy["deny_names"]:
        if fnmatch.fnmatchcase(path.name, name):
            return f"target {path} is a protected file name ({name})"
    for segment in policy["deny_segments"]:
        if segment and segment in path.parts:
            return f"target {path} is inside a protected path segment ({segment})"
    for raw in policy["deny"]:
        pattern = _expand_pattern(raw, policy)
        if _has_glob(pattern):
            if fnmatch.fnmatchcase(str(path), pattern):
                return f"target {path} is denied by {raw}"
            continue
        root = _resolved(Path(pattern).expanduser())
        if _under(path, root):
            return f"target {path} is under a denied root ({raw})"
    return ""


def _deny_root_reason(path: Path, policy: dict[str, Any]) -> str:
    """Only the configured deny roots/globs (no name/segment rules)."""
    for raw in policy["deny"]:
        pattern = _expand_pattern(raw, policy)
        if _has_glob(pattern):
            if fnmatch.fnmatchcase(str(path), pattern):
                return f"target {path} is denied by {raw}"
            continue
        root = _resolved(Path(pattern))
        if _under(path, root):
            return f"target {path} is under a denied root ({raw})"
    return ""


def _allow_reason(path: Path, policy: dict[str, Any]) -> str:
    work_dir = _resolved(Path(policy["work_dir"]))
    if _under(path, work_dir):
        return ""
    for raw in policy["allow"]:
        pattern = _expand_pattern(raw, policy)
        if _has_glob(pattern):
            if fnmatch.fnmatchcase(str(path), pattern):
                return ""
            continue
        root = _resolved(Path(pattern).expanduser())
        if _under(path, root):
            return ""
    return (
        f"target {path} is outside the allowed write roots; write inside "
        f"{policy['work_dir']} or the configured allow list"
    )


def _resolve_target(
    word: _Word, state: "_State", policy: dict[str, Any], *, write: bool
) -> tuple[Path | None, str]:
    """(resolved path, refusal reason). A refusal is always fail-closed."""
    text = word.text
    if not text:
        return None, "empty write target"
    if text.startswith("/dev/fd/"):
        try:
            int(text[len("/dev/fd/"):])
            return None, ""
        except ValueError:
            pass
    if text in ALWAYS_ALLOWED_SINKS:
        return None, ""
    if word.dynamic:
        return None, (
            "cannot verify the write target; use a literal path (no variables, "
            "command substitution or backticks)"
        )
    if word.glob:
        return None, (
            "cannot verify a write target containing a glob; use a literal path"
        )
    expanded = text.replace(_HOME, policy["home"]).replace(_PWD, state.cwd or "")
    if state.cwd is None and not os.path.isabs(expanded):
        return None, "cannot verify the write target after an untracked directory change"
    candidate = Path(expanded)
    if not candidate.is_absolute():
        candidate = Path(state.cwd or policy["work_dir"]) / candidate
    path = _resolved(candidate)
    reason = _deny_reason(path, policy)
    if reason:
        return path, reason
    if write:
        reason = _allow_reason(path, policy)
        if reason:
            return path, reason
    return path, ""


def _scan_tree(path: Path, policy: dict[str, Any]) -> str:
    """Bounded, fail-closed look for protected names under a recursive operand."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return ""
    except OSError:
        return f"cannot inspect {path}; copy or delete explicitly"
    if not stat.S_ISDIR(info.st_mode):
        return ""
    count = 0
    stack: list[tuple[Path, int]] = [(path, 0)]
    while stack:
        current, depth = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            return f"cannot inspect {current}; copy or delete explicitly"
        for entry in entries:
            count += 1
            if count > SCAN_MAX_ENTRIES:
                return (
                    f"{path} is too large to verify; delete or copy "
                    "sub-directories explicitly"
                )
            for name in policy["deny_names"]:
                if fnmatch.fnmatchcase(entry.name, name):
                    return f"{entry.path} is a protected file name ({name})"
            if entry.name in policy["deny_segments"]:
                return f"{entry.path} is a protected path segment"
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                return f"cannot inspect {entry.path}; copy or delete explicitly"
            if not is_dir or entry.name in SCAN_SKIP_DIRS:
                continue
            if depth >= SCAN_MAX_DEPTH:
                if _has_subdirectory(Path(entry.path)):
                    return (
                        f"{path} is too deep to verify; delete or copy "
                        "sub-directories explicitly"
                    )
                continue
            stack.append((Path(entry.path), depth + 1))
    return ""


def _has_subdirectory(path: Path) -> bool:
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False) and entry.name not in SCAN_SKIP_DIRS:
                        return True
                except OSError:
                    return True
    except OSError:
        return True
    return False


def _recursive_operand_reason(
    path: Path, policy: dict[str, Any], *, check_ancestor: bool
) -> str:
    if check_ancestor:
        for raw in policy["deny"]:
            pattern = _expand_pattern(raw, policy)
            if _has_glob(pattern):
                continue
            deny_root = _resolved(Path(pattern).expanduser())
            if _under(deny_root, path):
                return f"{path} contains a denied root ({raw})"
    return _scan_tree(path, policy)


# ---------------------------------------------------------------------------
# Simple-command grammar
# ---------------------------------------------------------------------------


@dataclass
class _State:
    cwd: str | None
    policy: dict[str, Any]


@dataclass
class _Parsed:
    words: list[_Word] = field(default_factory=list)
    redirects: list[tuple[str, _Word]] = field(default_factory=list)
    heredocs: list[_Heredoc] = field(default_factory=list)


def _parsed_commands(tokens: list[_Word], heredocs: list[_Heredoc]) -> list[_Parsed]:
    commands: list[_Parsed] = []
    current = _Parsed()
    heredoc_index = 0

    def finish() -> None:
        nonlocal current
        if current.words or current.redirects or current.heredocs:
            commands.append(current)
        current = _Parsed()

    i = 0
    while i < len(tokens):
        token = tokens[i]
        if token.op in _SEPARATORS:
            finish()
            i += 1
            continue
        if token.op in _HEREDOCS:
            i += 1
            if i < len(tokens) and not tokens[i].op:
                i += 1  # the delimiter word
            if heredoc_index < len(heredocs):
                current.heredocs.append(heredocs[heredoc_index])
                heredoc_index += 1
            continue
        if token.op in _REDIRECTS:
            i += 1
            if i < len(tokens) and not tokens[i].op:
                current.redirects.append((token.op, tokens[i]))
                i += 1
            else:
                finish()
            continue
        if token.op:
            finish()
            i += 1
            continue
        if token.text.isdigit() and not token.quoted and not token.dynamic:
            # An fd prefix: `2>` was lexed as a word "2" followed by ">".
            if i + 1 < len(tokens) and tokens[i + 1].op in (
                ">", ">>", ">|", "&>", "<", "<>", ">&", "<&"
            ):
                i += 1
                continue
        current.words.append(token)
        i += 1
    finish()
    return commands


def _string_option(args: list[str], *names: str) -> tuple[list[str], list[str]]:
    """Split args into (options+their values, operands) for a simple verb."""
    options: list[str] = []
    operands: list[str] = []
    i = 0
    after_end = False
    while i < len(args):
        arg = args[i]
        if after_end:
            operands.append(arg)
            i += 1
            continue
        if arg == "--":
            after_end = True
            i += 1
            continue
        if arg in names:
            options.append(arg)
            if i + 1 < len(args):
                options.append(args[i + 1])
                i += 2
                continue
            i += 1
            continue
        if arg.startswith("-") and arg != "-":
            options.append(arg)
            i += 1
            continue
        operands.append(arg)
        i += 1
    return options, operands


def _flags(args: list[str]) -> str:
    letters: list[str] = []
    for arg in args:
        if arg.startswith("--"):
            letters.append(arg)
        elif arg.startswith("-") and arg != "-":
            letters.extend(arg[1:])
    return "".join(letters)


def _has_inplace_flag(args: list[str]) -> bool:
    """`-i` in any short-flag cluster, or `--in-place[=SUF]`.

    `sed -ni`, `sed -Ei`, `sed -i.bak`, perl/ruby `-pi.bak` are all in-place.
    A bare `-n` or `-E` is not.
    """
    for arg in args:
        if arg == "--in-place" or arg.startswith("--in-place="):
            return True
        if arg.startswith("-") and not arg.startswith("--") and "i" in arg[1:]:
            return True
    return False


def _is_option_cluster(args: list[str], letter: str) -> bool:
    for arg in args:
        if arg.startswith("--"):
            if arg == f"--{letter}":
                return True
            continue
        if arg.startswith("-") and letter in arg[1:]:
            return True
    return False


def _write_targets(
    name: str, args: list[str], state: _State
) -> tuple[list[tuple[_Word, str]], list[tuple[Path, str]]]:
    """(targets, recursive-trees) for one command.

    `targets` are literal write operands as words (unresolved); `trees` are
    `(path, kind)` entries whose tree must be scanned (`kind` is "scan" or
    "ancestor+scan").
    """
    targets: list[tuple[_Word, str]] = []
    trees: list[tuple[Path, str]] = []
    policy = state.policy

    def word(value: str) -> _Word:
        return _Word(text=value)

    def resolve_target(value: _Word) -> Path | None:
        path, _reason = _resolve_target(value, state, policy, write=False)
        return path

    if name in {"rm", "rmdir", "unlink", "shred", "truncate", "touch", "mkdir", "mkfifo"}:
        value_options = {
            "shred": ("-n", "--iterations", "-s", "--size"),
            "truncate": ("-s", "--size", "-r", "--reference"),
            "touch": ("-d", "--date", "-r", "--reference", "-t", "--time"),
            "mkdir": ("-m", "--mode"),
            "mkfifo": ("-m", "--mode"),
        }.get(name, ())
        options, operands = _string_option(args, *value_options)
        recursive = (
            _is_option_cluster(options, "r")
            or _is_option_cluster(options, "R")
            or "--recursive" in options
            or (name == "rmdir" and (_is_option_cluster(options, "p") or "--parents" in options))
        )
        for operand in operands:
            if name == "truncate" and operand.startswith("+") and operand[1:].isdigit():
                continue  # a size delta, not a path
            target = word(operand)
            targets.append((target, name))
            if recursive:
                path = resolve_target(target)
                if path is not None:
                    trees.append((path, "ancestor+scan"))
        return targets, trees

    if name in {"chmod", "chown", "chgrp", "chattr", "setfacl", "chcon"}:
        options, operands = _string_option(
            args, "-m", "--mode", "-u", "--user", "-g", "--group", "-o", "--owner"
        )
        recursive = _is_option_cluster(options, "R") or "--recursive" in options
        uses_reference = any(arg.startswith("--reference") for arg in args)
        if name in {"chmod", "chattr"} and operands and not uses_reference:
            operands = operands[1:]  # the mode expression
        elif name in {"chown", "chgrp", "chcon"} and operands and not uses_reference:
            operands = operands[1:]  # owner:group expression
        for operand in operands:
            target = word(operand)
            targets.append((target, name))
            if recursive:
                path = resolve_target(target)
                if path is not None:
                    trees.append((path, "ancestor+scan"))
        return targets, trees

    if name in {"cp", "mv", "install", "ln", "rsync"}:
        value_options = (
            "-t",
            "--target-directory",
            "-m",
            "-o",
            "-g",
            "-S",
            "-e",
            "--rsh",
            "--exclude",
            "--include",
            "--filter",
            "--files-from",
            "--exclude-from",
            "--include-from",
            "--chmod",
            "--chown",
            "--link-dest",
            "--compare-dest",
            "--copy-dest",
            "--partial-dir",
            "--temp-dir",
            "-T",
        )
        options, operands = _string_option(args, *value_options)
        target_dir = ""
        for index, option in enumerate(options):
            if option in {"-t", "--target-directory"} and index + 1 < len(options):
                target_dir = options[index + 1]
            if option.startswith("--target-directory="):
                target_dir = option.split("=", 1)[1]
        recursive = (
            _is_option_cluster(options, "r")
            or _is_option_cluster(options, "R")
            or _is_option_cluster(options, "a")
            or "--recursive" in options
            or "--archive" in options
            or name == "rsync"
        )
        destination = target_dir or (operands[-1] if operands else "")
        sources = operands[:-1] if operands and not target_dir else operands
        if destination:
            targets.append((word(destination), name))
        if name == "ln":
            # A link to a denied directory launders every later write through it.
            for operand in operands:
                if operand != destination:
                    targets.append((word(operand), "ln-source"))
        if name == "mv":
            for operand in operands:
                targets.append((word(operand), "mv-source"))
                path = resolve_target(word(operand))
                if path is not None:
                    try:
                        if path.is_dir():
                            trees.append((path, "ancestor+scan"))
                    except OSError:
                        pass
        elif recursive:
            # H4(a): only the SOURCE tree is scanned. The destination is a
            # normal write target; scanning it made `cp -r staging worktree`
            # look like copying a `.git` tree into the destination.
            for operand in sources:
                path = resolve_target(word(operand))
                if path is not None:
                    trees.append((path, "ancestor+scan"))
        return targets, trees

    if name == "tee":
        _options, operands = _string_option(args)
        targets.extend((word(operand), "tee") for operand in operands)
        return targets, trees

    if name == "sed":
        in_place = _has_inplace_flag(args)
        _options, operands = _string_option(args, "-e", "--expression", "-f", "--file")
        if in_place:
            has_explicit_script = any(
                arg in {"-e", "--expression", "-f", "--file"} for arg in args
            )
            files = operands if has_explicit_script else operands[1:]
            targets.extend((word(operand), "sed") for operand in files)
        return targets, trees

    if name in {"perl", "ruby"}:
        in_place = _has_inplace_flag(args)
        _options, operands = _string_option(args, "-e")
        if in_place:
            has_script = "-e" in args
            files = operands if has_script else operands[1:]
            targets.extend((word(operand), name) for operand in files)
        return targets, trees

    if name == "dd":
        for arg in args:
            if arg.startswith("of="):
                targets.append((word(arg[3:]), "dd"))
        return targets, trees

    if name == "curl":
        _options, operands = _string_option(
            args, "-o", "--output", "-D", "--dump-header", "-c", "--cookie-jar"
        )
        for index, arg in enumerate(args):
            if arg in {"-o", "--output", "-D", "--dump-header", "-c", "--cookie-jar"}:
                if index + 1 < len(args):
                    targets.append((word(args[index + 1]), "curl"))
            elif arg.startswith("--output=") or arg.startswith("--dump-header="):
                targets.append((word(arg.split("=", 1)[1]), "curl"))
            elif arg.startswith("-o") and len(arg) > 2 and not arg.startswith("--"):
                targets.append((word(arg[2:]), "curl"))
        return targets, trees

    if name == "wget":
        for index, arg in enumerate(args):
            if arg in {"-O", "--output-document", "-P", "--directory-prefix"}:
                if index + 1 < len(args):
                    targets.append((word(args[index + 1]), "wget"))
            elif arg.startswith("--output-document=") or arg.startswith("--directory-prefix="):
                targets.append((word(arg.split("=", 1)[1]), "wget"))
            elif arg.startswith("-O") and len(arg) > 2:
                targets.append((word(arg[2:]), "wget"))
            elif arg.startswith("-P") and len(arg) > 2:
                targets.append((word(arg[2:]), "wget"))
        return targets, trees

    if name == "sort":
        for index, arg in enumerate(args):
            if arg in {"-o", "--output"} and index + 1 < len(args):
                targets.append((word(args[index + 1]), "sort"))
            elif arg.startswith("--output="):
                targets.append((word(arg.split("=", 1)[1]), "sort"))
            elif arg.startswith("-o") and len(arg) > 2:
                targets.append((word(arg[2:]), "sort"))
        return targets, trees

    if name == "tar":
        bundle = "".join(
            arg[1:] for arg in args if arg.startswith("-") and not arg.startswith("--")
        )
        old_style = bool(args) and bool(re.fullmatch(r"[A-Za-z]+", args[0]))
        if old_style:
            bundle += args[0]
        long_create = "--create" in args
        if not long_create and "c" not in bundle:
            return targets, trees
        for index, arg in enumerate(args):
            if arg in {"-f", "--file"} and index + 1 < len(args):
                targets.append((word(args[index + 1]), "tar"))
            elif arg.startswith("--file="):
                targets.append((word(arg.split("=", 1)[1]), "tar"))
            elif "f" in bundle and (
                (arg.startswith("-") and not arg.startswith("--") and arg.endswith("f"))
                or (index == 0 and old_style and arg.endswith("f"))
            ):
                if index + 1 < len(args):
                    targets.append((word(args[index + 1]), "tar"))
        return targets, trees

    if name == "ar":
        operation = _ar_operation(args)
        if any(letter in operation for letter in "rqd"):
            # The archive is the first non-operation operand.
            operands = _ar_operands(args)
            if operands:
                targets.append((word(operands[0]), "ar"))
        return targets, trees

    if name == "find":
        return _find_targets(args, state)

    return targets, trees


def _find_targets(
    args: list[str], state: _State
) -> tuple[list[tuple[_Word, str]], list[tuple[Path, str]]]:
    targets: list[tuple[_Word, str]] = []
    trees: list[tuple[Path, str]] = []
    roots = [arg for arg in args if not arg.startswith("-") and not arg.startswith("(")]
    delete = "-delete" in args
    exec_index = next((i for i, arg in enumerate(args) if arg in {"-exec", "-execdir", "-ok"}), -1)
    if delete or exec_index >= 0:
        for root in roots[:1]:
            targets.append((_Word(text=root), "find"))
            path, _reason = _resolve_target(_Word(text=root), state, state.policy, write=False)
            if path is not None:
                trees.append((path, "ancestor+scan"))
    if exec_index >= 0:
        tail: list[str] = []
        for arg in args[exec_index + 1:]:
            if arg in {";", "+"}:
                break
            tail.append(arg)
        if tail and tail[0] in {"rm", "rmdir", "shred", "unlink"}:
            pass  # the tree scan above already covers it
        elif tail:
            nested = _Parsed(words=[_Word(text=arg) for arg in tail])
            reason = _check_parsed(nested, state)
            if reason:
                raise GuardParseError(reason)
    return targets, trees


# ---------------------------------------------------------------------------
# Inline interpreter code
# ---------------------------------------------------------------------------

_INTERPRETERS = frozenset(
    {"python", "python3", "node", "nodejs", "perl", "ruby", "php", "pypy", "pypy3"}
)
_KILL_CODE_RE = re.compile(
    r"\b(?:os\.kill|killpg|process\.kill|Process\.kill|signal\.kill|send_signal)\b"
    r"|\.kill\s*\("
)
_STRING_LITERAL_RE = re.compile(
    r"""(?P<quote>'''|\"\"\"|'|")(?P<value>(?:\\.|(?!\1).)*?)\1""",
    re.DOTALL,
)


_AWK_NAMES = frozenset({"awk", "gawk", "mawk", "nawk"})
_PATH_IN_TEXT_RE = re.compile(
    r"(?:~|\$HOME|\$\{HOME\})/[^\s'\"`;|&<>()]*"
    r"|(?<![\w:/.])/[A-Za-z0-9._~-][^\s'\"`;|&<>(),]*"
)


def _awk_program(operands: list[str]) -> str:
    """awk's program text (not a `-f` script file)."""
    index = 0
    while index < len(operands):
        arg = operands[index]
        if arg in {"-f", "--file"}:
            return ""  # a program file: scripts from files are not inspected
        if arg in {"-F", "-v", "-i", "--field-separator", "--assign", "--include"}:
            index += 2
            continue
        if arg.startswith("-F") and len(arg) > 2:
            index += 1
            continue
        if arg.startswith("-v") and len(arg) > 2:
            index += 1
            continue
        if arg.startswith("-f") and len(arg) > 2:
            return ""  # a program file: scripts from files are not inspected
        if arg.startswith("-"):
            index += 1
            continue
        return arg
    return ""


def _interpreter_code(name: str, operands: list[str], heredocs: list[_Heredoc]) -> str:
    base = name.rsplit("/", 1)[-1]
    if base in _AWK_NAMES:
        return _awk_program(operands)
    if not (base in _INTERPRETERS or base.startswith("python")):
        return ""
    code_flags = {"-c", "-e", "-r"}
    for index, arg in enumerate(operands):
        if arg in code_flags and index + 1 < len(operands):
            return operands[index + 1]
    if operands and operands[-1] == "-" and heredocs:
        return "".join(body.body for body in heredocs)
    if heredocs and any(arg == "-" for arg in operands):
        return "".join(body.body for body in heredocs)
    return ""


def _literal_value_path(value: str, state: _State) -> Path:
    expanded = value.replace("$HOME", state.policy["home"]).replace(
        "${HOME}", state.policy["home"]
    )
    if expanded.startswith("~"):
        expanded = state.policy["home"] + expanded[1:]
    candidate = Path(expanded)
    if not candidate.is_absolute():
        candidate = Path(state.cwd or state.policy["work_dir"]) / candidate
    return _resolved(candidate)


def _check_shell_strings(value: str, state: _State) -> str:
    """Path-like substrings inside a code string literal, deny-checked only."""
    for match in _PATH_IN_TEXT_RE.finditer(value):
        substring = match.group(0).rstrip(".,:")
        if not substring:
            continue
        reason = _deny_reason(_literal_value_path(substring, state), state.policy)
        if reason:
            return reason
    return ""


def _check_interpreter_code(code: str, state: _State) -> str:
    policy = state.policy
    if policy["protect_processes"] and _KILL_CODE_RE.search(code):
        return (
            "refusing to signal processes from script code; use a literal "
            "`kill <pid>` command so the session marker can be checked"
        )
    for match in _STRING_LITERAL_RE.finditer(code):
        value = match.group("value")
        if not value:
            continue
        # (b) shell strings inside literals: deny rules only, at any depth.
        shell_reason = _check_shell_strings(value, state)
        if shell_reason:
            return f"script code targets a protected path via a shell string: {shell_reason}"
        # (a) the literal itself, including RELATIVE paths, is deny-checked.
        if "${" in value or "$(" in value or "`" in value:
            continue
        if "://" in value:
            continue
        path = _literal_value_path(value, state)
        reason = _deny_reason(path, policy)
        if reason:
            return f"script code targets a protected path: {reason}"
        if value.startswith("/") or value.startswith("~"):
            reason = _allow_reason(path, policy)
            if reason:
                return f"script code writes outside the allowed roots: {reason}"
    return ""


# ---------------------------------------------------------------------------
# Kill rule
# ---------------------------------------------------------------------------


def _read_environ(pid: int) -> bytes | None:
    try:
        return Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return None


def _has_marker(pid: int, policy: dict[str, Any], reader) -> bool:
    data = reader(pid)
    if not isinstance(data, bytes):
        return False
    marker = f"{SESSION_ENV}={policy.get('session_id', '')}".encode()
    if not policy.get("session_id"):
        return False
    return b"\x00" + marker + b"\x00" in b"\x00" + data + b"\x00"


def _check_kill(name: str, args: list[str], state: _State, reader) -> str:
    policy = state.policy
    if name in {"pkill", "killall", "skill"}:
        return (
            f"`{name}` selects processes by name and can hit processes mswea did "
            "not start; use `kill <literal pid>`"
        )
    if name == "fuser" and (
        _is_option_cluster(args, "k") or any(arg == "--kill" for arg in args)
    ):
        return (
            "`fuser -k` selects processes by file and can hit processes mswea did "
            "not start; use `kill <literal pid>`"
        )
    if name != "kill":
        return ""

    signal = ""
    pids: list[str] = []
    end_of_options = False
    i = 0
    while i < len(args):
        arg = args[i]
        if end_of_options:
            pids.append(arg)
            i += 1
            continue
        if arg == "--":
            end_of_options = True
            i += 1
            continue
        if arg in {"-s", "-n", "--signal"}:
            if i + 1 >= len(args):
                return "kill needs a signal number after -s/-n"
            signal = args[i + 1]
            i += 2
            continue
        if arg in {"-l", "-L", "--list"}:
            return ""
        if arg.startswith("-") and len(arg) > 1:
            value = arg[1:]
            if value.startswith("-"):
                pids.append(arg)
            elif value.upper() in {"SIGKILL", "KILL", "TERM", "SIGTERM", "INT", "SIGINT",
                                    "HUP", "SIGHUP", "QUIT", "SIGQUIT", "STOP", "SIGSTOP",
                                    "CONT", "SIGCONT", "USR1", "SIGUSR1", "USR2", "SIGUSR2"}:
                signal = value
            else:
                signal = value
            i += 1
            continue
        pids.append(arg)
        i += 1

    if signal.strip().upper() in {"0", "SIG0", "SIGNULL", "NULL"}:
        return ""  # a liveness probe: no signal is delivered
    if not pids:
        return "kill needs a pid; `kill` with no pid operand would list or fail"
    for pid in pids:
        if pid.startswith("-") or pid.startswith("+") or pid.startswith("%"):
            return (
                "cannot verify a group/job/signal target; print the pid first, "
                "then run `kill <literal pid>`"
            )
        if not pid.isdigit() or int(pid) <= 0:
            return (
                "cannot verify a dynamic pid; print the pid in one step, then run "
                "`kill <literal pid>` in the next"
            )
        if not _has_marker(int(pid), policy, reader):
            return (
                f"pid {pid} was not started by this mswea session; only its own "
                "processes may be signalled"
            )
    return ""


# ---------------------------------------------------------------------------
# Command analysis
# ---------------------------------------------------------------------------


def _ar_operation(args: list[str]) -> str:
    """ar's operation letters (old-style `rcs` or `-rcs`)."""
    for arg in args:
        if arg.startswith("--"):
            continue
        if arg.startswith("-") and len(arg) > 1:
            return arg[1:]
        if re.fullmatch(r"[A-Za-z]+", arg):
            return arg
        return ""
    return ""


def _ar_operands(args: list[str]) -> list[str]:
    """ar's non-option operands, skipping an old-style operation word."""
    operands = [arg for arg in args if not arg.startswith("-")]
    if operands and re.fullmatch(r"[A-Za-z]+", operands[0]) and operands[0] not in {
        "-", "--",
    }:
        return operands[1:]
    return operands


def _unwrap(
    words: list[str], *, protect_processes: bool = True
) -> tuple[str, list[str], str]:
    """Strip wrappers. Returns (command, args, refusal)."""
    current = list(words)
    while current:
        name = os.path.basename(current[0])
        args = current[1:]
        if name == "eval":
            if not args:
                return name, [], ""
            return "", [], ("__recurse__:" + " ".join(args))
        if name in {"bash", "sh", "dash", "zsh", "ksh"}:
            if "-c" in args:
                index = args.index("-c")
                if index + 1 >= len(args):
                    return "", [], "shell -c without a command string"
                return "", [], ("__recurse__:" + args[index + 1])
            return name, args, ""
        if name == "env":
            rest = args
            i = 0
            while i < len(rest):
                arg = rest[i]
                if arg in {"-i", "--ignore-environment"}:
                    if protect_processes:
                        return "", [], (
                            "`env -i` drops the session marker; it is refused because "
                            "the kill rule could no longer verify ownership"
                        )
                    i += 1
                    continue
                if arg in {"-u", "--unset"}:
                    if i + 1 < len(rest) and rest[i + 1] == SESSION_ENV:
                        if protect_processes:
                            return "", [], (
                                f"`env -u {SESSION_ENV}` drops the session marker; it is "
                                "refused because the kill rule could no longer verify ownership"
                            )
                    i += 2
                    continue
                if arg.startswith("--unset=") and arg.split("=", 1)[1] == SESSION_ENV:
                    if protect_processes:
                        return "", [], (
                            f"`env -u {SESSION_ENV}` drops the session marker; it is refused"
                        )
                    i += 1
                    continue
                if arg.startswith("-"):
                    i += 1
                    continue
                if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", arg):
                    i += 1
                    continue
                break
            if i >= len(rest):
                return name, [], ""
            current = rest[i:]
            continue
        if name in {"nohup", "time", "command", "exec", "setsid"}:
            rest = args
            while rest and rest[0].startswith("-"):
                rest = rest[1:]
            if not rest:
                return name, [], ""
            current = rest
            continue
        if name == "nice":
            rest = args
            while rest:
                if rest[0] in {"-n", "--adjustment"}:
                    rest = rest[2:]
                    continue
                if rest[0].startswith("--adjustment=") or re.match(r"^-\d+$", rest[0]):
                    rest = rest[1:]
                    continue
                break
            if not rest:
                return name, [], ""
            current = rest
            continue
        if name == "timeout":
            rest = args
            while rest and rest[0].startswith("-"):
                if rest[0] in {"-s", "--signal", "-k", "--kill-after"}:
                    rest = rest[2:]
                    continue
                rest = rest[1:]
            rest = rest[1:] if rest else rest  # the duration
            if not rest:
                return name, [], ""
            current = rest
            continue
        if name == "sudo":
            rest = args
            while rest and rest[0].startswith("-"):
                if rest[0] in {"-u", "--user", "-g", "--group"}:
                    rest = rest[2:]
                    continue
                rest = rest[1:]
            if not rest:
                return name, [], ""
            current = rest
            continue
        if name == "xargs":
            rest = args
            while rest and rest[0].startswith("-"):
                if rest[0] in {"-n", "-L", "-P", "-I", "-s", "-d", "-E", "-a"}:
                    rest = rest[2:]
                    continue
                rest = rest[1:]
            if not rest:
                return name, [], ""
            target = os.path.basename(rest[0])
            if target in {
                "rm", "rmdir", "unlink", "shred", "truncate", "touch", "mkdir",
                "mkfifo", "chmod", "chown", "chgrp", "chattr", "setfacl", "cp",
                "mv", "install", "ln", "rsync", "tee", "kill", "pkill",
                "killall", "skill", "patch",
            }:
                return "", [], (
                    f"`xargs {target}` has no literal target to verify; run the "
                    "command with explicit paths"
                )
            return target, rest[1:], ""
        return name, args, ""
    return "", [], ""


def _substitutions(text: str) -> list[str]:
    """Command substitutions (`$(...)` and backticks) inside one word."""
    found: list[str] = []
    i = 0
    while i < len(text):
        if text.startswith("$(", i):
            try:
                end = _consume_paren(text, i + 1)
            except GuardParseError:
                return found
            found.append(text[i + 2:end - 1])
            i = end
            continue
        if text[i] == "`":
            end = text.find("`", i + 1)
            if end < 0:
                return found
            found.append(text[i + 1:end])
            i = end + 1
            continue
        i += 1
    return found


def _check_redirects(parsed: _Parsed, state: _State) -> str:
    """Every write redirection target, including a bare `> file` command."""
    for op, target in parsed.redirects:
        if op in {"<", "<<"}:
            continue
        if op in {">&", "<&"} and target.text.isdigit():
            continue  # fd duplication
        if op == "&>" and target.text.isdigit():
            continue
        if target.dynamic:
            return (
                "cannot verify the write target; use a literal path (no variables, "
                "command substitution or backticks)"
            )
        _path, reason = _resolve_target(target, state, state.policy, write=True)
        if reason:
            return reason
    return ""


def _check_parsed(parsed: _Parsed, state: _State) -> str:
    policy = state.policy
    words = parsed.words
    reason = _check_redirects(parsed, state)
    if reason:
        return reason
    # A command substitution is a command: `echo $(rm -rf /)` must be checked.
    for word in words:
        if not word.dynamic:
            continue
        for inner in _substitutions(word.text):
            reason = _check_command(inner, _State(state.cwd, policy))
            if reason:
                return reason
    leading: list[str] = []
    index = 0
    while index < len(words):
        word = words[index]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", word.text):
            leading.append(word.text)
            index += 1
            continue
        break
    words = words[index:]
    while words and not words[0].dynamic and os.path.basename(words[0].text) in _SHELL_KEYWORDS:
        words = words[1:]
    if not words:
        return ""  # assignments only, or a bare shell keyword
    if words[0].dynamic:
        return "cannot verify a dynamically chosen command; use a literal command"

    command_text = words[0].text
    name = os.path.basename(command_text)
    args = [word.text for word in words[1:]]
    if any(word.dynamic for word in words[1:]):
        # A dynamic ARGUMENT is checked as a write operand when relevant; here
        # only the command identity matters.
        pass

    unwrapped, rest, refusal = _unwrap(
        [name, *args], protect_processes=policy["protect_processes"]
    )
    if refusal.startswith("__recurse__:"):
        # A sub-shell starts at the current cwd; its `cd` must not leak out.
        nested_command = refusal.split(":", 1)[1]
        return _check_command(nested_command, _State(state.cwd, state.policy))
    if refusal:
        return refusal
    name, args = unwrapped, rest

    if name == "popd":
        # The restored directory is unknown here; later relative writes refuse.
        state.cwd = None
        return ""

    if name in {"cd", "pushd"}:
        operands = [arg for arg in args if not arg.startswith("-")]
        if not operands:
            state.cwd = policy["home"] if name == "cd" else None
            return ""
        value = operands[0]
        word = next((w for w in words[1:] if w.text == value), _Word(text=value))
        if word.dynamic or word.glob:
            state.cwd = None
            return ""
        expanded = value.replace(_HOME, policy["home"]).replace(_PWD, state.cwd or "")
        target = Path(expanded)
        if not target.is_absolute():
            if state.cwd is None:
                state.cwd = None
                return ""
            target = Path(state.cwd) / target
        state.cwd = str(_resolved(target))
        return ""

    if name in {"git"}:
        dir_values: list[str] = []
        index = 0
        while index < len(args):
            arg = args[index]
            if arg == "-C" and index + 1 < len(args):
                dir_values.append(args[index + 1])
                index += 2
                continue
            if arg.startswith("-C") and len(arg) > 2 and not arg.startswith("--"):
                dir_values.append(arg[2:])
                index += 1
                continue
            if arg in {"--git-dir", "--work-tree"} and index + 1 < len(args):
                dir_values.append(args[index + 1])
                index += 2
                continue
            if arg.startswith("--git-dir=") or arg.startswith("--work-tree="):
                dir_values.append(arg.split("=", 1)[1])
            index += 1
        for value in dir_values:
            word = next((w for w in words if w.text == value), _Word(text=value))
            if word.dynamic or word.glob:
                return (
                    "cannot verify the git directory; use a literal path so the "
                    "deny list can be checked"
                )
            path, _reason = _resolve_target(word, state, policy, write=False)
            if path is not None:
                reason = _deny_root_reason(path, policy)
                if reason:
                    return reason
        if args and args[0] == "clean":
            flags = _flags(args[1:])
            if "x" in flags or "X" in flags:
                return (
                    "`git clean -x/-X` deletes ignored files (including protected "
                    "ones); it is refused"
                )
        return ""

    if name == "patch":
        return (
            "`patch` writes files named inside the patch; apply or edit the "
            "target explicitly instead"
        )

    if name in {"tar", "unzip", "cpio", "7z", "7za", "ar"}:
        bundle = "".join(
            arg[1:] for arg in args if arg.startswith("-") and not arg.startswith("--")
        )
        if name == "tar" and args and re.fullmatch(r"[A-Za-z]+", args[0]):
            bundle += args[0]  # old-style `tar xf file`
        ar_flags = _ar_operation(args) if name == "ar" else ""
        extracting = (
            name == "tar"
            and (
                "x" in bundle
                or "--extract" in args
                or "--get" in args
                or any(arg in {"-xf", "-xzf", "-xjf"} for arg in args)
            )
        ) or name in {"unzip", "cpio", "7z", "7za"} or (
            name == "ar" and "x" in ar_flags
        )
        if extracting:
            return (
                f"`{name}` extraction writes paths chosen by the payload; extract or "
                "edit the target explicitly instead"
            )

    if policy["protect_processes"]:
        kill_reason = _check_kill(name, args, state, _read_environ)
        if kill_reason:
            return kill_reason
    elif name in {"pkill", "killall", "skill"}:
        pass  # protection disabled: no kill rule at all

    code = _interpreter_code(name, args, parsed.heredocs)
    if code:
        reason = _check_interpreter_code(code, state)
        if reason:
            return reason
        # Inline code is not inspected for redirections, but an in-place
        # editor still has literal file operands to check.

    targets, trees = _write_targets(name, args, state)
    for word, verb in targets:
        if word.dynamic:
            return (
                f"cannot verify the {verb} write target; use a literal path (no "
                "variables, command substitution or backticks)"
            )
        _path, reason = _resolve_target(
            word, state, policy, write=verb != "ln-source"
        )
        if reason:
            return reason
    for path, kind in trees:
        reason = _recursive_operand_reason(
            path, policy, check_ancestor=kind == "ancestor+scan"
        )
        if reason:
            return reason
    return ""


def _check_command(command: str, state: _State) -> str:
    try:
        stripped, heredocs = _strip_heredocs(command)
        tokens = _lex(stripped)
        commands = _parsed_commands(tokens, heredocs)
    except GuardParseError as exc:
        return f"the command could not be parsed ({exc}); nothing was run"
    except Exception as exc:  # fail closed on any unexpected checker error
        return (
            f"the command could not be checked "
            f"({type(exc).__name__}: {exc}); nothing was run"
        )
    for parsed in commands:
        sub = _State(state.cwd, state.policy)
        try:
            reason = _check_parsed(parsed, sub)
        except Exception as exc:  # fail closed: an unparseable check is a refusal
            return (
                f"the command could not be checked "
                f"({type(exc).__name__}: {exc}); nothing was run"
            )
        if reason:
            return reason
        # `cd` inside `a; b` must carry to `b`.
        state.cwd = sub.cwd
    return ""


def check_command(
    command: str,
    policy: dict[str, Any],
    *,
    cwd: str | Path | None = None,
    submit_command: str = "",
    proc_reader=None,
) -> str:
    """The refusal reason for `command`, or "" when it may run.

    `proc_reader(pid)` returns `/proc/<pid>/environ` bytes (for tests); the
    default reads the real file.
    """
    text = str(command or "")
    if submit_command and text.strip() == submit_command.strip():
        return ""  # the submit flow is never refused
    base = str(Path(cwd or policy.get("work_dir") or os.getcwd()).expanduser().resolve())
    if proc_reader is not None:
        global _read_environ  # noqa: PLW0603 - test seam, restored by caller
        previous = _read_environ
        _read_environ = proc_reader
        try:
            return _check_command(text, _State(base, policy))
        finally:
            _read_environ = previous
    return _check_command(text, _State(base, policy))


def wrap_environment(
    environment: Any,
    policy: dict[str, Any],
    *,
    submit_command: str = "",
    on_refusal=None,
) -> Any:
    """Return `environment` with `execute` guarded; refusals never run anything.

    The refusal is an ordinary mini observation with returncode 126, so the
    model can adapt. Submission detection is untouched: a refused command can
    never look like the submit command.
    """
    original = environment.execute
    work_dir = str(policy.get("work_dir") or "")

    def execute(action, cwd: str = "", *, timeout: int | None = None) -> dict[str, Any]:
        command = ""
        if isinstance(action, dict):
            command = str(action.get("command") or "")
        try:
            reason = check_command(
                command, policy, cwd=cwd or work_dir, submit_command=submit_command
            )
        except Exception as exc:  # fail closed: never run after an internal error
            reason = (
                "fence check failed internally "
                f"({type(exc).__name__}); nothing was run"
            )
        if reason:
            if on_refusal is not None:
                on_refusal(reason)
            return {
                "output": f"refused by the CCB write fence: {reason}",
                "returncode": 126,
                "exception_info": (
                    "refused by the CCB write fence: refusals are policy; do not "
                    "work around them with scripts; say so in your reply"
                ),
            }
        return original(action, cwd=cwd, timeout=timeout)

    environment.execute = execute
    return environment


def fence_rule_text(policy: dict[str, Any]) -> str:
    """The first-turn rule paragraph; only appended when a fence is configured."""
    roots = ", ".join(str(item) for item in policy.get("allow") or []) or "(none)"
    return (
        "Write fence (mistake guard): commands may write only inside this "
        f"session's work directory and these roots: {roots}. Writes into protected "
        "paths, archive extraction, `patch`, `git clean -x/-X`, and signalling a "
        "process this session did not start are refused. A refusal is policy: do "
        "not work around it with scripts; say so in your reply."
    )
