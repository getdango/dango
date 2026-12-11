"""dango/cli/commands/remote_sync.py

Remote sync command: trigger data syncs on a cloud server via SSH.

Registered on the ``remote`` group defined in ``remote.py`` via a
``@remote.command()`` decorator.  The parent module triggers registration
by importing this module at the bottom of ``remote.py``.
"""

from __future__ import annotations

import json
import shlex
from typing import Any

import click
from rich.markup import escape
from rich.status import Status

from dango.cli import console
from dango.cli.commands.remote import remote
from dango.cli.commands.remote_mgmt import _VENV_PYTHON

_PROJECT_ROOT = "/srv/dango/project"
# Environment dango.service gives the web and scheduled syncs: dlt state under the project,
# and logging/config rooted at the project even though SSH-launched commands start from /.
SERVICE_ENV = f"env DANGO_CLOUD_MODE=true DANGO_PROJECT_ROOT={_PROJECT_ROOT} DLT_DATA_DIR={_PROJECT_ROOT}/.dlt"
# How the server's result line starts (``sync_trigger`` prints ``json.dumps(result)``).
_RESULT_PREFIX = '{"record_id": '
OUTCOME_UNKNOWN = (
    "outcome unknown: no sync result was received from the server. The sync may have "
    "completed, failed or still be running. Check the source's sync history on the server "
    "before running it again."
)


def server_sync_command(payload: dict[str, object]) -> str:
    """The server command of a remote sync (CLI and MCP), to run from ``/``.

    As the dango user (not root), isolated (-I): root never enters or imports from the
    dango-owned project directory. DANGO_CLOUD_MODE makes sync_trigger stop Metabase before
    writing; the project root is in the payload. The client cannot stop the sync (closing the
    connection does not), so the server limits it: ``timeout`` runs right before the sync, as the
    same user, and stops its whole process group at the limit (``sync_deadline``).
    """
    from dango.platform.sync_deadline import server_limit_prefix

    return (
        f"runuser -u dango -- {server_limit_prefix()} {SERVICE_ENV}"
        f" {_VENV_PYTHON} -m dango.platform.scheduling.sync_trigger"
        f" {shlex.quote(json.dumps(payload))}"
    )


def stopped_at_server_limit(exit_code: Any) -> str | None:
    """Why the sync ended, when *exit_code* says the server limit stopped it; else None."""
    from dango.platform.sync_deadline import SERVER_LIMIT_EXIT_CODE, server_limit_message

    return server_limit_message() if exit_code == SERVER_LIMIT_EXIT_CODE else None


def killed_on_server(exit_code: Any) -> str | None:
    """What a kill on the server can mean (the limit's, or another), when *exit_code* is one."""
    from dango.platform.sync_deadline import SERVER_KILLED_EXIT_CODE, server_killed_hint

    return server_killed_hint() if exit_code == SERVER_KILLED_EXIT_CODE else None


def _as_result(text: str) -> dict[str, Any] | None:
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) and isinstance(data.get("status"), str) else None


def read_sync_result(stdout: str) -> tuple[dict[str, Any] | None, str]:
    """Return the result the server printed (``None`` if unreadable) and its other output.

    The sync prints its own progress to the same stream, so the result is the last result
    line, which can follow unfinished text on that line. Output that is one JSON object with
    a status and nothing else is also a result.
    """
    data = _as_result(stdout.strip())
    if data is not None:
        return data, ""
    lines = stdout.split("\n")
    for index in range(len(lines) - 1, -1, -1):
        start = lines[index].rfind(_RESULT_PREFIX)
        if start < 0:
            continue
        data = _as_result(lines[index][start:])
        if data is not None and "duration_seconds" in data:
            lines[index] = lines[index][:start]
            return data, "\n".join(lines).strip()
    return None, stdout.strip()


def _print_unknown(source: str) -> None:
    console.print(
        f"[yellow]Sync {OUTCOME_UNKNOWN}[/yellow] (source: {escape(source)})", highlight=False
    )


