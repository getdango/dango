"""dango/cli/commands/schedule.py

Schedule management CLI commands (list, status, add, remove, enable, disable).
Operates directly on ``.dango/schedules.yml``.  Webhook subcommands in
``schedule_webhook.py``, registered via bottom-of-file import.
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any

import click
import yaml

from dango.cli import console
from dango.cli.utils import safe_confirm
from dango.logging import get_logger

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_SLUG_RE = re.compile(r"[a-z][a-z0-9_]*")

_FREQUENCY_CHOICES = [
    ("Every hour", "1h"),
    ("Every 2 hours", "2h"),
    ("Every 3 hours", "3h"),
    ("Every 4 hours", "4h"),
    ("Every 6 hours", "6h"),
    ("Every 8 hours", "8h"),
    ("Every 12 hours", "12h"),
    ("Daily", "daily"),
    ("Weekly", "weekly"),
    ("Weekdays (Mon–Fri)", "weekdays"),
    ("Select days...", "selectdays"),
    ("Custom cron", "custom"),
]

_TYPE_CHOICES = [
    ("Sync & Transform (recommended)", "sync"),
    ("Sync only (no transform)", "sync_only"),
    ("Transform only (dbt)", "dbt"),
    ("Script (custom Python)", "script"),
]

_DAY_CHOICES = [
    ("Monday", 1),
    ("Tuesday", 2),
    ("Wednesday", 3),
    ("Thursday", 4),
    ("Friday", 5),
    ("Saturday", 6),
    ("Sunday", 0),
]

_SCRIPT_TEMPLATE = '''\
"""scripts/{script_name}.py

Dango script — runs as a subprocess (scheduled or via Run Now in the Scripts tab).
"""
import os
from pathlib import Path

import duckdb

# Support both scheduled runs (DANGO_PROJECT_ROOT set) and manual runs
_env_root = os.environ.get("DANGO_PROJECT_ROOT")
project_root = Path(_env_root) if _env_root else Path(__file__).resolve().parent.parent

db_path = project_root / "data" / "warehouse.duckdb"

conn = duckdb.connect(str(db_path), read_only=True)
# TODO: add your queries here
# Example:
# rows = conn.sql("SELECT * FROM marts.my_table LIMIT 10").fetchall()
conn.close()
'''


def _load_schedules_yaml(project_root: Path) -> dict[str, Any]:
    """Load raw YAML from ``.dango/schedules.yml``, or empty dict if missing."""
    path = project_root / ".dango" / "schedules.yml"
    if not path.exists():
        return {}
    with open(path, encoding="utf-8") as f:
        data: dict[str, Any] = yaml.safe_load(f) or {}
    return data


def _save_schedules_yaml(project_root: Path, data: dict[str, Any]) -> None:
    """Atomic write via ``ConfigLoader.save_yaml()``.  Preserves both sections."""
    from dango.config.loader import ConfigLoader

    loader = ConfigLoader(project_root)
    loader.save_yaml(data, project_root / ".dango" / "schedules.yml")


def _schedules_lock(project_root: Path) -> Any:
    """The config lock: hold it from re-reading schedules.yml to saving it (never over a prompt)."""
    from dango.config.loader import ConfigLoader

    return ConfigLoader(project_root).config_lock()


def _find_schedule(schedules: list[dict[str, Any]], name: str) -> tuple[int, dict[str, Any]] | None:
    """Return (index, schedule_dict) for a schedule by name, or ``None``."""
    for i, sched in enumerate(schedules):
        if sched.get("name") == name:
            return i, sched
    return None


def _timing_schedule(sched: dict[str, Any]) -> Any:
    """Build a ScheduleConfig carrying only the timing fields (cron/timezone/enabled).

    Next-run computation depends only on those, so unrelated fields (e.g. a
    wizard preview with no sources yet) must not block it. Raises on an
    invalid cron or timezone.
    """
    from dango.config.schedules import ScheduleConfig, ScheduleType

    return ScheduleConfig(
        name="timing_preview",
        type=ScheduleType.SCRIPT,
        script_path="timing_preview.py",
        cron=sched.get("cron", ""),
        timezone=sched.get("timezone") or None,
        enabled=sched.get("enabled", True),
    )


def _next_run_datetimes(sched: dict[str, Any], count: int = 1) -> list[datetime]:
    """Next fire times (timezone-aware), honouring the schedule's timezone."""
    try:
        from dango.config.schedules import compute_next_runs

        return compute_next_runs(_timing_schedule(sched), count)
    except Exception:  # noqa: BLE001
        return []


