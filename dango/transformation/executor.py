"""dango/transformation/executor.py

Own POSIX process groups and correlate private launch handles without inferring native UUIDs or access.
"""

from __future__ import annotations

import fcntl
import os
import signal
import stat
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import Literal, ParamSpec, TypeVar

from dango.operations.contracts import (
    OperationContext,
    OperationRequest,
    OutcomeReceipt,
    request_digest,
)
from dango.platform.bundle import BundleProfile
from dango.storage.inputs import InputSet
from dango.storage.workspace_records import Workspace
from dango.transformation.artifact_records import Record, Text
from dango.transformation.artifacts import ArtifactError, BuildPlan, BuildReceipt
from dango.transformation.executor_prepare import (
    admitted,
    atomic_json,
    committed_project,
    native_catalog_recipe,
    private_directory,
    release_pins,
)
from dango.transformation.executor_records import (
    ExecutorServices,
    InstalledRuntime,
    PendingExecution,
)

_P = ParamSpec("_P")
_R = TypeVar("_R")


def _safe(method: Callable[_P, _R]) -> Callable[_P, _R]:
    @wraps(method)
    def call(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        """Retain fixed errors while confining private validation/native/filesystem diagnostics."""
        try:
            return method(*args, **kwargs)
        except ArtifactError:
            raise
        except Exception:
            raise ArtifactError("build_recovery_required") from None

    return call


class ProcessResult(Record):
    """Return an actual wait result for a Dango launch handle, never a guessed native UUID."""

    invocation_id: Text
    exit_code: int
    stdout_ref: Text
    stderr_ref: Text
    timed_out: bool


@dataclass
class _Child:
    process: subprocess.Popen[bytes]
    group: int
    complete: bool = False
    exit_code: int | None = None
    lost: bool = False


class ProcessPort:
    """Own POSIX sessions; serialize actual reaping with identity checks and signals.

    No external waiter may reap a port-owned child. Lost wait ownership is unknown,
    never permission to signal a stored integer. Caller authorization is executor-owned.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._children: dict[str, _Child] = {}

    @staticmethod
    def _supported() -> None:
        if os.name != "posix" or not hasattr(os, "killpg"):
            raise ArtifactError("artifact_unsupported")

    @staticmethod
    def _gone(group: int) -> bool:
        try:
            os.killpg(group, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        return False

    def _reap(self, child: _Child) -> int | None:
        """Collect only actual OS status, under the same lock that reserves signal eligibility."""
        with self._lock:
            if child.exit_code is not None or child.lost:
                return child.exit_code
            if child.process.returncode is not None:
                child.lost = True
                return None
            try:
                pid, status = os.waitpid(child.process.pid, os.WNOHANG)
            except InterruptedError:
                return None
            except (ChildProcessError, OSError):
                child.lost = True
                return None
            if pid:
                if pid != child.process.pid:
                    child.lost = True
                    return None
                try:
                    child.exit_code = os.waitstatus_to_exitcode(status)
                except ValueError:
                    child.lost = True
                    return None
                child.process.returncode = child.exit_code
                child.complete = self._gone(child.group)
            return child.exit_code

    def _wait_exit(self, child: _Child, seconds: float) -> int | None:
        """Poll/reap briefly under lock, sleeping outside it so cancellation can proceed."""
        deadline = time.monotonic() + seconds
        while True:
            with self._lock:
                code = self._reap(child)
                if code is not None or child.lost:
                    return code
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            time.sleep(min(0.01, remaining))

    def _signal(self, child: _Child, signum: int) -> bool:
        """Never release the leader's PID between eligibility, identity observation and signal."""
        with self._lock:
            self._reap(child)
            if child.exit_code is not None or child.lost:
                return False
            try:
                if os.getpgid(child.process.pid) != child.group or child.group != child.process.pid:
                    child.lost = True
                    return False
                os.killpg(child.group, signum)
                return True
            except OSError:
                child.lost = True
                return False

    def _group_finished(self, child: _Child) -> bool:
        """Confirm group absence after known exit; never signal an already reaped identity."""
        deadline = time.monotonic() + 2
        while True:
            with self._lock:
                if child.lost or child.exit_code is None:
                    return False
                if child.complete or self._gone(child.group):
                    child.complete = True
                    return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)

    def run(
        self,
        argv: tuple[str, ...],
        *,
        cwd: Path,
        env: dict[str, str],
        timeout_seconds: int,
        invocation_id: str,
    ) -> ProcessResult:
        """Use literal argv/DEVNULL/private output and return only confirmed owned OS wait status."""
        self._supported()
        if (
            type(argv) is not tuple
            or not argv
            or any(type(v) is not str or not v for v in argv)
            or not Path(argv[0]).is_absolute()
            or type(timeout_seconds) is not int
            or timeout_seconds <= 0
            or type(invocation_id) is not str
            or not invocation_id.strip()
            or type(env) is not dict
            or any(type(k) is not str or type(v) is not str for k, v in env.items())
            or not cwd.is_absolute()
            or cwd.resolve(strict=True) != cwd
        ):
            raise ArtifactError()
        descriptor = os.open(cwd, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            streams = []
            try:
                for name in ("stdout.log", "stderr.log"):
                    fd = os.open(
                        name,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                        0o600,
                        dir_fd=descriptor,
                    )
                    streams.append(os.fdopen(fd, "wb"))
                with self._lock:
                    if invocation_id in self._children:
                        raise ArtifactError("artifact_binding_mismatch")
                    process = subprocess.Popen(
                        argv,
                        cwd=cwd,
                        env=dict(env),
                        stdin=subprocess.DEVNULL,
                        stdout=streams[0],
                        stderr=streams[1],
                        shell=False,
                        start_new_session=True,
                    )
                    child = _Child(process=process, group=process.pid)
                    self._children[invocation_id] = child
                code = self._wait_exit(child, timeout_seconds)
                timed_out = False
                if code is None:
                    with self._lock:
                        if child.lost:
                            raise ArtifactError("build_recovery_required")
                    timed_out = True
                    if self.cancel(invocation_id) == "unknown":
                        raise ArtifactError("build_recovery_required")
                    code = self._wait_exit(child, 0)
                if code is None or not self._group_finished(child):
                    raise ArtifactError("build_recovery_required")
                return ProcessResult(
                    invocation_id=invocation_id,
                    exit_code=code,
                    stdout_ref=invocation_id + "/stdout.log",
                    stderr_ref=invocation_id + "/stderr.log",
                    timed_out=timed_out,
                )
            finally:
                for stream in streams:
                    stream.close()
        except (OSError, ValueError):
            raise ArtifactError("build_recovery_required") from None
        finally:
            os.close(descriptor)

    def cancel(self, invocation_id: str) -> Literal["stopped", "already_finished", "unknown"]:
        """Share TERM/KILL/reap eligibility across every run/cancel waiter; retain unknown state."""
        self._supported()
        with self._lock:
            child = self._children.get(invocation_id)
            if child is None:
                return "unknown"
            if child.complete:
                return "already_finished"
            self._reap(child)
            if child.lost:
                return "unknown"
            if child.exit_code is not None:
                return "already_finished" if child.complete else "unknown"
            if not self._signal(child, signal.SIGTERM):
                return "already_finished" if child.complete else "unknown"
        code = self._wait_exit(child, 2)
        if code is None:
            with self._lock:
                if child.lost:
                    return "unknown"
                if not self._signal(child, signal.SIGKILL):
                    return "stopped" if child.complete else "unknown"
            code = self._wait_exit(child, 2)
        if code is None:
            return "unknown"
        return "stopped" if self._group_finished(child) else "unknown"


class _PendingLog:
    """Read and publish only one original operation's retained private intent."""

    def __init__(self, directory: Path, owner: OperationContext):
        self.directory, self.owner = directory, owner

    def read(self) -> PendingExecution | None:
        """Treat absence as absence, but corrupt/mismatched state as explicit recovery."""
        from dango.transformation.artifacts import _json, _read

        fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                raw = _read(fd, "pending.json")
            except FileNotFoundError:
                return None
            _json(raw)
            value = PendingExecution.model_validate_json(raw)
            if (value.owner.operation_id, value.owner.project_id, value.owner.actor_id) != (
                self.owner.operation_id,
                self.owner.project_id,
                self.owner.actor_id,
            ):
                raise ArtifactError("artifact_binding_mismatch")
            return value
        except (ValueError, TypeError, OSError):
            raise ArtifactError("build_recovery_required") from None
        finally:
            os.close(fd)

    def save(self, value: PendingExecution) -> None:
        """Revalidate phase/owner/nested snapshots before atomic durable publication."""
        checked = PendingExecution.model_validate_json(value.model_dump_json())
        if checked.owner != self.owner:
            raise ArtifactError("artifact_binding_mismatch")
        atomic_json(self.directory, "pending.json", checked.model_dump_json().encode())


@contextmanager
def _pending_log(
    root: Path, workspace: Workspace, context: OperationContext
) -> Iterator[_PendingLog]:
    """Hold the persistent operation lock before workspace/allocator locks, without SQL transactions."""
    import hashlib

    key = hashlib.sha256(context.operation_id.encode()).hexdigest()
    directory = private_directory(
        root, (".dango", "state", "executions", workspace.workspace_id, key)
    )
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    lock = os.open("operation.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    try:
        before = os.fstat(lock)
        if (
            before.st_uid != os.getuid()
            or not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or stat.S_IMODE(before.st_mode) != 0o600
        ):
            raise ArtifactError("artifact_binding_mismatch")
        fcntl.flock(lock, fcntl.LOCK_EX)
        after = os.stat("operation.lock", dir_fd=fd, follow_symlinks=False)
        if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
            raise ArtifactError("build_recovery_required")
        yield _PendingLog(directory, context)
    finally:
        os.close(lock)
        os.close(fd)


def _release_after_exit(services: ExecutorServices, value: PendingExecution) -> None:
    """Refuse cleanup of unknown/running effects; preserve all original capture pins."""
    if value.phase not in {"exited", "finalized"} or value.exit_code is None:
        raise ArtifactError("build_recovery_required")
    release_pins(services, value.owner, value.pins)


class CandidateExecutor:
    """Require existing trusted service owners; missing native preparation refuses safely."""

    def __init__(
        self,
        project_root: Path,
        bundle_resolver: Callable[[str], BundleProfile],
        process_port: ProcessPort,
        *,
        execution_services: ExecutorServices | None = None,
        runtime_resolver: Callable[[str], InstalledRuntime] | None = None,
    ) -> None:
        self.root, self.bundle_resolver, self.port = project_root, bundle_resolver, process_port
        self.services, self.runtime_resolver = execution_services, runtime_resolver
        self._owners: dict[str, OperationContext] = {}

    @_safe
    def run_candidate(
        self,
        context: OperationContext,
        plan: BuildPlan,
        workspace: Workspace,
        inputs: InputSet,
    ) -> BuildReceipt:
        """Reject unbound authority before any process or private mutation.

        Actor-namespace/read-only/defer preparation is still a named qualification
        gate. The source-local draft deliberately does not invent driver options.
        """
        if self.services is None or self.runtime_resolver is None:
            raise ArtifactError("artifact_unsupported")
        admitted(self.services, context, plan, workspace, inputs)
        runtime = InstalledRuntime.model_validate_json(
            self.runtime_resolver(self.services.allocator.bundle).model_dump_json()
        )
        profile = self.bundle_resolver(runtime.bundle_id)
        profile = BundleProfile.model_validate(profile.model_dump())
        if profile.profile_id != runtime.profile_id or (
            profile.status != "qualified"
            and not (
                self.services.development_fixture
                and runtime.mode == "development_fixture"
                and profile.status == "candidate"
            )
        ):
            raise ArtifactError("artifact_unsupported")
        runtime.verify()
        committed_project(self.root, plan)
        native_catalog_recipe()
        raise ArtifactError("build_recovery_required")

    @_safe
    def cancel(self, context: OperationContext, invocation_id: str) -> OutcomeReceipt:
        """Require the admitted cancel request and original owner before consulting the port."""
        if self.services is None:
            raise ArtifactError("artifact_unsupported")
        request = OperationRequest(
            operation_name="transformation.cancel", payload={"invocation_id": invocation_id}
        )
        inspection = self.services.workspaces.store.inspect_effect(
            context, context.operation_id, "transformation.cancel"
        )
        owner = self._owners.get(invocation_id)
        if (
            inspection.operation_name != request.operation_name
            or inspection.request_digest != request_digest(context, request)
            or (
                owner is not None
                and (owner.project_id, owner.actor_id) != (context.project_id, context.actor_id)
            )
        ):
            raise ArtifactError("artifact_binding_mismatch")
        if owner is None:
            return OutcomeReceipt(
                operation_id=context.operation_id,
                status="recovery_required",
                result_ref=invocation_id,
                error_code="build_recovery_required",
                action="recover_build",
            )
        outcome = self.port.cancel(invocation_id)
        if outcome == "already_finished":
            return OutcomeReceipt(
                operation_id=context.operation_id, status="success", result_ref=invocation_id
            )
        return OutcomeReceipt(
            operation_id=context.operation_id,
            status="cancelled" if outcome == "stopped" else "recovery_required",
            result_ref=invocation_id,
            error_code="build_cancelled" if outcome == "stopped" else "build_recovery_required",
            action="retry_build" if outcome == "stopped" else "recover_build",
        )
