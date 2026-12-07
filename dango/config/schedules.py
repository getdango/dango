"""dango/config/schedules.py

Schedule configuration models, validation, and reload logic.

Defines the ``schedules:`` section of ``.dango/schedules.yml`` as Pydantic
models, validates cron expressions and source references, and provides a
reload function that diffs YAML configs against running APScheduler jobs.
"""

from __future__ import annotations

import re
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from dango.config.exceptions import ConfigValidationError
from dango.config.source_paths import local_separators_to_posix
from dango.logging import get_logger

if TYPE_CHECKING:
    from dango.platform.scheduling.scheduler import SchedulerService

logger = get_logger(__name__)

__all__ = [
    "CRON_PRESETS",
    "ReloadResult",
    "ScheduleConfig",
    "ScheduleType",
    "SchedulesConfig",
    "_install_script_dependencies",
    "_validate_script_path_for_schedule",
    "get_schedule_job_id",
    "load_schedules_config",
    "log_startup_checks",
    "reload_schedules",
    "save_schedules_config",
    "validate_schedules",
]

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

CRON_PRESETS: dict[str, str] = {
    "every_15m": "*/15 * * * *",
    "every_hour": "0 * * * *",
    "every_6h": "0 */6 * * *",
    "daily": "0 6 * * *",
    "weekly": "0 6 * * 1",
}

_SCHEDULE_JOB_PREFIX = "schedule:"

_SLUG_RE = re.compile(r"[a-z][a-z0-9_]*")

_VALID_NOTIFY_ON = frozenset({"failure", "success", "stale"})


def get_schedule_job_id(schedule_name: str) -> str:
    """Return the APScheduler job ID for a schedule name.

    Downstream consumers (TASK-038 CRUD API, TASK-041 sync wiring) should use
    this instead of hard-coding the ``schedule:`` prefix.
    """
    return f"{_SCHEDULE_JOB_PREFIX}{schedule_name}"


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class ScheduleType(str, Enum):
    """Type of scheduled job."""

    SYNC = "sync"
    SYNC_ONLY = "sync_only"
    DBT = "dbt"
    SCRIPT = "script"


class ScheduleConfig(BaseModel):
    """Configuration for a single scheduled job."""

    model_config = ConfigDict(frozen=True)

    name: str
    type: ScheduleType = ScheduleType.SYNC
    cron: str
    sources: list[str] = []
    enabled: bool = True
    timezone: str | None = None
    start_date: datetime | None = None
    misfire_grace_time: int | None = None
    timeout_minutes: int | None = None
    notify_on: list[str] = []
    dbt_command: str | None = None
    script_path: str | None = None
    run_on: str = "both"  # reserved, not used in v1
    script_args: str | None = None  # reserved, not used in v1

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        if not _SLUG_RE.fullmatch(v):
            msg = (
                f"Schedule name must be lowercase alphanumeric + underscore, "
                f"starting with a letter. Got: {v!r}"
            )
            raise ValueError(msg)
        return v

    @field_validator("cron")
    @classmethod
    def _validate_cron(cls, v: str) -> str:
        resolved = CRON_PRESETS.get(v, v)
        from croniter import croniter

        if not croniter.is_valid(resolved):
            msg = f"Invalid cron expression: {v!r}"
            if v in CRON_PRESETS:
                msg += f" (resolved from preset to {resolved!r})"
            raise ValueError(msg)
        return resolved

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, v: str | None) -> str | None:
        if v is None:
            return v
        from zoneinfo import ZoneInfo

        try:
            ZoneInfo(v)
        except Exception:  # noqa: BLE001 -- ZoneInfoNotFoundError, ValueError, OSError
            msg = f"Unknown timezone: {v!r}"
            raise ValueError(msg) from None
        return v

    @field_validator("timeout_minutes")
    @classmethod
    def _validate_timeout_minutes(cls, v: int | None) -> int | None:
        if v is not None and v <= 0:
            msg = f"timeout_minutes must be positive. Got: {v!r}"
            raise ValueError(msg)
        return v

    @field_validator("script_path")
    @classmethod
    def _posix_script_path(cls, v: str | None) -> str | None:
        return v if v is None else local_separators_to_posix(v)

    @field_validator("notify_on")
    @classmethod
    def _validate_notify_on(cls, v: list[str]) -> list[str]:
        invalid = set(v) - _VALID_NOTIFY_ON
        if invalid:
            msg = f"Invalid notify_on values: {sorted(invalid)}. Valid: {sorted(_VALID_NOTIFY_ON)}"
            raise ValueError(msg)
        return v

    @model_validator(mode="after")
    def _validate_type_fields(self) -> ScheduleConfig:
        if self.type in (ScheduleType.SYNC, ScheduleType.SYNC_ONLY) and not self.sources:
            msg = "Sync schedules must specify at least one source"
            raise ValueError(msg)
        if self.type == ScheduleType.SYNC_ONLY and self.dbt_command:
            msg = "sync_only schedules must not specify a dbt_command"
            raise ValueError(msg)
        if self.type == ScheduleType.DBT and not self.dbt_command:
            msg = "dbt schedules must specify a dbt_command"
            raise ValueError(msg)
        if self.type == ScheduleType.SCRIPT:
            if not self.script_path:
                msg = "Script schedules must specify a script_path"
                raise ValueError(msg)
            if self.sources:
                msg = "Script schedules must not specify sources"
                raise ValueError(msg)
            if self.dbt_command:
                msg = "Script schedules must not specify a dbt_command"
                raise ValueError(msg)
        return self

    def get_notify_on_dict(self) -> dict[str, bool] | None:
        """Convert ``notify_on`` list to dict for ``webhook.should_notify()`` interop.

        Returns ``None`` if ``notify_on`` is empty (use global defaults).
        """
        if not self.notify_on:
            return None
        return {
            "on_failure": "failure" in self.notify_on,
            "on_success": "success" in self.notify_on,
            "on_stale": "stale" in self.notify_on,
        }


