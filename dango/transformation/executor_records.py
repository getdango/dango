"""dango/transformation/executor_records.py

Bind installed development runtime bytes and private pending execution facts without granting access.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import stat
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Literal

from pydantic import Field, field_serializer, field_validator, model_validator
from typing_extensions import Self

from dango.operations.contracts import (
    OperationContext,
    OperationRequest,
    OutcomeReceipt,
    request_digest,
)
from dango.storage.catalogs import CatalogAllocator
from dango.storage.inputs import InputCaptureService, InputSet
from dango.storage.workspace_records import Workspace
from dango.storage.workspaces import WorkspaceService
from dango.transformation.artifact_records import Digest, LogicalPath, Record, Text
from dango.transformation.artifacts import ArtifactError, BuildPlan, BuildReceipt, _json

PROFILE = "t44a-python314-duckdb2-linux-amd64-development"
FIXTURE_HASH = "b6879d50f7220b8afa1a1b6b6266e27db6c3492a8fa2bc71747656c6411af449"


class InstalledFile(Record):
    """Snapshot one canonical regular installed file, excluding read access time."""

    path: Text
    sha256: Digest
    device: int = Field(ge=0)
    inode: int = Field(ge=0)
    uid: int = Field(ge=0)
    gid: int = Field(ge=0)
    mode: int = Field(ge=0)
    size: int = Field(ge=0)
    modified_ns: int
    changed_ns: int

    @field_validator("path")
    @classmethod
    def canonical_path(cls, value: str) -> str:
        """Validate portable absolute syntax without opening a filesystem in a validator."""
        path = Path(value)
        if not path.is_absolute() or ".." in path.parts or str(path) != value:
            raise ValueError("artifact_invalid")
        return value

    @classmethod
    def observe(cls, path: Path) -> InstalledFile:
        """Hash a canonical no-follow file and refuse concurrent structural/content changes."""
        try:
            if path.resolve(strict=True) != path:
                raise ArtifactError("artifact_binding_mismatch")
            if not hasattr(os, "O_NONBLOCK") or not hasattr(os, "O_NOFOLLOW"):
                raise ArtifactError("artifact_unsupported")
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                    raise ArtifactError("artifact_binding_mismatch")
                digest = hashlib.sha256(stream.read()).hexdigest()
                after = os.fstat(stream.fileno())
            identity = ("st_dev", "st_ino", "st_uid", "st_gid", "st_mode")
            fields = (*identity, "st_size", "st_mtime_ns", "st_ctime_ns")
            if any(getattr(before, key) != getattr(after, key) for key in fields):
                raise ArtifactError("artifact_binding_mismatch")
            return cls(
                path=str(path),
                sha256=digest,
                device=after.st_dev,
                inode=after.st_ino,
                uid=after.st_uid,
                gid=after.st_gid,
                mode=after.st_mode,
                size=after.st_size,
                modified_ns=after.st_mtime_ns,
                changed_ns=after.st_ctime_ns,
            )
        except ArtifactError:
            raise
        except (OSError, ValueError):
            raise ArtifactError("artifact_binding_mismatch") from None

    def verify(self) -> None:
        """Require the actual current installed bytes and identities to remain exact."""
        if self != self.observe(Path(self.path)):
            raise ArtifactError("artifact_binding_mismatch")


class InstalledRuntime(Record):
    """Carry trusted installation evidence; this immutable record is not authentication."""

    bundle_id: Text
    profile_id: Text
    os: Literal["linux", "darwin"]
    architecture: Text
    mode: Literal["development_fixture", "qualified"]
    evidence_ref: Text
    fixture_sha256: Digest
    launcher: InstalledFile
    payload: tuple[InstalledFile, ...]
    interpreter: InstalledFile
    adbc_manifest: InstalledFile
    adbc_library: InstalledFile
    extensions: tuple[InstalledFile, ...]
    environment: Mapping[Text, Text]

    @field_validator("environment")
    @classmethod
    def freeze_environment(cls, value: Mapping[str, str]) -> Mapping[str, str]:
        """Snapshot only required runtime location settings, never credential additions."""
        if not set(value) <= {"ADBC_DRIVER_PATH", "DUCKDB_EXTENSION_DIRECTORY"}:
            raise ValueError("artifact_invalid")
        return MappingProxyType(dict(value))

    @field_serializer("environment")
    def serialize_environment(self, value: Mapping[str, str]) -> dict[str, str]:
        """Produce detached ordinary JSON for durable private intent."""
        return dict(value)

    @model_validator(mode="after")
    def complete_installation(self) -> Self:
        """Require the exact candidate fixture identity and complete native dependencies."""
        if (
            not self.payload
            or not self.extensions
            or self.profile_id != PROFILE
            or self.fixture_sha256 != FIXTURE_HASH
        ):
            raise ValueError("artifact_invalid")
        if len({v.path for v in self.files()}) != len(self.files()):
            raise ValueError("artifact_invalid")
        return self

    def files(self) -> tuple[InstalledFile, ...]:
        """Enumerate all distinct launch and native dependency bytes for revalidation."""
        tools = (self.launcher, *self.payload, self.interpreter)
        return (*tools, self.adbc_manifest, self.adbc_library, *self.extensions)

    def child_home(self, home: Path) -> str:
        """Bind a fresh private home to the verified runtime's existing extension cache."""
        self.verify()
        root = Path(self.extensions[0].path).parent
        names = {Path(value.path).name for value in self.extensions}
        if (
            home.resolve(strict=True) != home
            or names != {"ducklake.duckdb_extension", "postgres_scanner.duckdb_extension"}
            or any(
                (root / "v2.0.0/linux_amd64" / Path(value.path).name).resolve(strict=True)
                != Path(value.path)
                for value in self.extensions
            )
        ):
            raise ArtifactError("artifact_binding_mismatch")
        cache = home / ".duckdb"
        cache.mkdir(mode=0o700)
        (cache / "extensions").symlink_to(root)
        return str(home)

    def verify(self) -> None:
        """Recheck every installed file before process creation, without PATH discovery."""
        for value in self.files():
            value.verify()


