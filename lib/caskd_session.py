from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

from ccb_mcpv_bridge import (
    Decision,
    DecisionKind,
    decide as decide_mcpv,
    record_decision_status,
    render_shell_prefix,
)
from ccb_config import apply_backend_env
from project_id import compute_ccb_project_id
from session_utils import find_project_session_file as _find_project_session_file, safe_write_session
from terminal import get_backend_for_session, get_shell_type

apply_backend_env()


def find_project_session_file(work_dir: Path) -> Optional[Path]:
    return _find_project_session_file(work_dir, ".codex-session")


def _read_json(path: Path) -> dict:
    try:
        raw = path.read_text(encoding="utf-8-sig")
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _now_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


@dataclass
class CodexProjectSession:
    session_file: Path
    data: dict

    @property
    def terminal(self) -> str:
        return (self.data.get("terminal") or "tmux").strip() or "tmux"

    @property
    def pane_id(self) -> str:
        v = self.data.get("pane_id")
        if not v and self.terminal == "tmux":
            v = self.data.get("tmux_session")
        return str(v or "").strip()

    @property
    def pane_title_marker(self) -> str:
        return str(self.data.get("pane_title_marker") or "").strip()

    @property
    def codex_session_path(self) -> str:
        return str(self.data.get("codex_session_path") or "").strip()

    @property
    def codex_session_id(self) -> str:
        return str(self.data.get("codex_session_id") or "").strip()

    @property
    def work_dir(self) -> str:
        return str(self.data.get("work_dir") or self.session_file.parent)

    @property
    def policy_project_root(self) -> Path:
        for key in ("project_root", "work_dir"):
            raw = self.data.get(key)
            if isinstance(raw, str) and raw.strip():
                return Path(raw).expanduser()
        parent = self.session_file.parent
        if parent.name in (".ccb", ".ccb_config"):
            return parent.parent
        return parent

    @property
    def runtime_dir(self) -> Path:
        return Path(self.data.get("runtime_dir") or self.session_file.parent)

    @property
    def start_cmd(self) -> str:
        # Prefer explicit codex_start_cmd when present.
        return str(self.data.get("codex_start_cmd") or self.data.get("start_cmd") or "").strip()

    def backend(self):
        return get_backend_for_session(self.data)

    def _attach_pane_log(self, backend: object, pane_id: str) -> None:
        ensure = getattr(backend, "ensure_pane_log", None)
        if callable(ensure):
            try:
                ensure(str(pane_id))
            except Exception:
                pass

    def ensure_pane(self) -> Tuple[bool, str]:
        backend = self.backend()
        if not backend:
            return False, "Terminal backend not available"

        pane_id = self.pane_id
        previous_pane = str(pane_id or "").strip()
        launch_id = str(self.data.get("session_id") or "").strip()
        marker = self.pane_title_marker
        resolver = getattr(backend, "find_pane_by_title_marker", None)
        # ONE listing per attempt answers everything below. Two panes claiming one marker means the
        # recorded pane is not provably this project's any more (a stale pane from a finished launch
        # keeps the marker), so refuse before any rebind or respawn: nothing is typed into a guess.
        status_of = getattr(backend, "resolve_title_marker", None)
        marker_status = ""
        marker_owner: Optional[str] = None
        if marker and callable(status_of):
            try:
                marker_status, owned = status_of(marker)
                marker_status = str(marker_status or "").strip()
                marker_owner = str(owned or "").strip() or None
            except Exception:
                marker_status, marker_owner = "unreadable", None
            if marker_status == "ambiguous":
                return False, f"Pane marker {marker} is claimed by more than one pane"

        def _resolve_marker_owner() -> Optional[str]:
            """The owner from the listing taken above; the old lookup only when there is no listing."""
            if callable(status_of):
                return marker_owner if marker_status == "owner" else None
            try:
                return resolver(marker, self.work_dir)
            except Exception:
                return None

        if pane_id and backend.is_alive(pane_id):
            # WezTerm multi-window: verify the alive pane belongs to this project.
            # Without this check a stale pane_id that was recycled by another project
            # passes is_alive() and routes the ask to the wrong workspace.
            cwd_check = getattr(backend, "pane_belongs_to_cwd", None)
            if not cwd_check or cwd_check(pane_id, self.work_dir):
                if marker and (callable(status_of) or callable(resolver)):
                    try:
                        resolved = _resolve_marker_owner()
                        if resolved and str(resolved) != str(pane_id) and backend.is_alive(str(resolved)):
                            _invalidate_role_claims(launch_id, previous_pane)
                            self.data["pane_id"] = str(resolved)
                            self.data["updated_at"] = _now_str()
                            self._write_back()
                            self._attach_pane_log(backend, str(resolved))
                            return True, str(resolved)
                    except Exception:
                        pass
                self._attach_pane_log(backend, pane_id)
                return True, pane_id
            # else: pane alive but belongs to wrong project — fall through to marker resolution

        resolved: Optional[str] = (
            _resolve_marker_owner() if marker and (callable(status_of) or callable(resolver)) else None
        )
        if resolved and backend.is_alive(str(resolved)):
            _invalidate_role_claims(launch_id, previous_pane)
            self.data["pane_id"] = str(resolved)
            self.data["updated_at"] = _now_str()
            self._write_back()
            self._attach_pane_log(backend, str(resolved))
            return True, str(resolved)

        # tmux self-heal: if pane exists but is dead (remain-on-exit), respawn in-place.
        if self.terminal == "tmux":
            policy_error = str(self.data.get("mcpv_policy_error") or "").strip()
            if policy_error:
                return False, f"launch_policy_error:{policy_error}"
            start_cmd = self.start_cmd
            respawn = getattr(backend, "respawn_pane", None)
            if start_cmd and callable(respawn):
                last_err: str | None = None
                is_pane_dead = getattr(backend, "is_pane_dead", None)
                candidates = [resolved]
                if pane_id and str(pane_id) != str(resolved or ""):
                    candidates.append(pane_id)
                for target in candidates:
                    if not target or not str(target).startswith("%") or not callable(is_pane_dead):
                        continue
                    try:
                        if not is_pane_dead(str(target)):
                            continue
                    except Exception:
                        continue
                    if str(target) != str(resolved or ""):
                        cwd_check = getattr(backend, "pane_belongs_to_cwd", None)
                        foreign_marker = getattr(backend, "pane_has_different_ccb_marker", None)
                        try:
                            if not callable(cwd_check) or not cwd_check(str(target), self.work_dir):
                                continue
                            if not callable(foreign_marker) or foreign_marker(str(target), marker):
                                continue
                        except Exception:
                            continue
                    try:
                        saver = getattr(backend, "save_crash_log", None)
                        if callable(saver):
                            try:
                                runtime = self.runtime_dir
                                runtime.mkdir(parents=True, exist_ok=True)
                                crash_log = runtime / f"pane-crash-{int(time.time())}.log"
                                saver(str(target), str(crash_log), lines=1000)
                            except Exception:
                                pass
                        _invalidate_role_claims(launch_id, str(target))
                        credential_prefix = _role_credential_prefix(
                            launch_id, str(target), str(self.session_file)
                        )
                        respawn(
                            str(target),
                            cmd=credential_prefix + start_cmd,
                            cwd=self.work_dir,
                            remain_on_exit=True,
                            kill_live=False,
                        )
                        if backend.is_alive(str(target)):
                            self.data["pane_id"] = str(target)
                            self.data["updated_at"] = _now_str()
                            self._write_back()
                            self._attach_pane_log(backend, str(target))
                            return True, str(target)
                        last_err = "respawn did not revive pane"
                    except Exception as exc:
                        last_err = f"{exc}"
                if last_err:
                    return False, f"Pane not alive and respawn failed: {last_err}"

        return False, f"Pane not alive: {pane_id}"

    def update_codex_log_binding(self, *, log_path: Optional[str], session_id: Optional[str]) -> None:
        old_path = str(self.data.get("codex_session_path") or "").strip()
        old_id = str(self.data.get("codex_session_id") or "").strip()

        updated = False
        binding_changed = False
        log_path_str = ""
        if log_path:
            log_path_str = str(log_path).strip()
        if log_path_str and self.data.get("codex_session_path") != log_path_str:
            self.data["codex_session_path"] = log_path_str
            updated = True
            binding_changed = True
        refresh_policy = bool(session_id and self.data.get("mcpv_policy_error"))
        if session_id and (self.data.get("codex_session_id") != session_id or refresh_policy):
            if self.data.get("codex_session_id") != session_id:
                self.data["codex_session_id"] = session_id
                binding_changed = True
            managed = bool(self.data.get("ccb_managed_launch"))
            caller = str(self.data.get("ccb_launch_caller") or "").strip().lower()
            required = bool(self.data.get("mcpv_policy_required"))
            if required and (not managed or caller != "codex"):
                decision = Decision.error("policy_decision_failed")
            else:
                decision = decide_mcpv("codex", self.policy_project_root, managed, caller)
                if required and not decision.policy_present:
                    decision = Decision.error("policy_import_failed")
            if decision.kind is DecisionKind.ERROR:
                self.data["mcpv_policy_error"] = decision.reason_code
                record_decision_status(self.policy_project_root, "codex", decision)
            else:
                prefix = render_shell_prefix(decision, shell_type=get_shell_type())
                self.data["codex_start_cmd"] = f"{prefix}codex resume {session_id}"
                self.data.pop("mcpv_policy_error", None)
                record_decision_status(self.policy_project_root, "codex", decision)
            updated = True

        if updated:
            new_id = str(session_id or "").strip()
            if not new_id and log_path_str:
                try:
                    new_id = Path(log_path_str).stem
                except Exception:
                    new_id = ""
            if old_id and old_id != new_id:
                self.data["old_codex_session_id"] = old_id
            if old_path and (old_path != log_path_str or (old_id and old_id != new_id)):
                self.data["old_codex_session_path"] = old_path
            if binding_changed and (old_path or old_id):
                self.data["old_updated_at"] = _now_str()
                try:
                    from ctx_transfer_utils import maybe_auto_transfer

                    old_path_obj = None
                    if old_path:
                        try:
                            old_path_obj = Path(old_path).expanduser()
                        except Exception:
                            old_path_obj = None
                    maybe_auto_transfer(
                        provider="codex",
                        work_dir=Path(self.work_dir),
                        session_path=old_path_obj,
                        session_id=old_id or None,
                    )
                except Exception:
                    pass

            self.data["updated_at"] = _now_str()
            if self.data.get("active") is False:
                self.data["active"] = True
            self._write_back()

    def _write_back(self) -> None:
        payload = json.dumps(self.data, ensure_ascii=False, indent=2) + "\n"
        ok, err = safe_write_session(self.session_file, payload)
        if not ok:
            # Best-effort: never raise (daemon should continue).
            _ = err


