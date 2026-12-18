"""dango/web/routes/upload.py

File upload, listing, and deletion endpoints for CSV and local_files sources.
"""

import logging
import os
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import duckdb
import yaml
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    HTTPException,
    Query,
    Request,
    UploadFile,
)

from dango.auth.audit import AuditEvent, log_auth_event
from dango.auth.models import User
from dango.auth.permissions import require_permission
from dango.config.source_paths import read_directory
from dango.validation import sanitize_path_component, validate_source_name
from dango.web.helpers import (
    append_log_entry,
    get_duckdb_path,
    get_project_root,
    get_source_row_count,
    load_sources_config,
    save_sync_history_entry,
)
from dango.web.routes.sync import run_sync_task
from dango.web.routes.websocket import ws_manager
from dango.web.source_file_guard import check_deletable_source_file, records_of_file

logger = logging.getLogger(__name__)

router = APIRouter(tags=["upload"])

#: Largest accepted upload. The Caddyfile template caps request bodies slightly above this.
MAX_UPLOAD_BYTES = 100 * 1024 * 1024
_UPLOAD_CHUNK_BYTES = 1024 * 1024


def _audit(
    event: AuditEvent,
    user: User,
    request: Request,
    project_root: Path,
    **extra: Any,
) -> None:
    """Log an audit event with standard fields."""
    log_auth_event(
        event,
        user_id=user.id,
        email=user.email,
        ip=request.client.host if request.client else None,
        details=extra,
        log_dir=project_root / ".dango" / "logs",
    )


