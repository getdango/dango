"""dango/cli/commands/deploy.py

Deploy group and destroy command for Dango cloud deployments.

Command hierarchy::

    dango deploy                        — Interactive deployment wizard (default)
    dango deploy --reconnect            — Reconnect to existing server
    dango deploy --byos --server-ip X   — Deploy to your own server
    dango deploy destroy                — Tear down cloud infrastructure
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, NoReturn

import click
from rich.markup import escape

from dango.cli import console
from dango.cli.commands import backup_notices

# ---------------------------------------------------------------------------
# Top-level group
# ---------------------------------------------------------------------------


@click.group(invoke_without_command=True)
@click.option("--non-interactive", is_flag=True, help="Non-interactive mode (requires flags/env).")
@click.option("--reconnect", is_flag=True, help="Reconnect to an existing server.")
@click.option("--ip", type=str, default=None, help="Server IP for --reconnect.")
@click.option("--region", type=str, default=None, help="DO region slug.")
@click.option("--size", type=str, default=None, help="Droplet size slug.")
@click.option("--domain", type=str, default=None, help="Custom domain for HTTPS.")
@click.option("--admin-email", type=str, default=None, help="Admin user email.")
@click.option(
    "--admin-password", type=str, default=None, help="Admin password (or DANGO_ADMIN_PASSWORD env)."
)
@click.option("--skip-backups", is_flag=True, help="Skip automated backup setup.")
@click.option("--byos", is_flag=True, help="Deploy to an existing server (any provider).")
@click.option("--server-ip", type=str, default=None, help="Server IP/hostname for --byos.")
@click.option("--ssh-user", type=str, default="root", help="SSH user for --byos.")
@click.option("--ssh-key", type=str, default=None, help="SSH key path for --byos.")
@click.option(
    "--allow-ip",
    "allow_ip",
    multiple=True,
    help="Without --domain: restrict ports 80/443 to this IPv4 address or CIDR (repeatable).",
)
@click.option(
    "--accept-http-exposure",
    is_flag=True,
    help="Without --domain: deploy over plain HTTP with the web ports open to the internet.",
)
@click.pass_context
def deploy(  # noqa: PLR0913
    ctx: click.Context,
    non_interactive: bool,
    reconnect: bool,
    ip: str | None,
    region: str | None,
    size: str | None,
    domain: str | None,
    admin_email: str | None,
    admin_password: str | None,
    skip_backups: bool,
    byos: bool,
    server_ip: str | None,
    ssh_user: str,
    ssh_key: str | None,
    allow_ip: tuple[str, ...],
    accept_http_exposure: bool,
) -> None:
    """Deploy and manage Dango cloud infrastructure.

    Run without a subcommand to start the interactive deployment wizard.

    \b
    Examples:
      dango deploy                              Interactive wizard
      dango deploy --non-interactive            All params via flags/env (DO)
      dango deploy --non-interactive --allow-ip 203.0.113.7
                                                No domain: restrict web access
      dango deploy --reconnect --ip X           Reconnect to existing server
      dango deploy --byos --server-ip X         Deploy to your own server
      dango deploy destroy                      Tear down cloud infrastructure
    """
    ctx.ensure_object(dict)

    if ctx.invoked_subcommand is not None:
        return

    from dango.cli.utils import require_project_context, require_push_platform

    project_root: Path = require_project_context(ctx)
    if not reconnect:
        require_push_platform()  # native Windows: refuse before any key or server is made

    # --- Existing deployment guard ---
    if not reconnect:
        from dango.config.loader import ConfigLoader

        loader = ConfigLoader(project_root)
        cloud_cfg = loader.load_cloud_config()
        if cloud_cfg is not None and cloud_cfg.droplet_ip is not None:
            console.print(
                "[yellow]A cloud deployment already exists.[/yellow] "
                "Did you mean [bold]dango remote push[/bold]?"
            )
            console.print("  To destroy and redeploy: [bold]dango deploy destroy[/bold] first.")
            raise SystemExit(1)

    # --- Reconnect mode ---
    if reconnect:
        _handle_reconnect(project_root, ip)
        return

    # --- BYOS non-interactive mode ---
    if byos:
        _handle_byos(
            project_root,
            server_ip=server_ip,
            ssh_user=ssh_user,
            ssh_key=ssh_key,
            domain=domain,
            admin_email=admin_email,
            admin_password=admin_password,
            allow_ip=allow_ip,
            accept_http_exposure=accept_http_exposure,
        )
        return

    # --- Non-interactive DO mode ---
    if non_interactive:
        from dango.cli.commands.orphan_notice import warn_untracked_droplets

        warn_untracked_droplets(project_root)
        _handle_do_deploy(
            project_root,
            region=region,
            size=size,
            domain=domain,
            admin_email=admin_email,
            admin_password=admin_password,
            skip_backups=skip_backups,
            allow_ip=allow_ip,
            accept_http_exposure=accept_http_exposure,
        )
        return

    # --- Interactive mode: provider selection ---
    console.print("\n[bold]Select deployment provider:[/bold]\n")
    console.print("  1. DigitalOcean (automated provisioning)")
    console.print("  2. I already have a server (any cloud provider)\n")

    choice = click.prompt("  Choice", default="1", show_default=True)

    from dango.cli.commands.deploy_wizard import resolve_exposure_flags

    # Flags given here pre-answer the wizard's web-access question.
    preset_ips, preset_ack = resolve_exposure_flags(
        domain=domain,
        allow_ip=allow_ip,
        accept_http_exposure=accept_http_exposure,
        byos=choice == "2",
        require=False,
    )

    if choice == "2":
        from dango.cli.commands.deploy_provision import run_byos_setup
        from dango.cli.commands.deploy_wizard import run_byos_wizard

        byos_config = run_byos_wizard(project_root, accept_http_exposure=preset_ack, domain=domain)
        try:
            byos_result = run_byos_setup(project_root, byos_config)
        except Exception:
            raise SystemExit(1) from None

        _print_byos_success(byos_result, byos_config)
    else:
        from dango.cli.commands.deploy_wizard import run_wizard
        from dango.cli.commands.orphan_notice import warn_untracked_droplets

        warn_untracked_droplets(project_root)
        wizard_config = run_wizard(
            project_root, allowed_ips=preset_ips, accept_http_exposure=preset_ack, domain=domain
        )
        _handle_do_deploy_with_config(project_root, wizard_config)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _handle_reconnect(project_root: Path, ip: str | None) -> None:
    """Reconnect to an existing Dango server and write cloud.yml."""
    from dango.config.loader import ConfigLoader
    from dango.config.models import CloudConfig
    from dango.exceptions import CloudProvisioningError
    from dango.platform.cloud.project_files import read_project_file
    from dango.platform.cloud.ssh import SSHManager

    if not ip:
        console.print("[red]Error:[/red] --ip is required with --reconnect.")
        raise SystemExit(1)

    key_path = project_root / ".dango" / "cloud_key"
    if not key_path.exists():
        console.print(f"[red]Error:[/red] SSH key not found at {key_path}")
        console.print("  Cannot reconnect without the original SSH key.")
        raise SystemExit(1)

    ssh = SSHManager(key_path=key_path)
    try:
        ssh.connect(ip, username="root")
    except Exception as exc:
        console.print(f"[red]Error:[/red] SSH connection failed: {escape(str(exc))}")
        raise SystemExit(1) from exc

    try:
        try:
            project_yml = read_project_file(ssh, "/srv/dango/project/.dango/project.yml")
        except CloudProvisioningError as exc:
            console.print(
                "[red]Error:[/red] Server is not a Dango deployment or the project file "
                f"is unreadable: {escape(str(exc))}"
            )
            raise SystemExit(1) from exc
        head = "\n".join(project_yml.splitlines()[:5])
        if not head.strip():
            console.print("[red]Error:[/red] Server does not appear to be a Dango deployment.")
            raise SystemExit(1)
    finally:
        ssh.disconnect()

    # Write minimal cloud.yml
    loader = ConfigLoader(project_root)
    config = CloudConfig(droplet_ip=ip)
    loader.save_cloud_config(config)

    console.print(f"[green]Reconnected[/green] to server at {ip}.")
    console.print("  Run [bold]dango remote status[/bold] for details.")


def _handle_byos(
    project_root: Path,
    *,
    server_ip: str | None,
    ssh_user: str,
    ssh_key: str | None,
    domain: str | None,
    admin_email: str | None,
    admin_password: str | None,
    allow_ip: tuple[str, ...] = (),
    accept_http_exposure: bool = False,
) -> None:
    """Run BYOS deployment (non-interactive via --byos flag)."""
    from dango.cli.commands.deploy_provision import run_byos_setup
    from dango.cli.commands.deploy_wizard import run_byos_non_interactive

    config = run_byos_non_interactive(
        project_root,
        server_ip=server_ip,
        ssh_user=ssh_user,
        ssh_key_path=ssh_key,
        domain=domain,
        admin_email=admin_email,
        admin_password=admin_password,
        allow_ip=allow_ip,
        accept_http_exposure=accept_http_exposure,
    )

    try:
        result = run_byos_setup(project_root, config, non_interactive=True)
    except Exception:
        raise SystemExit(1) from None

    _print_byos_success(result, config)


def _handle_do_deploy(
    project_root: Path,
    *,
    region: str | None,
    size: str | None,
    domain: str | None,
    admin_email: str | None,
    admin_password: str | None,
    skip_backups: bool,
    allow_ip: tuple[str, ...] = (),
    accept_http_exposure: bool = False,
) -> None:
    """Run DO deployment (non-interactive mode)."""
    from dango.cli.commands.deploy_wizard import run_non_interactive

    config = run_non_interactive(
        project_root,
        region=region,
        size=size,
        domain=domain,
        admin_email=admin_email,
        admin_password=admin_password,
        skip_backups=skip_backups,
        allow_ip=allow_ip,
        accept_http_exposure=accept_http_exposure,
    )
    _handle_do_deploy_with_config(project_root, config, non_interactive=True)


def _handle_do_deploy_with_config(
    project_root: Path,
    config: Any,
    *,
    non_interactive: bool = False,
) -> None:
    """Execute DO provisioning with a completed WizardConfig."""
    from dango.cli.commands.deploy_provision import run_provisioning

    try:
        result = run_provisioning(project_root, config, non_interactive=non_interactive)
    except Exception:
        raise SystemExit(1) from None

    _print_deploy_success(
        url=result.url,
        ip=result.droplet_ip,
        admin_email=config.admin_email,
        admin_password=result.admin_password,
        warnings=result.warnings,
        domain=config.domain,
        backup_enabled=bool(
            config.enable_backups and config.spaces_access_key and config.spaces_secret_key
        ),
        allowed_ips=list(result.allowed_ips),
    )


def _print_byos_success(result: Any, config: Any) -> None:
    """Print BYOS deployment success output."""
    _print_deploy_success(
        url=result.url,
        ip=result.server_ip,
        admin_email=config.admin_email,
        admin_password=result.admin_password,
        warnings=result.warnings,
        domain=config.domain,
        backup_enabled=False,
        byos=True,
    )


def _print_deploy_success(
    *,
    url: str,
    ip: str,
    admin_email: str,
    admin_password: str = "",
    warnings: list[str],
    domain: str | None = None,
    backup_enabled: bool = False,
    allowed_ips: list[str] | None = None,
    byos: bool = False,
) -> None:
    """Print deployment success output (shared by DO and BYOS paths)."""
    console.print("\n[bold green]Deployment complete![/bold green]")
    console.print(f"  URL:      {url}")
    console.print(f"  IP:       {ip}")
    console.print(f"  Admin:    {admin_email}")
    if admin_password:
        console.print(f"  Password: {admin_password}")
        console.print("  [dim]Save this password — it will not be shown again.[/dim]")
    if domain:
        console.print(f"\n  [bold]DNS setup:[/bold] Point an A record for {domain} to {ip}")
        console.print(
            "  Do this first: HTTPS needs the name to resolve. If HTTPS is still down some "
            "minutes after it does (Caddy backs off after failed certificate attempts, up to "
            "30 minutes), run [bold]dango remote ssh[/bold] and on the server, as root: "
            "[bold]systemctl restart caddy[/bold]"
        )
    if backup_enabled:
        console.print(
            "\n  [bold]Backups:[/bold] Enabled (daily at 02:00 UTC to Spaces). "
            "Run [bold]dango remote backup download[/bold] to save a local copy."
        )
    elif byos:
        console.print()
        for number, text in enumerate(backup_notices.byos_deploy_notice_lines()):
            style = "yellow" if number == 0 else "dim"
            console.print(f"  [{style}]{escape(text)}[/{style}]", highlight=False, soft_wrap=True)
        console.print("  See https://docs.getdango.dev/deployment/backups for BYOS backup options.")
    else:
        console.print(
            "\n  [yellow]Backups:[/yellow] Not configured. Backups are stored on this "
            "server only — if the server is lost, so are your backups. "
            "Add Spaces keys with [bold]dango remote backup enable[/bold]."
        )
    if warnings:
        for w in warnings:
            console.print(f"  [yellow]Warning:[/yellow] {w}")
    console.print("\n  Next: Visit the URL above and log in with your admin credentials.")
    console.print("  Sync your data sources from the Sources page.")
    if not domain:
        _print_http_only_block(allowed_ips or [], byos=byos)

    import webbrowser

    webbrowser.open(url)


def _print_http_only_block(allowed_ips: list[str], *, byos: bool) -> None:
    """State the exposure of a deploy without a domain (plain HTTP)."""
    if allowed_ips:
        access = f"restricted to {', '.join(allowed_ips)}"
    elif byos:
        access = "OPEN to the internet unless your own firewall restricts ports 80/443"
    else:
        access = (
            "OPEN to the internet "
            "(restrict it with [bold]dango remote firewall allow-ip <your-ip>[/bold])"
        )
    console.print(
        "\n  [bold red]HTTP only — credentials travel unencrypted.[/bold red]"
        "\n  Admin password, session cookie and API keys are sent in clear text."
        f"\n  Web access: {access}"
        "\n  Next: set up HTTPS with [bold]dango remote domain set <domain>[/bold]"
    )


def _load_deploy_config(ctx: click.Context) -> tuple[Any, Path]:
    """Load CloudConfig for deploy commands, return (config, project_root).

    Raises:
        SystemExit: If no cloud deployment found.
    """
    from dango.cli.utils import require_project_context
    from dango.config.loader import ConfigLoader

    project_root: Path = require_project_context(ctx)
    loader = ConfigLoader(project_root)
    cloud_cfg = loader.load_cloud_config()

    if cloud_cfg is None or cloud_cfg.droplet_ip is None:
        console.print("[red]Error:[/red] No cloud deployment found. Nothing to destroy.")
        raise SystemExit(1)

    return cloud_cfg, project_root


def _compute_ssh_fingerprint(public_key_path: Path) -> str | None:
    """Compute MD5 fingerprint of an SSH public key (DO format).

    Returns colon-separated hex digest or None if the key cannot be read.
    """
    try:
        import base64

        content = public_key_path.read_text(encoding="utf-8").strip()
        parts = content.split()
        if len(parts) < 2:
            return None
        key_data = base64.b64decode(parts[1])
        digest = hashlib.md5(key_data).hexdigest()  # noqa: S324 — MD5 for fingerprint matching only
        return ":".join(digest[i : i + 2] for i in range(0, len(digest), 2))
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# destroy command
# ---------------------------------------------------------------------------


@deploy.command("destroy")
@click.option("--force", is_flag=True, help="Skip confirmation and backup prompts.")
@click.option(
    "--delete-spaces",
    is_flag=True,
    help="Also delete the Spaces bucket and all its contents.",
)
@click.option(
    "--keep-spaces",
    is_flag=True,
    hidden=True,
    help="Deprecated. Spaces are preserved by default now.",
)
@click.option("--keep-ssh-key", is_flag=True, help="Keep the SSH key on DigitalOcean.")
@click.pass_context
def deploy_destroy(
    ctx: click.Context,
    force: bool,
    delete_spaces: bool,
    keep_spaces: bool,
    keep_ssh_key: bool,
) -> None:
    """Tear down all cloud infrastructure for this project.

    For DigitalOcean: deletes the Droplet, firewall, SSH key (from DO),
    and optionally the Spaces bucket.  Spaces buckets are preserved by
    default — use ``--delete-spaces`` to remove them.

    For BYOS: stops and removes the Dango services and files on the server, then
    removes the local cloud.yml.  Nothing is deleted while something is mounted
    under /srv/dango or the dango user's home.  If the Docker teardown fails, or
    containers or volumes of this project are still there afterwards, the server
    files are kept.  cloud.yml is kept whenever the server cleanup did not finish.
    Local SSH keys and project files are never deleted.

    Use --force to skip confirmation prompts.

    Examples:
      dango deploy destroy
      dango deploy destroy --force
      dango deploy destroy --delete-spaces
    """
    cloud_cfg, project_root = _load_deploy_config(ctx)

    # --delete-spaces takes precedence; --keep-spaces is a no-op (keep is default)
    should_delete_spaces = delete_spaces

    if cloud_cfg.provider == "byos":
        if keep_spaces or delete_spaces:
            console.print(
                "[yellow]Note:[/yellow] --keep-spaces and --delete-spaces are "
                "DigitalOcean-only options and have no effect for BYOS deployments."
            )
        _destroy_byos(cloud_cfg, project_root, force)
    else:
        _destroy_do(cloud_cfg, project_root, force, should_delete_spaces, keep_ssh_key)


_SERVER_GONE_HINT = "If the server no longer exists, delete .dango/cloud.yml yourself."


def _print_plain(text: str) -> None:
    """Print server-derived text literally and unwrapped, so paths stay whole."""
    console.print(escape(text), highlight=False, soft_wrap=True)


def _stop_incomplete(hint: str = "") -> NoReturn:
    """End a BYOS destroy that did not finish: say so, keep cloud.yml, exit non-zero."""
    _print_plain(
        "The destroy is not complete, so .dango/cloud.yml was kept. "
        "When the problem is fixed, run `dango deploy destroy` again."
    )
    if hint:
        _print_plain(hint)
    raise click.Abort()


def _stop_for_mounts(reasons: list[str], done: str) -> NoReturn:
    """Refuse to delete server files that may reach into a mounted filesystem."""
    console.print("[red]Error:[/red] Server files cannot be removed safely:")
    for reason in reasons:
        _print_plain(f"  {reason}")
    _print_plain(done)
    _print_plain(
        "Unmount any mount point named above on the server (if it is busy, stop dango-web and "
        "the Dango containers first). If a mount holds Dango's project files (for example "
        "/srv/dango itself), remove the Dango containers and volumes with Docker first: "
        "destroy cannot remove them once those files are unmounted."
    )
    _stop_incomplete()


def _require_removed(result: Any, what: str, done: str) -> None:
    """Stop the destroy if deleting *what* on the server failed."""
    if result.exit_code != 0:
        console.print("[red]Error:[/red] A server cleanup step failed.")
        detail = " ".join(result.stderr.split())[:300]
        _print_plain(f"Could not remove {what} (exit {result.exit_code}) {detail}")
        _print_plain(done)
        _stop_incomplete()


def _destroy_byos(cloud_cfg: Any, project_root: Path, force: bool) -> None:
    """Tear down a BYOS deployment: stop services, clean server, remove local config."""
    from rich.panel import Panel

    summary_lines = [
        f"  Server: [bold]{cloud_cfg.droplet_ip}[/bold]",
        "  Provider: BYOS",
        "  This will stop all Dango services and remove all data from the server.",
        "  [dim]The server itself will NOT be deleted — do that via your cloud provider.[/dim]",
    ]
    if cloud_cfg.domain:
        summary_lines.append(f"  Domain: {cloud_cfg.domain}")

    console.print(
        Panel(
            "\n".join(summary_lines),
            title="[red]BYOS Destroy Summary[/red]",
            border_style="red",
        )
    )
    backup_notices.print_secrets_reminder(cloud_cfg, project_root)

    # Static backup warning (no server check needed)
    if not force:
        console.print(
            "\n[yellow]All data on the server will be permanently deleted. "
            "Back up first if needed.[/yellow]"
        )

    # Confirm
    if not force:
        confirm = click.prompt(
            f"\nType the server IP ({cloud_cfg.droplet_ip}) to confirm",
            default="",
            show_default=False,
        )
        if confirm != cloud_cfg.droplet_ip:
            console.print("[yellow]Aborted.[/yellow] Input did not match.")
            raise SystemExit(1)

    # --- Clean up remote server ---
    from dango.platform.cloud import destroy_guard, destroy_leftovers, destroy_teardown
    from dango.platform.cloud.ssh import SSHManager

    key_path = _resolve_key_path(cloud_cfg, project_root)
    if key_path.exists():
        ssh = SSHManager(key_path=key_path)
        try:
            ssh.connect(cloud_cfg.droplet_ip)

            # 0. Look for mounts before anything is stopped or deleted
            if refusals := destroy_guard.mount_refusals(ssh):
                _stop_for_mounts(refusals, "Nothing on the server was stopped or deleted.")

            # 1. Stop dango-web (the unit is only removed once the Docker teardown succeeded,
            #    so a failed teardown can be undone by starting it again)
            console.print("Stopping dango-web service...")
            ssh.exec_command("systemctl stop dango-web 2>/dev/null || true", timeout=15)

            # 2. Stop and remove Docker containers, volumes, images; check nothing is left
            console.print("Stopping Docker services...")
            teardown = destroy_teardown.run_teardown(ssh, project_root)
            if teardown.unfinished:
                # Leave the server files and the local config for a retry, and start
                # dango-web again (its unit is still installed).
                ssh.exec_command("systemctl start dango-web 2>/dev/null || true", timeout=15)
                console.print("[red]Error:[/red] The Docker teardown is not finished.")
                for line in teardown.unfinished:
                    _print_plain(line)
                _print_plain("dango-web was started again.")
                _stop_incomplete()
            if not teardown.ran:
                console.print(
                    "No Docker teardown to run (Docker or Dango's compose files are not on "
                    "the server)."
                )

            # 2b. Remove the dango-web unit
            ssh.exec_command("systemctl disable dango-web 2>/dev/null || true", timeout=10)
            ssh.exec_command(
                "rm -f /etc/systemd/system/dango-web.service && systemctl daemon-reload",
                timeout=10,
            )

            # 3. Remove all Dango files (checked again: the teardown above can take minutes)
            ran = "the Docker teardown ran" if teardown.ran else "no Docker teardown was needed"
            done = f"dango-web was stopped and removed, and {ran}."
            if reason := destroy_guard.server_root_refusal(ssh):
                _stop_for_mounts([reason], f"{done} Nothing under /srv/dango was deleted.")
            console.print("Removing server files...")
            removed = ssh.exec_command(destroy_guard.REMOVE_SERVER_ROOT_CMD, timeout=30)
            _require_removed(removed, "/srv/dango", done)

            # 4. Remove dango system user and its home
            done = f"{done} /srv/dango was removed."
            if reason := destroy_guard.home_refusal(ssh):
                _stop_for_mounts([reason], f"{done} The dango user and its home were kept.")
            removed = ssh.exec_command(destroy_guard.REMOVE_USER_CMD, timeout=10)
            _require_removed(removed, "the dango user and its home", done)

            # 4b. Remove what setup installed outside /srv/dango: backup timer, sudoers rules,
            #     compose helper, runner users and their network rules
            done = f"{done} The dango user and its home were removed."
            removed = ssh.exec_command(destroy_leftovers.REMOVE_LEFTOVERS_CMD, timeout=60)
            _require_removed(removed, "the backup timer, sudoers rules and runner users", done)
            for note in (removed.stdout or "").splitlines():
                if note.strip():
                    _print_plain(f"Note: {note.strip()}")

            # 5. Remove Caddy config
            ssh.exec_command(
                "rm -f /etc/caddy/Caddyfile && systemctl reload caddy 2>/dev/null || true",
                timeout=10,
            )

            console.print("[green]Server cleaned up.[/green]")
        except click.Abort:
            raise
        except Exception as exc:
            console.print(
                f"[red]Error:[/red] Could not clean up the remote server: {escape(str(exc))}"
            )
            _stop_incomplete(_SERVER_GONE_HINT)
        finally:
            ssh.disconnect()
    else:
        console.print("[red]Error:[/red] SSH key not found. Nothing was done on the server.")
        _stop_incomplete(_SERVER_GONE_HINT)

    # Remove local config
    cloud_yml = project_root / ".dango" / "cloud.yml"
    if cloud_yml.exists():
        try:
            cloud_yml.unlink()
            console.print("[green]Removed[/green] .dango/cloud.yml")
        except OSError as exc:
            console.print(
                f"[yellow]Warning:[/yellow] Could not remove cloud.yml: {escape(str(exc))}"
            )

    console.print("\n[green]BYOS deployment destroyed.[/green]")
    console.print(
        "\n[bold yellow]Important:[/bold yellow] Delete the server in your "
        "cloud provider's dashboard to stop billing."
    )


def _destroy_do(
    cloud_cfg: Any,
    project_root: Path,
    force: bool,
    delete_spaces: bool,
    keep_ssh_key: bool,
) -> None:
    """Tear down a DigitalOcean deployment (delete cloud resources)."""
    from rich.panel import Panel

    # --- Show destruction summary ---
    summary_lines = [
        f"  Droplet: [bold]{cloud_cfg.droplet_id}[/bold] at {cloud_cfg.droplet_ip or 'unknown'}"
        f" ({cloud_cfg.size}, {cloud_cfg.region})",
    ]
    if cloud_cfg.firewall_id:
        summary_lines.append(f"  Firewall: {cloud_cfg.firewall_id}")

    ssh_action = "keep" if keep_ssh_key else "delete"
    summary_lines.append(f"  SSH key (DO): will {ssh_action}")

    if cloud_cfg.spaces:
        if delete_spaces:
            spaces_action = "DELETED (all contents + bucket)"
        else:
            spaces_action = "KEPT (use --delete-spaces to remove)"
        summary_lines.append(
            f"  Spaces bucket: {cloud_cfg.spaces.bucket} — will be {spaces_action}"
        )

    console.print(
        Panel(
            "\n".join(summary_lines),
            title="[red]Destruction Summary[/red]",
            border_style="red",
        )
    )
    backup_notices.print_secrets_reminder(cloud_cfg, project_root)

    # --- Offer backup download (unless --force) ---
    if not force and cloud_cfg.droplet_ip:
        _offer_backup_download(cloud_cfg, project_root)

    # --- Type-to-confirm (unless --force) ---
    if not force:
        ip = cloud_cfg.droplet_ip or str(cloud_cfg.droplet_id)
        confirm = click.prompt(
            f"\nType the server IP ({ip}) to confirm destruction",
            default="",
            show_default=False,
        )
        if confirm != ip:
            console.print("[yellow]Aborted.[/yellow] Input did not match.")
            raise SystemExit(1)

    # --- Delete resources ---
    import os

    if not os.environ.get("DIGITALOCEAN_TOKEN"):
        # Check saved credential before prompting
        from dango.config.cloud_credentials import get_do_token

        saved_token = get_do_token(project_root=project_root)
        if saved_token:
            os.environ["DIGITALOCEAN_TOKEN"] = saved_token
        else:
            console.print("[yellow]DIGITALOCEAN_TOKEN not found.[/yellow]")
            token = click.prompt("Enter your DigitalOcean API token", hide_input=True)
            if not token.strip():
                raise SystemExit(1)
            os.environ["DIGITALOCEAN_TOKEN"] = token.strip()

    from dango.platform.cloud.digitalocean import DigitalOceanClient

    client = DigitalOceanClient()
    errors: list[str] = []

    # 1. Delete droplet
    if cloud_cfg.droplet_id:
        try:
            client.delete_droplet(cloud_cfg.droplet_id)
            console.print("[green]Deleted[/green] droplet.")
        except Exception as exc:
            errors.append(f"Droplet: {exc}")
            console.print(f"[red]Failed[/red] to delete droplet: {escape(str(exc))}")

    # 2. Delete firewall
    if cloud_cfg.firewall_id:
        try:
            client.delete_firewall(cloud_cfg.firewall_id)
            console.print("[green]Deleted[/green] firewall.")
        except Exception as exc:
            errors.append(f"Firewall: {exc}")
            console.print(f"[red]Failed[/red] to delete firewall: {escape(str(exc))}")

    # 3. Delete SSH key from DO
    if not keep_ssh_key:
        _delete_ssh_key(client, cloud_cfg, project_root, errors)

    # 4. Delete Spaces bucket (only with explicit --delete-spaces)
    if cloud_cfg.spaces and delete_spaces:
        _delete_spaces_bucket(cloud_cfg, errors)

    # --- Clean local config ---
    cloud_yml = project_root / ".dango" / "cloud.yml"
    if cloud_yml.exists():
        try:
            cloud_yml.unlink()
            console.print("[green]Removed[/green] .dango/cloud.yml")
        except OSError as exc:
            errors.append(f"Config cleanup: {exc}")

    # --- Show Spaces reuse note if bucket was kept ---
    if cloud_cfg.spaces and not delete_spaces:
        console.print(
            f"\n[dim]Spaces bucket '{cloud_cfg.spaces.bucket}' was preserved.[/dim] "
            "[dim]Re-deploying with the same project name and region will reuse "
            "this bucket and its backups.[/dim]"
        )

    # --- Report results ---
    key_path = _resolve_key_path(cloud_cfg, project_root)
    if key_path.exists():
        console.print(f"\n[dim]Local SSH key kept at: {key_path}[/dim]")

    if errors:
        console.print(f"\n[yellow]Completed with {len(errors)} error(s):[/yellow]")
        for err in errors:
            console.print(f"  - {err}")
    else:
        console.print("\n[green]All cloud resources destroyed successfully.[/green]")


def _resolve_key_path(cloud_cfg: Any, project_root: Path) -> Path:
    """Resolve SSH key path from config."""
    from dango.cli.commands.remote_mgmt import _resolve_ssh_key_path

    return _resolve_ssh_key_path(cloud_cfg, project_root)


def _offer_backup_download(cloud_cfg: Any, project_root: Path) -> None:
    """Offer to download the latest backup before destroying.

    Checks both on-server backups (via SSH) and Spaces backups (via the
    Spaces API).  Shows the latest from each location so the user can
    make an informed decision.
    """
    from dango.platform.cloud.ssh import SSHManager

    # --- Check Spaces for available backups (best-effort) ---
    spaces_latest: str | None = None
    spaces_count: int = 0
    if cloud_cfg.spaces:
        try:
            from dango.platform.cloud.spaces import SpacesClient

            spaces_client = SpacesClient(
                bucket=cloud_cfg.spaces.bucket,
                region=cloud_cfg.spaces.region or cloud_cfg.region,
                access_key_env=cloud_cfg.spaces.access_key_env,
                secret_key_env=cloud_cfg.spaces.secret_key_env,
            )
            objects = spaces_client.list_objects(prefix="backups/")
            archives = [o for o in objects if o.get("Key", "").endswith(".tar.gz")]
            if archives:
                archives.sort(key=lambda x: x["Key"], reverse=True)
                spaces_count = len(archives)
                spaces_latest = archives[0]["Key"].rsplit("/", 1)[-1]
        except Exception:  # noqa: BLE001
            pass  # Best-effort — silently skip if Spaces is unreachable

    # --- Check on-server backups via SSH ---
    key_path = _resolve_key_path(cloud_cfg, project_root)
    if not key_path.exists():
        return

    ssh = SSHManager(key_path=key_path)

    server_latest: str | None = None

    try:
        ssh.connect(cloud_cfg.droplet_ip)
    except Exception:  # noqa: BLE001
        # If we have Spaces backups but can't reach the server, still offer Spaces download
        if spaces_latest:
            if not _prompt_download_spaces(cloud_cfg, project_root, spaces_latest, spaces_count):
                return
            console.print(
                "[yellow]Warning:[/yellow] Could not connect to server to check "
                "for backups, but Spaces backups are available."
            )
            return
        console.print("[yellow]Warning:[/yellow] Could not connect to server to check for backups.")
        return

    try:
        result = ssh.exec_command("ls -t /srv/dango/backups/deploy/ 2>/dev/null | head -1")
        if result.success and result.stdout.strip():
            candidate = result.stdout.strip()
            if not ("/" in candidate or "\\" in candidate) and candidate:
                server_latest = candidate

        # No backups anywhere
        if not server_latest and not spaces_latest:
            console.print(
                "[yellow]Warning:[/yellow] No backups found on server or in Spaces. "
                "Consider backing up your data before proceeding."
            )
            return

        # Build prompt with info from both sources
        server_info = f"server: {server_latest}" if server_latest else "no server backups"
        spaces_info = ""
        if spaces_latest:
            label = "backup" if spaces_count == 1 else "backups"
            spaces_info = f"Spaces: {spaces_latest} ({spaces_count} {label})"

        hint_parts = [server_info]
        if spaces_info:
            hint_parts.append(spaces_info)
        hint = ", ".join(hint_parts)

        _dl_answer = click.prompt(
            f"Download latest backup before destroying? ({hint}) (yes/no)",
            default="no",
            show_default=True,
        )
        if str(_dl_answer).lower().strip() not in ("yes", "y"):
            return

        # Prefer server backup for download (already have SSH connection)
        if server_latest:
            remote_path = f"/srv/dango/backups/deploy/{server_latest}"
            local_path = project_root / f"dango-backup-{server_latest}"
            try:
                ssh.download_file(remote_path, local_path)
                console.print(f"[green]Downloaded[/green] backup to {local_path}")
            except Exception as exc:
                console.print(
                    f"[yellow]Warning:[/yellow] Failed to download backup: {escape(str(exc))}"
                )
        elif spaces_latest:
            _download_from_spaces(cloud_cfg, project_root, spaces_latest)
    finally:
        ssh.disconnect()


def _prompt_download_spaces(
    cloud_cfg: Any,
    project_root: Path,
    spaces_latest: str,
    spaces_count: int,
) -> bool:
    """Prompt to download a Spaces backup. Returns True if download attempted."""
    label = "backup" if spaces_count == 1 else "backups"
    _dl_answer = click.prompt(
        f"Download latest Spaces backup ({spaces_latest}, {spaces_count} {label}) "
        "before destroying? (yes/no)",
        default="no",
        show_default=True,
    )
    if str(_dl_answer).lower().strip() in ("yes", "y"):
        _download_from_spaces(cloud_cfg, project_root, spaces_latest)
        return True
    return False


def _download_from_spaces(cloud_cfg: Any, project_root: Path, backup_name: str) -> None:
    """Download a backup from Spaces to the local project root."""
    try:
        from dango.platform.cloud.spaces import SpacesClient

        client = SpacesClient(
            bucket=cloud_cfg.spaces.bucket,
            region=cloud_cfg.spaces.region or cloud_cfg.region,
            access_key_env=cloud_cfg.spaces.access_key_env,
            secret_key_env=cloud_cfg.spaces.secret_key_env,
        )
        key = f"backups/{backup_name}"
        data = client.download(key)
        local_path = project_root / f"dango-backup-{backup_name}"
        local_path.write_bytes(data)
        console.print(f"[green]Downloaded[/green] backup to {local_path}")
    except Exception as exc:
        console.print(
            f"[yellow]Warning:[/yellow] Failed to download Spaces backup: {escape(str(exc))}"
        )


def _delete_ssh_key(
    client: Any,
    cloud_cfg: Any,
    project_root: Path,
    errors: list[str],
) -> None:
    """Delete SSH key from DigitalOcean."""
    if cloud_cfg.ssh_key_id:
        try:
            client.delete_ssh_key(cloud_cfg.ssh_key_id)
            console.print("[green]Deleted[/green] SSH key from DigitalOcean.")
        except Exception as exc:
            errors.append(f"SSH key: {exc}")
            console.print(f"[red]Failed[/red] to delete SSH key: {escape(str(exc))}")
        return

    # Fallback: find key by fingerprint
    key_path = _resolve_key_path(cloud_cfg, project_root)
    pub_path = Path(f"{key_path}.pub")
    if not pub_path.exists():
        console.print("[dim]No SSH key ID or public key found — skipping key deletion.[/dim]")
        return

    fingerprint = _compute_ssh_fingerprint(pub_path)
    if not fingerprint:
        console.print("[dim]Could not compute SSH key fingerprint — skipping key deletion.[/dim]")
        return

    try:
        keys = client.list_ssh_keys()
        for key in keys:
            if key.get("fingerprint") == fingerprint:
                client.delete_ssh_key(key["id"])
                console.print(
                    "[green]Deleted[/green] SSH key from DigitalOcean (matched by fingerprint)."
                )
                return
        console.print(
            "[dim]SSH key not found on DigitalOcean — may have been deleted already.[/dim]"
        )
    except Exception as exc:
        errors.append(f"SSH key: {exc}")
        console.print(f"[red]Failed[/red] to delete SSH key: {escape(str(exc))}")


def _delete_spaces_bucket(cloud_cfg: Any, errors: list[str]) -> None:
    """Delete all objects in the Spaces bucket, then delete the bucket."""
    from dango.platform.cloud.spaces import SpacesClient

    spaces_cfg = cloud_cfg.spaces
    try:
        spaces = SpacesClient(
            bucket=spaces_cfg.bucket,
            region=spaces_cfg.region or cloud_cfg.region,
            access_key_env=spaces_cfg.access_key_env,
            secret_key_env=spaces_cfg.secret_key_env,
        )

        objects = spaces.list_objects()
        if objects:
            console.print(f"  Deleting {len(objects)} object(s) from Spaces...")
            for obj in objects:
                spaces.delete(obj["Key"])

        spaces.delete_bucket()
        console.print("[green]Deleted[/green] Spaces bucket.")
    except Exception as exc:
        errors.append(f"Spaces: {exc}")
        console.print(f"[red]Failed[/red] to delete Spaces bucket: {escape(str(exc))}")
