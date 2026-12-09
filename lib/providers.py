from __future__ import annotations

from dataclasses import dataclass


@dataclass
class ProviderDaemonSpec:
    daemon_key: str
    protocol_prefix: str
    state_file_name: str
    log_file_name: str
    idle_timeout_env: str
    lock_name: str


@dataclass
class ProviderClientSpec:
    protocol_prefix: str
    enabled_env: str
    autostart_env_primary: str
    autostart_env_legacy: str
    state_file_env: str
    session_filename: str
    daemon_bin_name: str
    daemon_module: str


CASKD_SPEC = ProviderDaemonSpec(
    daemon_key="caskd",
    protocol_prefix="cask",
    state_file_name="caskd.json",
    log_file_name="caskd.log",
    idle_timeout_env="CCB_CASKD_IDLE_TIMEOUT_S",
    lock_name="caskd",
)


GASKD_SPEC = ProviderDaemonSpec(
    daemon_key="gaskd",
    protocol_prefix="gask",
    state_file_name="gaskd.json",
    log_file_name="gaskd.log",
    idle_timeout_env="CCB_GASKD_IDLE_TIMEOUT_S",
    lock_name="gaskd",
)


OASKD_SPEC = ProviderDaemonSpec(
    daemon_key="oaskd",
    protocol_prefix="oask",
    state_file_name="oaskd.json",
    log_file_name="oaskd.log",
    idle_timeout_env="CCB_OASKD_IDLE_TIMEOUT_S",
    lock_name="oaskd",
)

HASKD_SPEC = ProviderDaemonSpec(
    daemon_key="askd",
    protocol_prefix="ask",
    state_file_name="askd.json",
    log_file_name="askd.log",
    idle_timeout_env="CCB_ASKD_IDLE_TIMEOUT_S",
    lock_name="askd",
)

PI_SPEC = ProviderDaemonSpec(
    daemon_key="askd",
    protocol_prefix="ask",
    state_file_name="askd.json",
    log_file_name="askd.log",
    idle_timeout_env="CCB_ASKD_IDLE_TIMEOUT_S",
    lock_name="askd",
)

# These providers expose transcript progress when the caller leaves the wait
# budget implicit. Keep the capability separate from provider identity and
# preserve Codex's established timeout defaults.
#
# Pi joins them: a long Pi turn keeps writing its session JSONL, so waiting on
# transcript growth (plus its own busy signal) is exactly what Codex does. An
# explicit --timeout keeps wall-clock semantics for every provider.
PROGRESS_MODE_PROVIDERS = frozenset({"codex", "hermes", "pi", "mswea"})


LASKD_SPEC = ProviderDaemonSpec(
    daemon_key="laskd",
    protocol_prefix="lask",
    state_file_name="laskd.json",
    log_file_name="laskd.log",
    idle_timeout_env="CCB_LASKD_IDLE_TIMEOUT_S",
    lock_name="laskd",
)


CASK_CLIENT_SPEC = ProviderClientSpec(
    protocol_prefix="cask",
    enabled_env="CCB_CASKD",
    autostart_env_primary="CCB_CASKD_AUTOSTART",
    autostart_env_legacy="CCB_AUTO_CASKD",
    state_file_env="CCB_CASKD_STATE_FILE",
    session_filename=".codex-session",
    daemon_bin_name="askd",
    daemon_module="askd.daemon",
)


GASK_CLIENT_SPEC = ProviderClientSpec(
    protocol_prefix="gask",
    enabled_env="CCB_GASKD",
    autostart_env_primary="CCB_GASKD_AUTOSTART",
    autostart_env_legacy="CCB_AUTO_GASKD",
    state_file_env="CCB_GASKD_STATE_FILE",
    session_filename=".gemini-session",
    daemon_bin_name="askd",
    daemon_module="askd.daemon",
)


OASK_CLIENT_SPEC = ProviderClientSpec(
    protocol_prefix="oask",
    enabled_env="CCB_OASKD",
    autostart_env_primary="CCB_OASKD_AUTOSTART",
    autostart_env_legacy="CCB_AUTO_OASKD",
    state_file_env="CCB_OASKD_STATE_FILE",
    session_filename=".opencode-session",
    daemon_bin_name="askd",
    daemon_module="askd.daemon",
)


LASK_CLIENT_SPEC = ProviderClientSpec(
    protocol_prefix="lask",
    enabled_env="CCB_LASKD",
    autostart_env_primary="CCB_LASKD_AUTOSTART",
    autostart_env_legacy="CCB_AUTO_LASKD",
    state_file_env="CCB_LASKD_STATE_FILE",
    session_filename=".claude-session",
    daemon_bin_name="askd",
    daemon_module="askd.daemon",
)

HASK_CLIENT_SPEC = ProviderClientSpec(
    protocol_prefix="ask",
    enabled_env="CCB_ASKD",
    autostart_env_primary="CCB_ASKD_AUTOSTART",
    autostart_env_legacy="CCB_AUTO_ASKD",
    state_file_env="CCB_ASKD_STATE_FILE",
    session_filename=".hermes-session",
    daemon_bin_name="askd",
    daemon_module="askd.daemon",
)

PI_CLIENT_SPEC = ProviderClientSpec(
    protocol_prefix="ask",
    enabled_env="CCB_ASKD",
    autostart_env_primary="CCB_ASKD_AUTOSTART",
    autostart_env_legacy="CCB_AUTO_ASKD",
    state_file_env="CCB_ASKD_STATE_FILE",
    session_filename=".pi-session",
    daemon_bin_name="askd",
    daemon_module="askd.daemon",
)


# mini-SWE-agent is headless: the viewer pane exists so registry, live-session
# inventory, roles and teardown work unchanged, but the adapter never pastes
# into it. It shares the unified askd daemon like Hermes and Pi.
MSWEA_CLIENT_SPEC = ProviderClientSpec(
    protocol_prefix="ask",
    enabled_env="CCB_ASKD",
    autostart_env_primary="CCB_ASKD_AUTOSTART",
    autostart_env_legacy="CCB_AUTO_ASKD",
    state_file_env="CCB_ASKD_STATE_FILE",
    session_filename=".mswea-session",
    daemon_bin_name="askd",
    daemon_module="askd.daemon",
)