def _get_next_run(sched: dict[str, Any]) -> str:
    """Next run time for a schedule dict, formatted in the schedule's timezone."""
    runs = _next_run_datetimes(sched, 1)
    return runs[0].strftime("%Y-%m-%d %H:%M %Z") if runs else "\u2014"


def _get_next_runs(sched: dict[str, Any], count: int = 3) -> list[str]:
    """Return next *count* run times as formatted strings."""
    return [r.strftime("%Y-%m-%d %H:%M %Z") for r in _next_run_datetimes(sched, count)]


def _query_scheduler_api(project_root: Path) -> dict[str, Any] | None:
    """Query THIS project's running web server for scheduler status.

    Returns the ``/api/internal/scheduler/status`` JSON, or ``None`` if this
    project's server is not running, is unreachable, or answers with a
    different ``project_root``.
    """
    try:
        import httpx

        from dango.cli.helpers.process_manager import is_project_server_running
        from dango.config.loader import ConfigLoader

        if not is_project_server_running(project_root):
            return None
        config = ConfigLoader(project_root).load_config()
        port = config.platform.port
        resp = httpx.get(f"http://localhost:{port}/api/internal/scheduler/status", timeout=3.0)
        if resp.status_code == 200:
            data: dict[str, Any] = resp.json()
            if data.get("project_root") == str(project_root.resolve()):
                return data
    except Exception:  # noqa: BLE001
        logger.debug("scheduler_api_query_failed", exc_info=True)
    return None


def _get_local_timezone() -> str:
    """Return the local IANA timezone name (e.g., 'America/New_York').

    Tries multiple detection methods:
    1. /etc/localtime symlink (macOS/Linux)
    2. tzinfo.key (Python 3.12+ or zoneinfo-backed runtimes)
    3. Falls back to "UTC"
    """
    import os
    import sys

    # Method 1: /etc/localtime symlink (macOS/Linux)
    try:
        link = os.readlink("/etc/localtime")
        if "zoneinfo/" in link:
            iana = link.split("zoneinfo/")[-1]
            if iana:
                return iana
    except (OSError, ValueError):  # noqa: BLE001
        pass

    # Method 1.5: Windows — try tzlocal (IANA names), then time.tzname
    if sys.platform == "win32":
        try:
            from tzlocal import get_localzone_name

            tz_name = get_localzone_name()
            if tz_name:
                return tz_name
        except Exception:  # noqa: BLE001
            pass
        try:
            import time as _time

            tz_name = _time.tzname[0]
            if tz_name:
                return tz_name
        except Exception:  # noqa: BLE001
            pass

    # Method 2: tzinfo.key (Python 3.12+)
    try:
        from datetime import datetime, timezone

        tz = datetime.now(timezone.utc).astimezone().tzinfo
        if tz is not None and hasattr(tz, "key"):
            return str(tz.key)
    except Exception:  # noqa: BLE001
        pass

    return "UTC"


def _build_hourly_hours(interval: int, start_hour: int) -> list[int]:
    """Compute run hours for an interval starting at *start_hour*."""
    return sorted(h % 24 for h in range(start_hour, start_hour + 24, interval))