class SchedulesConfig(BaseModel):
    """Top-level container for schedule definitions."""

    model_config = ConfigDict(frozen=True)

    schedules: list[ScheduleConfig] = []


class ReloadResult(BaseModel):
    """Result of a schedule reload operation.

    Note: ``unchanged`` is always empty in the current implementation because
    APScheduler 3.x has no cheap way to diff trigger parameters. All existing
    jobs that remain in config are treated as ``updated`` (remove + re-add).
    """

    model_config = ConfigDict(frozen=True)

    added: list[str] = []
    updated: list[str] = []
    removed: list[str] = []
    unchanged: list[str] = []


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


def load_schedules_config(project_root: Path) -> SchedulesConfig:
    """Load schedule config from ``.dango/schedules.yml``.

    Returns an empty ``SchedulesConfig`` if the file is missing.

    Raises:
        ConfigValidationError: If the file exists but contains invalid data.
    """
    path = project_root / ".dango" / "schedules.yml"
    if not path.exists():
        return SchedulesConfig()

    try:
        with open(path, encoding="utf-8") as f:
            data: dict[str, Any] = yaml.safe_load(f) or {}
    except yaml.YAMLError as e:
        raise ConfigValidationError(f"Invalid YAML in {path}:\n{e}") from e

    schedules_data = data.get("schedules")
    if schedules_data is None:
        return SchedulesConfig()

    try:
        return SchedulesConfig(schedules=schedules_data)
    except Exception as e:
        raise ConfigValidationError(f"Invalid schedule configuration in {path}:\n{e}") from e


def save_schedules_config(project_root: Path, config: SchedulesConfig) -> None:
    """Save schedule config to ``.dango/schedules.yml``.

    Serialises the config with ``mode="json"`` so datetimes become ISO strings.
    Only the ``schedules`` key is replaced — every other top-level section
    (e.g. ``notifications.webhooks``) is preserved. The write is atomic.

    Raises:
        ConfigValidationError: If the existing file is not valid YAML (the file
            is left untouched rather than overwritten).
    """
    from dango.config.loader import ConfigLoader

    path = project_root / ".dango" / "schedules.yml"
    data: dict[str, Any] = {}
    if path.exists():
        try:
            with open(path, encoding="utf-8") as f:
                loaded = yaml.safe_load(f)
        except yaml.YAMLError as e:
            raise ConfigValidationError(f"Invalid YAML in {path}:\n{e}") from e
        if isinstance(loaded, dict):
            data = loaded
    data["schedules"] = [s.model_dump(exclude_none=True, mode="json") for s in config.schedules]
    ConfigLoader(project_root).save_yaml(data, path)


# ---------------------------------------------------------------------------
# Cross-validation
# ---------------------------------------------------------------------------


