# This repo puts lib/ on sys.path at runtime (test/conftest.py).
# pyright: reportMissingImports=false
"""P2: the command-level write fence and kill rule (mistake guard)."""
from __future__ import annotations

import json
from pathlib import Path

import mswea_guard
import pytest

SESSION_ID = "sess-fence-1"
SUBMIT = "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"
FIXTURES = Path(__file__).parent / "fixtures" / "mswea"

# Built in code so no test source contains a literal protected file name.
SYSTEM_TMP = "/" + "tmp"
ENV_NAME = "." + "env"
ENV_GLOB = "." + "env.*"


def _policy(tmp_path: Path, **overrides) -> dict:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    policy = {
        "allow": [str(tmp_path / "wt-*")],
        "deny": [],
        "deny_names": [ENV_NAME, ENV_GLOB],
        "deny_segments": [".git"],
        "protect_processes": True,
        "work_dir": str(work),
        "home": str(tmp_path / "home"),
        "session_id": SESSION_ID,
    }
    policy.update(overrides)
    return policy


def _check(policy: dict, command: str, *, cwd: Path | None = None, reader=None) -> str:
    return mswea_guard.check_command(
        command,
        policy,
        cwd=str(cwd or policy["work_dir"]),
        submit_command=SUBMIT,
        proc_reader=reader,
    )


def _marked(*pids: int):
    wanted = set(pids)

    def reader(pid: int) -> bytes | None:
        return b"\x00CCB_MSWEA_SESSION=" + SESSION_ID.encode() + b"\x00" if pid in wanted else None

    return reader


# ---------------------------------------------------------------------------
# Write operands and zones
# ---------------------------------------------------------------------------