@router.post("/api/sources/{source_name}/upload-csv")
async def upload_csv_to_source(
    source_name: str,
    request: Request,
    file: UploadFile = File(...),
    background_tasks: BackgroundTasks = None,
    trigger_sync: bool = False,  # Default to false - let frontend control when to sync
    user: User = Depends(require_permission("csv.upload")),
):
    """Upload a CSV file to an existing pre-configured CSV source.

    By default, this only saves the file to disk without triggering sync.
    This allows batch uploads to complete quickly, then trigger ONE sync at the end.

    Args:
        source_name: Name of the existing CSV source (from path)
        file: CSV file to upload
        trigger_sync: If True, immediately trigger sync after upload (default: False)

    Returns:
        Success message and file info
    """
    source_name = validate_source_name(source_name)
    try:
        import aiofiles

        project_root = get_project_root()

        # Load sources configuration
        sources_file = project_root / ".dango" / "sources.yml"
        if not sources_file.exists():
            raise HTTPException(status_code=404, detail="No sources configured")

        with open(sources_file, encoding="utf-8") as f:
            config = yaml.safe_load(f) or {}

        # Find the source
        source_config = None
        for source in config.get("sources", []):
            if source.get("name") == source_name:
                source_config = source
                break

        if not source_config:
            raise HTTPException(status_code=404, detail=f"Source '{source_name}' not found")

        # Validate source is a file-based type
        source_type = source_config.get("type")
        if source_type not in ("csv", "local_files"):
            raise HTTPException(
                status_code=400,
                detail=f"Source '{source_name}' is not a file source (type: {source_type})",
            )

        # Validate file type
        allowed_extensions = {".csv", ".json", ".jsonl", ".ndjson", ".parquet"}
        if not file.filename:
            raise HTTPException(status_code=400, detail="No filename provided")
        file_ext = Path(file.filename).suffix.lower()
        if source_type == "csv" and file_ext != ".csv":
            raise HTTPException(
                status_code=400, detail="Only CSV files are supported for this source"
            )
        if source_type == "local_files" and file_ext not in allowed_extensions:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported file format. Supported: {', '.join(sorted(allowed_extensions))}",
            )

        # Get directory from source config
        config_key = "local_files" if source_type == "local_files" else "csv"
        file_config = source_config.get(config_key, {})
        directory = read_directory(project_root, file_config.get("directory", "data"))

        # Resolve directory path (could be relative or absolute)
        data_dir = Path(directory)
        if not data_dir.is_absolute():
            data_dir = project_root / directory

        # Create data directory if it doesn't exist
        data_dir.mkdir(parents=True, exist_ok=True)

        # Sanitize the uploaded filename to prevent directory traversal
        safe_filename = sanitize_path_component(file.filename or "unnamed")

        # Check if file already exists
        file_path = data_dir / safe_filename
        # Defense-in-depth: ensure resolved path stays within data_dir
        if not file_path.resolve().is_relative_to(data_dir.resolve()):
            raise HTTPException(status_code=400, detail="Invalid filename.")
        if file_path.exists():
            raise HTTPException(
                status_code=409,
                detail=f"File '{safe_filename}' already exists. Delete the existing file first or rename your file.",
            )
        # Stream to disk in chunks with a running byte count: the whole upload is never held
        # in memory, and reading stops as soon as the cap is passed.
        written = 0
        too_large = False
        try:
            async with aiofiles.open(file_path, "wb") as buffer:
                while chunk := await file.read(_UPLOAD_CHUNK_BYTES):
                    written += len(chunk)
                    if written > MAX_UPLOAD_BYTES:
                        too_large = True
                        break
                    await buffer.write(chunk)
        except BaseException:
            file_path.unlink(missing_ok=True)
            raise
        if too_large:
            file_path.unlink(missing_ok=True)
            raise HTTPException(
                status_code=413,
                detail=f"File too large. Maximum upload size is {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.",
            )

        logger.info(f"Uploaded file for source '{source_name}': {file_path}")

        append_log_entry(
            {
                "timestamp": datetime.now(tz=timezone.utc).isoformat(),
                "level": "success",
                "source": source_name,
                "message": f"CSV uploaded: {safe_filename}",
            }
        )
        _audit(
            AuditEvent.CSV_UPLOADED,
            user,
            request,
            project_root,
            source_name=source_name,
            filename=safe_filename,
        )

        # Broadcast upload event via WebSocket
        await ws_manager.broadcast(
            {
                "event": "file_uploaded",
                "source": source_name,
                "message": f"File {safe_filename} uploaded to {source_name}",
                "timestamp": datetime.now(tz=timezone.utc).isoformat(),
            },
            log=False,
        )

        # Only trigger sync if explicitly requested (for batch upload optimization)
        if trigger_sync and background_tasks:
            background_tasks.add_task(
                run_sync_task,
                source_name,
                full_refresh=False,
                start_date=None,
                end_date=None,
                rerun_if_busy=True,
            )
            logger.info(f"Triggered immediate sync for source '{source_name}'")

        return {
            "success": True,
            "message": f"File uploaded successfully: {safe_filename}"
            + (" - Sync started." if trigger_sync else ""),
            "source_name": source_name,
            "file_name": safe_filename,
            "auto_sync": trigger_sync,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error uploading CSV: {e}")
        raise HTTPException(status_code=500, detail="Upload failed") from e


@router.get("/api/sources/{source_name}/csv-files")
async def get_csv_files(
    source_name: str,
    user: User = Depends(require_permission("source.view")),
):
    """Get CSV files for a source - both on disk and loaded into database.

    Args:
        source_name: Name of the CSV source

    Returns:
        List of files with their status (on_disk, loaded, both)
    """
    source_name = validate_source_name(source_name)
    try:
        project_root = get_project_root()

        # Load sources configuration
        sources_file = project_root / ".dango" / "sources.yml"
        if not sources_file.exists():
            raise HTTPException(status_code=404, detail="No sources configured")

        with open(sources_file, encoding="utf-8") as f:
            config = yaml.safe_load(f) or {}

        # Find the source
        source_config = None
        for source in config.get("sources", []):
            if source.get("name") == source_name:
                source_config = source
                break

        if not source_config:
            raise HTTPException(status_code=404, detail=f"Source '{source_name}' not found")

        # Validate source is a file-based type
        source_type = source_config.get("type")
        if source_type not in ("csv", "local_files"):
            raise HTTPException(
                status_code=400, detail=f"Source '{source_name}' is not a file source"
            )

        config_key = "local_files" if source_type == "local_files" else "csv"
        file_config = source_config.get(config_key, {})
        directory = read_directory(project_root, file_config.get("directory", "data"))
        file_pattern = file_config.get(
            "file_pattern", "*" if source_type == "local_files" else "*.csv"
        )

        # Resolve directory path
        if not Path(directory).is_absolute():
            directory = project_root / directory
        else:
            directory = Path(directory)

        # Files on disk and the loader's records are joined by key (the path below the source
        # folder, ``ingestion/file_keys.py``), so a copied or moved project lists its files as
        # loaded although its records still name the old project's paths
        from dango.ingestion.file_keys import file_key

        folder = str(directory)
        files_on_disk: dict[str, dict[str, Any]] = {}
        if directory.exists():
            # the loader's own listing (``**``, hidden folders, links); a lock file and a duplicate
            # stay listed, as the delete guard treats them as the source's files
            from dango.ingestion.csv_loader import SUPPORTED_READ_FUNCTIONS
            from dango.ingestion.file_listing import list_source_files

            listing = list_source_files(directory, file_pattern, SUPPORTED_READ_FUNCTIONS)
            for filepath in sorted([*listing.files, *listing.kept, *listing.duplicates]):
                if not os.path.exists(filepath):  # a broken link has no size to show
                    continue
                stat = os.stat(filepath)
                files_on_disk[file_key(filepath, folder)] = {
                    "filename": os.path.basename(filepath),
                    "size": stat.st_size,
                    "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(),
                    "path": filepath,
                }

        # The loader's records, one per key (a live record before a deleted one)
        files_loaded: dict[str, dict[str, Any]] = {}
        duckdb_path = get_duckdb_path()
        if duckdb_path.exists():
            conn = duckdb.connect(str(duckdb_path), config={"access_mode": "read_only"})
            try:
                columns = {
                    name
                    for (name,) in conn.execute(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = '_dango_file_metadata'"
                    ).fetchall()
                }
                if columns:
                    key_column = "file_key" if "file_key" in columns else "NULL"
                    # deleted files only if loaded within the last 7 days
                    rows = conn.execute(
                        f"""
                        SELECT file_path, rows_loaded, loaded_at, status, {key_column}
                        FROM _dango_file_metadata
                        WHERE source_name = ?
                        AND (status != 'deleted' OR loaded_at > NOW() - INTERVAL 7 DAY)
                        ORDER BY status = 'deleted', loaded_at DESC
                        """,
                        [source_name],
                    ).fetchall()
                    for filepath, rows_loaded, loaded_at, status, key in rows:
                        files_loaded.setdefault(
                            key or file_key(filepath, folder),
                            {
                                "filename": os.path.basename(filepath),
                                "rows_loaded": rows_loaded,
                                "loaded_at": loaded_at.isoformat() if loaded_at else None,
                                "status": status,
                                "path": filepath,
                            },
                        )
            finally:
                conn.close()

        all_files = []
        for key, info in files_on_disk.items():
            record = files_loaded.get(key)
            file_info = {
                "filename": info["filename"],
                "path": info["path"],
                "size": info["size"],
                "modified": info["modified"],
                "on_disk": True,
                "loaded": record is not None,
            }
            if record is not None:
                file_info["rows_loaded"] = record["rows_loaded"]
                file_info["loaded_at"] = record["loaded_at"]
                file_info["status"] = record["status"]
            all_files.append(file_info)

        # Files in the records but not on disk (deleted)
        for key, info in files_loaded.items():
            if key not in files_on_disk:
                all_files.append(
                    {
                        "filename": info["filename"],
                        "path": info["path"],
                        "size": None,
                        "modified": None,
                        "on_disk": False,
                        "loaded": True,
                        "rows_loaded": info["rows_loaded"],
                        "loaded_at": info["loaded_at"],
                        "status": "file_deleted",
                    }
                )

        return {
            "source_name": source_name,
            "directory": str(directory),
            "file_pattern": file_pattern,
            "files": all_files,
            "total_files": len(all_files),
            "files_on_disk": len(files_on_disk),
            "files_loaded": len(files_loaded),
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting CSV files: {e}")
        raise HTTPException(status_code=500, detail="Failed to get CSV files") from e


@router.delete("/api/sources/{source_name}/csv-files")
async def delete_csv_file(
    source_name: str,
    request: Request,
    file_path: str = Query(..., description="Full path to file to delete"),
    background_tasks: BackgroundTasks = None,
    user: User = Depends(require_permission("csv.delete")),
):
    """Delete a CSV file from filesystem and trigger sync to update database.

    VERSION: 2025-11-04-v2 (immediate DB cleanup, delete metadata record)

    Args:
        source_name: Name of the CSV source
        file_path: Full path to the file to delete
        background_tasks: FastAPI background tasks

    Returns:
        Success message with deletion details
    """
    source_name = validate_source_name(source_name)
    logger.info(
        f"DELETE ENDPOINT CALLED - VERSION 2025-11-04-v2 - source: {source_name}, file: {file_path}"
    )

    try:
        project_root = get_project_root()
        sources_config = load_sources_config()

        # Find source config
        source_config = next((s for s in sources_config if s.get("name") == source_name), None)
        if not source_config:
            raise HTTPException(status_code=404, detail=f"Source '{source_name}' not found")

        # Verify source is a file-based type
        source_type = source_config.get("type")
        if source_type not in ("csv", "local_files"):
            raise HTTPException(
                status_code=400, detail=f"Source '{source_name}' is not a file source"
            )

        # Verify file exists
        file_to_delete = Path(file_path)
        if not file_to_delete.exists():
            raise HTTPException(status_code=404, detail=f"File not found: {file_path}")

        # Verify file is in the source directory (security check)
        config_key = "local_files" if source_type == "local_files" else "csv"
        source_dir_config = source_config.get(config_key, {})
        source_directory = source_dir_config.get("directory")
        if not source_directory:
            raise HTTPException(status_code=500, detail="Source directory not configured")
        default_pattern = "*" if source_type == "local_files" else "*.csv"
        file_pattern = source_dir_config.get("file_pattern", default_pattern)

        # Resolve source directory relative to project root (the file list shows paths under
        # the folder as configured, before links are resolved)
        listed_dir = project_root / read_directory(project_root, source_directory)
        source_dir = listed_dir.resolve()

        try:
            file_to_delete.resolve().relative_to(source_dir)
        except ValueError:
            raise HTTPException(
                status_code=403, detail="Cannot delete files outside source directory"
            ) from None

        from dango.config import ConfigLoader

        loader = ConfigLoader(project_root)
        config = loader.load_config()
        duckdb_path = project_root / config.platform.duckdb_path
        duckdb_path_resolved = duckdb_path.resolve()

        # Only the source's own input files: never the warehouse, its sidecars, application
        # state, or a file outside the source's formats and pattern. A link is removed itself,
        # never the file it points to; a path through a linked folder is refused.
        deletable = check_deletable_source_file(
            file_to_delete,
            source_dir=source_dir,
            file_pattern=file_pattern,
            project_root=project_root,
            warehouse_path=duckdb_path_resolved,
            listed_dir=listed_dir,
        )
        file_to_delete = deletable.path

        # Delete data from database FIRST (before deleting file)
        # This ensures data is cleaned up immediately and user sees instant feedback
        filename = file_to_delete.name
        logger.info(f"Starting DB cleanup for file: {filename}")

        logger.info(f"DuckDB path (config): {config.platform.duckdb_path}")
        logger.info(f"DuckDB path (resolved): {duckdb_path_resolved}")
        logger.info(f"File exists: {duckdb_path_resolved.exists()}")
        logger.info(
            f"File size: {duckdb_path_resolved.stat().st_size if duckdb_path_resolved.exists() else 'N/A'}"
        )

        # Rows and metadata record go in ONE transaction under the DuckDB write lock: either
        # both are removed or neither is, so a failure part-way cannot leave the rows gone while
        # the metadata still says "loaded" (the next sync would then treat the file as unchanged
        # and never reload it). The lock keeps this write from colliding with a running sync.
        from dango.utils import DbtLock, DbtLockError

        lock = DbtLock(
            project_root=project_root,
            source="ui",
            operation=f"delete {filename} from {source_name}",
        )
        try:
            lock.acquire(timeout=0)
        except DbtLockError as e:
            raise HTTPException(
                status_code=409,
                detail="A sync or dbt run is using the database. Try again when it finishes.",
            ) from e

        cleanup_failed = False
        refused: str | None = None
        conn = None
        try:
            conn = duckdb.connect(str(duckdb_path_resolved))
            target_schema = f"raw_{source_name}"
            target_table = f'"{target_schema}"."{source_name}"'
            table_exists = (
                conn.execute(
                    "SELECT COUNT(*) FROM information_schema.tables "
                    "WHERE table_schema = ? AND table_name = ?",
                    [target_schema, source_name],
                ).fetchone()[0]
                > 0
            )
            metadata_table_exists = (
                conn.execute(
                    "SELECT COUNT(*) FROM information_schema.tables "
                    "WHERE table_name = '_dango_file_metadata'"
                ).fetchone()[0]
                > 0
            )
            # Rows and records are found by the file's key (its path below the source folder):
            # first the source's keys are filled and follow the folder setting, as a plain sync
            # does (each its own transaction; a refusal changes nothing and deletes nothing)
            if table_exists and not metadata_table_exists:
                refused = (
                    f"The file records of '{source_name}' are missing, so its rows cannot be told "
                    f"apart by file. Run 'dango sync {source_name} --full-refresh' to load every "
                    "file again."
                )
            elif table_exists:
                from dango.ingestion.file_key_delete import keys_ready_for_delete

                refused = keys_ready_for_delete(
                    conn,
                    project_root,
                    source_name=source_name,
                    folder=listed_dir,
                    setting=Path(read_directory(project_root, source_directory)),
                    pattern=file_pattern,
                )
                if refused is not None:
                    conn = None  # closed by the refusal
            if refused is None:
                # Rows and records go in ONE transaction under the DuckDB write lock: either both
                # are removed or neither is, so the next sync never trusts a record whose rows are
                # gone. The lock keeps this write from colliding with a running sync.
                conn.execute("BEGIN TRANSACTION")
                if table_exists:
                    # DuckDB reports the affected row count as the DELETE's own result row
                    deleted = conn.execute(
                        f"DELETE FROM {target_table} WHERE _dango_file_path = ?", [deletable.key]
                    ).fetchone()
                    rows_deleted = deleted[0] if deleted else 0
                    logger.info(f"Deleted {rows_deleted} rows from {target_table}")
                else:
                    logger.warning(
                        f"Table {target_table} doesn't exist - file was never synced. "
                        "Skipping data deletion."
                    )
                if metadata_table_exists:
                    # this file's records: its key, and (records without a key while no table
                    # exists) the records of the same directory entry, however its path was written
                    records = conn.execute(
                        "SELECT file_path, status FROM _dango_file_metadata WHERE source_name = ?",
                        [source_name],
                    ).fetchall()
                    keyed = conn.execute(
                        "SELECT COUNT(*) FROM information_schema.columns "
                        "WHERE table_name = '_dango_file_metadata' AND column_name = 'file_key'"
                    ).fetchone()[0]
                    if keyed:
                        conn.execute(
                            "DELETE FROM _dango_file_metadata WHERE source_name = ? AND file_key = ?",
                            [source_name, deletable.key],
                        )
                    for recorded in {file_path, *records_of_file(records, deletable)}:
                        conn.execute(
                            "DELETE FROM _dango_file_metadata "
                            "WHERE source_name = ? AND file_path = ?",
                            [source_name, recorded],
                        )
                    logger.info("Deleted the file's metadata records")
                conn.execute("COMMIT")
                logger.info(f"DB cleanup complete for file: {filename}")

        except Exception as e:
            logger.error(f"ERROR during DB cleanup: {type(e).__name__}: {str(e)}")
            logger.error(f"Traceback: {traceback.format_exc()}")
            cleanup_failed = True
            if conn is not None:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    logger.debug("rollback_failed", exc_info=True)

        finally:
            # Always close the connection, then release the lock
            if conn is not None:
                try:
                    conn.close()
                    logger.info("DB connection closed")
                except Exception:
                    logger.debug("db_close_failed", exc_info=True)
            lock.release()

        # Never unlink a file whose rows or metadata could not be cleaned up: the next sync
        # would otherwise leave data from a file that no longer exists.
        if refused is not None:
            raise HTTPException(status_code=409, detail=f"{refused} The file was not deleted.")
        if cleanup_failed:
            raise HTTPException(
                status_code=500,
                detail="Database cleanup failed; the file was not deleted. Try again.",
            )

        # Delete file from filesystem
        os.remove(file_to_delete)
        logger.info(f"Deleted file: {file_to_delete}")

        # Broadcast deletion event
        await ws_manager.broadcast(
            {
                "event": "csv_deleted",
                "source": source_name,
                "message": f"Deleted {filename}",
                "timestamp": datetime.now(tz=timezone.utc).isoformat(),
            },
            log=False,
        )

        # Log activity
        log_message = f"Deleted file: {filename}"
        append_log_entry(
            {
                "timestamp": datetime.now(tz=timezone.utc).isoformat(),
                "level": "info",
                "source": source_name,
                "message": log_message,
            }
        )
        _audit(
            AuditEvent.CSV_DELETED,
            user,
            request,
            project_root,
            source_name=source_name,
            filename=filename,
        )

        # Trigger dbt run for downstream models (in background)
        if background_tasks:
            background_tasks.add_task(run_dbt_after_delete, source_name)
            logger.info(f"Triggered dbt run for {source_name} after file deletion")

        return {
            "success": True,
            "message": f"File deleted: {filename}",
            "file_path": file_path,
            "source_name": source_name,
            "background_sync": True,
        }

    except HTTPException as he:
        logger.error(f"HTTP Exception during delete: {he.status_code} - {he.detail}")
        raise
    except Exception as e:
        logger.error(f"UNEXPECTED ERROR deleting CSV file: {type(e).__name__}: {str(e)}")
        logger.error(f"Traceback: {traceback.format_exc()}")
        raise HTTPException(status_code=500, detail="Failed to delete file") from e


async def run_dbt_after_delete(source_name: str):
    """Run dbt models after file deletion to update staging/downstream tables.

    This ensures that when files are deleted, the staging models reflect
    the current state of the raw data (with rows removed)
    """
    from dango.utils import DbtLock, DbtLockError

    start_time = time.time()
    sync_timestamp = datetime.now(tz=timezone.utc).isoformat()
    project_root = get_project_root()

    # Try to acquire lock before running dbt
    lock = None
    try:
        lock = DbtLock(
            project_root=project_root,
            source="ui",
            operation=f"dbt run after {source_name} file deletion",
        )
        lock.acquire()
    except DbtLockError as e:
        # Lock is held by another process - broadcast error and return
        error_msg = str(e).split("\n")[0]
        await ws_manager.broadcast(
            {
                "event": "dbt_run_all_failed",
                "source": f"dbt (triggered by {source_name} delete)",
                "message": error_msg,
                "timestamp": datetime.now(tz=timezone.utc).isoformat(),
            },
            log=False,
        )
        append_log_entry(
            {
                "timestamp": datetime.now(tz=timezone.utc).isoformat(),
                "level": "error",
                "source": f"dbt (triggered by {source_name} delete)",
                "message": f"dbt run blocked: {error_msg}",
            }
        )
        logger.warning(f"Could not acquire dbt lock for delete operation: {e}")
        return

    try:
        from dango.transformation import run_dbt_models

        # Log dbt start
        append_log_entry(
            {
                "timestamp": sync_timestamp,
                "level": "info",
                "source": f"dbt (triggered by {source_name} delete)",
                "message": f"Running dbt models for {source_name} after file deletion",
            }
        )

        # Broadcast dbt started
        await ws_manager.broadcast(
            {
                "event": "dbt_run_all_started",
                "source": f"dbt (triggered by {source_name} delete)",
                "message": "Updating models after file deletion",
                "timestamp": sync_timestamp,
            },
            log=False,
        )

        # Run dbt for this source and downstream models
        # Use source:source_name+ to run all models dependent on this source
        select_criteria = f"source:{source_name}+"
        dbt_success, dbt_output = run_dbt_models(
            get_project_root(), select=select_criteria, full_refresh=True
        )

        # Calculate duration
        duration = time.time() - start_time

        # Get current row count
        rows_processed = get_source_row_count(source_name) or 0

        if dbt_success:
            # Log success
            append_log_entry(
                {
                    "timestamp": datetime.now(tz=timezone.utc).isoformat(),
                    "level": "success",
                    "source": f"dbt (triggered by {source_name} delete)",
                    "message": "dbt models updated successfully",
                }
            )

            # Broadcast completion
            await ws_manager.broadcast(
                {
                    "event": "dbt_run_all_completed",
                    "source": f"dbt (triggered by {source_name} delete)",
                    "message": "Models updated after file deletion",
                    "timestamp": datetime.now(tz=timezone.utc).isoformat(),
                },
                log=False,
            )

            # Save sync history with success
            history_entry = {
                "timestamp": sync_timestamp,
                "status": "success",
                "duration_seconds": round(duration, 2),
                "rows_processed": rows_processed,
                "full_refresh": False,
                "error_message": None,
            }
            save_sync_history_entry(source_name, history_entry)
        else:
            from dango.transformation.failure_report import STORED_REASON_CHARS, reason_line

            # stored text names the failed models and error kinds only (no row values)
            reason = reason_line(project_root, dbt_output, limit=STORED_REASON_CHARS)
            append_log_entry(
                {
                    "timestamp": datetime.now(tz=timezone.utc).isoformat(),
                    "level": "error",
                    "source": f"dbt (triggered by {source_name} delete)",
                    "message": f"dbt run failed: {reason}",
                }
            )

            # Broadcast failure
            await ws_manager.broadcast(
                {
                    "event": "dbt_run_all_failed",
                    "source": f"dbt (triggered by {source_name} delete)",
                    "message": "dbt run failed",
                    "timestamp": datetime.now(tz=timezone.utc).isoformat(),
                },
                log=False,
            )

            # Save sync history with failure
            history_entry = {
                "timestamp": sync_timestamp,
                "status": "failed",
                "duration_seconds": round(duration, 2),
                "rows_processed": 0,
                "full_refresh": False,
                "error_message": reason,
            }
            save_sync_history_entry(source_name, history_entry)

    except Exception as e:
        from dango.transformation.failure_report import STORED_REASON_CHARS, exception_line

        error_line = exception_line(project_root, e, limit=STORED_REASON_CHARS)
        logger.error(f"Error running dbt after delete: {error_line}")
        duration = time.time() - start_time

        append_log_entry(
            {
                "timestamp": datetime.now(tz=timezone.utc).isoformat(),
                "level": "error",
                "source": f"dbt (triggered by {source_name} delete)",
                "message": f"Error running dbt: {error_line}",
            }
        )

        # Save sync history with exception
        history_entry = {
            "timestamp": sync_timestamp,
            "status": "failed",
            "duration_seconds": round(duration, 2),
            "rows_processed": 0,
            "full_refresh": False,
            "error_message": error_line,
        }
        save_sync_history_entry(source_name, history_entry)
    finally:
        if lock is not None:
            try:
                lock.release()
            except Exception:  # noqa: BLE001
                pass