def load_project_session(work_dir: Path) -> Optional[CodexProjectSession]:
    session_file = find_project_session_file(work_dir)
    if not session_file:
        return None
    data = _read_json(session_file)
    if not data:
        return None
    return CodexProjectSession(session_file=session_file, data=data)


def compute_session_key(session: CodexProjectSession) -> str:
    """
    Compute the daemon routing/serialization key for this provider.

    Hard rule: include provider + ccb_project_id to isolate projects and providers.
    """
    pid = str(session.data.get("ccb_project_id") or "").strip()
    if not pid:
        try:
            pid = compute_ccb_project_id(Path(session.work_dir))
        except Exception:
            pid = ""
    return f"codex:{pid}" if pid else "codex:unknown"


def _role_credential_prefix(launch_id: str, pane_id: str, session_file: str) -> str:
    """Credential env for a respawned pane, re-derived from the launch record.

    The stored start command intentionally carries no token. If this lookup
    fails the pane still respawns -- it just cannot claim a role.
    """
    try:
        from live_roles import credential_env_prefix_for_pane

        return credential_env_prefix_for_pane(launch_id, pane_id, session_file)
    except Exception:
        return ""


def _invalidate_role_claims(launch_id: str, pane_id: str) -> None:
    """Drop a role claim recorded for a pane that just died or was replaced.

    Role assignments are per pane incarnation: a respawned or replacement
    pane never inherits one. Best-effort -- recovery must not depend on it.
    """
    launch_id = str(launch_id or "").strip()
    pane_id = str(pane_id or "").strip()
    if not launch_id or not pane_id:
        return
    # Best-effort tidy-up only. Recovery proceeds whatever this returns: the
    # stored pane process witness is what makes a respawned pane's old
    # assignment invalid, so a lock timeout or a failed write here changes
    # nothing about correctness.
    try:
        from live_roles import invalidate_pane_claims

        invalidate_pane_claims(launch_id, pane_id)
    except Exception:
        pass