def validate_schedules(
    schedules: list[ScheduleConfig],
    source_names: set[str],
    average_durations: dict[str, float] | None = None,
) -> tuple[list[str], list[str]]:
    """Cross-validate schedules against known sources.

    Returns ``(errors, warnings)`` — both empty means all good.

    Checks:
    1. Duplicate schedule names (error)
    2. Unknown source references (error)
    3. Cron interval < avg duration * 0.8 (warning, when durations provided)
    4. Overlapping crons for shared sources (warning)
    """
    errors: list[str] = []
    warnings: list[str] = []

    # 1. Duplicate names
    seen_names: dict[str, int] = {}
    for sched in schedules:
        seen_names[sched.name] = seen_names.get(sched.name, 0) + 1
    for name, count in seen_names.items():
        if count > 1:
            errors.append(f"Duplicate schedule name: {name!r} (appears {count} times)")

    # 2. Unknown sources
    for sched in schedules:
        if sched.type == ScheduleType.SCRIPT:
            continue
        for src in sched.sources:
            if src not in source_names:
                errors.append(f"Schedule {sched.name!r} references unknown source: {src!r}")

    # 3. Interval vs duration check
    if average_durations:
        for sched in schedules:
            if sched.type not in (ScheduleType.SYNC, ScheduleType.SYNC_ONLY):
                continue
            interval = get_cron_interval_seconds(sched.cron)
            for src in sched.sources:
                avg = average_durations.get(src)
                if avg is not None and interval < avg * 0.8:
                    warnings.append(
                        f"Schedule {sched.name!r}: cron interval ({interval:.0f}s) "
                        f"is less than 80% of avg duration for {src!r} ({avg:.0f}s)"
                    )

    # 4. Overlapping crons for shared sources
    warnings.extend(_detect_overlaps(schedules))

    return errors, warnings


def get_cron_interval_seconds(cron_expr: str, sample_count: int = 5) -> float:
    """Return the minimum interval between consecutive cron runs in seconds.

    Samples ``sample_count`` consecutive intervals and returns the smallest one.
    This handles non-uniform crons like ``0 6,18 * * *`` (12h and 12h gap) or
    ``0 9-17 * * 1-5`` where sampling only two ticks might see a long weekend gap.
    """
    from croniter import croniter

    it = croniter(cron_expr)
    prev: float = it.get_next(float)
    min_interval = float("inf")
    for _ in range(sample_count):
        nxt: float = it.get_next(float)
        gap = nxt - prev
        if gap < min_interval:
            min_interval = gap
        prev = nxt
    return min_interval


def _detect_overlaps(
    schedules: list[ScheduleConfig],
    check_count: int = 10,
    proximity_seconds: int = 60,
) -> list[str]:
    """Detect schedules with overlapping cron times for shared sources."""
    from croniter import croniter

    # Build source→schedule mapping (only enabled sync schedules)
    source_schedules: dict[str, list[ScheduleConfig]] = {}
    for sched in schedules:
        if not sched.enabled or sched.type not in (ScheduleType.SYNC, ScheduleType.SYNC_ONLY):
            continue
        for src in sched.sources:
            source_schedules.setdefault(src, []).append(sched)

    warnings: list[str] = []
    checked_pairs: set[tuple[str, ...]] = set()

    for src, scheds in source_schedules.items():
        if len(scheds) < 2:
            continue
        for i, s1 in enumerate(scheds):
            for s2 in scheds[i + 1 :]:
                pair_key = tuple(sorted([s1.name, s2.name]))
                if pair_key in checked_pairs:
                    continue
                checked_pairs.add(pair_key)

                it1 = croniter(s1.cron)
                it2 = croniter(s2.cron)
                times1 = [it1.get_next(float) for _ in range(check_count)]
                times2 = [it2.get_next(float) for _ in range(check_count)]

                for t1 in times1:
                    for t2 in times2:
                        if abs(t1 - t2) < proximity_seconds:
                            warnings.append(
                                f"Schedules {s1.name!r} and {s2.name!r} have "
                                f"overlapping cron times for shared source {src!r}"
                            )
                            break
                    else:
                        continue
                    break

    return warnings


# ---------------------------------------------------------------------------
# Startup logging
# ---------------------------------------------------------------------------


