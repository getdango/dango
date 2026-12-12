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
from typing import TYPE_CHECKING, Literal

from dango.operations.contracts import OperationContext, OperationRequest, request_digest
from dango.operations.store import EffectInspection
from dango.storage.catalogs import CatalogBinding, _quote
from dango.storage.inputs import InputSet
from dango.storage.workspace_records import Workspace
from dango.storage.workspace_state import current_binding
from dango.transformation.artifacts import ArtifactError, BuildPlan, selected_nodes
from dango.transformation.executor_records import ExecutorServices, InstalledRuntime, OwnPin
from dango.transformation.executor_records import finalize_artifacts as finalize_artifacts

if TYPE_CHECKING:
    from dango.transformation.executor import ProcessPort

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
    inspection = execution_identity(services, context, plan, workspace, inputs)
    expected = inspection.request_digest
    if (
        inspection.state == "finalized"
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


def native_catalog_recipe(
    directory: Path,
    output: CatalogBinding | None,
    captured: CatalogBinding | None,
    credentials: Mapping[str, dict[str, str]],
) -> None:
    """Declare credential-free parse catalogs, or checked physical namespaces for launch."""
    from dango.storage.catalogs import _dsn

    if (output is None) != (captured is None):
        raise ArtifactError("artifact_binding_mismatch")
    rows = []
    for alias, binding, read_only in (("candidate", output, False), ("captured", captured, True)):
        options: dict[str, str | bool | int] = {
            "metadata_path": ":memory:",
            "read_only": True,
            "create_if_not_exists": False,
        }
        if binding is not None:
            options = {
                "metadata_path": "postgres:" + _dsn(credentials[binding.binding_id]),
                "metadata_schema": binding.metadata_schema,
                "data_path": binding.data_root_ref,
                "catalog_database": alias,
                "automatic_migration": False,
                "create_if_not_exists": False,
                "read_only": read_only,
                "data_inlining_row_limit": 0,
            }
        rows.append(
            {
                "name": alias,
                "type": "ducklake",
                "table_format": "default",
                "config": {"duckdb": options},
            }
        )
    atomic_json(directory, "catalogs.yml", json.dumps({"catalogs": rows}).encode())


def prepare_invocation(
    directory: Path,
    files: Mapping[str, bytes],
    plan: BuildPlan,
    runtime: InstalledRuntime,
    inputs: InputSet,
    port: ProcessPort,
    environment: dict[str, str],
) -> tuple[Path, dict[str, str], Path, tuple[str, ...], tuple[str, ...]]:
    """Parse exact source without warehouse credentials; validate support/DAG before native writes."""
    from dango.transformation.artifacts import (
        ArtifactEvidence,
        _json,
        _read,
        inspect_project_inventory,
    )

    if {"profiles.yml", "catalogs.yml"} & files.keys() or plan.command != "build":
        raise ArtifactError("artifact_unsupported")
    environment["HOME"] = runtime.child_home(private_directory(directory, ("home",)))
    stage = private_directory(directory, ("project",))
    inventory = stage_project(stage, files)
    native_catalog_recipe(stage, None, None, {})
    inventory["catalogs.yml"] = hashlib.sha256((stage / "catalogs.yml").read_bytes()).hexdigest()
    config = private_directory(directory, ("profiles",))
    output_profile = {
        "type": "duckdb",
        "path": ":memory:",
        "database": "memory",
        "schema": "sales",
        "threads": 2,
        "extensions": ["postgres_scanner", "ducklake"],
        "settings": {
            "memory_limit": "512MB",
            "max_temp_directory_size": "512MB",
            "extension_directory": str(Path(runtime.extensions[0].path).parent),
        },
    }
    profile = {"probe": {"target": "dev", "outputs": {"dev": output_profile}}}
    atomic_json(config, "profiles.yml", json.dumps(profile).encode())
    target = private_directory(directory, ("parse-target",))
    parse_cwd = private_directory(directory, ("parse-process",))
    common: tuple[str, ...] = ("--project-dir", str(stage), "--profiles-dir", str(config))
    common += ("--log-path", str(directory / "native-logs"), "--log-format", "json")
    result = port.run(
        (runtime.launcher.path, "parse", *common, "--target-path", str(target)),
        cwd=parse_cwd,
        env=environment,
        timeout_seconds=120,
        invocation_id=directory.name + "-parse",
    )
    if result.exit_code != 0 or result.timed_out:
        raise ArtifactError("build_failed")
    verify_stage(stage, inventory)
    fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        raw = _read(fd, "manifest.json")
    finally:
        os.close(fd)
    evidence = ArtifactEvidence(
        sha256=hashlib.sha256(raw).hexdigest(),
        byte_length=len(raw),
        evidence_ref="private:parse-manifest",
    )
    if any(
        f.disposition != "observed_admitted"
        for f in inspect_project_inventory(raw, evidence, inventory)
    ):
        raise ArtifactError("artifact_unsupported")
    manifest = _json(raw)
    required = selected_nodes(manifest, plan)
    # Only exact native names selecting the proven closure may reach the CLI.
    selectors = tuple(manifest["nodes"][node]["name"] + "+" for node in plan.start_nodes)
    if plan.selectors != selectors or not set(plan.expected_outputs) <= set(required):
        raise ArtifactError("artifact_binding_mismatch")
    relations = {r.relation_id: r for r in inputs.selected_upstream_relations}
    used = set()
    for identity in plan.deferred_upstreams:
        node = manifest["nodes"][identity]
        relation_id = node["config"].get("meta", {}).get("captured_relation_id")
        if relation_id not in relations or relation_id in used:
            raise ArtifactError("artifact_binding_mismatch")
        used.add(relation_id)
        relation = relations[relation_id]
        node.update(
            database="captured",
            schema=relation.schema_name,
            alias=relation.table_name,
            relation_name=".".join(
                map(_quote, ("captured", relation.schema_name, relation.table_name))
            ),
        )
        node["config"].update(
            catalog_name="captured",
            database="captured",
            schema=relation.schema_name,
            alias=relation.table_name,
        )
    if used != relations.keys():
        raise ArtifactError("artifact_binding_mismatch")
    state = private_directory(directory, ("captured-state",))
    atomic_json(state, "manifest.json", json.dumps(manifest).encode())
    target = private_directory(directory, ("target",))
    argv = (
        runtime.launcher.path,
        "build",
        *common,
        "--target-path",
        str(target),
        "--select",
        *plan.selectors,
        "--no-manage-state",
        "--defer",
        "--favor-state",
        "--state",
        str(state),
    )
    return stage, inventory, target, required, argv


def execution_identity(
    services: ExecutorServices,
    context: OperationContext,
    plan: BuildPlan,
    workspace: Workspace,
    inputs: InputSet,
) -> EffectInspection:
    """Check exact original request even for immutable historical replay, before private IO."""
    expected = request_digest(
        context,
        OperationRequest(
            operation_name="transformation.run_candidate",
            payload={
                "plan": plan.model_dump(mode="json"),
                "workspace": workspace.model_dump(mode="json"),
                "inputs": inputs.model_dump(mode="json"),
            },
        ),
    )
    state = services.workspaces.store.inspect_effect(context, context.operation_id, "build")
    if state.request_digest != expected or state.operation_name != "transformation.run_candidate":
        raise ArtifactError("artifact_binding_mismatch")
    return state


def release_pins(
    services: ExecutorServices, context: OperationContext, pins: tuple[OwnPin, ...]
) -> None:
    """Release exactly recorded build pins, only after the caller has confirmed child exit."""
    for pin in pins:
        services.workspaces.release_pin(context, pin.workspace_id, pin.pin_id)
