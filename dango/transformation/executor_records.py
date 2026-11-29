"""dango/transformation/executor_records.py

Bind installed development runtime bytes and private pending execution facts without granting access.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Literal

from pydantic import Field, field_serializer, field_validator, model_validator
from typing_extensions import Self

from dango.operations.contracts import OperationContext, OperationRequest, request_digest
from dango.storage.catalogs import CatalogAllocator
from dango.storage.inputs import InputCaptureService, InputSet
from dango.storage.workspace_records import Workspace
from dango.storage.workspaces import WorkspaceService
from dango.transformation.artifact_records import Digest, LogicalPath, Record, Text
from dango.transformation.artifacts import ArtifactError, BuildPlan, _json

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
            fields = (
                "st_dev",
                "st_ino",
                "st_uid",
                "st_gid",
                "st_mode",
                "st_size",
                "st_mtime_ns",
                "st_ctime_ns",
            )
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
        paths = [v.path for v in self.files()]
        if len(set(paths)) != len(paths):
            raise ValueError("artifact_invalid")
        return self

    def files(self) -> tuple[InstalledFile, ...]:
        """Enumerate all distinct launch and native dependency bytes for revalidation."""
        return (
            self.launcher,
            *self.payload,
            self.interpreter,
            self.adbc_manifest,
            self.adbc_library,
            *self.extensions,
        )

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
            (self.owner.project_id, self.owner.actor_id)
            != (self.workspace.project_id, self.workspace.actor_id)
            or (self.owner.project_id, self.owner.actor_id)
            != (self.inputs.project_id, self.inputs.actor_id)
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