def test_a_write_inside_the_work_dir_is_allowed(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    assert _check(policy, "echo hello > note.txt") == ""


def test_a_write_inside_an_allow_glob_is_allowed(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    (tmp_path / "wt-feature").mkdir()
    assert _check(policy, f"echo hello > {tmp_path}/wt-feature/note.txt") == ""


def test_a_write_outside_the_allow_roots_is_refused(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    reason = _check(policy, f"echo hello > {tmp_path}/outside/note.txt")
    assert "outside the allowed write roots" in reason


def test_a_tilde_and_home_variable_write_resolve_to_home(tmp_path: Path) -> None:
    policy = _policy(tmp_path, allow=[str(tmp_path / "home" / "projects" / "*")])
    (tmp_path / "home" / "projects" / "a").mkdir(parents=True)
    assert _check(policy, "echo x > ~/projects/a/note.txt") == ""
    assert _check(policy, "echo x > $HOME/projects/a/other.txt") == ""
    assert "outside the allowed write roots" in _check(
        policy, "echo x > ~/elsewhere/note.txt"
    )


def test_a_cd_chain_sets_the_base_for_relative_writes(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    allowed = tmp_path / "wt-feature"
    allowed.mkdir()
    assert _check(policy, f"cd {allowed} && echo x > note.txt") == ""
    assert "outside the allowed write roots" in _check(
        policy, f"cd {tmp_path} && echo x > note.txt"
    )


def test_a_variable_write_target_is_refused(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    assert "cannot verify" in _check(policy, "echo x > $TARGET")
    assert "cannot verify" in _check(policy, "echo x > $(mktemp)")


def test_a_glob_write_target_is_refused(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    assert "glob" in _check(policy, "echo x > *.txt")


def test_always_allowed_sinks_are_not_targets(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    assert _check(policy, "echo x >/dev/null") == ""
    assert _check(policy, "echo x >/dev/stdout") == ""
    assert _check(policy, "echo x 2>/dev/null | cat") == ""
    assert _check(policy, "echo x >/dev/fd/3") == ""


def test_a_deny_root_beats_an_allow_root(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    vault = tmp_path / "work" / "vault"
    vault.mkdir()
    policy = _policy(tmp_path, deny=[str(vault)])
    assert "denied root" in _check(policy, "echo x > vault/secret.txt")


def test_deny_names_match_at_any_depth(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    (tmp_path / "work" / "sub").mkdir()
    assert "protected file name" in _check(policy, f"echo x > sub/{ENV_NAME}")
    assert "protected file name" in _check(policy, f"touch {ENV_NAME}.local")


def test_deny_segments_match_the_git_directory(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    (tmp_path / "work" / ".git").mkdir()
    assert "protected path segment" in _check(policy, "echo x > .git/config")


def test_a_symlink_cannot_launder_a_denied_target(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    policy = _policy(tmp_path, deny=[str(vault)])
    link = tmp_path / "work" / "link"
    link.symlink_to(vault, target_is_directory=True)
    assert "denied root" in _check(policy, "echo x > link/secret.txt")


# ---------------------------------------------------------------------------
# Write verbs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "cp src.txt /outside/dir/dest.txt",
        "mv src.txt /outside/dir/dest.txt",
        "install -m 644 src.txt /outside/dir/dest.txt",
        "ln -s src.txt /outside/dir/dest.txt",
        "tee /outside/dir/dest.txt",
        "truncate -s 0 /outside/dir/dest.txt",
        "touch /outside/dir/dest.txt",
        "mkdir -p /outside/dir",
        "mkfifo /outside/dir/pipe",
        "chmod 600 /outside/dir/dest.txt",
        "chown user /outside/dir/dest.txt",
        "sed -i 's/a/b/' /outside/dir/dest.txt",
        "perl -i -pe 's/a/b/' /outside/dir/dest.txt",
        "dd if=/dev/zero of=/outside/dir/dest.bin",
        "curl -o /outside/dir/dest.txt https://example.com",
        "wget -O /outside/dir/dest.txt https://example.com",
        "sort -o /outside/dir/dest.txt src.txt",
        "tar -cf /outside/dir/dest.tar src",
    ],
)
def test_each_recognised_write_verb_is_refused_outside(tmp_path: Path, command: str) -> None:
    policy = _policy(tmp_path)
    assert "outside the allowed write roots" in _check(policy, command)


@pytest.mark.parametrize(
    "command", ["rm -rf .", "chmod -R 755 .", "chown -R user ."]
)
def test_recursive_operands_are_scanned_for_protected_entries(
    tmp_path: Path, command: str
) -> None:
    policy = _policy(tmp_path)
    (tmp_path / "work" / ".git").mkdir()
    assert "protected path segment" in _check(policy, command)


def test_a_recursive_rmdir_scans_its_tree(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    (tmp_path / "work" / "dir" / ".git").mkdir(parents=True)
    assert "protected path segment" in _check(policy, "rmdir -p dir")


def test_a_recursive_copy_scans_the_source_tree(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    source = tmp_path / "work" / "src"
    (source / ".git").mkdir(parents=True)
    assert "protected path segment" in _check(policy, "cp -r src dest")


def test_a_scan_that_exceeds_its_entry_bound_refuses(tmp_path: Path, monkeypatch) -> None:
    policy = _policy(tmp_path)
    tree = tmp_path / "work" / "many"
    tree.mkdir()
    for index in range(5):
        (tree / f"f{index}.txt").write_text("x", encoding="utf-8")
    monkeypatch.setattr(mswea_guard, "SCAN_MAX_ENTRIES", 2)
    assert "too large to verify" in _check(policy, "rm -rf many")


def test_archive_extraction_and_patch_are_refused(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    for command in (
        "tar xf archive.tar",
        "tar --extract --file=archive.tar",
        "unzip archive.zip",
        "cpio -i < archive.cpio",
        "7z x archive.7z",
        "ar x archive.a",
        "patch -p1 < change.patch",
    ):
        assert "explicitly instead" in _check(policy, command), command


def test_find_delete_outside_the_allow_roots_is_refused(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    assert "outside the allowed write roots" in _check(
        policy, f"find {tmp_path}/outside -delete"
    )
    assert _check(policy, "find . -delete") == ""


def test_git_clean_with_ignored_files_is_refused(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    assert "git clean" in _check(policy, "git clean -fdx")


def test_git_commit_and_apply_are_allowed(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    assert _check(policy, "git commit -m 'done'") == ""
    assert _check(policy, "git apply change.patch") == ""


# ---------------------------------------------------------------------------
# Heredocs and inline interpreters
# ---------------------------------------------------------------------------


def test_a_non_interpreter_heredoc_body_is_data_not_commands(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    command = "cat > note.txt <<'EOF'\nrm -rf /\n$HOME/.ssh\nEOF"
    assert _check(policy, command) == ""


def test_an_interpreter_heredoc_body_is_scanned_as_code(tmp_path: Path) -> None:
    policy = _policy(tmp_path, deny=[str(tmp_path / "vault")])
    (tmp_path / "vault").mkdir()
    command = f"python3 - <<'PY'\nopen('{tmp_path}/vault/secret.txt', 'w').write('x')\nPY"
    assert "protected path" in _check(policy, command)


def test_an_interpreter_heredoc_outside_the_allow_roots_is_refused(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    command = f"python3 - <<'PY'\nopen('{tmp_path}/outside/x.txt', 'w')\nPY"
    assert "outside the allowed roots" in _check(policy, command)


def test_relative_code_literals_are_allowed(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    command = "python3 - <<'PY'\nopen('src/app.ts').read()\nPY"
    assert _check(policy, command) == ""


def test_code_that_kills_a_process_is_refused(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    for command in (
        "python3 -c 'import os; os.kill(1, 9)'",
        "node -e 'process.kill(1, \"SIGKILL\")'",
        "python3 -c \"__import__('os').kill(1, 9)\"",
    ):
        assert "signal processes from script code" in _check(policy, command), command


def test_a_command_substitution_is_checked_as_a_command(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    assert "outside the allowed write roots" in _check(policy, "echo $(rm -rf /)")
    assert _check(policy, "kill -0 $(cat /tmp/x.pid)") == ""


def test_a_wrapped_shell_command_is_recursed_into(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    assert "outside the allowed write roots" in _check(
        policy, f"bash -c 'echo x > {tmp_path}/outside/f'"
    )
    assert "outside the allowed write roots" in _check(
        policy, f"env nohup timeout 5 nice -n 1 sudo sh -c 'echo x > {tmp_path}/outside/f'"
    )


def test_env_cannot_shed_the_session_marker(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    assert "env -i" in _check(policy, "env -i true")
    assert "drops the session marker" in _check(
        policy, f"env -u {mswea_guard.SESSION_ENV} true"
    )


def test_an_unparseable_command_is_refused(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    assert "could not be parsed" in _check(policy, "echo 'unterminated")


# ---------------------------------------------------------------------------
# Kill rule
# ---------------------------------------------------------------------------


def test_signal_zero_is_always_allowed(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    for command in (
        "kill -0 999999",
        "kill -s 0 999999",
        "kill -0 $(cat /tmp/x.pid)",
        "if kill -0 $(cat /tmp/x.pid) 2>/dev/null; then echo RUNNING; fi",
    ):
        assert _check(policy, command) == "", command


def test_a_marked_pid_may_be_signalled(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    assert _check(policy, "kill 111 222", reader=_marked(111, 222)) == ""
    assert _check(policy, "kill -9 111", reader=_marked(111)) == ""


def test_an_unmarked_pid_is_refused(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    assert "was not started by this mswea session" in _check(
        policy, "kill -9 111", reader=_marked(222)
    )


def test_group_and_job_targets_are_refused(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    for command in ("kill -9 -- -123", "kill -9 -123", "kill %1", "kill -9"):
        assert _check(policy, command, reader=_marked(123)) != "", command


def test_a_dynamic_pid_is_refused_for_a_real_signal(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    assert "dynamic pid" in _check(policy, "kill -9 $(cat /tmp/x.pid)")
    assert "dynamic pid" in _check(policy, "kill -9 $PID")


def test_name_based_kills_are_refused(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    for command in ("pkill -f vitest", "killall node", "fuser -k /tmp/x"):
        assert "did not start" in _check(policy, command), command


def test_xargs_kill_is_refused(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    assert "explicit paths" in _check(policy, "pgrep -f vitest | xargs kill -9")


# ---------------------------------------------------------------------------
# Real fixture: zero false refusals
# ---------------------------------------------------------------------------


def _fixture_commands() -> list[str]:
    return json.loads((FIXTURES / "real_commands.json").read_text(encoding="utf-8"))


def _fixture_policy() -> dict:
    return {
        "allow": ["/work/wt-*", SYSTEM_TMP],
        "deny": [],
        "deny_names": [ENV_NAME, ENV_GLOB],
        "deny_segments": [".git"],
        "protect_processes": True,
        "work_dir": "/work/wt-app",
        "home": "/home/tester",
        "session_id": SESSION_ID,
    }


def test_every_real_fixture_command_is_allowed() -> None:
    policy = _fixture_policy()
    reader = _marked(1993448, 1993450, 1993484)
    refusals = [
        (index, _check(policy, command, reader=reader))
        for index, command in enumerate(_fixture_commands())
    ]
    refused = [(index, reason) for index, reason in refusals if reason]
    assert refused == [], refused


def test_a_constructed_negative_control_proves_the_fixture_check_can_fail() -> None:
    # Same command, same policy, but the process marker is gone: the fixture's
    # literal `kill` must be refused. This is the constructed control.
    policy = _fixture_policy()
    commands = _fixture_commands()
    kill_command = next(command for command in commands if command.startswith("kill 1993448"))
    assert _check(policy, kill_command, reader=_marked()) != ""


def test_a_constructed_negative_control_proves_the_write_check_can_fail() -> None:
    policy = _fixture_policy()
    policy["allow"] = [SYSTEM_TMP]
    write_command = next(
        command for command in _fixture_commands() if "cat > database/" in command
    )
    assert "outside the allowed write roots" in _check(policy, write_command)


# ---------------------------------------------------------------------------
# Runner-level hook (no mini needed: a fake environment)
# ---------------------------------------------------------------------------


class _FakeEnvironment:
    def __init__(self) -> None:
        self.executed: list[tuple[dict, str]] = []

    def execute(self, action: dict, cwd: str = "", *, timeout=None) -> dict:
        self.executed.append((action, cwd))
        return {"output": "ran", "returncode": 0, "exception_info": ""}


def test_a_fenced_execute_does_not_run_the_command(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    environment = _FakeEnvironment()
    refused: list[str] = []
    mswea_guard.wrap_environment(
        environment, policy, submit_command=SUBMIT, on_refusal=refused.append
    )
    outside = tmp_path / "outside" / "x.txt"
    result = environment.execute({"command": f"echo x > {outside}"}, cwd=str(policy["work_dir"]))
    assert environment.executed == []
    assert result["returncode"] == 126
    assert "refused by the CCB write fence" in result["output"]
    assert refused and "outside the allowed write roots" in refused[0]
    assert not outside.exists()

    ran = environment.execute({"command": "echo ok > note.txt"}, cwd=str(policy["work_dir"]))
    assert ran["returncode"] == 0
    assert len(environment.executed) == 1


def test_the_submit_command_is_never_refused(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    assert _check(policy, SUBMIT) == ""
    # Even a deliberately broken policy (no allow roots would be a config
    # error) cannot refuse the exact submit command.
    assert mswea_guard.check_command(SUBMIT, policy, submit_command=SUBMIT) == ""


# ---------------------------------------------------------------------------
# Fix round 1 (F1-F8)
# ---------------------------------------------------------------------------


def _deny_policy(tmp_path: Path) -> dict:
    vault = tmp_path / "vault"
    vault.mkdir(exist_ok=True)
    claude = tmp_path / "home" / ".claude"
    return _policy(tmp_path, deny=[str(vault), str(claude)])


def test_f1_a_bare_redirection_is_checked(tmp_path: Path) -> None:
    policy = _deny_policy(tmp_path)
    vault = tmp_path / "vault"
    for command in (
        f"> {vault}/x",
        f">> {vault}/x",
        f"2> {vault}/x",
        f"&> {vault}/x",
    ):
        assert "denied root" in _check(policy, command), command


def test_f1_control_a_bare_redirection_inside_the_work_dir_is_allowed(
    tmp_path: Path, monkeypatch
) -> None:
    policy = _deny_policy(tmp_path)
    assert _check(policy, "> note.txt") == ""
    # Negative control: without the redirect check the bypass returns.
    monkeypatch.setattr(mswea_guard, "_check_redirects", lambda *_args: "")
    assert _check(policy, f"> {tmp_path}/vault/x") == ""


def test_f2_eval_is_recursed_as_a_command(tmp_path: Path) -> None:
    policy = _deny_policy(tmp_path)
    vault = tmp_path / "vault"
    assert "denied root" in _check(policy, f"eval 'echo x > {vault}/x'")
    # eval joins its operands with spaces, exactly like the shell.
    assert "denied root" in _check(policy, f"eval echo x '>' {vault}/x")


def test_f2_control_a_benign_eval_is_allowed(tmp_path: Path, monkeypatch) -> None:
    policy = _deny_policy(tmp_path)
    assert _check(policy, "eval 'echo hi'") == ""
    vault = tmp_path / "vault"
    real = mswea_guard._unwrap

    def without_eval(words, **kwargs):
        if words and words[0].rsplit("/", 1)[-1] == "eval":
            return "eval", words[1:], ""
        return real(words, **kwargs)

    # Negative control: without eval recursion the bypass returns.
    monkeypatch.setattr(mswea_guard, "_unwrap", without_eval)
    assert _check(policy, f"eval 'echo x > {vault}/x'") == ""


def test_f3_in_place_flag_clusters_are_detected(tmp_path: Path) -> None:
    policy = _deny_policy(tmp_path)
    vault = tmp_path / "vault"
    for command in (
        f"sed -ni 's/a/b/' {vault}/f",
        f"sed -Ei 's/a/b/' {vault}/f",
        f"sed -i.bak 's/a/b/' {vault}/f",
        f"sed --in-place=.bak 's/a/b/' {vault}/f",
        f"perl -pi -e 's/a/b/' {vault}/f",
        f"perl -i.bak -pe 's/a/b/' {vault}/f",
        f"ruby -i -e 'x' {vault}/f",
    ):
        assert "denied root" in _check(policy, command), command


def test_f3_control_sed_without_in_place_is_allowed(tmp_path: Path, monkeypatch) -> None:
    policy = _deny_policy(tmp_path)
    vault = tmp_path / "vault"
    assert _check(policy, f"sed -n '1p' {vault}/f") == ""
    assert _check(policy, f"sed -E 's/a/b/' {vault}/f") == ""
    # Negative control: without the cluster helper, `-ni` is no longer a write.
    monkeypatch.setattr(mswea_guard, "_has_inplace_flag", lambda *_args: False)
    assert _check(policy, f"sed -ni 's/a/b/' {vault}/f") == ""


def test_f4a_relative_code_literals_are_deny_checked(
    tmp_path: Path, monkeypatch
) -> None:
    policy = _deny_policy(tmp_path)
    for command in (
        "python3 -c \"open('.git/config','w')\"",
        "python3 -c \"open('.env','w')\"",
        "node -e \"require('fs').writeFileSync('.env','x')\"",
    ):
        assert "protected" in _check(policy, command), command
    # Negative control: without resolving the literal, the check cannot fire.
    neutral = tmp_path / "neutral"
    monkeypatch.setattr(
        mswea_guard, "_literal_value_path", lambda *_args, **_kwargs: neutral
    )
    assert _check(policy, "python3 -c \"open('.git/config','w')\"") == ""


def test_f4b_paths_inside_code_strings_are_deny_checked(
    tmp_path: Path, monkeypatch
) -> None:
    policy = _deny_policy(tmp_path)
    vault = tmp_path / "vault"
    commands = (
        "python3 -c \"import os; os.system('echo x > ~/.claude/x')\"",
        f"python3 -c \"import subprocess; subprocess.run('x > {vault}/y', shell=True)\"",
        f"awk '{{print > \"{vault}/y\"}}' input.txt",
    )
    for command in commands:
        assert "denied root" in _check(policy, command), command
    # Negative control: without the substring scan these strings are ignored.
    monkeypatch.setattr(mswea_guard, "_check_shell_strings", lambda *_args: "")
    assert _check(policy, commands[0]) == ""


def test_f4_control_ordinary_code_strings_stay_allowed(tmp_path: Path) -> None:
    policy = _deny_policy(tmp_path)
    assert _check(policy, "python3 -c \"import os; os.system('ls /usr/bin')\"") == ""
    assert _check(policy, "python3 -c \"open('src/app.ts').read()\"") == ""


def test_f5_pushd_tracks_cwd_and_popd_forgets_it(tmp_path: Path) -> None:
    policy = _deny_policy(tmp_path)
    vault = tmp_path / "vault"
    work = tmp_path / "work"
    assert "denied root" in _check(policy, f"pushd {vault} && echo x > y")
    assert _check(policy, f"pushd {work} && echo x > y") == ""
    assert "untracked directory change" in _check(
        policy, f"cd {work} && popd && echo x > y"
    )
    assert "untracked directory change" in _check(policy, "pushd \"$DIR\" && echo x > y")


def test_f5_control_plain_cd_still_tracks(tmp_path: Path) -> None:
    policy = _deny_policy(tmp_path)
    assert _check(policy, f"cd {tmp_path / 'work'} && echo x > y") == ""


def test_f6_ln_operands_are_deny_checked(tmp_path: Path, monkeypatch) -> None:
    policy = _deny_policy(tmp_path)
    vault = tmp_path / "vault"
    work = tmp_path / "work"
    assert "denied root" in _check(policy, f"ln -s {vault} {work}/link")
    (vault / "f").write_text("x", encoding="utf-8")
    assert "denied root" in _check(policy, f"ln {vault}/f {work}/hard")
    # The existing destination check is unchanged.
    assert "denied root" in _check(policy, f"ln -s /tmp/x {vault}/link")

    real = mswea_guard._write_targets

    def without_ln_source(name, args, state):
        targets, trees = real(name, args, state)
        return [(word, verb) for word, verb in targets if verb != "ln-source"], trees

    # Negative control: drop only the new source-link check.
    monkeypatch.setattr(mswea_guard, "_write_targets", without_ln_source)
    assert _check(policy, f"ln -s {vault} {work}/link") == ""


def test_f6_control_a_link_outside_deny_is_allowed(tmp_path: Path) -> None:
    policy = _deny_policy(tmp_path)
    assert _check(policy, f"ln -s /tmp/x {tmp_path / 'work'}/link") == ""


def test_f7_git_directory_options_are_deny_checked(tmp_path: Path) -> None:
    policy = _deny_policy(tmp_path)
    vault = tmp_path / "vault"
    for command in (
        f"git -C {vault} add -A",
        f"git --git-dir={vault}/.git status",
        f"git --work-tree={vault} status",
        "git -C \"$DIR\" status",
    ):
        assert _check(policy, command) != "", command


def test_f7_control_git_reads_outside_allow_are_allowed(tmp_path: Path) -> None:
    policy = _deny_policy(tmp_path)
    assert _check(policy, "git -C /tmp/example-repo status") == ""
    assert _check(policy, "git status") == ""
    # The repo's own .git is a segment rule, not a deny ROOT: reads still work.
    assert _check(policy, "git --git-dir=.git status") == ""


class _GuardedEnvironment:
    def __init__(self) -> None:
        self.executed: list[str] = []

    def execute(self, action: dict, cwd: str = "", *, timeout=None) -> dict:
        self.executed.append(str(action.get("command")))
        return {"output": "ran", "returncode": 0, "exception_info": ""}


def test_f8_a_checker_exception_is_a_refusal(tmp_path: Path, monkeypatch) -> None:
    policy = _deny_policy(tmp_path)

    def boom(*_args, **_kwargs):
        raise RuntimeError("injected checker failure")

    monkeypatch.setattr(mswea_guard, "_check_parsed", boom)
    reason = _check(policy, "echo hi")
    assert "could not be checked" in reason
    assert "RuntimeError" in reason


def test_f8_the_wrapper_fails_closed_on_an_internal_error(
    tmp_path: Path, monkeypatch
) -> None:
    policy = _deny_policy(tmp_path)
    environment = _GuardedEnvironment()
    refused: list[str] = []

    def boom(*_args, **_kwargs):
        raise RuntimeError("injected checker failure")

    monkeypatch.setattr(mswea_guard, "check_command", boom)
    mswea_guard.wrap_environment(
        environment, policy, submit_command=SUBMIT, on_refusal=refused.append
    )
    result = environment.execute({"command": "echo hi"}, cwd=str(policy["work_dir"]))
    assert environment.executed == []
    assert result["returncode"] == 126
    assert "fence check failed internally" in result["output"]
    assert "nothing was run" in result["output"]
    assert refused and "fence check failed internally" in refused[0]


def test_f8_control_a_benign_command_still_runs(tmp_path: Path) -> None:
    policy = _deny_policy(tmp_path)
    environment = _GuardedEnvironment()
    mswea_guard.wrap_environment(environment, policy, submit_command=SUBMIT)
    result = environment.execute({"command": "echo hi"}, cwd=str(policy["work_dir"]))
    assert result["returncode"] == 0
    assert environment.executed == ["echo hi"]


# ---------------------------------------------------------------------------
# Fix round 3 (H3, H4)
# ---------------------------------------------------------------------------


def test_h3_home_forms_match_like_tilde_in_allow_and_deny(tmp_path: Path) -> None:
    home = tmp_path / "home"
    policy = _policy(
        tmp_path,
        allow=["$HOME/wt-*", "${HOME}/alt-*"],
        deny=["$HOME/vault", "${HOME}/private"],
    )
    assert _check(policy, "echo x > ~/wt-1/f") == ""
    assert _check(policy, "echo x > $HOME/wt-1/f") == ""
    assert _check(policy, "echo x > ${HOME}/wt-1/f") == ""
    assert _check(policy, "echo x > ${HOME}/alt-1/f") == ""
    assert "denied root" in _check(policy, "echo x > $HOME/vault/f")
    assert "denied root" in _check(policy, "echo x > ${HOME}/vault/f")
    assert "denied root" in _check(policy, "echo x > ${HOME}/private/f")
    # Negative control: without expansion these patterns resolve nowhere.
    assert mswea_guard._expand_pattern("$HOME/x", policy) == str(home / "x")
    assert mswea_guard._expand_pattern("${HOME}/x", policy) == str(home / "x")


def test_h4a_cp_and_rsync_scan_only_the_source_tree(tmp_path: Path) -> None:
    policy = _deny_policy(tmp_path)
    work = tmp_path / "work"
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "file.txt").write_text("x", encoding="utf-8")
    worktree = work / "wt"
    (worktree / ".git").mkdir(parents=True)

    # The destination is a git worktree: it is a write target, not a source.
    assert _check(policy, f"cp -r {staging} {worktree}") == ""
    assert _check(policy, f"rsync -a {staging}/ {worktree}/") == ""

    # A source tree with .git is still refused.
    dirty = tmp_path / "dirty"
    (dirty / ".git").mkdir(parents=True)
    assert "protected path segment" in _check(policy, f"cp -r {dirty} {work}/dest")


def test_h4b_ar_reads_are_allowed_and_extraction_still_refused(
    tmp_path: Path,
) -> None:
    policy = _policy(tmp_path)
    assert _check(policy, "ar t lib.a") == ""
    assert _check(policy, "ar p lib.a member") == ""
    assert _check(policy, "ar tv lib.a") == ""
    assert "extraction" in _check(policy, "ar x lib.a")
    assert _check(policy, "ar rcs lib.a obj.o") == ""
    assert "outside the allowed write roots" in _check(
        policy, f"ar rcs {tmp_path}/outside/lib.a obj.o"
    )
    # Control: only writes are checked; reading the same archive is fine.
    assert "extraction" not in _check(policy, f"ar t {tmp_path}/outside/lib.a")


def test_h4c_env_i_is_allowed_only_when_process_protection_is_off(
    tmp_path: Path,
) -> None:
    protected = _deny_policy(tmp_path)
    assert "env -i" in _check(protected, "env -i echo hi")

    unprotected = _deny_policy(tmp_path)
    unprotected["protect_processes"] = False
    assert _check(unprotected, "env -i echo hi") == ""
    # The write fence still applies after the wrapper is stripped.
    assert "denied root" in _check(
        unprotected, f"env -i rm -rf {tmp_path}/vault"
    )
