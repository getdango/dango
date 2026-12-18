"""dango/telemetry.py

Opt-in anonymous telemetry: a one-time "install ping" fired at `dango
init`, plus a weekly "heartbeat" ping registered as a fixed internal
scheduler job (`SchedulerService._setup_telemetry_heartbeat()` in
`platform/scheduling/scheduler.py`) whenever `dango start` runs. The
heartbeat exists so an "active install" (>=2 heartbeats, >=7 days
apart) is measurable — the install ping alone can't distinguish a
one-time `dango init` from an install still in active use weeks later.

Payload is limited to an anonymous install UUID, Dango version, Python
version, OS name, and source *type* names (e.g. "postgres", "stripe") —
never source names, credentials, row counts, schema, or query text.

Best-effort with a bounded wait: the network call runs on a daemon
thread, joined with a timeout of `_TIMEOUT_SECONDS`, so `dango init`
waits at most that long for the ping to actually land before moving on
— a short-lived CLI process exits so quickly that an un-joined thread
essentially never gets scheduled before interpreter shutdown kills it
(verified empirically: without a join, the ping never completes on a
normal `dango init` exit). Silent on ALL failure (network, disk,
permission, whatever) — telemetry must never raise or break any CLI
command, and never waits longer than the timeout regardless of what's
slow (DNS, connect, read, anything). Failed or unfinished pings are
never queued for retry; a dropped ping is just dropped.

Identity is machine-level (``~/.dango/telemetry.json``), not project-scoped,
so one consultant with five client projects on one laptop counts as one
user rather than five.
"""

from __future__ import annotations

import json
import os
import platform
import threading
from pathlib import Path
from typing import Any
from uuid import uuid4

TELEMETRY_ENDPOINT = "https://telemetry.getdango.dev/v1/ping"

# The four telemetry providers `dango telemetry` and the `/settings/telemetry`
# web page both control. Defined here (Level 0) rather than in
# `cli/commands/telemetry.py` (Level 3) so `web/routes/telemetry.py` (Level 2)
# can import it without a Level-2-imports-Level-3 violation.
PROVIDERS = ("dango", "dbt", "dlt", "metabase")

_TIMEOUT_SECONDS = 2

_CONFIG_DIR = Path.home() / ".dango"
_IDENTITY_FILE = _CONFIG_DIR / "telemetry.json"
_GLOBAL_CONFIG_FILE = _CONFIG_DIR / "config.yml"

_CI_ENV_VARS = (
    "CI",
    "GITHUB_ACTIONS",
    "GITLAB_CI",
    "JENKINS_URL",
    "BUILDKITE",
    "CIRCLECI",
    "TRAVIS",
    "CODEBUILD_BUILD_ID",
)

# Matches the community DO_NOT_TRACK convention (consoledonottrack.com) and
# dbt-core's own DO_NOT_TRACK check (dbt/cli/flags.py) — the exact tool this
# module's opt-out is meant to be consistent with.
_TRUTHY_ENV_VALUES = ("1", "t", "true", "y", "yes")
_FALSY_ENV_VALUES = ("0", "f", "false", "n", "no")

# dlt's own on/off variable (RuntimeConfiguration.dlthub_telemetry) and the
# marker holding the value Dango last wrote to it. `apply_dlt_telemetry_env`
# writes the variable from the machine config, so a falsy value found there is
# the user's explicit opt-out only if it is not the value Dango wrote itself;
# without the marker, a "false" Dango wrote while the config said off would
# keep dlt telemetry off after the user turned it back on (and would reach
# child processes the same way). The marker is an env var so it travels with
# the variable it describes.
_DLT_ENV_VAR = "RUNTIME__DLTHUB_TELEMETRY"
_DLT_ENV_WRITTEN_MARKER = "DANGO_DLT_TELEMETRY_ENV_WRITTEN"


