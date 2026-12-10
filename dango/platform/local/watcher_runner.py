#!/usr/bin/env python3
"""dango/platform/local/watcher_runner.py

Background process that monitors file changes and triggers sync/dbt operations. Started by `dango start` and stopped by `dango stop`.
"""

from __future__ import annotations

import re
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any


def setup_signal_handlers(watcher: Any) -> None:
    """Set up graceful shutdown on SIGTERM/SIGINT"""

    def signal_handler(signum: int, frame: Any) -> None:
        """Handle SIGTERM/SIGINT for graceful watcher shutdown."""
        print("[FileWatcher] Received shutdown signal, stopping...")
        watcher.stop()
        sys.exit(0)

    signal.signal(signal.SIGTERM, signal_handler)
    signal.signal(signal.SIGINT, signal_handler)


def _stderr_excerpt(project_root: Path, stderr: str) -> str:
    """The start of a failed command's error output, secrets masked before the cut."""
    from dango.utils.redact import redact_project_text

    return redact_project_text(project_root, stderr)[:500]


def _sync_limit_seconds() -> int:
    from dango.platform.sync_deadline import WATCHER_SYNC_LIMIT_MINUTES

    return WATCHER_SYNC_LIMIT_MINUTES * 60


#: Seconds a watcher sync may run before it is stopped (the watcher started it, so it enforces it).
SYNC_LIMIT_SECONDS = _sync_limit_seconds()


def _refused_sources(printed: str) -> list[str]:
    """Names of the sources a sync did not run because a sync of them was already running."""
    from dango.ingestion.source_lock import ALREADY_RUNNING_PHRASE

    pattern = rf"Source '([^']+)' was not synced: {re.escape(ALREADY_RUNNING_PHRASE)}"
    return sorted(set(re.findall(pattern, printed)))


def _run_sync_once(project_root: Path, source: str | None = None) -> tuple[bool, list[str]]:
    """Run ``dango sync`` (all sources, or just *source*) once.

    Returns (succeeded, names of the sources refused because a sync of them was already running).
    """
    print(f"[FileWatcher] Triggering sync at {datetime.now().isoformat()}")

    from dango.utils.stdio import utf8_stdio_env

    try:
        result = _run_with_limit(
            project_root,
            [sys.executable, "-m", "dango.cli.main", "sync", *([source] if source else [])],
            utf8_stdio_env(),
        )
        if result is None:
            from dango.platform.sync_deadline import watcher_limit_message

            print(f"[FileWatcher] {watcher_limit_message()}")
            return False, []

        if result.returncode == 0:
            print("[FileWatcher] Sync completed successfully")
            return True, []
        print(f"[FileWatcher] Sync failed with code {result.returncode}")
        if result.stderr:
            print(f"[FileWatcher] Error: {_stderr_excerpt(project_root, result.stderr)}")
        # the printed reason may wrap lines: read it with the whitespace collapsed
        printed = " ".join(f"{result.stdout or ''} {result.stderr or ''}".split())
        return False, _refused_sources(printed)

    except Exception as e:
        print(f"[FileWatcher] Sync error: {e}")
        return False, []