@dataclass(frozen=True)
class ExecutorServices:
    """Inject existing trusted owners; request data cannot enable development admission."""

    workspaces: WorkspaceService
    inputs: InputCaptureService
    allocator: CatalogAllocator
    development_fixture: bool = False

    def validate(self) -> None:
        """Reject a mixed allocator/store/root graph before any credential or native call."""
        if (
            type(self.development_fixture) is not bool
            or self.workspaces.allocator is not self.allocator
            or self.inputs.allocator is not self.allocator
            or self.inputs.workspaces is not self.workspaces
            or self.inputs.store is not self.workspaces.store
            or self.inputs.root != self.workspaces.root
        ):
            raise ArtifactError("artifact_binding_mismatch")


class OwnPin(Record):
    """Retain only this original build operation's pin identities for cleanup/recovery."""

    workspace_id: Text
    pin_id: Text


class PendingExecution(Record):
    """Persist honest prelaunch facts, never a fabricated final native invocation binding."""

    schema_version: Literal[1]
    handle: Text
    owner: OperationContext
    request_digest: Digest
    plan: BuildPlan
    runtime: InstalledRuntime
    workspace: Workspace
    inputs_json: str
    source_files: Mapping[LogicalPath, Digest]
    pins: tuple[OwnPin, ...]
    phase: Literal["prepared", "running", "exited", "recovery_required", "finalized"]
    exit_code: int | None
    native_invocation_id: Text | None

    @field_validator("inputs_json")
    @classmethod
    def canonical_inputs(cls, value: str) -> str:
        """Retain only validated canonical immutable bytes, never a storage-model alias."""
        _json(value.encode())
        inputs = InputSet.model_validate_json(value)
        return json.dumps(
            inputs.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )

    @property
    def inputs(self) -> InputSet:
        """Decode a fresh public snapshot; caller mutation cannot change retained provenance."""
        return InputSet.model_validate_json(self.inputs_json)

    @field_validator("schema_version", mode="before")
    @classmethod
    def exact_version(cls, value: object) -> object:
        """Keep bool distinct from the integer schema identity."""
        if type(value) is not int or value != 1:
            raise ValueError("artifact_invalid")
        return value

    @field_validator("source_files")
    @classmethod
    def freeze_files(cls, value: Mapping[str, str]) -> Mapping[str, str]:
        """Detach committed source hashes from mutable caller mappings."""
        return MappingProxyType(dict(value))

    @field_serializer("source_files")
    def serialize_files(self, value: Mapping[str, str]) -> dict[str, str]:
        """Serialize the private source inventory without mutable aliases."""
        return dict(value)

    @model_validator(mode="after")
    def phase_and_owner(self) -> Self:
        """Reject invented prelaunch outcomes and mismatched retained public snapshots."""
        owner = OperationContext.model_validate(self.owner.model_dump())
        workspace = Workspace.model_validate(self.workspace.model_dump())
        inputs = self.inputs
        payload: dict[str, object] = {
            "plan": self.plan.model_dump(mode="json"),
            "workspace": workspace.model_dump(mode="json"),
            "inputs": inputs.model_dump(mode="json"),
        }
        expected = request_digest(
            owner, OperationRequest(operation_name="transformation.run_candidate", payload=payload)
        )
        if self.request_digest != expected:
            raise ValueError("artifact_binding_mismatch")
        if (
            len(
                {
                    (owner.project_id, owner.actor_id),
                    (workspace.project_id, workspace.actor_id),
                    (inputs.project_id, inputs.actor_id),
                }
            )
            != 1
            or (self.plan.workspace_id, self.plan.input_set_id, self.plan.code_commit)
            != (self.workspace.workspace_id, self.inputs.input_set_id, self.workspace.code_commit)
            or len({p.workspace_id for p in self.pins}) != len(self.pins)
            or len({p.pin_id for p in self.pins}) != len(self.pins)
            or not self.source_files
            or (
                self.phase in {"prepared", "running"}
                and (self.exit_code is not None or self.native_invocation_id is not None)
            )
            or (self.phase in {"exited", "finalized"} and self.exit_code is None)
            or (self.phase == "finalized" and self.native_invocation_id is None)
        ):
            raise ValueError("artifact_binding_mismatch")
        return self