def log_startup_checks(
    schedules: list[ScheduleConfig],
    source_names: set[str],
    project_root: Path,
) -> None:
    """Log INFO for unscheduled sources and WARNING for cloud conflicts."""
    if not schedules:
        logger.info("no_schedules_configured")
        return

    # Unscheduled sources
    scheduled_sources: set[str] = set()
    for sched in schedules:
        scheduled_sources.update(sched.sources)

    unscheduled = source_names - scheduled_sources
    if unscheduled:
        logger.info(
            "unscheduled_sources",
            sources=sorted(unscheduled),
        )

    # Cloud conflict check
    try:
        from dango.config.helpers import is_running_on_cloud

        if is_running_on_cloud():
            logger.warning(
                "cloud_schedule_conflict",
                message=(
                    "A cloud deployment is active. Local schedules may conflict "
                    "with cloud-side scheduling."
                ),
            )
    except Exception:  # noqa: BLE001
        logger.debug("cloud_config_check_failed", exc_info=True)


# ---------------------------------------------------------------------------
# Script support helpers
# ---------------------------------------------------------------------------


def _install_script_dependencies(project_root: Path) -> None:
    """Install script dependencies from ``scripts/requirements.txt`` if it exists.

    Uses ``pip install`` via subprocess. Never raises — warns on failure.
    """
    import subprocess
    import sys

    from dango.utils.stdio import utf8_stdio_env

    req_file = project_root / "scripts" / "requirements.txt"
    if not req_file.exists():
        return
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pip", "install", "-r", str(req_file)],
            env=utf8_stdio_env(),
            capture_output=True,
            text=True,
            timeout=120,
            encoding="utf-8",
            errors="replace",
        )
        if result.returncode != 0:
            logger.warning(
                "script_deps_install_failed",
                stderr=result.stderr.strip(),
            )
    except subprocess.TimeoutExpired:
        logger.warning("script_deps_install_timed_out")
    except Exception:  # noqa: BLE001
        logger.debug("script_deps_install_error", exc_info=True)


def _validate_script_path_for_schedule(script_path: str, project_root: Path) -> str | None:
    """Validate a script path at schedule activation time.

    Checks path traversal, file existence, and ``ast.parse()`` syntax.

    Returns an error message string on failure, or ``None`` on success.
    """
    import ast

    scripts_dir = (project_root / "scripts").resolve()
    script_full = (scripts_dir / script_path).resolve()

    # Prevent path traversal — path must be inside scripts/
    if not script_full.is_relative_to(scripts_dir):
        return f"Script path {script_path!r} escapes scripts/ directory"

    if not script_full.exists() or not script_full.is_file():
        return f"Script {script_path!r} not found in scripts/"

    # Syntax validation (does not execute code)
    try:
        source = script_full.read_text(encoding="utf-8")
        ast.parse(source)
    except SyntaxError as e:
        return f"Script {script_path!r} has syntax error: {e}"

    return None


# ---------------------------------------------------------------------------
# Reload
# ---------------------------------------------------------------------------


def compute_next_runs(sched: ScheduleConfig, count: int = 1) -> list[datetime]:
    """Next fire times (timezone-aware) using the same trigger reload_schedules() builds.

    Returns [] for a disabled schedule or an invalid cron/timezone. Never raises.
    """
    if not sched.enabled or count < 1:
        return []
    try:
        from apscheduler.triggers.cron import CronTrigger

        trigger_kwargs: dict[str, Any] = {}
        if sched.timezone:
            trigger_kwargs["timezone"] = sched.timezone
        trigger = CronTrigger.from_crontab(sched.cron, **trigger_kwargs)
        now = datetime.now(trigger.timezone)
        runs: list[datetime] = []
        previous: datetime | None = None
        for _ in range(count):
            nxt = trigger.get_next_fire_time(previous, previous or now)
            if nxt is None:
                break
            runs.append(nxt)
            previous = nxt
        return runs
    except Exception:  # noqa: BLE001 -- display helper, never raises
        return []