def _build_cron_interactive(selection: str) -> str | None:
    """Prompt for time specifics based on frequency *selection* and return cron.

    Returns ``None`` if the user cancels a prompt.
    """
    import inquirer

    if selection == "custom":
        from croniter import croniter

        answers = inquirer.prompt(
            [
                inquirer.Text(
                    "cron",
                    message="Cron expression (5-part)",
                    validate=lambda _, x: croniter.is_valid(x),
                )
            ]
        )
        if answers is None:
            return None
        cron_val: str = answers["cron"]
        return cron_val

    if selection == "weekly":
        # Day → hour → minute (coarse to fine)
        answers = inquirer.prompt(
            [
                inquirer.List(
                    "day",
                    message="Day of week",
                    choices=[label for label, _ in _DAY_CHOICES],
                    default="Monday",
                )
            ]
        )
        if answers is None:
            return None
        day_num = dict(_DAY_CHOICES)[answers["day"]]

        answers = inquirer.prompt(
            [
                inquirer.Text(
                    "hour",
                    message="Hour (0-23)",
                    default="6",
                    validate=lambda _, x: x.isdigit() and 0 <= int(x) <= 23,
                )
            ]
        )
        if answers is None:
            return None
        hour = int(answers["hour"])

        answers = inquirer.prompt(
            [
                inquirer.Text(
                    "minute",
                    message="Minute (0-59)",
                    default="0",
                    validate=lambda _, x: x.isdigit() and 0 <= int(x) <= 59,
                )
            ]
        )
        if answers is None:
            return None
        minute = int(answers["minute"])
        return f"{minute} {hour} * * {day_num}"

    if selection == "daily":
        # Hour → minute
        answers = inquirer.prompt(
            [
                inquirer.Text(
                    "hour",
                    message="Hour (0-23)",
                    default="6",
                    validate=lambda _, x: x.isdigit() and 0 <= int(x) <= 23,
                )
            ]
        )
        if answers is None:
            return None
        hour = int(answers["hour"])

        answers = inquirer.prompt(
            [
                inquirer.Text(
                    "minute",
                    message="Minute (0-59)",
                    default="0",
                    validate=lambda _, x: x.isdigit() and 0 <= int(x) <= 59,
                )
            ]
        )
        if answers is None:
            return None
        minute = int(answers["minute"])
        return f"{minute} {hour} * * *"

    if selection == "weekdays":
        # Hour → minute (day-of-week fixed to 1-5)
        answers = inquirer.prompt(
            [
                inquirer.Text(
                    "hour",
                    message="Hour (0-23)",
                    default="6",
                    validate=lambda _, x: x.isdigit() and 0 <= int(x) <= 23,
                )
            ]
        )
        if answers is None:
            return None
        hour = int(answers["hour"])

        answers = inquirer.prompt(
            [
                inquirer.Text(
                    "minute",
                    message="Minute (0-59)",
                    default="0",
                    validate=lambda _, x: x.isdigit() and 0 <= int(x) <= 59,
                )
            ]
        )
        if answers is None:
            return None
        minute = int(answers["minute"])
        return f"{minute} {hour} * * 1-5"

    if selection == "selectdays":
        # Multi-select days → hour → minute
        answers = inquirer.prompt(
            [
                inquirer.Checkbox(
                    "days",
                    message="Select days (SPACE to toggle, ENTER to confirm)",
                    choices=[label for label, _ in _DAY_CHOICES],
                    default=["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"],
                )
            ]
        )
        if answers is None:
            return None
        selected_labels: list[str] = answers["days"]
        if not selected_labels:
            console.print("[red]Please select at least one day.[/red]")
            return None
        day_map = dict(_DAY_CHOICES)
        day_nums = sorted(day_map[label] for label in selected_labels)
        days_csv = ",".join(str(d) for d in day_nums)

        answers = inquirer.prompt(
            [
                inquirer.Text(
                    "hour",
                    message="Hour (0-23)",
                    default="6",
                    validate=lambda _, x: x.isdigit() and 0 <= int(x) <= 23,
                )
            ]
        )
        if answers is None:
            return None
        hour = int(answers["hour"])

        answers = inquirer.prompt(
            [
                inquirer.Text(
                    "minute",
                    message="Minute (0-59)",
                    default="0",
                    validate=lambda _, x: x.isdigit() and 0 <= int(x) <= 59,
                )
            ]
        )
        if answers is None:
            return None
        minute = int(answers["minute"])
        return f"{minute} {hour} * * {days_csv}"

    # Hourly intervals: 1h, 2h, 3h, 4h, 6h, 8h, 12h
    interval = int(selection.rstrip("h"))

    # Minute → start_hour (minute first since it applies to every run)
    answers = inquirer.prompt(
        [
            inquirer.Text(
                "minute",
                message="Minute (0-59)",
                default="0",
                validate=lambda _, x: x.isdigit() and 0 <= int(x) <= 59,
            )
        ]
    )
    if answers is None:
        return None
    minute = int(answers["minute"])

    # Every hour: just minute, no start_hour needed
    if interval == 1:
        return f"{minute} * * * *"

    # Prompt start hour
    answers = inquirer.prompt(
        [
            inquirer.Text(
                "start_hour",
                message=f"Start hour (0-23, runs every {interval}h from this hour)",
                default="0",
                validate=lambda _, x: x.isdigit() and 0 <= int(x) <= 23,
            )
        ]
    )
    if answers is None:
        return None
    start_hour = int(answers["start_hour"])

    hours = _build_hourly_hours(interval, start_hour)
    hours_csv = ",".join(str(h) for h in hours)
    console.print(f"  Runs at hours: {hours_csv}")
    return f"{minute} {hours_csv} * * *"


def _show_next_runs(cron_expr: str, timezone: str | None = None) -> None:
    """Print next 3 scheduled run times (in *timezone* when given)."""
    runs = _get_next_runs({"cron": cron_expr, "timezone": timezone}, 3)
    if runs:
        console.print("[dim]Next run times:[/dim]")
        for i, r in enumerate(runs, 1):
            console.print(f"  {i}. {r}")