def is_ci() -> bool:
    """Detect whether the process is running inside a known CI environment.

    CI is the single biggest source of install-count inflation
    (``LAUNCH-READINESS.md`` §A1c), so pings must never fire from CI
    regardless of any stored consent.

    A variable set to an explicit falsy value (e.g. ``CI=false``, as some
    nested build tools set) is not treated as CI, even though it is
    "present" — only bare presence with a non-falsy value counts.

    Returns:
        True if any recognized CI environment variable indicates CI.
    """
    for var in _CI_ENV_VARS:
        value = os.environ.get(var)
        if value and value.strip().lower() not in _FALSY_ENV_VALUES:
            return True
    return False


def _env_opts_out_of_telemetry(tool_env_var: str | None = None) -> bool:
    """Return True if the process env holds a telemetry opt-out.

    ``DO_NOT_TRACK`` set to a truthy value or ``DANGO_TELEMETRY`` set to a
    falsy value is an opt-out. With ``tool_env_var`` (a third-party tool's own
    on/off variable, e.g. ``RUNTIME__DLTHUB_TELEMETRY``), that variable set to
    a falsy value counts too, unless Dango itself put that value there (see
    `apply_dlt_telemetry_env`). Only opt-outs are read: a truthy
    ``DANGO_TELEMETRY`` or tool variable never counts as an opt-in, and the
    result is per process, never written to disk.
    """
    if os.environ.get("DO_NOT_TRACK", "").strip().lower() in _TRUTHY_ENV_VALUES:
        return True
    if os.environ.get("DANGO_TELEMETRY", "").strip().lower() in _FALSY_ENV_VALUES:
        return True
    if tool_env_var is not None:
        value = os.environ.get(tool_env_var)
        if value is not None and value != os.environ.get(_DLT_ENV_WRITTEN_MARKER):
            return value.strip().lower() in _FALSY_ENV_VALUES
    return False


def is_telemetry_enabled() -> bool:
    """Check whether telemetry is enabled, honouring every opt-out signal.

    Any one of the following disables telemetry, checked in this order:
    ``DO_NOT_TRACK`` set to a truthy value, ``DANGO_TELEMETRY`` set to a
    falsy value, running in CI, ``telemetry: false`` in
    ``~/.dango/config.yml``, or a previously stored "no" answer in
    ``~/.dango/telemetry.json``. A missing or corrupt config/identity file
    is treated as "no opt-out recorded" rather than raising.

    Returns:
        True if telemetry may be sent, False if any opt-out applies.
    """
    if _env_opts_out_of_telemetry():
        return False
    if is_ci():
        return False

    if _GLOBAL_CONFIG_FILE.is_file():
        try:
            import yaml

            with open(_GLOBAL_CONFIG_FILE, encoding="utf-8") as f:
                config_data: dict[str, Any] = yaml.safe_load(f) or {}
            if config_data.get("telemetry") is False:
                return False
        except Exception:
            pass

    if _IDENTITY_FILE.is_file():
        try:
            with open(_IDENTITY_FILE, encoding="utf-8") as f:
                identity_data: dict[str, Any] = json.load(f)
            if identity_data.get("enabled") is False:
                return False
        except Exception:
            pass

    return True