def _run_with_limit(
    project_root: Path, argv: list[str], env: dict[str, str]
) -> subprocess.CompletedProcess[str] | None:
    """Run the sync command; past ``SYNC_LIMIT_SECONDS`` end it and its children, return None.

    The stop (``sync_stop.stop_sync_process``: stop signal, then a kill after the grace period,
    then every child it started) runs beside the read of its output, so a sync that keeps writing
    while it unwinds is not blocked on a full pipe.
    """
    process = subprocess.Popen(
        argv,
        cwd=project_root,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        stdout, stderr = process.communicate(timeout=SYNC_LIMIT_SECONDS)
    except subprocess.TimeoutExpired:
        from dango.platform.sync_stop import stop_sync_process

        stopper = threading.Thread(
            target=stop_sync_process, args=(project_root, process, None), daemon=True
        )
        stopper.start()
        process.communicate()
        stopper.join()
        return None
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


def run_sync_command(project_root: Path) -> bool:
    """Execute dango sync command"""
    return _run_sync_once(project_root)[0]


def _source_is_syncing(project_root: Path, source_name: str) -> bool:
    """True while a sync of *source_name* holds its lock (looks without taking it for long)."""
    from dango.ingestion.source_lock import source_sync_lock

    with source_sync_lock(project_root, source_name) as busy:
        return busy is not None


class SyncWithRerun:
    """Runs the watcher's sync, and syncs a source once more when it was refused as busy.

    A source that is already syncing refuses a second sync. If that sync had listed its files
    before the new file arrived, nobody would load the file. So each refused source is waited
    for and synced on its own, once, as soon as its lock is free: only that source, never the
    others. A later watcher sync replaces the waiting list with what it was refused itself, and
    a source that fails for another reason is not tried again.
    """

    def __init__(self, project_root: Path, poll_seconds: float) -> None:
        self.project_root = project_root
        self.poll_seconds = poll_seconds
        self._lock = threading.Lock()
        self._waiting: set[str] = set()
        self._timer: threading.Timer | None = None

    def run(self) -> bool:
        """Run the sync once; wait for the sources it was refused, drop the rest."""
        succeeded, refused = _run_sync_once(self.project_root)
        with self._lock:
            self._waiting = set(refused)
            if not self._waiting:
                self._cancel_timer()
        if refused:
            print(
                f"[FileWatcher] Already syncing, so not loaded: {', '.join(refused)}. "
                f"Each is synced once when its sync ends (checked every {int(self.poll_seconds)}s)"
            )
            self._arm()
        return succeeded

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _arm(self) -> None:
        with self._lock:
            if self._timer is not None or not self._waiting:
                return
            self._timer = threading.Timer(self.poll_seconds, self._check)
            self._timer.daemon = True
            self._timer.start()

    def _check(self) -> None:
        with self._lock:
            self._timer = None
            waiting = sorted(self._waiting)
        for name in waiting:
            if _source_is_syncing(self.project_root, name):
                continue
            with self._lock:
                self._waiting.discard(name)
            print(f"[FileWatcher] {name} is free: running its queued sync")
            _, refused = _run_sync_once(self.project_root, name)
            with self._lock:
                self._waiting.update(refused)
        self._arm()


def run_dbt_command(project_root: Path, changed_files: list[Any] | None = None) -> bool:
    """
    Execute dbt run command with optional selective run based on changed files

    Args:
        project_root: Project root path
        changed_files: Optional list of changed file paths for selective runs
    """
    from dango.transformation import _dbt_telemetry_env, _get_dbt_executable
    from dango.utils import DbtLock, DbtLockError

    print(f"[FileWatcher] Triggering dbt at {datetime.now().isoformat()}")

    dbt_dir = project_root / "dbt"
    if not dbt_dir.exists():
        print("[FileWatcher] dbt directory not found, skipping")
        return False

    # Try to acquire lock before running dbt
    try:
        lock = DbtLock(
            project_root=project_root,
            source="watcher",
            operation="dbt run (auto-triggered by file watcher)",
        )
        lock.acquire()
    except DbtLockError as e:
        print(f"[FileWatcher] Could not acquire dbt lock: {str(e).split(chr(10))[0]}")
        return False

    # Build dbt command with optional selection
    cmd = [_get_dbt_executable(), "run"]

    if changed_files:
        # Extract model names from file paths and build selection criteria
        model_names = []
        for file_path in changed_files:
            file_path_obj = Path(file_path)
            # Extract model name (filename without .sql extension)
            if file_path_obj.suffix == ".sql" and "models" in file_path_obj.parts:
                model_name = file_path_obj.stem
                model_names.append(model_name)

        if model_names:
            # Run only changed models and their downstream dependencies
            select_criteria = " ".join([f"{model}+" for model in model_names])
            cmd.extend(["--select", select_criteria])
            print(f"[FileWatcher] Running selective dbt for models: {', '.join(model_names)}")
        else:
            print("[FileWatcher] Running all dbt models (no .sql models detected)")
    else:
        print("[FileWatcher] Running all dbt models")

    try:
        result = subprocess.run(
            cmd,
            cwd=dbt_dir,
            capture_output=True,
            text=True,
            timeout=3600,  # 1 hour timeout
            env=_dbt_telemetry_env(),
            encoding="utf-8",
            errors="replace",
        )

        if result.returncode == 0:
            # Update persistent model status
            from dango.utils.dbt_status import update_model_status

            update_model_status(project_root)

            print("[FileWatcher] dbt run completed successfully")
            return True
        else:
            print(f"[FileWatcher] dbt run failed with code {result.returncode}")
            if result.stderr:
                print(f"[FileWatcher] Error: {_stderr_excerpt(project_root, result.stderr)}")
            return False

    except subprocess.TimeoutExpired:
        print("[FileWatcher] dbt run timed out after 1 hour")
        return False
    except Exception as e:
        print(f"[FileWatcher] dbt run error: {e}")
        return False
    finally:
        # Always release the lock
        lock.release()


def regenerate_dbt_docs(project_root: Path) -> bool:
    """Regenerate dbt docs under the dbt lock; a busy warehouse only prints a warning."""
    from dango.transformation.docs_locked import generate_dbt_docs_locked

    success, output = generate_dbt_docs_locked(project_root, source="watcher")
    if success:
        print("[FileWatcher] ✓ dbt docs regenerated")
    else:
        print(f"[FileWatcher] ⚠ dbt docs generation failed: {output}")
    return success


def run_validate_command(project_root: Path) -> bool:
    """Execute dango validate command"""
    print(f"[FileWatcher] Triggering validation at {datetime.now().isoformat()}")

    from dango.utils.stdio import utf8_stdio_env

    try:
        result = subprocess.run(
            [sys.executable, "-m", "dango.cli.main", "validate"],
            cwd=project_root,
            env=utf8_stdio_env(),
            capture_output=True,
            text=True,
            timeout=300,  # 5 minutes timeout
            encoding="utf-8",
            errors="replace",
        )

        if result.returncode == 0:
            print("[FileWatcher] Validation completed successfully")
            return True
        else:
            print(f"[FileWatcher] Validation failed with code {result.returncode}")
            if result.stderr:
                print(f"[FileWatcher] Error: {_stderr_excerpt(project_root, result.stderr)}")
            return False

    except subprocess.TimeoutExpired:
        print("[FileWatcher] Validation timed out after 5 minutes")
        return False
    except Exception as e:
        print(f"[FileWatcher] Validation error: {e}")
        return False


def watch_data_directories(multi_watcher: Any, project_root: Path, directories: list[str]) -> None:
    """Watch the user's data directories; only the path below each decides what is hidden."""
    for watch_dir_str in directories:
        watch_dir = project_root / watch_dir_str
        watch_dir.mkdir(parents=True, exist_ok=True)
        multi_watcher.watch_directory("file_sync", watch_dir, recursive=True, data_files=True)
        print(f"[FileWatcher] Watching data files in: {watch_dir}")


def main() -> None:
    """Main entry point for watcher runner"""

    from dango.logging import configure_logging
    from dango.utils.log_redaction import redact_standard_streams
    from dango.utils.stdio import ensure_safe_stdio

    ensure_safe_stdio()  # before any output, for a start without utf8_stdio_env()

    # Get project root from command line argument
    if len(sys.argv) < 2:
        print("Usage: watcher_runner.py <project_root>")
        sys.exit(1)

    project_root = Path(sys.argv[1]).resolve()
    # Our output is .dango/watcher.log: mask secrets as written. Before configure_logging, so
    # that its console handler writes through the masking stream.
    redact_standard_streams(project_root)
    configure_logging()

    if not project_root.exists():
        print(f"Error: Project root does not exist: {project_root}")
        sys.exit(1)

    print(f"[FileWatcher] Starting for project: {project_root}")

    # Load configuration
    from dango.config import ConfigLoader

    try:
        loader = ConfigLoader(project_root)
        config = loader.load_config()
    except Exception as e:
        print(f"[FileWatcher] Failed to load config: {e}")
        sys.exit(1)

    # Get platform settings
    platform = config.platform

    print(f"[FileWatcher] Auto-sync: {platform.auto_sync}")
    print(f"[FileWatcher] Auto-dbt: {platform.auto_dbt}")
    print(f"[FileWatcher] Debounce: {platform.debounce_seconds}s")

    if not platform.auto_sync and not platform.auto_dbt:
        print("[FileWatcher] Both auto-sync and auto-dbt disabled, exiting")
        sys.exit(0)

    # Initialize MultiTargetWatcher
    from dango.platform.local.watcher import MultiTargetWatcher

    multi_watcher = MultiTargetWatcher()

    # Target 1: Data files → sync (auto-generates staging + dbt)
    if platform.auto_sync:
        syncer = SyncWithRerun(project_root, 15.0)

        def file_callback(event_data: dict) -> None:
            """Data file changes → trigger sync"""
            files = event_data["files"]
            print(f"[FileWatcher] File changes detected, triggering sync for {len(files)} files")
            syncer.run()

        multi_watcher.add_watch_target(
            name="file_sync",
            callback=file_callback,
            watch_patterns=set(platform.watch_patterns),
            debounce_seconds=platform.debounce_seconds,
        )

        watch_data_directories(multi_watcher, project_root, platform.watch_directories)

    # Target 2: dbt models (SQL files) → dbt run
    if platform.auto_dbt:

        def dbt_callback(event_data: dict) -> None:
            """dbt model changes → trigger selective dbt run"""
            files = event_data["files"]
            print(
                f"[FileWatcher] dbt model changes detected ({len(files)} files), triggering selective dbt run"
            )
            run_dbt_command(project_root, changed_files=files)

        multi_watcher.add_watch_target(
            name="dbt_models",
            callback=dbt_callback,
            watch_patterns={"*.sql", "*.yml"},  # Watch SQL models and schema files
            debounce_seconds=platform.debounce_seconds,
        )

        # Watch dbt/models directory
        dbt_models_dir = project_root / "dbt" / "models"
        if dbt_models_dir.exists():
            multi_watcher.watch_directory("dbt_models", dbt_models_dir, recursive=True)
            print(f"[FileWatcher] Watching dbt models in: {dbt_models_dir}")
        else:
            print(f"[FileWatcher] dbt models directory not found: {dbt_models_dir}")

    # Target 3: sources.yml → validation + docs regeneration
    def sources_callback(event_data: dict) -> None:
        """sources.yml changes → trigger validation + regenerate docs"""
        print("[FileWatcher] sources.yml changed, triggering validation")
        run_validate_command(project_root)

        # Auto-regenerate dbt docs after sources.yml changes
        print("[FileWatcher] Regenerating dbt docs after sources.yml changes...")
        regenerate_dbt_docs(project_root)

    multi_watcher.add_watch_target(
        name="sources_config",
        callback=sources_callback,
        watch_patterns={"sources.yml"},
        debounce_seconds=60,  # Shorter debounce for config changes (1 minute)
    )

    # Watch .dango directory for sources.yml
    dango_dir = project_root / ".dango"
    if dango_dir.exists():
        multi_watcher.watch_directory("sources_config", dango_dir, recursive=False)
        print(f"[FileWatcher] Watching sources.yml in: {dango_dir}")

    # Set up signal handlers
    def signal_handler(signum: int, frame: Any) -> None:
        """Handle SIGTERM/SIGINT for graceful multi-watcher shutdown."""
        print("[FileWatcher] Received shutdown signal, stopping...")
        multi_watcher.stop()
        sys.exit(0)

    signal.signal(signal.SIGTERM, signal_handler)
    signal.signal(signal.SIGINT, signal_handler)

    # Start watching
    multi_watcher.start()

    print("[FileWatcher] Started successfully")
    print(f"[FileWatcher] Debounce period: {platform.debounce_seconds}s")
    print("[FileWatcher] Press Ctrl+C to stop")

    # Keep process alive
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n[FileWatcher] Stopping...")
        multi_watcher.stop()
        print("[FileWatcher] Stopped")


if __name__ == "__main__":
    main()