def _get_configured_port(project_root: Path) -> int:
    """Read the web UI port from project config, defaulting to 8800."""
    try:
        from dango.config import ConfigLoader

        config = ConfigLoader(project_root).load_config()
        return config.platform.port
    except Exception:
        return 8800


def _try_reload_running_scheduler(project_root: Path) -> None:
    """Notify running server to reload schedules. Best-effort, never raises."""
    try:
        from dango.cli.helpers.process_manager import is_project_server_running

        port = _get_configured_port(project_root)
        if not is_project_server_running(project_root):
            console.print("[dim]Schedule will load on next `dango start`.[/dim]")
            return

        import requests

        resp = requests.post(
            f"http://localhost:{port}/api/internal/schedules/reload",
            headers={"X-Requested-With": "XMLHttpRequest"},
            timeout=5,
        )
        if resp.status_code == 200:
            console.print("[green]Scheduler reloaded.[/green]")
        else:
            console.print("[dim]Restart `dango start` to apply changes to running scheduler.[/dim]")
    except Exception:
        console.print("[dim]Restart `dango start` to apply changes to running scheduler.[/dim]")


def _toggle_schedule(ctx: click.Context, name: str, *, enable: bool) -> None:
    """Shared logic for enable/disable commands."""
    from dango.cli.utils import require_project_context

    project_root = require_project_context(ctx)
    action = "enabled" if enable else "disabled"
    with _schedules_lock(project_root):
        data = _load_schedules_yaml(project_root)
        schedules = data.get("schedules", [])

        result = _find_schedule(schedules, name)
        if result is None:
            console.print(f"[red]Error:[/red] Schedule '{name}' not found.")
            raise click.Abort()

        _, sched = result
        current = sched.get("enabled", True)

        if current == enable:
            console.print(f"[blue]Schedule '{name}' is already {action}.[/blue]")
            return

        sched["enabled"] = enable
        _save_schedules_yaml(project_root, data)
    console.print(f"[green]Schedule '{name}' {action}.[/green]")
    _try_reload_running_scheduler(project_root)


# ---------------------------------------------------------------------------
# Top-level group
# ---------------------------------------------------------------------------


@click.group()
@click.pass_context
def schedule(ctx: click.Context) -> None:
    """Manage data sync schedules.

    Configure when and how data sources are synchronized.
    """
    ctx.ensure_object(dict)


# ---------------------------------------------------------------------------
# schedule list
# ---------------------------------------------------------------------------


@schedule.command("list")
@click.pass_context
def schedule_list(ctx: click.Context) -> None:
    """List all configured schedules."""
    from dango.cli.utils import require_project_context

    project_root = require_project_context(ctx)
    data = _load_schedules_yaml(project_root)
    schedules = data.get("schedules", [])

    if not schedules:
        console.print(
            "[dim]No schedules configured.[/dim] Run [bold]dango schedule add[/bold] to create one."
        )
        return

    from rich.table import Table

    table = Table(title="Schedules")
    table.add_column("Name", style="bold", no_wrap=False)
    table.add_column("Type")
    table.add_column("Cron")
    table.add_column("Sources", no_wrap=False, overflow="fold")
    table.add_column("Enabled")
    table.add_column("Next Run")

    for sched in schedules:
        sources = sched.get("sources", [])
        enabled = sched.get("enabled", True)
        if sources:
            sources_str = ", ".join(sources)
        elif sched.get("type") == "script":
            sources_str = sched.get("script_path", "—")
        else:
            sources_str = "—"
        table.add_row(
            sched.get("name", "?"),
            sched.get("type", "sync"),
            sched.get("cron", "?"),
            sources_str,
            "[green]yes[/green]" if enabled else "[red]no[/red]",
            _get_next_run(sched) if enabled else "—",
        )

    console.print(table)


# ---------------------------------------------------------------------------
# schedule status
# ---------------------------------------------------------------------------


