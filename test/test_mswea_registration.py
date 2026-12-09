# This repo puts lib/ on sys.path at runtime (test/conftest.py).
# pyright: reportMissingImports=false
from __future__ import annotations

import importlib.util
import json
from importlib.machinery import SourceFileLoader
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, path: Path):
    loader = SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def test_provider_registries_include_mswea() -> None:
    import providers
    from ccb_runtime_status import SESSION_FILENAMES, SUPPORTED_PROVIDERS
    from ccb_start_config import _ALLOWED_PROVIDERS
    from session_utils import CCB_SESSION_FILENAMES

    assert providers.MSWEA_CLIENT_SPEC.session_filename == ".mswea-session"
    assert "mswea" in providers.PROGRESS_MODE_PROVIDERS
    # The existing members must survive untouched.
    assert {"codex", "hermes", "pi"} <= providers.PROGRESS_MODE_PROVIDERS
    assert "mswea" in SUPPORTED_PROVIDERS
    assert SESSION_FILENAMES["mswea"] == ".mswea-session"
    assert "mswea" in _ALLOWED_PROVIDERS
    assert ".mswea-session" in CCB_SESSION_FILENAMES


def test_askd_registers_the_mswea_adapter() -> None:
    askd = _load("askd_under_test", REPO_ROOT / "bin" / "askd")
    assert "mswea" in askd.ALL_PROVIDERS
    assert askd.ADAPTER_CLASSES["mswea"].__name__ == "MsweaAdapter"


def test_ask_knows_mswea_but_not_as_a_peer_or_notify_target() -> None:
    ask = _load("ask_under_test", REPO_ROOT / "bin" / "ask")
    assert "mswea" in ask.PROVIDER_DAEMONS
    assert ask.PROVIDER_DAEMONS["mswea"] == ""
    assert "mswea" not in ask.PEER_PROVIDERS
    # One-way notify is refused in v1, so it must not join the unified notify set.
    assert "mswea" not in ask.UNIFIED_NOTIFY_PROVIDERS


def test_pend_is_receipt_only_for_mswea() -> None:
    pend = _load("pend_under_test", REPO_ROOT / "bin" / "pend")
    assert pend.PROVIDER_PENDS["mswea"] == ""


def test_activity_labels_and_completion_names() -> None:
    activity = _load("activity_under_test", REPO_ROOT / "config" / "ccb-activity.py")
    assert "mswea" in activity.PROVIDER_ORDER
    assert activity.PROVIDER_LABEL["mswea"] == "M"


def test_install_links_the_viewer() -> None:
    script = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")
    assert "bin/ccb-mswea-viewer" in script


def test_shipped_example_config_is_valid() -> None:
    from mswea_comm import validate_config

    raw = json.loads((REPO_ROOT / "config" / "mswea.example.json").read_text(encoding="utf-8"))
    config = validate_config(raw, source="config/mswea.example.json")
    assert config["environment"] == "docker"
    assert config["allow_unsandboxed"] is False
    # Public placeholders only: no owner path or secret-looking value.
    text = json.dumps(raw)
    assert "/home/" not in text
    assert "api_key" not in text.lower()


def test_ccb_accepts_solo_and_mixed_mswea_launches() -> None:
    ccb = _load("ccb_under_test", REPO_ROOT / "ccb")
    assert ccb._parse_providers(["mswea"]) == ["mswea"]
    assert ccb._parse_providers(["mswea", "pi"]) == ["mswea", "pi"]
    assert ccb._parse_providers(["codex", "mswea"]) == ["codex", "mswea"]


def test_viewer_is_not_an_agent() -> None:
    viewer = (REPO_ROOT / "bin" / "ccb-mswea-viewer").read_text(encoding="utf-8")
    # It follows a log; it must not contain an agent launch or a model call.
    assert "minisweagent" not in viewer
    assert "--log" in viewer