def _read_global_config() -> dict[str, Any]:
    """Read ~/.dango/config.yml, returning {} if absent, unreadable, or malformed."""
    if not _GLOBAL_CONFIG_FILE.is_file():
        return {}
    try:
        import yaml

        with open(_GLOBAL_CONFIG_FILE, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except Exception:
        return {}


def _write_global_config_key(key: str, value: Any) -> bool:
    """Set a single key in ~/.dango/config.yml, preserving every other key.

    Never raises — matching this module's existing telemetry-write
    conventions (set_telemetry_enabled). Instead, returns whether the write
    succeeded so callers that need an honest failure signal (e.g.
    `_set_dbt_telemetry()`, which converts a False return into a
    click.ClickException so `--all` can skip and continue) can act on it,
    while a caller with a genuinely best-effort contract can ignore the
    return value.

    Returns:
        True if the key was written to disk, False if the write failed for
        any reason (the setting doesn't stick and can be retried).
    """
    try:
        _CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        import yaml

        from dango.utils.atomic_files import write_text_atomic

        data = _read_global_config()
        data[key] = value
        write_text_atomic(
            _GLOBAL_CONFIG_FILE, yaml.dump(data, default_flow_style=False, sort_keys=False)
        )
        return True
    except Exception:
        return False


def get_dbt_telemetry_state() -> bool:
    """Return dbt's current opt-in state per ~/.dango/config.yml (default: on).

    Relocated here (Level 0) from `cli/commands/telemetry.py`'s
    `_get_dbt_telemetry_state()` (1.0.8-U) — both the CLI and
    `web/routes/telemetry.py` (Level 2) call this same function so there is
    one real implementation, not two.
    """
    data = _read_global_config()
    return bool(data.get("dbt_telemetry", True))


def set_dbt_telemetry_state(enabled: bool) -> None:
    """Write dbt's opt-out state to ~/.dango/config.yml under the dbt_telemetry key.

    Machine-level (~/.dango/), matching Dango's own telemetry identity scope
    — one opt-out covers every project on the machine. Read by
    `_dbt_telemetry_env()` in `transformation/__init__.py`.

    Relocated here (Level 0) from `cli/commands/telemetry.py`'s
    `_set_dbt_telemetry()` (1.0.8-U). This module has no `click` import
    (Level 0 cannot depend on Level 3), so callers that need a
    `click.ClickException` (the CLI) catch the plain `OSError` below and
    wrap it themselves.

    Raises:
        OSError: If the write fails (e.g. permission denied, disk full) —
            converted from `_write_global_config_key()`'s False return so
            callers get an honest failure signal to act on.
    """
    if not _write_global_config_key("dbt_telemetry", enabled):
        raise OSError("Could not write ~/.dango/config.yml")


def _read_legacy_dlt_toml_opt_out(project_root: Path) -> bool | None:
    """Read a pre-1.0.8-OPS-2 project-level dlt opt-out, for one-time migration only.

    Returns the explicit ``[runtime].dlthub_telemetry`` value from the
    project's `.dlt/config.toml` if present and parseable, or None if the
    file is absent, unparseable, or has no explicit value (dlt's own
    default is True, same as ours, so an absent key needs no migration).

    Never raises — this is a best-effort read for migration purposes only,
    not the source of truth going forward (see `get_dlt_telemetry_state`).
    """
    config_path = project_root / ".dlt" / "config.toml"
    if not config_path.exists():
        return None
    try:
        import tomlkit

        doc = tomlkit.parse(config_path.read_text(encoding="utf-8"))
        runtime = doc.get("runtime")
        if runtime is None or "dlthub_telemetry" not in runtime:
            return None
        return bool(runtime["dlthub_telemetry"])
    except Exception:
        return None


def get_dlt_telemetry_state(project_root: Path | None = None) -> bool:
    """Return dlt's effective opt-in state: env opt-outs, then ~/.dango/config.yml (default: on).

    Any env opt-out turns dlt telemetry off for this process, before the
    config file or a legacy file is read: ``DO_NOT_TRACK`` truthy,
    ``DANGO_TELEMETRY`` falsy, or ``RUNTIME__DLTHUB_TELEMETRY`` already set to
    a falsy value. An env value never turns on what the config turned off,
    and the env check never writes the config file.

    Machine-level (1.0.8-OPS-2), matching `get_dbt_telemetry_state()` —
    moved off project-level `.dlt/config.toml` (which was git-tracked by
    default, the exact inconsistency this task fixes: see
    `1.0.x-planning/1.0.8/OPS-2-telemetry-storage-consolidation.md`).

    One-time migration: if the global config has no `dlt_telemetry` key yet
    AND `project_root` is given AND that project's `.dlt/config.toml` has an
    explicit `dlthub_telemetry = false` from before this change, that
    opt-out is migrated into `~/.dango/config.yml` (written once, here) so
    an existing user's prior "no" answer survives the storage move instead
    of silently reverting to the new default. A prior explicit `true` needs
    no migration (matches the new default already). The legacy file itself
    is left untouched — dlt may still read it directly, but
    `_apply_dlt_telemetry_env()` (dango/ingestion/dlt_runner.py) always
    overrides it with the machine-level value via the env var before any
    dlt pipeline runs, so the legacy file stops being consulted for
    anything dango-controlled from this point on.

    Args:
        project_root: Current project root, if any — only used to look for
            a legacy opt-out to migrate on first read. Not required for
            subsequent reads once the global key exists.
    """
    if _env_opts_out_of_telemetry(_DLT_ENV_VAR):
        return False

    data = _read_global_config()
    if "dlt_telemetry" in data:
        return bool(data["dlt_telemetry"])

    if project_root is not None:
        legacy = _read_legacy_dlt_toml_opt_out(project_root)
        if legacy is False:
            _write_global_config_key("dlt_telemetry", False)
            return False

    return True


def apply_dlt_telemetry_env(project_root: Path | None = None) -> None:
    """Put dlt's effective telemetry state into its own env var for this process.

    dlt reads ``RUNTIME__DLTHUB_TELEMETRY`` from ``os.environ`` when it
    resolves its runtime configuration, so the state from
    `get_dlt_telemetry_state()` (env opt-outs, then the machine config) is
    written there as ``"true"`` or ``"false"``. A falsy value the user already
    set is never replaced by ``"true"``. When Dango writes the value itself it
    also records it in a marker variable so a later call, here or in a child
    process, can tell Dango's own value from the user's; the user's own
    opt-out leaves no marker.

    dlt caches whether telemetry has started per process, so this only
    affects dlt pipelines created after the first call.
    """
    user_opt_out = _env_opts_out_of_telemetry(_DLT_ENV_VAR)
    value = "true" if get_dlt_telemetry_state(project_root) else "false"
    os.environ[_DLT_ENV_VAR] = value
    if user_opt_out:
        os.environ.pop(_DLT_ENV_WRITTEN_MARKER, None)
    else:
        os.environ[_DLT_ENV_WRITTEN_MARKER] = value


def refresh_dlt_telemetry(project_root: Path | None = None) -> None:
    """Apply the current dlt telemetry state to a long-running process before it runs dlt again.

    dlt starts its usage statistics once per process and keeps sending them after the user
    turns them off. A process that runs syncs in-process for a long time (the MCP server)
    calls this before each sync: it writes the env value (`apply_dlt_telemetry_env`) and,
    when telemetry is now off and dlt already started it, stops dlt's tracker. dlt then
    starts it again from the current configuration (off) the next time it would send.
    Turning telemetry back on needs no action here. Never raises.
    """
    try:
        apply_dlt_telemetry_env(project_root)
        if get_dlt_telemetry_state(project_root):
            return
        from dlt.common.runtime import telemetry as dlt_telemetry

        if dlt_telemetry.is_telemetry_started():
            dlt_telemetry.stop_telemetry()
    except Exception:  # noqa: BLE001 - telemetry handling must never break a sync
        pass


def set_dlt_telemetry_state(enabled: bool) -> None:
    """Write dlt's opt-out state to ~/.dango/config.yml under the dlt_telemetry key.

    Machine-level (1.0.8-OPS-2), matching `set_dbt_telemetry_state()` — one
    opt-out covers every project on the machine, translated into dlt's own
    `RUNTIME__DLTHUB_TELEMETRY` env-var override at pipeline-invocation time
    by `_apply_dlt_telemetry_env()` (dango/ingestion/dlt_runner.py), never
    written into a project's git-tracked `.dlt/config.toml`.

    Raises:
        OSError: If the write fails (e.g. permission denied, disk full) —
            converted from `_write_global_config_key()`'s False return so
            callers get an honest failure signal to act on.
    """
    if not _write_global_config_key("dlt_telemetry", enabled):
        raise OSError("Could not write ~/.dango/config.yml")


def set_metabase_telemetry_intent(project_root: Path, enabled: bool) -> bool:
    """Record Metabase's desired telemetry state before Metabase is running.

    Writes the same ``.dango/metabase_telemetry_state`` cache file that
    ``set_metabase_telemetry()`` (Level 2, live API call) writes after a
    successful toggle, so `dango telemetry status` reports it and
    ``setup_metabase()`` applies it as ``allow_tracking`` when it first
    provisions Metabase.

    Returns:
        True if the file was written, False on any failure (never raises).
    """
    try:
        from dango.utils.atomic_files import write_text_atomic

        state_file = project_root / ".dango" / "metabase_telemetry_state"
        state_file.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(state_file, "true" if enabled else "false")
        return True
    except OSError:
        return False


def apply_all_providers(enabled: bool, project_root: Path | None = None) -> dict[str, str]:
    """Set every provider's telemetry state at once (the `dango init` answer).

    Dango, dbt and dlt are machine-level; Metabase is recorded as an intent
    for ``project_root`` because it is not running yet (see
    `set_metabase_telemetry_intent`). Never raises: each provider's outcome
    is reported in the returned dict (``"on"``/``"off"`` on success,
    ``"failed"`` or ``"skipped"`` otherwise).
    """
    state = "on" if enabled else "off"
    results: dict[str, str] = {}
    set_telemetry_enabled(enabled)
    results["dango"] = state
    for name, setter in (("dbt", set_dbt_telemetry_state), ("dlt", set_dlt_telemetry_state)):
        try:
            setter(enabled)
            results[name] = state
        except OSError:
            results[name] = "failed"
    if project_root is None:
        results["metabase"] = "skipped"
    else:
        ok = set_metabase_telemetry_intent(project_root, enabled)
        results["metabase"] = state if ok else "failed"
    return results


def has_recorded_consent() -> bool:
    """Check whether the user has already answered the telemetry prompt.

    Returns:
        True if ``~/.dango/telemetry.json`` already stores an explicit
        "enabled" answer (from a prior `dango init` run), False otherwise.
    """
    try:
        if _IDENTITY_FILE.is_file():
            with open(_IDENTITY_FILE, encoding="utf-8") as f:
                data: dict[str, Any] = json.load(f)
            return "enabled" in data
    except Exception:
        pass
    return False


def _get_or_create_uuid() -> str:
    """Return the persisted anonymous install UUID, creating it if absent.

    Does a plain read-modify-write with no file lock: this only ever runs
    once, synchronously, inside `dango init` (never from a background or
    scheduled process), matching the no-lock precedent already used for
    ``~/.dango/`` in `dango.config.cloud_credentials` and
    `dango.platform.local.network`.
    """
    try:
        if _IDENTITY_FILE.is_file():
            with open(_IDENTITY_FILE, encoding="utf-8") as f:
                data: dict[str, Any] = json.load(f)
            existing = data.get("uuid")
            if existing:
                return str(existing)
    except Exception:
        pass

    new_uuid = str(uuid4())
    try:
        _CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        existing_data: dict[str, Any] = {}
        if _IDENTITY_FILE.is_file():
            try:
                with open(_IDENTITY_FILE, encoding="utf-8") as f:
                    existing_data = json.load(f)
            except Exception:
                existing_data = {}
        existing_data["uuid"] = new_uuid
        from dango.utils.atomic_files import write_text_atomic

        write_text_atomic(_IDENTITY_FILE, json.dumps(existing_data, indent=2))
    except Exception:
        pass
    return new_uuid


def set_telemetry_enabled(enabled: bool) -> None:
    """Persist the user's telemetry consent answer.

    Called once, right after the `dango init` prompt. Merges with (does
    not clobber) any existing ``uuid`` key already stored — a plain
    read-modify-write, same single-process reasoning as
    `_get_or_create_uuid`. Never raises: a failure to persist just means
    the prompt reappears on the next `dango init`.

    Args:
        enabled: The user's answer — True for "yes", False for "no".
    """
    try:
        _CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        data: dict[str, Any] = {}
        if _IDENTITY_FILE.is_file():
            try:
                with open(_IDENTITY_FILE, encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                data = {}
        data["enabled"] = enabled
        from dango.utils.atomic_files import write_text_atomic

        write_text_atomic(_IDENTITY_FILE, json.dumps(data, indent=2))
    except Exception:
        pass


def ping(event: str, source_types: list[str] | None = None) -> None:
    """Fire an anonymous telemetry ping. Never raises, waits at most `_TIMEOUT_SECONDS`.

    A no-op when telemetry is disabled (see `is_telemetry_enabled`). The
    actual network call runs on a daemon thread, joined with a timeout —
    a short-lived CLI process exits so quickly that an un-joined
    background thread essentially never gets a chance to run before
    interpreter shutdown kills it (verified empirically), so a bounded
    wait here is what actually gives the ping a real chance to land, not
    just a theoretical one. Never waits longer than the timeout even if
    the thread is still running (DNS hang, slow network, anything) — it
    is abandoned as a daemon thread at that point, and the caller
    proceeds immediately. All failures — DNS, timeout, TLS, a non-2xx
    response, anything — are swallowed silently inside that thread and
    never queued for retry.

    Args:
        event: The event name, e.g. ``"install"``.
        source_types: Configured source *type* names only (e.g.
            ``["postgres", "stripe"]``) — never source names, credentials,
            or schema content.
    """
    if not is_telemetry_enabled():
        return

    thread = threading.Thread(target=_send_ping, args=(event, source_types), daemon=True)
    thread.start()
    thread.join(timeout=_TIMEOUT_SECONDS)


def _send_ping(event: str, source_types: list[str] | None) -> None:
    """Build and POST the ping payload. Runs on a background thread; never raises."""
    try:
        import urllib.request

        from dango import __version__

        payload = {
            "uuid": _get_or_create_uuid(),
            "event": event,
            "version": __version__,
            "os": platform.system(),
            "python_version": platform.python_version(),
            "source_types": sorted(set(source_types or [])),
            # No is_ci field: ping() already refuses to run at all when
            # is_ci() is true, so every payload that actually reaches here
            # would always carry the same fixed False — sending it would
            # imply per-ping variability that can never exist client-side.
            # The Worker's schema defaults this column to 0 when absent.
        }
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            TELEMETRY_ENDPOINT,
            data=body,
            headers={
                "Content-Type": "application/json",
                # Cloudflare's bot-fight mode (enabled on this endpoint) blocks
                # requests with no User-Agent — urllib sends none by default.
                "User-Agent": f"dango-cli/{__version__}",
            },
            method="POST",
        )
        urllib.request.urlopen(req, timeout=_TIMEOUT_SECONDS)
    except Exception:
        pass


def heartbeat(source_types: list[str] | None = None) -> None:
    """Fire an anonymous ``"heartbeat"`` telemetry ping.

    A thin wrapper around `ping()` — reuses its threading/timeout/opt-out
    logic unchanged. Called weekly by `heartbeat_job()` via the scheduler's
    fixed internal ``dango-internal:telemetry-heartbeat`` job (see
    `SchedulerService._setup_telemetry_heartbeat()`), never directly by
    user-facing code.

    Args:
        source_types: Configured source *type* names only (e.g.
            ``["postgres", "stripe"]``) — never source names, credentials,
            or schema content.
    """
    ping("heartbeat", source_types=source_types)


def heartbeat_job(project_root: str) -> None:
    """Module-level, picklable wrapper for the scheduled heartbeat job.

    APScheduler 3.x requires module-level functions for job persistence
    (matching `cleanup_history_job`/`cleanup_login_attempts_job`'s
    convention of taking `project_root` as a plain string, not a `Path` —
    APScheduler's `SQLAlchemyJobStore` needs args to be picklable).

    Reads configured source *type* names the same way
    `_prompt_telemetry_consent()` does in `cli/init.py`
    (``config.sources.get_enabled_sources()`` -> ``.type.value``). A
    config load failure still lets the heartbeat fire (with no
    ``source_types``) rather than skip it entirely — matching this
    module's existing "telemetry must never break, and never blocks on a
    detail it doesn't strictly need" posture.

    Args:
        project_root: Dango project root as a string (APScheduler
            serializes args).
    """
    source_types: list[str] | None = None
    try:
        from dango.config.helpers import get_config

        config = get_config(Path(project_root))
        source_types = [s.type.value for s in config.sources.get_enabled_sources()]
    except Exception:
        pass

    heartbeat(source_types=source_types)