def reload_schedules(
    scheduler: SchedulerService,
    new_schedules: list[ScheduleConfig],
    project_root: Path,
) -> ReloadResult:
    """Diff running jobs against config and apply changes.

    Only touches jobs with the ``schedule:`` ID prefix.

    Returns a ``ReloadResult`` summarizing what changed.
    """
    from apscheduler.triggers.cron import CronTrigger

    from dango.platform.scheduling.jobs import (
        run_scheduled_dbt,
        run_scheduled_script,
        run_scheduled_sync,
    )

    # Collect current schedule jobs
    existing_jobs: dict[str, Any] = {}
    for job in scheduler.get_jobs():
        if job.id.startswith(_SCHEDULE_JOB_PREFIX):
            existing_jobs[job.id] = job

    # Build desired state from enabled schedules
    desired: dict[str, ScheduleConfig] = {}
    for sched in new_schedules:
        if sched.enabled:
            desired[get_schedule_job_id(sched.name)] = sched

    existing_ids = set(existing_jobs.keys())
    desired_ids = set(desired.keys())

    added: list[str] = []
    removed: list[str] = []
    updated: list[str] = []
    unchanged: list[str] = []

    # Remove jobs no longer in config
    for job_id in existing_ids - desired_ids:
        scheduler.remove_job(job_id)
        name = job_id.removeprefix(_SCHEDULE_JOB_PREFIX)
        removed.append(name)

    # Add or update
    for job_id, sched in desired.items():
        trigger_kwargs: dict[str, Any] = {}
        if sched.timezone:
            trigger_kwargs["timezone"] = sched.timezone
        trigger = CronTrigger.from_crontab(sched.cron, **trigger_kwargs)

        job_kwargs: dict[str, Any] = {
            "id": job_id,
            "name": sched.name,
        }
        if sched.misfire_grace_time is not None:
            job_kwargs["misfire_grace_time"] = sched.misfire_grace_time
        if sched.start_date is not None:
            job_kwargs["next_run_time"] = sched.start_date

        func: Any
        func_kwargs: dict[str, Any]
        if sched.type in (ScheduleType.SYNC, ScheduleType.SYNC_ONLY):
            func = run_scheduled_sync
            func_kwargs = {
                "schedule_name": sched.name,
                "sources": list(sched.sources),
                "project_root": str(project_root),
                "skip_dbt": sched.type == ScheduleType.SYNC_ONLY,
                "_timeout_minutes": sched.timeout_minutes,
            }
        elif sched.type == ScheduleType.SCRIPT:
            _install_script_dependencies(project_root)
            error = _validate_script_path_for_schedule(
                sched.script_path,  # type: ignore[arg-type]
                project_root,
            )
            if error:
                logger.warning(
                    "script_schedule_validation_failed",
                    schedule=sched.name,
                    error=error,
                )
                continue
            func = run_scheduled_script
            func_kwargs = {
                "schedule_name": sched.name,
                "script_path": sched.script_path,
                "project_root": str(project_root),
                "_timeout_minutes": sched.timeout_minutes,
            }
        else:
            func = run_scheduled_dbt
            func_kwargs = {
                "schedule_name": sched.name,
                "dbt_command": sched.dbt_command,
                "project_root": str(project_root),
                "_timeout_minutes": sched.timeout_minutes,
            }

        if job_id in existing_ids:
            # Check if trigger and kwargs actually changed before removing.
            # Removing and re-adding destroys APScheduler's stored next_run_time,
            # which prevents catch-up of missed jobs on restart.
            existing_job = existing_jobs[job_id]
            existing_trigger = existing_job.trigger
            trigger_changed = str(existing_trigger) != str(trigger) or str(
                getattr(existing_trigger, "timezone", None)
            ) != str(getattr(trigger, "timezone", None))

            # Compare every kwarg, the timeout too: the job runs with the timeout stored in its
            # own kwargs, so a changed timeout_minutes has to replace the stored job. A job stored
            # before the key existed has no timeout: that is "no value", so it is replaced once
            # when the schedule gives one. Replacing keeps next_run_time (below) and does not
            # touch a run that is already going.
            existing_kwargs = dict(getattr(existing_job, "kwargs", None) or {})
            existing_kwargs.setdefault("_timeout_minutes", None)
            kwargs_changed = existing_kwargs != func_kwargs
            legacy_script_timeout = (
                sched.type == ScheduleType.SCRIPT
                and "_timeout_minutes" not in (getattr(existing_job, "kwargs", None) or {})
            )
            kwargs_changed = kwargs_changed or legacy_script_timeout

            if trigger_changed or kwargs_changed:
                scheduler.remove_job(job_id)
                updated.append(sched.name)
                # If only kwargs changed (trigger stayed the same), preserve next_run_time.
                # If trigger also changed, remove it (the old fire time is no longer valid).
                if kwargs_changed and not trigger_changed:
                    job_kwargs["next_run_time"] = existing_job.next_run_time
                scheduler.add_job(func, trigger, kwargs=func_kwargs, **job_kwargs)
            else:
                unchanged.append(sched.name)
        else:
            added.append(sched.name)
            scheduler.add_job(func, trigger, kwargs=func_kwargs, **job_kwargs)

    return ReloadResult(
        added=added,
        updated=updated,
        removed=removed,
        unchanged=unchanged,
    )