class PendingLog:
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
        from dango.transformation.executor_prepare import atomic_json

        atomic_json(self.directory, "pending.json", checked.model_dump_json().encode())


@contextmanager
def pending_log(
    root: Path, workspace: Workspace, context: OperationContext
) -> Iterator[PendingLog]:
    """Hold the persistent operation lock before workspace/allocator locks, without SQL transactions."""
    from dango.transformation.executor_prepare import private_directory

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
        yield PendingLog(directory, context)
    finally:
        os.close(lock)
        os.close(fd)


def release_after_exit(services: ExecutorServices, value: PendingExecution) -> None:
    """Refuse cleanup of unknown/running effects; preserve all original capture pins."""
    if value.phase not in {"exited", "finalized"} or value.exit_code is None:
        raise ArtifactError("build_recovery_required")
    from dango.transformation.executor_prepare import release_pins

    release_pins(services, value.owner, value.pins)


def finalize_artifacts(
    target: Path,
    plan: BuildPlan,
    bundle_id: str,
    exit_code: int,
    required: tuple[str, ...],
    source_files: Mapping[str, str],
) -> BuildReceipt:
    """Publish final binding only from current native bytes and an actual known wait exit.

    Caller must have confirmed owned group exit and created a fresh target for this
    invocation. Opaque diagnostics remain private; they never override node outcomes.
    """
    from uuid import UUID

    from dango.transformation.artifacts import (
        ArtifactEvidence,
        InvocationBinding,
        _json,
        _read,
        parse_artifacts,
    )
    from dango.transformation.executor_prepare import atomic_json

    if type(exit_code) is not int:
        raise ArtifactError("build_recovery_required")
    fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        entries = {}
        for name in ("manifest.json", "run_results.json", "catalog.json"):
            try:
                raw = _read(fd, name)
            except FileNotFoundError:
                if name == "catalog.json":
                    continue
                raise ArtifactError("artifact_missing") from None
            entries[name] = (
                raw,
                ArtifactEvidence(
                    sha256=hashlib.sha256(raw).hexdigest(),
                    byte_length=len(raw),
                    evidence_ref="private:sha256:" + hashlib.sha256(raw).hexdigest(),
                ),
            )
        native = _json(entries["manifest.json"][0])["metadata"]["invocation_id"]
        if type(native) is not str or str(UUID(native)) != native:
            raise ArtifactError("artifact_binding_mismatch")
        binding = InvocationBinding(
            schema_version=1,
            plan=plan,
            invocation_id=native,
            bundle_id=bundle_id,
            exit_code=exit_code,
            warn_policy="error",
            required_node_ids=required,
            native_profile="t44a-dbt-oss-2.0.8-manifest12-results6",
            artifacts={name: data[1] for name, data in entries.items()},
            supplied_project_files=source_files,
            diagnostics={},
        )
        try:
            os.stat("invocation.json", dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise ArtifactError("artifact_binding_mismatch")
        atomic_json(target, "invocation.json", binding.model_dump_json().encode())
    except (ValueError, TypeError, KeyError):
        raise ArtifactError("artifact_binding_mismatch") from None
    finally:
        os.close(fd)
    artifacts = parse_artifacts(target, plan.code_commit, plan.input_set_id, plan.command)
    successful = exit_code == 0 and all(n.status == "success" for n in artifacts.node_outcomes)
    successful = successful and all(
        f.disposition == "observed_admitted" for f in artifacts.support_inventory
    )
    return BuildReceipt(
        plan_hash=plan.plan_hash,
        workspace_id=plan.workspace_id,
        input_set_id=plan.input_set_id,
        code_commit=plan.code_commit,
        bundle_id=bundle_id,
        invocation_id=native,
        exit_code=exit_code,
        status="success" if successful else "failed",
        artifacts=artifacts,
        error_code=None if successful else "build_failed",
        action=None if successful else "inspect_private_build_evidence",
    )


def final_outcome(value: PendingExecution, receipt: BuildReceipt) -> OutcomeReceipt:
    """Anchor the complete original finalized snapshot in the immutable canonical outcome."""
    binding = receipt.artifacts.binding if receipt.artifacts is not None else None
    if (
        binding is None
        or value.phase != "finalized"
        or binding.plan != value.plan
        or receipt.bundle_id != value.runtime.bundle_id
        or receipt.exit_code != value.exit_code
        or receipt.invocation_id != value.native_invocation_id
        or dict(binding.supplied_project_files) != dict(value.source_files)
    ):
        raise ArtifactError("artifact_binding_mismatch")
    raw = value.model_dump_json().encode() + b"\n" + receipt.model_dump_json().encode()
    evidence = "private:execution-sha256:" + hashlib.sha256(raw).hexdigest()
    return OutcomeReceipt(
        operation_id=value.owner.operation_id,
        status=receipt.status,
        result_ref=receipt.invocation_id,
        error_code=receipt.error_code,
        action=receipt.action,
        evidence_refs=(evidence,),
    )
