"""dango/transformation/executor_prepare.py

Join admitted services, immutable committed source and the allocator's exact private launch boundary.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Literal

from dango.operations.contracts import OperationContext, OperationRequest, request_digest
from dango.storage.catalogs import CatalogBinding
from dango.storage.inputs import InputSet
from dango.storage.workspace_records import Workspace
from dango.storage.workspace_state import current_binding
from dango.transformation.artifacts import ArtifactError, BuildPlan, BuildReceipt
from dango.transformation.executor_records import ExecutorServices, OwnPin

OPERATION = "transformation.run_candidate"


def admitted(
    services: ExecutorServices,
    context: OperationContext,
    plan: BuildPlan,
    workspace: Workspace,
    inputs: InputSet,
) -> str:
    """Match canonical original request and current service-owned records before staging."""
    services.validate()
    context = OperationContext.model_validate(context.model_dump())
    plan = BuildPlan.model_validate(plan.model_dump())
    workspace = Workspace.model_validate(workspace.model_dump())
    inputs = InputSet.model_validate_json(inputs.model_dump_json())
    payload: dict[str, object] = {
        "plan": plan.model_dump(mode="json"),
        "workspace": workspace.model_dump(mode="json"),
        "inputs": inputs.model_dump(mode="json"),
    }
    expected = request_digest(context, OperationRequest(operation_name=OPERATION, payload=payload))
    inspection = services.workspaces.store.inspect_effect(context, context.operation_id, OPERATION)
    if (
        inspection.operation_name != OPERATION
        or inspection.request_digest != expected
        or inspection.state == "finalized"
        or (context.project_id, context.actor_id) != (workspace.project_id, workspace.actor_id)
        or (context.project_id, context.actor_id) != (inputs.project_id, inputs.actor_id)
        or (plan.workspace_id, plan.code_commit, plan.input_set_id)
        != (workspace.workspace_id, workspace.code_commit, inputs.input_set_id)
        or inputs.state != "ready"
        or workspace.state != "ready"
        or workspace.workspace_id == inputs.workspace_id
    ):
        raise ArtifactError("artifact_binding_mismatch")
    if services.workspaces.get(context, workspace.workspace_id) != workspace:
        raise ArtifactError("artifact_binding_mismatch")
    current = services.inputs.inspect_capture(context, inputs.input_set_id)
    if current.model_dump() != inputs.model_dump():
        raise ArtifactError("artifact_binding_mismatch")
    return expected


def acquire_pins(
    services: ExecutorServices,
    context: OperationContext,
    workspace: Workspace,
    inputs: InputSet,
    handle: str,
) -> tuple[OwnPin, ...]:
    """Acquire original-operation build pins without releasing any capture-owned pin."""
    pins = []
    for identity in sorted({workspace.workspace_id, inputs.workspace_id}):
        pin = services.workspaces.acquire_pin(context, identity, "build", handle)
        pins.append(OwnPin(workspace_id=identity, pin_id=pin.pin_id))
    return tuple(pins)


def release_pins(
    services: ExecutorServices, context: OperationContext, pins: tuple[OwnPin, ...]
) -> None:
    """Release exactly recorded build pins, only after the caller has confirmed child exit."""
    for pin in pins:
        services.workspaces.release_pin(context, pin.workspace_id, pin.pin_id)


@contextmanager
def catalog_launch_scope(
    services: ExecutorServices,
    context: OperationContext,
    requests: tuple[tuple[CatalogBinding, Literal["read", "write"]], ...],
) -> Iterator[Mapping[str, dict[str, str]]]:
    """Mirror ALL public attach checks before private profile use; hold no SQLite transaction.

    This finite private allocator coupling is deliberate. Service/pin calls must be
    completed before entry and after exit; allocator identities are ordered here.
    Read authorization alone does not establish a subprocess read-only attachment.
    """
    services.validate()
    unique: dict[str, tuple[CatalogBinding, Literal["read", "write"]]] = {}
    for binding, action in requests:
        prior = unique.get(binding.binding_id)
        if prior is not None and prior != (binding, action):
            raise ArtifactError("artifact_binding_mismatch")
        unique[binding.binding_id] = (binding, action)
    with ExitStack() as stack:
        credentials = {}
        for identity, (binding, action) in sorted(unique.items()):
            owned = stack.enter_context(
                services.allocator._scope(context, binding.workspace_id, binding)
            )
            if (
                binding.state != "ready"
                or owned.record is None
                or owned.record["phase"] != "prepared"
            ):
                raise ArtifactError("artifact_binding_mismatch")
            credential = services.allocator._access(context, binding, action)
            owned.validate_root()
            stack.enter_context(owned.root())
            services.allocator.port.inspect_owned(binding, credential, owned.record["native"])
            credentials[identity] = credential
        yield credentials


def bindings(
    services: ExecutorServices,
    context: OperationContext,
    workspace: Workspace,
    inputs: InputSet,
) -> tuple[CatalogBinding, CatalogBinding]:
    """Resolve current owned records without confusing that read with native authorization."""
    output, _ = current_binding(services.allocator, context, workspace.workspace_id)
    captured, _ = current_binding(services.allocator, context, inputs.workspace_id)
    if (
        output.binding_id == captured.binding_id
        or output.data_root_ref == captured.data_root_ref
        or output.metadata_schema == captured.metadata_schema
        or output.binding_id != workspace.catalog_binding_ref
        or output.data_root_ref != workspace.data_root_ref
        or any(
            not r.captured_relation_ref.startswith(captured.binding_id + "/")
            for r in inputs.selected_upstream_relations
        )
    ):
        raise ArtifactError("artifact_binding_mismatch")
    return output, captured


def private_directory(root: Path, parts: tuple[str, ...]) -> Path:
    """Create task-private state through no-follow descriptors, refusing foreign writable state."""
    if not root.is_absolute() or root.resolve(strict=True) != root:
        raise ArtifactError("artifact_binding_mismatch")
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts:
            if not part or part in {".", ".."} or "/" in part:
                raise ArtifactError()
            try:
                os.mkdir(part, 0o700, dir_fd=fd)
            except FileExistsError:
                pass
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            mode = stat.S_IMODE(info.st_mode)
            if info.st_uid != os.getuid() or mode & 0o022 or (part == parts[-1] and mode != 0o700):
                raise ArtifactError("artifact_binding_mismatch")
    finally:
        os.close(fd)
    return root.joinpath(*parts)


def atomic_json(directory: Path, name: str, payload: bytes) -> None:
    """Fsync validated private JSON and its containing directory before publishing a generation."""
    if "/" in name or name in {"", ".", ".."}:
        raise ArtifactError()
    json.loads(payload)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    temporary = "." + os.urandom(16).hex() + ".pending"
    try:
        output = os.open(
            temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd
        )
        with os.fdopen(output, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
        os.fsync(fd)
    finally:
        try:
            os.unlink(temporary, dir_fd=fd)
        except FileNotFoundError:
            pass
        os.close(fd)


def committed_project(root: Path, plan: BuildPlan) -> dict[str, bytes]:
    """Read one complete finite committed project revision, never a mutable checkout override.

    The controlled fixture commits dbt/<definition_revision>/ trees A and B in the
    SAME code commit. This is not a general project registry or source compiler.
    """
    revision = plan.definition_revision
    if revision not in {"A", "B"}:
        raise ArtifactError("artifact_unsupported")
    if (
        not root.is_absolute()
        or root.resolve(strict=True) != root
        or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", plan.code_commit)
    ):
        raise ArtifactError("artifact_binding_mismatch")
    # Repository, object stores, replacement namespaces and config injection may
    # otherwise reinterpret unchanged object IDs. These settings are per-call.
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(
        GIT_NO_REPLACE_OBJECTS="1", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull
    )

    def git(*args: str) -> bytes:
        """Use literal argument arrays and finite output to read the exact local object."""
        result = subprocess.run(
            ("git", "--no-replace-objects", "-C", str(root), *args),
            env=environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=30,
            check=False,
        )
        if result.returncode != 0 or len(result.stdout) > 8388608:
            raise ArtifactError("artifact_binding_mismatch")
        return result.stdout

    if (
        git("rev-parse", "--show-toplevel").decode().strip() != str(root)
        or git("rev-parse", "--verify", "HEAD^{commit}").decode().strip() != plan.code_commit
    ):
        raise ArtifactError("artifact_binding_mismatch")
    prefix = "dbt/" + revision + "/"
    rows = git("ls-tree", "-rz", "--full-tree", plan.code_commit, "--", prefix).split(b"\0")
    files = {}
    for row in filter(None, rows):
        metadata, path = row.split(b"\t", 1)
        mode, kind, identity = metadata.decode().split()
        name = path.decode()
        if mode != "100644" or kind != "blob" or not name.startswith(prefix):
            raise ArtifactError("artifact_unsupported")
        relative = name[len(prefix) :]
        if not relative or any(p in {"", ".", ".."} for p in relative.split("/")):
            raise ArtifactError()
        if not relative.endswith((".sql", ".yml", ".yaml", ".csv", ".md", ".json")):
            raise ArtifactError("artifact_unsupported")
        if relative.startswith("macros/") or relative in {
            "packages.yml",
            "dependencies.yml",
            "package-lock.yml",
        }:
            raise ArtifactError("artifact_unsupported")
        files[relative] = git("cat-file", "blob", identity)
    if "dbt_project.yml" not in files or sum(map(len, files.values())) > 8388608:
        raise ArtifactError("artifact_missing")
    return files


def stage_project(directory: Path, files: Mapping[str, bytes]) -> dict[str, str]:
    """Materialize a fresh exact committed inventory, with no collision or symlink overwrite."""
    hashes = {}
    for name, raw in sorted(files.items()):
        parts = tuple(name.split("/"))
        parent = private_directory(directory, parts[:-1]) if len(parts) > 1 else directory
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            output = os.open(
                parts[-1], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400, dir_fd=fd
            )
            with os.fdopen(output, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.fsync(fd)
        finally:
            os.close(fd)
        hashes[name] = hashlib.sha256(raw).hexdigest()
    return hashes


def verify_stage(directory: Path, inventory: Mapping[str, str]) -> None:
    """Refuse changed, added or substituted staged files before native preparation/use."""
    observed = {}
    for path in directory.rglob("*"):
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or info.st_uid != os.getuid():
            raise ArtifactError("artifact_binding_mismatch")
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ArtifactError("artifact_binding_mismatch")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            raw = stream.read(8388609)
            after = os.fstat(stream.fileno())
        keys = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
        if len(raw) > 8388608 or any(getattr(before, k) != getattr(after, k) for k in keys):
            raise ArtifactError("artifact_binding_mismatch")
        observed[str(path.relative_to(directory))] = hashlib.sha256(raw).hexdigest()
    if observed != dict(inventory):
        raise ArtifactError("artifact_binding_mismatch")


def selected_nodes(manifest: Mapping[str, object], plan: BuildPlan) -> tuple[str, ...]:
    """Validate the finite closure using native manifest edges, not a second SQL/DAG parser."""
    nodes, children, parents = (manifest[key] for key in ("nodes", "child_map", "parent_map"))
    if not all(type(v) is dict for v in (nodes, children, parents)):
        raise ArtifactError()
    assert isinstance(nodes, dict) and isinstance(children, dict) and isinstance(parents, dict)
    if plan.command == "docs_generate":
        if plan.start_nodes or plan.included_descendants or plan.expected_outputs:
            raise ArtifactError("artifact_binding_mismatch")
        return ()
    for values in (
        plan.start_nodes,
        plan.included_descendants,
        plan.deferred_upstreams,
        plan.expected_outputs,
        plan.selectors,
    ):
        if len(set(values)) != len(values):
            raise ArtifactError("artifact_binding_mismatch")
    starts = set(plan.start_nodes)
    if not starts or len(starts) != len(plan.start_nodes) or not starts <= nodes.keys():
        raise ArtifactError("artifact_binding_mismatch")
    closure, todo = set(starts), list(starts)
    while todo:
        identity = todo.pop()
        edges = children.get(identity, [])
        if type(edges) is not list or any(type(v) is not str for v in edges):
            raise ArtifactError()
        for child in edges:
            if child not in nodes:
                raise ArtifactError()
            if child not in closure:
                closure.add(child)
                todo.append(child)
    if (
        closure - starts != set(plan.included_descendants)
        or not set(plan.expected_outputs) <= closure
    ):
        raise ArtifactError("artifact_binding_mismatch")
    deferred: set[str] = set()
    for identity in closure:
        edges = parents.get(identity, [])
        if type(edges) is not list or any(type(v) is not str for v in edges):
            raise ArtifactError()
        deferred.update(parent for parent in edges if parent not in closure)
    if deferred != set(plan.deferred_upstreams):
        raise ArtifactError("artifact_binding_mismatch")
    return tuple(sorted(closure))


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


def native_catalog_recipe() -> None:
    """Refuse the unqualified namespace/read-only/defer join instead of inventing driver keys.

    The bounded installed-help/config stage must establish actual supported options
    before this internal capability boundary can be implemented and admitted.
    """
    raise ArtifactError("artifact_unsupported")
