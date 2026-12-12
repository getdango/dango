"""tests/integration/executor_host.py

Prove the conventional ordinary client boundary and the first real captured-input executor build.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
from pathlib import Path


def check_client(work: Path) -> dict:
    """Observe ordinary identity and denied mounts/network; a container label grants no authority."""
    assert os.getuid() == 501 and os.getgid() == 20
    status = dict(
        line.split(":", 1)
        for line in Path("/proc/self/status").read_text().splitlines()
        if ":" in line
    )
    assert int(status["CapEff"].strip(), 16) == 0 and status["NoNewPrivs"].strip() == "1"
    assert not Path("/var/run/docker.sock").exists()
    denied = []
    for name in ("/root/.ssh", "/home/runner/.ssh", "/var/run/docker.sock"):
        assert not Path(name).exists()
        denied.append(name)
    for name in ("/source/.t06b-denied", "/tools/.t06b-denied", "/.t06b-denied"):
        try:
            Path(name).write_bytes(b"forbidden")
        except OSError:
            denied.append(name)
        else:
            raise AssertionError("Forbidden filesystem write")
    for host in ("169.254.169.254", "1.1.1.1"):
        with socket.socket() as connection:
            connection.settimeout(1)
            assert connection.connect_ex((host, 80)) != 0, "Unexpected egress"
    marker = work / "private-write"
    marker.write_bytes(b"owned")
    marker.unlink()
    return {
        "uid": os.getuid(),
        "gid": os.getgid(),
        "cap_eff": status["CapEff"].strip(),
        "no_new_privileges": True,
        "denied": denied,
        "egress_denied": True,
        "private_write": True,
    }


def plan_for(commit, workspace, inputs):
    """Bind an independently specified two-model closure and two captured frontier relations."""
    from dango.transformation.artifacts import BuildPlan

    prefix = "model.t06b_probe."
    value = {
        "command": "build",
        "plan_id": "captured350",
        "workspace_id": workspace.workspace_id,
        "input_set_id": inputs.input_set_id,
        "code_commit": commit,
        "definition_revision": "A",
        "selectors": ("middle+",),
        "start_nodes": (prefix + "middle",),
        "included_descendants": (prefix + "last",),
        "deferred_upstreams": (prefix + "upstream", prefix + "finance"),
        "expected_outputs": (prefix + "middle", prefix + "last"),
        "destructive_changes": (),
        "required_capabilities": (),
        "known_impacts": (),
        "possible_impacts": (),
        "unknown_impacts": (),
    }
    value["plan_hash"] = hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return BuildPlan(**value)


def smoke(work: Path, commit: str) -> dict:
    """Use the real services/executor on captured350 after live360; literal row oracles gate expansion."""
    from native_inputs import InputRig

    from dango.platform.bundle import BundleProfile
    from dango.storage.catalogs import CatalogError
    from dango.transformation.executor import CandidateExecutor, ProcessPort
    from dango.transformation.executor_records import ExecutorServices, InstalledRuntime

    root = work / "task"
    fixture_commit = (work / "fixture-commit").read_text().strip()
    rig = InputRig(root)

    # This finite fixture allocates every workspace at the SAME immutable A/B source commit.
    def allocate():
        ctx = rig.admit(
            "workspace.allocate",
            {"branch_ref": "feature/same", "code_commit": fixture_commit, "location": "remote"},
        )
        return ctx, rig.service.allocate(ctx, "feature/same", fixture_commit, "remote")

    rig.allocate = allocate
    rig.install()
    _, inputs = rig.capture(relations=("sales", "finance"))
    _, workspace = rig.allocate()
    runtime = InstalledRuntime.model_validate_json(
        (work / "evidence/installed-runtime.json").read_bytes()
    )
    import json as json_module

    from executor_cases import frozen_components

    profile = BundleProfile.model_validate_json(
        json_module.dumps(
            json.loads((Path("/source/tests/fixtures/runtime_profiles.json")).read_bytes())[
                "profile"
            ]
        )
    )
    assert frozen_components() and profile.status == "candidate"

    class ObservedPort(ProcessPort):
        """Observe real product wait results without replacing its process/group implementation."""

        def run(self, argv, **kwargs):
            row = {"argv": list(argv), "handle": kwargs["invocation_id"], "cwd": str(kwargs["cwd"])}
            row["private_home_ref"] = kwargs["env"].get("HOME")
            if argv[1] == "build":
                project = Path(argv[argv.index("--project-dir") + 1])
                row["catalog_profile_sha256"] = hashlib.sha256(
                    (project / "catalogs.yml").read_bytes()
                ).hexdigest()
            try:
                result = super().run(argv, **kwargs)
                row["result"] = result.model_dump(mode="json")
                return result
            except BaseException as error:
                row["safe_code"] = getattr(error, "code", None)
                raise
            finally:
                path = work / "evidence/native-commands.json"
                rows = json.loads(path.read_bytes()) if path.exists() else []
                path.write_text(json.dumps([*rows, row]))

    executor = CandidateExecutor(
        work / "fixture",
        lambda _: profile,
        ObservedPort(),
        execution_services=ExecutorServices(rig.service, rig.inputs, rig.allocator, True),
        runtime_resolver=lambda _: runtime,
    )
    plan = plan_for(fixture_commit, workspace, inputs)
    context = rig.admit(
        "transformation.run_candidate",
        {
            "plan": plan.model_dump(mode="json"),
            "workspace": workspace.model_dump(mode="json"),
            "inputs": inputs.model_dump(mode="json"),
        },
    )
    capture = rig.native.current(inputs.workspace_id)
    with rig.allocator.attach(context, rig.accepted.binding, read_only=True) as connection:
        assert connection.execute("SELECT sum(amount) FROM catalog.sales.orders").fetchone() == (
            360,
        )
    with rig.allocator.attach(context, capture, read_only=True) as connection:
        assert connection.execute("SELECT sum(amount) FROM catalog.sales.orders").fetchone() == (
            350,
        )
        assert connection.execute("SELECT sum(amount) FROM catalog.finance.orders").fetchone() == (
            7,
        )
        try:
            connection.execute("UPDATE catalog.sales.orders SET amount=999")
        except Exception as error:
            assert "read" in str(error).lower()
        else:
            raise AssertionError("Captured write admitted")
    before = rig.native.metadata(capture)
    peer = rig.peer()
    peer_ctx = peer.admit(
        "workspace.allocate",
        {"branch_ref": "feature/peer", "code_commit": fixture_commit, "location": "remote"},
    )
    peer_workspace = peer.service.allocate(peer_ctx, "feature/peer", fixture_commit, "remote")
    foreign = peer.native.current(peer_workspace.workspace_id)
    try:
        with rig.allocator.attach(context, foreign, read_only=False):
            raise AssertionError("Another actor admitted")
    except CatalogError:
        pass
    # Remove the peer's synthetic credential from the client's filesystem before dbt launch.
    (work / "peer-ready").touch(mode=0o600)
    import time

    deadline = time.monotonic() + 60
    while not Path("/gate/peer-secret-removed").exists():
        assert time.monotonic() < deadline
        time.sleep(0.05)
    assert not Path("/secrets/catalog-b.json").exists()
    receipt = executor.run_candidate(context, plan, workspace, inputs)
    assert receipt.status == "success" and receipt.exit_code == 0
    assert executor.run_candidate(context, plan, workspace, inputs) == receipt
    with rig.allocator.attach(
        context, rig.native.current(workspace.workspace_id), read_only=True
    ) as connection:
        assert connection.execute("SELECT * FROM catalog.sales.middle").fetchall() == [(350, 7)]
        assert connection.execute("SELECT * FROM catalog.sales.last").fetchall() == [(350, 7, 357)]
        tables = connection.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_catalog='catalog' ORDER BY table_name"
        ).fetchall()
        assert tables == [("last",), ("middle",)]
    assert rig.native.metadata(capture) == before
    target = next(
        (work / "fixture/.dango/state/executions" / workspace.workspace_id).glob("*/target")
    )
    denial = captured_profile_denial(rig, work, runtime, workspace, inputs, target.parent)
    # Export only artifact bytes, never generated secret-bearing catalogs/profile or raw pending state.
    target = next(
        (work / "fixture/.dango/state/executions" / workspace.workspace_id).glob("*/target")
    )
    evidence = work / "evidence/native-build"
    evidence.mkdir(mode=0o700)
    for name in ("manifest.json", "run_results.json", "invocation.json"):
        raw = (target / name).read_bytes()
        for credential in (rig.native.credential, peer.native.credential):
            assert credential["password"].encode() not in raw
        (evidence / name).write_bytes(raw)
    (work / "evidence/build-receipt.json").write_text(receipt.model_dump_json())
    peer.dispose(peer_workspace)
    rig.dispose(workspace)
    rig.release()
    return {
        "status": "PASS_CAPTURED350_EXECUTOR_SMOKE",
        "commit": commit,
        "fixture_commit": fixture_commit,
        "plan_hash": plan.plan_hash,
        "invocation_id": receipt.invocation_id,
        "artifacts": dict(receipt.artifacts.artifact_hashes),
        "exit_code": 0,
        "live": 360,
        "captured": 350,
        "finance": 7,
        "middle": [350, 7],
        "last": [350, 7, 357],
        "unrelated_unbuilt": True,
        "captured_write_denied": denial["status"] == "PASS_PINNED_DBT_CAPTURED_READ_ONLY",
        "other_actor_denied": True,
        "captured_metadata_unchanged": True,
        "service_cleanup": True,
        "lifetime_released": True,
        "warehouse_rows": {str(n): "UNRUN" for n in range(1, 5)},
    }


def expansion_gate(work: Path, commit: str) -> dict:
    """Derive readiness from the actual parsed native binding/result and independent output receipt."""
    from dango.transformation.artifacts import parse_artifacts

    value = json.loads((work / "evidence/smoke-result.json").read_bytes())
    artifacts = parse_artifacts(
        work / "evidence/native-build",
        value["fixture_commit"],
        json.loads((work / "evidence/native-build/invocation.json").read_bytes())["plan"][
            "input_set_id"
        ],
        "build",
    )
    assert value["status"] == "PASS_CAPTURED350_EXECUTOR_SMOKE" and value["commit"] == commit
    assert value["live"] == 360 and value["captured"] == 350 and value["finance"] == 7
    assert value["middle"] == [350, 7] and value["last"] == [350, 7, 357]
    assert value["service_cleanup"] and value["lifetime_released"] and value["unrelated_unbuilt"]
    assert (
        value["captured_write_denied"]
        and value["other_actor_denied"]
        and value["captured_metadata_unchanged"]
    )
    denial = json.loads((work / "evidence/captured-profile-denial.json").read_bytes())
    assert denial["status"] == "PASS_PINNED_DBT_CAPTURED_READ_ONLY"
    assert (
        denial["captured_total"] == 350
        and denial["finance_total"] == 7
        and denial["metadata_unchanged"]
    )
    commands = json.loads((work / "evidence/native-commands.json").read_bytes())
    actual = next(row for row in commands if row["argv"][1] == "build")
    assert denial["profile_sha256"] == actual["catalog_profile_sha256"]
    for name, expected in denial["artifacts"].items():
        assert (
            hashlib.sha256(
                (work / "evidence/captured-profile-denial" / name).read_bytes()
            ).hexdigest()
            == expected
        )
    from executor_cases import denial_event

    assert denial_event(denial["command"], denial["streams"]) == denial["diagnostic"]
    error = validate_profile_denial(
        denial["command"],
        json.loads((work / "evidence/captured-profile-denial/manifest.json").read_bytes()),
        json.loads((work / "evidence/captured-profile-denial/run_results.json").read_bytes()),
        denial["diagnostic"],
    )
    assert denial["model_error"] == error
    assert value["fixture_commit"] == (work / "fixture-commit").read_text().strip()
    assert artifacts.binding.plan.plan_hash == value["plan_hash"]
    assert artifacts.invocation_id == value["invocation_id"] and artifacts.binding.exit_code == 0
    assert dict(artifacts.artifact_hashes) == value["artifacts"]
    assert {n.node_id for n in artifacts.node_outcomes} == {
        "model.t06b_probe.middle",
        "model.t06b_probe.last",
    }
    assert all(n.status == "success" for n in artifacts.node_outcomes)
    return {
        "status": "VERIFIED_NATIVE_SMOKE",
        "commit": commit,
        "invocation_id": artifacts.invocation_id,
        "manifest_sha256": artifacts.artifact_hashes["manifest.json"],
        "plan_hash": artifacts.binding.plan.plan_hash,
    }


def validate_profile_denial(command, manifest, results, diagnostic):
    """Require an actual model engine read-only error, never a generic CLI/setup failure."""
    from uuid import UUID

    assert command["argv"][command["argv"].index("--log-format") + 1] == "json"
    wait = command["wait"]
    assert type(wait["exit_code"]) is int and wait["exit_code"] > 0
    assert wait["known_exit"] and wait["group_exited"] and not wait["timed_out"]
    assert not wait["recovery_required"] and not command["overflow"]
    identity = "model.t06b_ro_probe.write_attempt"
    node = manifest["nodes"][identity]
    assert (
        node["database"] == "captured" and node["schema"] == "sales" and node["alias"] == "orders"
    )
    assert (
        node["config"]["materialized"] == "table" and node["config"]["catalog_name"] == "captured"
    )
    assert manifest["metadata"]["dbt_version"] == results["metadata"]["dbt_version"] == "2.0.8"
    assert manifest["metadata"]["invocation_id"] == results["metadata"]["invocation_id"]
    assert str(UUID(manifest["metadata"]["invocation_id"])) == manifest["metadata"]["invocation_id"]
    assert len(results["results"]) == 1
    assert (
        results["results"][0]["unique_id"] == identity
        and results["results"][0]["status"] == "error"
    )
    assert type(diagnostic) is str and len(diagnostic.encode()) <= 16384
    info = json.loads(diagnostic)["info"]
    assert info["invocation_id"] == manifest["metadata"]["invocation_id"]
    assert (info["code"], info["name"], info["level"]) == ("1308", "DbDriverFailed", "error")
    prefix = (
        "[error] [DbDriverFailed (dbt1308)]: Failed to create schema 'sales' "
        "in database 'captured' in remote for " + identity + ": "
    )
    assert type(info["msg"]) is str and info["msg"].startswith(prefix)
    error = info["msg"][len(prefix) :]
    assert results["results"][0]["message"] in {"Compilation Error", error}
    statement = (
        r'(?:Invalid Input Error: )?Cannot execute statement of type "(?:CREATE|DROP|ALTER|INSERT|UPDATE|DELETE|EXECUTE)" '
        r'on database (?:"captured"|captured) which is attached in read-only mode!'
    )
    transaction = (
        r'(?:TransactionContext Error: )?Cannot write to database "captured" '
        r"- transaction is launched in read-only mode"
    )
    assert re.fullmatch(statement, error) or re.fullmatch(transaction, error)
    return error


def captured_profile_denial(rig, work, runtime, workspace, inputs, execution):
    """Attempt table replacement via pinned dbt and the exact executor-produced v2 profile bytes."""
    from executor_cases import denial_event, run_command

    from dango.transformation import _dbt_telemetry_env
    from dango.transformation.executor_prepare import (
        acquire_pins,
        bindings,
        catalog_launch_scope,
        private_directory,
        release_pins,
    )
    from dango.transformation.executor_records import ExecutorServices

    raw = (execution / "project/catalogs.yml").read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    commands = json.loads((work / "evidence/native-commands.json").read_bytes())
    actual = next(row for row in commands if row["argv"][1] == "build")
    assert actual["catalog_profile_sha256"] == digest
    captured = next(row for row in json.loads(raw)["catalogs"] if row["name"] == "captured")
    assert captured["config"]["duckdb"]["read_only"] is True
    project = work / "captured-write-probe"
    (project / "models").mkdir(mode=0o700, parents=True)
    (project / "catalogs.yml").write_bytes(raw)
    assert hashlib.sha256((project / "catalogs.yml").read_bytes()).hexdigest() == digest
    (project / "dbt_project.yml").write_text(
        "name: t06b_ro_probe\nversion: '1.0'\nconfig-version: 2\nprofile: probe\n"
        "models:\n  t06b_ro_probe:\n    +materialized: table\n    +catalog_name: captured\n    +database: captured\n"
    )
    (project / "models/write_attempt.sql").write_text(
        "{{ config(alias='orders') }}\nselect 999::INTEGER id, 999::INTEGER amount\n"
    )
    context = rig.admit(
        "fixture.dbt_read_only_probe",
        {"input_set_id": inputs.input_set_id, "profile_sha256": digest},
    )
    services = ExecutorServices(rig.service, rig.inputs, rig.allocator, True)
    assert services.inputs.inspect_capture(context, inputs.input_set_id) == inputs
    output, binding = bindings(services, context, workspace, inputs)
    before = rig.native.metadata(binding)
    pins = acquire_pins(services, context, workspace, inputs, "captured-profile-write-denial")
    target = work / "captured-write-target"
    target.mkdir(mode=0o700)
    runtime.verify()
    with catalog_launch_scope(services, context, ((output, "write"), (binding, "read"))):
        command = run_command(
            (
                runtime.launcher.path,
                "build",
                "--project-dir",
                str(project),
                "--profiles-dir",
                str(execution / "profiles"),
                "--target-path",
                str(target),
                "--log-path",
                str(work / "captured-write-logs"),
                "--log-format",
                "json",
                "--select",
                "write_attempt",
                "--no-manage-state",
            ),
            work / "evidence",
            "captured-write-probe",
            {
                **_dbt_telemetry_env(),
                **runtime.environment,
                "HOME": runtime.child_home(private_directory(work, ("captured-write-home",))),
            },
        )
    runtime.verify()
    streams = {
        name: (work / "evidence/captured-write-probe" / name).read_bytes().decode()
        for name in ("stdout.log", "stderr.log")
    }
    diagnostic = "\n".join(streams.values())
    diagnostic = diagnostic.replace(rig.native.credential["password"], "[REDACTED]")
    (work / "evidence/captured-profile-diagnostic.txt").write_text(diagnostic[:16384])
    manifest = json.loads((target / "manifest.json").read_bytes())
    results = json.loads((target / "run_results.json").read_bytes())
    # Retain bounded native failure artifacts before classifying an as-yet unobserved rendering.
    assert command["wait"]["known_exit"] and command["wait"]["group_exited"]
    evidence = work / "evidence/captured-profile-denial"
    evidence.mkdir(mode=0o700)
    hashes = {}
    for name in ("manifest.json", "run_results.json"):
        content = (target / name).read_bytes()
        assert rig.native.credential["password"].encode() not in content
        (evidence / name).write_bytes(content)
        hashes[name] = hashlib.sha256(content).hexdigest()
    assert all(rig.native.credential["password"] not in text for text in streams.values())
    diagnostic = denial_event(command, streams)
    (work / "evidence/captured-profile-diagnostic.txt").write_text(diagnostic)
    model_error = validate_profile_denial(command, manifest, results, diagnostic)
    assert rig.native.metadata(binding) == before
    with rig.allocator.attach(context, binding, read_only=True) as connection:
        assert connection.execute("SELECT sum(amount) FROM catalog.sales.orders").fetchone() == (
            350,
        )
        assert connection.execute("SELECT sum(amount) FROM catalog.finance.orders").fetchone() == (
            7,
        )
    value = {
        "status": "PASS_PINNED_DBT_CAPTURED_READ_ONLY",
        "profile_sha256": digest,
        "command": command,
        "diagnostic": diagnostic,
        "streams": streams,
        "model_error": model_error,
        "artifacts": hashes,
        "native_invocation_id": manifest["metadata"]["invocation_id"],
        "captured_total": 350,
        "finance_total": 7,
        "metadata_unchanged": True,
    }
    raw_receipt = json.dumps(value).encode()
    metadata = sum(path.stat().st_size for path in (work / "evidence").rglob("*.json"))
    assert metadata + len(raw_receipt) <= command["budget"]["metadata"] == 8388608
    (work / "evidence/captured-profile-denial.json").write_bytes(raw_receipt)
    release_pins(services, context, pins)
    rig.finish(context)
    return value