def _show_schedule_detail(project_root: Path, schedules: list[dict[str, Any]], name: str) -> None:
    """Show detailed status for a single schedule (BUG-041)."""
    result = _find_schedule(schedules, name)
    if result is None:
        console.print(f"[red]Error:[/red] Schedule '{name}' not found.")
        raise click.Abort()

    _, sched = result
    enabled = sched.get("enabled", True)

    console.print(f"[bold]Schedule:[/bold] {name}")
    console.print(f"  Type:     {sched.get('type', 'sync')}")
    console.print(f"  Cron:     {sched.get('cron', '?')}")
    console.print(f"  Enabled:  {'yes' if enabled else 'no'}")
    if sched.get("timezone"):
        console.print(f"  Timezone: {sched['timezone']}")
    if sched.get("sources"):
        console.print(f"  Sources:  {', '.join(sched['sources'])}")
    if sched.get("dbt_command"):
        console.print(f"  dbt cmd:  {sched['dbt_command']}")
    if sched.get("script_path"):
        console.print(f"  Script:   {sched['script_path']}")
    if sched.get("timeout_minutes") is not None:
        console.print(f"  Timeout:  {sched['timeout_minutes']} min")
    if sched.get("notify_on"):
        console.print(f"  Notify:   {', '.join(sched['notify_on'])}")

    # Scheduler loaded state (this project's running web server)
    sched_api = _query_scheduler_api(project_root)
    live_next: str | None = None
    if sched_api is not None:
        entry = next((e for e in sched_api.get("schedules", []) if e.get("name") == name), None)
        if not sched_api.get("running"):
            console.print("  Loaded:   [red]no[/red] (scheduler not running)")
        elif entry is not None and entry.get("loaded"):
            console.print("  Loaded:   [green]yes[/green] (scheduler running)")
            live_next = entry.get("next_run_time")
        else:
            console.print("  Loaded:   [red]no[/red] (not loaded in running scheduler)")

    # Next run
    if enabled:
        next_str = _get_next_run(sched)
        if live_next:
            try:
                from zoneinfo import ZoneInfo

                parsed = datetime.fromisoformat(live_next)
                if sched.get("timezone"):
                    parsed = parsed.astimezone(ZoneInfo(sched["timezone"]))
                else:
                    parsed = parsed.astimezone()
                next_str = parsed.strftime("%Y-%m-%d %H:%M %Z").strip()
            except (ValueError, KeyError, OSError):
                pass
        console.print(f"  Next run: {next_str}")

    # Recent history from scheduler.db
    from dango.platform.scheduling.history import get_scheduler_db_path

    db_path = get_scheduler_db_path(project_root)
    if db_path.exists():
        from dango.platform.scheduling.history import get_schedule_history

        runs, _total = get_schedule_history(db_path, name, limit=5)
        if runs:
            console.print("\n[bold]Recent runs:[/bold]")
            for run in runs:
                status = run.get("status", "?")
                started = run.get("started_at", "?")
                color = "green" if status == "success" else "red"
                console.print(f"  {started} — [{color}]{status}[/{color}]")
        else:
            console.print("\n[dim]No run history yet.[/dim]")
    else:
        console.print("\n[dim]No run history yet.[/dim]")


@schedule.command("status")
@click.argument("name", required=False, default=None)
@click.pass_context
def schedule_status(ctx: click.Context, name: str | None = None) -> None:
    """Show scheduler status overview, or details for a single schedule."""
    from dango.cli.utils import require_project_context

    project_root = require_project_context(ctx)
    data = _load_schedules_yaml(project_root)
    schedules = data.get("schedules", [])

    if not schedules:
        console.print(
            "[dim]No schedules configured.[/dim] Run [bold]dango schedule add[/bold] to create one."
        )
        return

    # Per-schedule detail mode (BUG-041)
    if name is not None:
        _show_schedule_detail(project_root, schedules, name)
        return

    # 1. Next scheduled run (earliest across enabled schedules, timezone-aware)
    earliest_name: str | None = None
    earliest_dt: datetime | None = None
    for sched in schedules:
        if not sched.get("enabled", True):
            continue
        runs = _next_run_datetimes(sched, 1)
        if runs and (earliest_dt is None or runs[0] < earliest_dt):
            earliest_dt = runs[0]
            earliest_name = sched.get("name", "?")

    if earliest_dt is not None:
        console.print(
            f"[bold]Next run:[/bold] {earliest_name} at {earliest_dt.strftime('%Y-%m-%d %H:%M %Z')}"
        )
    else:
        console.print("[bold]Next run:[/bold] [dim]no enabled schedules[/dim]")

    # 2. Last run (from scheduler.db if exists)
    from dango.platform.scheduling.history import get_scheduler_db_path

    db_path = get_scheduler_db_path(project_root)
    if db_path.exists():
        from dango.platform.scheduling.history import get_recent_history

        recent = get_recent_history(db_path, limit=1)
        if recent:
            last = recent[0]
            console.print(
                f"[bold]Last run:[/bold] {last.get('schedule_name', '?')} — "
                f"{last.get('status', '?')} at {last.get('started_at', '?')}"
            )
        else:
            console.print("[bold]Last run:[/bold] [dim]never[/dim]")
    else:
        console.print("[bold]Last run:[/bold] [dim]never[/dim]")

    # 3. Unscheduled sources
    try:
        from dango.config.loader import ConfigLoader

        loader = ConfigLoader(project_root)
        sources_cfg = loader.load_sources_config()
        all_sources = {s.name for s in sources_cfg.sources if s.enabled}
    except Exception:
        logger.debug("sources_config_load_failed")
        all_sources = set()

    scheduled_sources: set[str] = set()
    for sched in schedules:
        scheduled_sources.update(sched.get("sources", []))

    unscheduled = sorted(all_sources - scheduled_sources)
    if unscheduled:
        console.print(
            f"[bold]Unscheduled sources:[/bold] [yellow]{', '.join(unscheduled)}[/yellow]"
        )

    # 4. Validation warnings
    from dango.config.schedules import ScheduleConfig, validate_schedules

    try:
        sched_models = [ScheduleConfig(**s) for s in schedules]
        errors, warnings = validate_schedules(sched_models, all_sources)
        for e in errors:
            console.print(f"[red]Error:[/red] {e}")
        for w in warnings:
            console.print(f"[yellow]Warning:[/yellow] {w}")
    except Exception:
        logger.debug("schedule_validation_failed")

    # 5. Scheduler loaded state (query running web server)
    sched_api = _query_scheduler_api(project_root)
    if sched_api is not None:
        if sched_api.get("running"):
            yaml_enabled = sum(1 for s in schedules if s.get("enabled", True))
            loaded = sum(1 for e in sched_api.get("schedules", []) if e.get("loaded"))
            console.print(
                f"[bold]Scheduler:[/bold] [green]running[/green] "
                f"({yaml_enabled} schedule(s) enabled, {loaded} loaded)"
            )
        else:
            console.print("[bold]Scheduler:[/bold] [red]not running[/red]")


