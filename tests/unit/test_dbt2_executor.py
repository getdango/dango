"""tests/unit/test_dbt2_executor.py

Check executor-local strict records and real-store joins without claiming native dbt compatibility.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from dango.storage.catalogs import CatalogError
from dango.transformation.artifacts import ArtifactError, BuildPlan
from dango.transformation.executor import CandidateExecutor, ProcessPort, ProcessResult
from dango.transformation.executor_prepare import (
    OPERATION,
    acquire_pins,
    admitted,
    atomic_json,
    bindings,
    catalog_launch_scope,
    finalize_artifacts,
    private_directory,
    release_pins,
    selected_nodes,
    stage_project,
    verify_stage,
)
from dango.transformation.executor_records import ExecutorServices, InstalledFile
from tests.unit.input_support import InputRig
from tests.unit.test_dbt2_artifacts import fixture

pytestmark = pytest.mark.unit


def plan(**changes):
    value = {
        "command": "build",
        "plan_id": "plan",
        "workspace_id": "output",
        "code_commit": "commit",
        "input_set_id": "input",
        "definition_revision": "A",
        "selectors": ("middle+",),
        "start_nodes": ("middle",),
        "included_descendants": ("last",),
        "deferred_upstreams": ("upstream",),
        "expected_outputs": ("middle", "last"),
        "destructive_changes": (),
        "required_capabilities": (),
        "known_impacts": (),
        "possible_impacts": (),
        "unknown_impacts": (),
    } | changes
    value["plan_hash"] = hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return BuildPlan(**value)


@pytest.fixture
def service_rig(tmp_path):
    rig = InputRig(tmp_path)
    try:
        yield rig
    finally:
        rig.close()


def admitted_build(rig):
    _, inputs = rig.capture()
    _, output = rig.allocate()
    build = plan(workspace_id=output.workspace_id, input_set_id=inputs.input_set_id)
    context = rig.admit(
        OPERATION,
        {
            "plan": build.model_dump(mode="json"),
            "workspace": output.model_dump(mode="json"),
            "inputs": inputs.model_dump(mode="json"),
        },
    )
    services = ExecutorServices(rig.service, rig.capture_service, rig.allocator, True)
    return services, context, build, output, inputs


def test_stale_commit_or_inputs_refused(service_rig):
    services, context, build, output, inputs = admitted_build(service_rig)
    assert len(admitted(services, context, build, output, inputs)) == 64
    before = service_rig.observation()
    for wrong in (build.model_copy(update={"code_commit": "stale"}), plan(input_set_id="stale")):
        with pytest.raises((ArtifactError, ValidationError)):
            admitted(services, context, wrong, output, inputs)
    assert service_rig.observation() == before


def test_build_pins_preserve_original_capture_pins(service_rig):
    services, context, build, output, inputs = admitted_build(service_rig)
    pins = acquire_pins(services, context, output, inputs, "handle")
    assert len(pins) == 2
    assert pins == acquire_pins(services, context, output, inputs, "handle")
    release_pins(services, context, pins)
    assert services.inputs.inspect_capture(context, inputs.input_set_id) == inputs
    assert set(inputs.retention_pins).isdisjoint({p.pin_id for p in pins})


def test_private_catalog_scope_checks_authority_before_credentials(service_rig):
    services, context, _, output, inputs = admitted_build(service_rig)
    target, capture = bindings(services, context, output, inputs)
    with catalog_launch_scope(services, context, ((target, "write"), (capture, "read"))) as values:
        assert set(values) == {target.binding_id, capture.binding_id}
    calls = tuple(service_rig.port.calls)
    service_rig.grant = False
    with pytest.raises(CatalogError), catalog_launch_scope(services, context, ((target, "write"),)):
        pytest.fail("revoked scope yielded credentials")
    assert tuple(service_rig.port.calls) == calls


@pytest.mark.parametrize(
    "field,value", [("exit_code", True), ("timed_out", 1), ("extra", "x"), ("invocation_id", " ")]
)
def test_process_result_strict(field, value):
    data = {
        "invocation_id": "handle",
        "exit_code": 0,
        "stdout_ref": "private:out",
        "stderr_ref": "private:err",
        "timed_out": False,
    }
    with pytest.raises(ValidationError):
        ProcessResult(**(data | {field: value}))


def test_installed_file_detects_change_and_symlink(tmp_path):
    path = tmp_path / "payload"
    path.write_bytes(b"original")
    snapshot = InstalledFile.observe(path)
    snapshot.verify()
    path.write_bytes(b"changed")
    with pytest.raises(ArtifactError):
        snapshot.verify()
    link = tmp_path / "alias"
    link.symlink_to(path)
    with pytest.raises(ArtifactError):
        InstalledFile.observe(link)


def test_no_follow_private_state_and_atomic_json(tmp_path):
    private = private_directory(tmp_path, ("owned",))
    atomic_json(private, "intent.json", b'{"state":"prepared"}')
    assert json.loads((private / "intent.json").read_bytes()) == {"state": "prepared"}
    assert (private / "intent.json").stat().st_mode & 0o777 == 0o600
    (tmp_path / "alias").symlink_to(private, target_is_directory=True)
    with pytest.raises(OSError):
        private_directory(tmp_path, ("alias",))


def test_staged_inventory_refuses_additions_and_collisions(tmp_path):
    directory = private_directory(tmp_path, ("stage",))
    inventory = stage_project(
        directory, {"dbt_project.yml": b"name: fixed\n", "models/a.sql": b"select 1\n"}
    )
    verify_stage(directory, inventory)
    with pytest.raises(FileExistsError):
        stage_project(directory, {"dbt_project.yml": b"replace"})
    (directory / "unexpected.py").write_text("raise RuntimeError")
    with pytest.raises(ArtifactError):
        verify_stage(directory, inventory)


def native_graph():
    return {
        "nodes": {name: {} for name in ("upstream", "middle", "last", "unrelated")},
        "child_map": {"upstream": ["middle"], "middle": ["last"], "last": [], "unrelated": []},
        "parent_map": {"middle": ["upstream"], "last": ["middle"]},
    }


def test_selected_middle_descendants_use_captured_upstreams():
    assert selected_nodes(native_graph(), plan()) == ("last", "middle")
    with pytest.raises(ArtifactError):
        selected_nodes(native_graph(), plan(deferred_upstreams=()))


def test_unrelated_model_not_built():
    assert "unrelated" not in selected_nodes(native_graph(), plan())
    with pytest.raises(ArtifactError):
        selected_nodes(native_graph(), plan(included_descendants=("last", "unrelated")))


def test_final_binding_uses_actual_native_uuid_exit_and_bytes(tmp_path):
    target, binding = fixture(tmp_path)
    (target / "invocation.json").unlink()
    build = BuildPlan.model_validate_json(json.dumps(binding["plan"]))
    receipt = finalize_artifacts(
        target, build, "bundle", 0, tuple(binding["required_node_ids"]), {}
    )
    assert receipt.status == "success"
    assert receipt.invocation_id == binding["invocation_id"]
    assert receipt.artifacts.binding.exit_code == 0
    with pytest.raises(ArtifactError):
        finalize_artifacts(target, build, "bundle", 0, tuple(binding["required_node_ids"]), {})


def test_failed_data_test_blocks_success(tmp_path):
    target, binding = fixture(tmp_path)
    (target / "invocation.json").unlink()
    native = json.loads((target / "run_results.json").read_bytes())
    native["results"][2]["status"] = "fail"
    (target / "run_results.json").write_text(json.dumps(native))
    build = BuildPlan.model_validate_json(json.dumps(binding["plan"]))
    receipt = finalize_artifacts(
        target, build, "bundle", 1, tuple(binding["required_node_ids"]), {}
    )
    assert receipt.status == "failed" and receipt.error_code == "build_failed"


def test_missing_execution_services_has_no_process_or_mutation(tmp_path):
    executor = CandidateExecutor(tmp_path, lambda _: pytest.fail("resolver called"), ProcessPort())
    with pytest.raises(ArtifactError, match="artifact_unsupported"):
        executor.run_candidate(None, None, None, None)
    assert list(tmp_path.iterdir()) == []


def synthetic_runtime(tmp_path):
    """Build record-only installed-byte fixtures; none is a native runtime qualification."""
    from dango.transformation.executor_records import FIXTURE_HASH, PROFILE, InstalledRuntime

    values = []
    for index in range(7):
        path = tmp_path / f"installed-{index}"
        path.write_bytes(f"synthetic-file-{index}".encode())
        values.append(InstalledFile.observe(path))
    return InstalledRuntime(
        bundle_id=PROFILE,
        profile_id=PROFILE,
        os="linux",
        architecture="x86_64",
        mode="development_fixture",
        evidence_ref="synthetic:record-only",
        fixture_sha256=FIXTURE_HASH,
        launcher=values[0],
        payload=(values[1],),
        interpreter=values[2],
        adbc_manifest=values[3],
        adbc_library=values[4],
        extensions=(values[5], values[6]),
        environment={"ADBC_DRIVER_PATH": str(tmp_path)},
    )


def test_runtime_nested_immutability_and_changed_file(tmp_path):
    from dango.transformation.executor_records import InstalledRuntime

    runtime = synthetic_runtime(tmp_path)
    runtime.verify()
    with pytest.raises(TypeError):
        runtime.environment["ADBC_DRIVER_PATH"] = "changed"
    detached = runtime.model_dump(mode="json")
    detached["environment"]["ADBC_DRIVER_PATH"] = "changed"
    assert runtime.environment["ADBC_DRIVER_PATH"] == str(tmp_path)
    assert InstalledRuntime.model_validate_json(runtime.model_dump_json()) == runtime
    Path(runtime.payload[0].path).write_bytes(b"changed installed payload")
    with pytest.raises(ArtifactError):
        runtime.verify()


def pending_fixture(rig, tmp_path):
    from dango.transformation.executor_records import PendingExecution

    services, context, build, output, inputs = admitted_build(rig)
    runtime = synthetic_runtime(tmp_path)
    pins = acquire_pins(services, context, output, inputs, "handle")
    return services, PendingExecution(
        schema_version=1,
        handle="handle",
        owner=context,
        request_digest=admitted(services, context, build, output, inputs),
        plan=build,
        runtime=runtime,
        workspace=output,
        inputs_json=inputs.model_dump_json(),
        source_files={"models/model.sql": "a" * 64},
        pins=pins,
        phase="prepared",
        exit_code=None,
        native_invocation_id=None,
    )


def test_pending_intent_is_durable_and_unknown_exit_preserves_pins(service_rig, tmp_path):
    from dango.transformation.executor import _pending_log, _release_after_exit

    services, value = pending_fixture(service_rig, tmp_path)
    with _pending_log(service_rig.root, value.workspace, value.owner) as journal:
        assert journal.read() is None
        journal.save(value)
        assert journal.read() == value
    before = service_rig.observation()
    with pytest.raises(ArtifactError, match="build_recovery_required"):
        _release_after_exit(services, value)
    assert service_rig.observation() == before
    exited = value.model_copy(update={"phase": "exited", "exit_code": -15})
    _release_after_exit(services, exited)
    assert services.inputs.inspect_capture(value.owner, value.inputs.input_set_id) == value.inputs


@pytest.mark.parametrize(
    "change",
    [
        {"schema_version": True},
        {"exit_code": 0},
        {"native_invocation_id": "guessed"},
        {"phase": "exited"},
        {"phase": "finalized", "exit_code": 0},
    ],
)
def test_pending_phase_refuses_fabricated_outcomes(service_rig, tmp_path, change):
    from dango.transformation.executor_records import PendingExecution

    _, value = pending_fixture(service_rig, tmp_path)
    data = value.model_dump(mode="json") | change
    with pytest.raises(ValidationError):
        PendingExecution.model_validate_json(json.dumps(data))


def test_committed_A_B_staging_uses_one_exact_commit(tmp_path):
    """Only this owned temporary source fixture creates Git commits, never the product branch."""
    import subprocess

    from dango.transformation.executor_prepare import committed_project

    repo = tmp_path / "fixture-project"
    repo.mkdir()

    def git(*args):
        return subprocess.run(
            ("git", "-C", str(repo), *args), check=True, capture_output=True
        ).stdout

    git("init")
    for revision, amount in (("A", 200), ("B", 210)):
        path = repo / "dbt" / revision
        path.mkdir(parents=True)
        (path / "dbt_project.yml").write_text("name: fixture\n")
        (path / "input.csv").write_text(f"id,amount\n2,{amount}\n")
    git("add", "dbt")
    git(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@invalid",
        "commit",
        "-m",
        "owned source fixture",
    )
    commit = git("rev-parse", "HEAD").decode().strip()
    first = committed_project(repo, plan(code_commit=commit))
    second = committed_project(repo, plan(code_commit=commit, definition_revision="B"))
    assert first["input.csv"] == b"id,amount\n2,200\n"
    assert second["input.csv"] == b"id,amount\n2,210\n"
    (repo / "dbt/A/input.csv").write_text("uncommitted override")
    assert committed_project(repo, plan(code_commit=commit)) == first
    with pytest.raises(ArtifactError):
        committed_project(repo, plan(code_commit="stale"))


def test_cancel_unknown_registry_has_no_signal_authority(service_rig):
    from unittest.mock import patch

    services, owner, _, _, _ = admitted_build(service_rig)
    port = ProcessPort()
    executor = CandidateExecutor(
        service_rig.root, lambda _: None, port, execution_services=services
    )
    caller = service_rig.admit("transformation.cancel", {"invocation_id": "lost"})
    with patch.object(port, "cancel", side_effect=AssertionError("unknown identity signalled")):
        result = executor.cancel(caller, "lost")
    assert result.status == "recovery_required" and result.error_code == "build_recovery_required"
    executor._owners["owned"] = owner
    foreign = service_rig.context(actor_id="foreign")
    foreign = service_rig.admit(
        "transformation.cancel", {"invocation_id": "owned"}, context=foreign
    )
    with patch.object(port, "cancel", side_effect=AssertionError("foreign caller signalled")):
        with pytest.raises(ArtifactError):
            executor.cancel(foreign, "owned")


@pytest.mark.parametrize(
    "mutation",
    [
        "exposed_alias",
        "serialized",
        "forced_instance",
        "malformed",
        "journal_load",
        "preconstructed_type",
    ],
)
def test_pending_input_snapshot_cannot_change_under_original_digest(
    service_rig, tmp_path, mutation
):
    from dango.transformation.executor import _pending_log
    from dango.transformation.executor_records import PendingExecution

    _, value = pending_fixture(service_rig, tmp_path)
    original = value.inputs.model_dump(mode="json")
    if mutation == "exposed_alias":
        alias = value.inputs
        alias.catalog_snapshot_ids["accepted-production"] = "999"
        assert value.inputs.model_dump(mode="json") == original
        assert (
            PendingExecution.model_validate_json(value.model_dump_json()).inputs.model_dump(
                mode="json"
            )
            == original
        )
        return
    data = json.loads(value.model_dump_json())
    if mutation == "preconstructed_type":
        key = "inputs" if "inputs" in data else "inputs_json"
        unsafe = value.model_copy(
            update={
                key: value.inputs.model_copy(
                    update={"catalog_snapshot_ids": {"accepted-production": False}}
                )
            }
        )
        with pytest.raises(ValidationError):
            PendingExecution.model_validate(unsafe)
        return
    snapshot = data["inputs"] if "inputs" in data else json.loads(data["inputs_json"])
    snapshot["catalog_snapshot_ids"]["accepted-production"] = (
        True if mutation == "malformed" else "999"
    )
    key = "inputs" if "inputs" in data else "inputs_json"
    data[key] = snapshot if key == "inputs" else json.dumps(snapshot)
    if mutation == "journal_load":
        with _pending_log(service_rig.root, value.workspace, value.owner) as journal:
            journal.save(value)
            path = journal.directory / "pending.json"
            path.write_text(json.dumps(data))
            before = service_rig.observation()
            with pytest.raises(ArtifactError, match="build_recovery_required"):
                journal.read()
            assert service_rig.observation() == before
    elif mutation == "forced_instance":
        unsafe = value.model_copy(
            update={
                key: value.inputs.model_copy(
                    update={"catalog_snapshot_ids": snapshot["catalog_snapshot_ids"]}
                )
                if key == "inputs"
                else data[key]
            }
        )
        with _pending_log(service_rig.root, value.workspace, value.owner) as journal:
            with pytest.raises(ValidationError):
                journal.save(unsafe)
    else:
        with pytest.raises(ValidationError):
            PendingExecution.model_validate_json(json.dumps(data))


def test_pending_original_alias_and_other_payload_tampering(service_rig, tmp_path):
    from dango.transformation.executor_records import PendingExecution

    _, value = pending_fixture(service_rig, tmp_path)
    original = service_rig.capture_service.inspect_capture(value.owner, value.inputs.input_set_id)
    snapshot = value.model_dump(mode="json")
    value = PendingExecution.model_validate_json(
        json.dumps(snapshot | {"inputs_json": original.model_dump_json()})
    )
    original.catalog_snapshot_ids["accepted-production"] = "999"
    assert value.inputs.catalog_snapshot_ids["accepted-production"] == "2"
    for field, changes in (
        ("workspace", {"lease_expiry": "2027-01-01T00:00:00+00:00"}),
        ("owner", {"permission_revision": "changed"}),
        (
            "plan",
            plan(
                workspace_id=value.plan.workspace_id,
                input_set_id=value.plan.input_set_id,
                definition_revision="B",
            ).model_dump(mode="json"),
        ),
    ):
        data = snapshot | {field: snapshot[field] | changes}
        with pytest.raises(ValidationError):
            PendingExecution.model_validate_json(json.dumps(data))