def _report_result(source: str, result: Any) -> None:
    """Print the outcome of a waited-for sync; exit 1 unless the server reported success."""
    stdout = (result.stdout or "").strip()
    # A command that ended with an error status has no result to trust.
    data, other = read_sync_result(stdout) if result.success else (None, stdout)
    if other:
        click.echo(other)  # server text, printed as it is (no Rich markup)

    limit = stopped_at_server_limit(getattr(result, "exit_code", None))
    if not result.success and limit is not None:
        console.print(f"[red]Sync failed[/red] for [bold]{escape(source)}[/bold]: {escape(limit)}")
        raise SystemExit(1)

    status = data["status"] if data is not None else None
    if data is not None and status == "success":
        duration = data.get("duration_seconds", 0)
        console.print(
            f"[green]Sync completed[/green] for [bold]{escape(source)}[/bold] in {duration}s."
        )
        return
    if data is not None and status == "failed":
        error = data.get("error", "Unknown error")
        console.print(
            f"[red]Sync failed[/red] for [bold]{escape(source)}[/bold]: {escape(str(error))}"
        )
        raise SystemExit(1)

    stderr = (result.stderr or "").strip()
    if stderr and (not result.success or not stdout):
        console.print(f"[red]Error:[/red] {escape(stderr)}")
    _print_unknown(source)
    killed = None if result.success else killed_on_server(getattr(result, "exit_code", None))
    if killed is not None:
        console.print(escape(killed), highlight=False)
    raise SystemExit(1)


@remote.command("sync")
@click.argument("source")
@click.option("--full-refresh", is_flag=True, help="Run a full refresh sync.")
@click.option(
    "--backfill",
    default=None,
    help="Backfill duration (e.g. 7d, 2w, 1m).",
)
@click.option(
    "--wait",
    is_flag=True,
    help="Wait for sync to complete and show result.",
)
@click.pass_context
def remote_sync(
    ctx: click.Context,
    source: str,
    full_refresh: bool,
    backfill: str | None,
    wait: bool,
) -> None:
    """Trigger a data sync on the remote cloud server.

    Runs the sync via SSH using the server's Python venv and Dango
    installation. With ``--wait`` the exit status is 0 only when the server reports a
    successful sync; it is 1 for a failed sync and when no result is received.

    Examples:

      dango remote sync my_source

      dango remote sync my_source --full-refresh --wait

      dango remote sync my_source --backfill 7d --wait
    """
    from dango.cli.commands.remote_mgmt import (
        _load_cloud_config_with_ip,
        _make_ssh_manager,
    )
    from dango.exceptions import CloudSSHError
    from dango.platform.cloud.remote_launch import build_background_launch
    from dango.validation import parse_backfill_duration

    # Validate backfill locally before SSH
    backfill_days: int | None = None
    if backfill is not None:
        try:
            backfill_days = parse_backfill_duration(backfill)
        except ValueError as exc:
            console.print(f"[red]Error:[/red] {escape(str(exc))}")
            raise SystemExit(1) from None

    cloud_cfg, project_root = _load_cloud_config_with_ip(ctx)
    ssh = _make_ssh_manager(cloud_cfg, project_root)

    try:
        ssh.connect(cloud_cfg.droplet_ip)
    except Exception as exc:
        console.print(f"[red]Error:[/red] Failed to connect to server: {escape(str(exc))}")
        raise SystemExit(1) from exc

    # Build the JSON payload for the server-side runner
    payload: dict[str, object] = {
        "sources": [source],
        "full_refresh": full_refresh,
        "project_root": _PROJECT_ROOT,
    }
    if backfill_days is not None:
        payload["backfill_days"] = backfill_days

    sudo_cmd = server_sync_command(payload)
    cmd = f"cd / && {sudo_cmd}"
    from dango.platform.sync_deadline import client_wait_seconds

    try:
        if wait:
            with Status(f"Syncing [bold]{source}[/bold]...", console=console):
                result = ssh.exec_command(cmd, timeout=client_wait_seconds(), check=False)
            _report_result(source, result)
        else:
            # Fire-and-forget: only the sync command is backgrounded; the directory check
            # and a short liveness check run in the foreground (see remote_launch).
            script = build_background_launch("/", sudo_cmd)
            result = ssh.exec_command(f"sh -c {shlex.quote(script)}", timeout=30, check=False)
            if not result.success:
                stderr = result.stderr.strip() if result.stderr else "Could not start sync"
                console.print(f"[red]Error:[/red] {escape(stderr)}")
                raise SystemExit(1)
            console.print(
                f"[green]Sync triggered[/green] for [bold]{source}[/bold] "
                f"(running in background on server)."
            )
    except CloudSSHError as exc:
        console.print(f"[red]Error:[/red] SSH command failed: {escape(str(exc))}")
        if wait:
            _print_unknown(source)
        raise SystemExit(1) from exc
    finally:
        ssh.disconnect()