# ---------------------------------------------------------------------------
# schedule add (interactive wizard)
# ---------------------------------------------------------------------------


@schedule.command("add")
@click.pass_context
def schedule_add(ctx: click.Context) -> None:
    """Add a new schedule via interactive wizard."""
    import inquirer

    from dango.cli.utils import require_project_context

    project_root = require_project_context(ctx)
    data = _load_schedules_yaml(project_root)
    schedules = data.setdefault("schedules", [])
    existing_names = {s.get("name") for s in schedules}

    console.print("[dim]Press Ctrl+C at any time to cancel[/dim]\n")

    # 1. Name (validate after prompt to avoid per-keystroke flicker)
    console.print(
        "[dim]Format: lowercase, start with letter, only letters/digits/underscores[/dim]"
    )
    while True:
        answers = inquirer.prompt(
            [
                inquirer.Text(
                    "name",
                    message="Schedule name",
                ),
            ]
        )
        if answers is None:
            return
        name: str = answers["name"]
        if not _SLUG_RE.fullmatch(name):
            console.print(
                "[red]Invalid name.[/red] Must be lowercase, start with a letter, "
                "and contain only letters, digits, and underscores."
            )
            continue
        if name in existing_names:
            console.print(f"[red]Name '{name}' already exists.[/red] Choose a different name.")
            continue
        break

    # 2. Type (BUG-037: friendly labels, default to sync)
    type_labels = [label for label, _ in _TYPE_CHOICES]
    answers = inquirer.prompt([inquirer.List("type", message="Schedule type", choices=type_labels)])
    if answers is None:
        return
    sched_type: str = dict(_TYPE_CHOICES)[answers["type"]]

    # 3a. Sources (sync only) / 3b. dbt command / 3c. script path
    sources: list[str] = []
    dbt_command: str | None = None
    script_path: str | None = None
    timeout_minutes: int = 30
    if sched_type in ("sync", "sync_only"):
        try:
            from dango.config.loader import ConfigLoader

            loader = ConfigLoader(project_root)
            sources_cfg = loader.load_sources_config()
            available = [s.name for s in sources_cfg.sources if s.enabled]
        except Exception:
            available = []
        # BUG-038: auto-select if only one source
        if len(available) == 1:
            sources = [available[0]]
            console.print(f"[green]Auto-selected source: {available[0]}[/green]")
        elif available:
            while True:
                answers = inquirer.prompt(
                    [
                        inquirer.Checkbox(
                            "sources",
                            message="Select sources to sync (SPACE to toggle, ENTER to confirm)",
                            choices=available,
                        )
                    ]
                )
                if answers is None:
                    return
                sources = answers["sources"]
                if sources:
                    break
                console.print("[red]Please select at least one source.[/red]")
        if not sources:
            console.print("[red]Error:[/red] Sync schedules require at least one source.")
            raise click.Abort()
    elif sched_type == "script":
        # Discover .py files in scripts/ directory (reuses shared discovery)
        from dango.web.routes.scripts_helpers import _discover_scripts

        scripts = _discover_scripts(project_root)
        script_choices: list[tuple[str, str]] = [(s["name"], s["path"]) for s in scripts]

        if not script_choices:
            if safe_confirm(
                "No Python scripts found in scripts/ directory. Create a starter script?",
                default=True,
            ):
                name_answers = inquirer.prompt(
                    [
                        inquirer.Text(
                            "script_name",
                            message="Script filename",
                            default="my_report.py",
                            validate=lambda _, x: (
                                x.endswith(".py")
                                and x not in ("__init__.py",)
                                and not x.startswith((".", "_"))
                            ),
                        )
                    ]
                )
                if name_answers is None:
                    return
                script_name = name_answers["script_name"]
                scripts_dir_path = project_root / "scripts"
                scripts_dir_path.mkdir(parents=True, exist_ok=True)
                script_full = scripts_dir_path / script_name
                if script_full.exists():
                    console.print(f"[red]scripts/{script_name} already exists.[/red]")
                    raise click.Abort()
                script_full.write_text(
                    _SCRIPT_TEMPLATE.format(script_name=Path(script_name).stem),
                    encoding="utf-8",
                    newline="\n",
                )
                console.print(f"[green]✓ Created scripts/{script_name}[/green]")
                script_path = script_name
            else:
                console.print(
                    "[red]No Python scripts found in scripts/ directory.[/red] Add a .py file first."
                )
                raise click.Abort()
        else:
            answers = inquirer.prompt(
                [
                    inquirer.List(
                        "script_path",
                        message="Select a script to run",
                        choices=[label for label, _ in script_choices],
                    )
                ]
            )
            if answers is None:
                return
            script_path = answers["script_path"]

        # Timeout prompt
        answers = inquirer.prompt(
            [
                inquirer.Text(
                    "timeout_minutes",
                    message="Timeout (minutes)",
                    default="30",
                    validate=lambda _, x: x.isdigit() and int(x) > 0,
                )
            ]
        )
        if answers is None:
            return
        timeout_minutes = int(answers["timeout_minutes"])
    else:
        answers = inquirer.prompt(
            [
                inquirer.Text(
                    "dbt_command",
                    message="dbt command (e.g., run +model+, run --select tag:daily)",
                    default="run",
                )
            ]
        )
        if answers is None:
            return
        dbt_command = answers["dbt_command"]

    # 4. Frequency (BUG-039: time customization with preview)
    freq_labels = [label for label, _ in _FREQUENCY_CHOICES]
    answers = inquirer.prompt(
        [inquirer.List("frequency", message="Run frequency", choices=freq_labels)]
    )
    if answers is None:
        return
    selection: str = dict(_FREQUENCY_CHOICES)[answers["frequency"]]

    cron = _build_cron_interactive(selection)
    if cron is None:
        return

    # 5. Timezone
    from zoneinfo import available_timezones

    valid_zones = available_timezones()
    answers = inquirer.prompt(
        [inquirer.Text("timezone", message="Timezone", default=_get_local_timezone())]
    )
    if answers is None:
        return
    timezone_str: str = answers["timezone"]

    while timezone_str not in valid_zones:
        console.print(f"[red]Invalid timezone: '{timezone_str}'[/red]")
        console.print(
            "[dim]Examples: US/Eastern, US/Pacific, Europe/London, Asia/Singapore, UTC[/dim]"
        )
        answers = inquirer.prompt([inquirer.Text("timezone", message="Timezone", default="UTC")])
        if answers is None:
            return
        timezone_str = answers["timezone"]

    _show_next_runs(cron, timezone_str)

    # 6. Notify on (BUG-040: skip if no webhooks configured)
    notify_on: list[str] = []
    try:
        from dango.platform.notifications.webhook import load_notification_config

        notif_cfg = load_notification_config(project_root)
        has_webhooks = notif_cfg is not None and len(notif_cfg.webhooks) > 0
    except Exception:
        has_webhooks = False

    if has_webhooks:
        answers = inquirer.prompt(
            [
                inquirer.Checkbox(
                    "notify_on",
                    message="Notify on (select events)",
                    choices=["failure", "success", "stale"],
                    default=["failure", "success", "stale"],
                )
            ]
        )
        if answers is None:
            return
        notify_on = answers["notify_on"]
    else:
        console.print(
            "[dim]Tip: Configure webhooks in .dango/schedules.yml to receive schedule alerts[/dim]"
        )

    # Build + save
    entry: dict[str, Any] = {
        "name": name,
        "type": sched_type,
        "cron": cron,
        "enabled": True,
        "timezone": timezone_str,
    }
    if sources:
        entry["sources"] = sources
    if dbt_command:
        entry["dbt_command"] = dbt_command
    if sched_type == "script":
        entry["script_path"] = script_path
        entry["timeout_minutes"] = timeout_minutes
    if notify_on:
        entry["notify_on"] = notify_on

    console.print()
    console.print("[bold]Schedule summary:[/bold]")
    console.print(f"  Name: {name}  Type: {sched_type}  Cron: {cron}")
    if sources:
        console.print(f"  Sources: {', '.join(sources)}")
    if dbt_command:
        console.print(f"  dbt cmd: {dbt_command}")
    if sched_type == "script":
        console.print(f"  Script:  {script_path}")
        console.print(f"  Timeout: {timeout_minutes} min")
    console.print(f"  Timezone: {timezone_str}")
    if notify_on:
        console.print(f"  Notify on: {', '.join(notify_on)}")
    console.print()

    # Read again under the lock: another command may have saved since the prompts began
    with _schedules_lock(project_root):
        data = _load_schedules_yaml(project_root)
        schedules = data.setdefault("schedules", [])
        if _find_schedule(schedules, name) is not None:
            console.print(f"[red]Error:[/red] Schedule '{name}' already exists.")
            raise click.Abort()
        schedules.append(entry)
        _save_schedules_yaml(project_root, data)
    console.print(f"[green]Schedule '{name}' added.[/green]")
    _try_reload_running_scheduler(project_root)


# ---------------------------------------------------------------------------
# schedule remove
# ---------------------------------------------------------------------------


@schedule.command("remove")
@click.argument("name")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation prompt.")
@click.pass_context
def schedule_remove(ctx: click.Context, name: str, yes: bool) -> None:
    """Remove a schedule by name."""
    from dango.cli.utils import require_project_context

    project_root = require_project_context(ctx)
    data = _load_schedules_yaml(project_root)
    schedules = data.get("schedules", [])

    result = _find_schedule(schedules, name)
    if result is None:
        console.print(f"[red]Error:[/red] Schedule '{name}' not found.")
        raise click.Abort()

    idx, sched = result
    console.print(f"Schedule: [bold]{name}[/bold]")
    console.print(f"  Type: {sched.get('type', 'sync')}  Cron: {sched.get('cron', '?')}")

    if not yes:
        if not safe_confirm("Remove this schedule?"):
            console.print("[dim]Cancelled.[/dim]")
            return

    # Read again under the lock: another command may have saved since the question
    with _schedules_lock(project_root):
        data = _load_schedules_yaml(project_root)
        schedules = data.get("schedules", [])
        found = _find_schedule(schedules, name)
        if found is None:
            console.print(f"[red]Error:[/red] Schedule '{name}' not found.")
            raise click.Abort()
        schedules.pop(found[0])
        data["schedules"] = schedules
        _save_schedules_yaml(project_root, data)
    console.print(f"[green]Schedule '{name}' removed.[/green]")
    _try_reload_running_scheduler(project_root)


# ---------------------------------------------------------------------------
# schedule enable / disable
# ---------------------------------------------------------------------------


@schedule.command("enable")
@click.argument("name")
@click.pass_context
def schedule_enable(ctx: click.Context, name: str) -> None:
    """Enable a disabled schedule."""
    _toggle_schedule(ctx, name, enable=True)


@schedule.command("disable")
@click.argument("name")
@click.pass_context
def schedule_disable(ctx: click.Context, name: str) -> None:
    """Disable an active schedule."""
    _toggle_schedule(ctx, name, enable=False)


# ---------------------------------------------------------------------------
# schedule reload
# ---------------------------------------------------------------------------


@schedule.command("reload")
@click.pass_context
def schedule_reload(ctx: click.Context) -> None:
    """Reload schedules from .dango/schedules.yml into the running scheduler.

    Use after manually editing .dango/schedules.yml to apply changes without restarting dango.
    """
    from dango.cli.utils import require_project_context

    project_root = require_project_context(ctx)
    _try_reload_running_scheduler(project_root)


# ---------------------------------------------------------------------------
# Webhook subgroup shell + cross-file registration
# ---------------------------------------------------------------------------


@schedule.group()
@click.pass_context
def webhook(ctx: click.Context) -> None:
    """Manage webhook notifications for schedules."""
    ctx.ensure_object(dict)


# Register webhook subcommands from separate module (follows remote.py pattern)
import dango.cli.commands.schedule_webhook as _schedule_webhook  # noqa: E402, F401
