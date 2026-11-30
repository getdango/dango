"""tests/integration/native_executor.py

Run only an explicit pinned installed-runtime discriminator; import/collection starts no activity.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import sys
import tarfile
import textwrap
import zipfile
from pathlib import Path

WHITELIST_HASH = "e41ee8514493e9055d80fa25ab6781b4c81273eb0c7bb82b518d87af27235bed"
TOTAL_BOUND = 9417122500
EXTRAS = {
    "sqlglot-30.31.0-py3-none-any.whl": (
        811981,
        4399104,
    ),  # Already in T05's22, outside base acquire().
    "dbt_oss-2.0.8-cp310-abi3-manylinux_2_28_x86_64.whl": (69149130, 218804224),
    "mashumaro-3.23-py3-none-any.whl": (78621, 811008),
    "msgpack-1.2.4-cp314-cp314-manylinux2014_x86_64.manylinux_2_17_x86_64.manylinux_2_28_x86_64.whl": (
        465078,
        1736704,
    ),
    "pytz-2026.6-py2.py3-none-any.whl": (506321, 5419008),
    "dbc-linux-amd64-0.3.1.tar.gz": (4335865, 10805248),
    "duckdb_linux_amd64_v2.0.0.tar.gz": (27416478, 96002048),
}


def acquire(root: Path) -> None:
    """Reuse T05 base acquisition and add only its existing composer plus six frozen archives."""
    from executor_cases import frozen_components
    from native_catalog_bindings import ARTIFACTS, EXTENSIONS, disk_gate, download
    from native_catalog_bindings import acquire as base_acquire

    source = Path(__file__).parents[2]
    workflow = (source / ".github/workflows/t05-native-inputs.yml").read_bytes()
    assert (
        hashlib.sha256(workflow).hexdigest()
        == "895657f224c9a116c6c89de1e0dcaed27b663a8b9fe7097ac15ec6775fe78631"
    )
    raw = (
        textwrap.dedent(
            workflow.decode()
            .split("<<'IMPORT_PINS'\n", 1)[1]
            .split("\n          IMPORT_PINS", 1)[0]
        )
        + "\n"
    ).encode()
    assert (
        hashlib.sha256(raw).hexdigest()
        == "592cde6750fd8241341bb0e42d463869e7804ed41d03faffafc8e680f036d38a"
    )
    (root / "import-pins.json").write_bytes(raw)
    components = frozen_components()
    rows = [list(row) for row in ARTIFACTS] + json.loads(raw)
    for name, (size, _) in EXTRAS.items():
        component = components["t44a-" + name]["component"]
        rows.append([name, component["artifact_ref"], component["sha256"], size])
    for name, pin in EXTENSIONS.items():
        rows.append([name + ".duckdb_extension.gz", pin["url"], pin["sha256"], pin["compressed"]])
    assert len(rows) == len({row[0] for row in rows}) == 30
    assert (
        hashlib.sha256(json.dumps(sorted(rows), separators=(",", ":")).encode()).hexdigest()
        == WHITELIST_HASH
    )
    assert sum(row[3] for row in rows) == 249931964
    base_acquire(root)
    upper = json.loads((root / "work/acquisition.json").read_text())["wheel_allocated_upper"]
    observations = []
    for name, (size, expanded_bound) in EXTRAS.items():
        component = components["t44a-" + name]
        pin = component["component"]
        disk_gate(root, size + expanded_bound + 402653184)
        (root / "work/executor-acquisition-stage.json").write_text(
            json.dumps({"artifact": name, "phase": "verified_download_pending"})
        )
        target = root / "tools/artifacts" / name
        with target.open("xb") as output:
            output.write(download(root, name, pin["artifact_ref"], pin["sha256"], size))
        if name.endswith(".whl"):
            with zipfile.ZipFile(target) as archive:
                expanded = sum(
                    ((m.file_size + 4095) // 4096 + 1) * 4096 for m in archive.infolist()
                )
            assert expanded <= expanded_bound
            upper += expanded
        else:
            with tarfile.open(target) as archive:
                members = archive.getmembers()
                assert all(m.isdir() or m.isfile() for m in members)
                assert all(
                    not m.name.startswith("/") and ".." not in Path(m.name).parts for m in members
                )
                expanded = sum(((m.size + 4095) // 4096 + 1) * 4096 for m in members)
                assert expanded <= expanded_bound
                actual = {}
                for member in members:
                    if member.isfile():
                        stream = archive.extractfile(member)
                        assert stream is not None
                        actual[member.name] = hashlib.sha256(stream.read()).hexdigest()
                (root / "work/executor-acquisition-stage.json").write_text(
                    json.dumps(
                        {
                            "artifact": name,
                            "phase": "tar_member_verification",
                            "actual_member_hashes": actual,
                            "expected_member_hashes": component["native_hashes"],
                            "expanded_upper": expanded,
                        }
                    )
                )
                assert actual == component["native_hashes"]
                if name.startswith("dbc-"):
                    destination = root / "tools/dbc-tool"
                    destination.mkdir()
                    archive.extractall(destination, filter="data")
        observations.append(
            {"filename": name, "bytes": size, "sha256": pin["sha256"], "expanded_upper": expanded}
        )
    assert upper <= 469762048
    (root / "work/executor-acquisition.json").write_text(
        json.dumps(
            {
                "status": "PASS",
                "whitelist_sha256": WHITELIST_HASH,
                "whitelist_count": 30,
                "download_compressed_bytes": 249931964,
                "archive_metadata_reserve": 1048576,
                "one_site_allocated_upper": upper,
                "duplicate_site_or_venv": False,
                "extensions": EXTENSIONS,
                "adapter_files": observations,
                "total_owned_bound": TOTAL_BOUND,
            }
        )
    )


def export_evidence(work: Path, destination: Path) -> None:
    """Copy only fixed bounded ordinary reports/help/docs; never archives, credentials or payload."""
    import stat

    root_names = (
        "acquisition.json",
        "acquisition-stage.json",
        "executor-acquisition.json",
        "executor-acquisition-stage.json",
        "target-import.json",
        "source-binding.json",
        "component-stage.json",
        "component-error.json",
        "host-bindings.json",
        "host-dependency-stage.json",
    )
    evidence_names = (
        "installed-runtime.json",
        "launcher-observation.json",
        "wheel-layout.json",
        "wheel-provenance.json",
        "host-result.json",
        "host-isolation-bootstrap.json",
        "host-isolation-prepare.json",
        "fixture-staging.json",
        "installed-result.json",
    )
    paths = [(work / name, Path(name)) for name in root_names]
    paths += [(work / "evidence" / name, Path(name)) for name in evidence_names]
    commands = (
        "dbc-install",
        "pip-install",
        "pip-check",
        "host-git-version",
        "host-git-exec",
        "host-ld-cache",
        "fixture-git-init",
        "fixture-git-add",
        "fixture-git-commit",
        "fixture-git-head",
        "parse-a",
        "parse-b",
        "version",
        "top-help",
        "build-help",
        "snapshot-help",
        "docs-help",
        "parse-help",
    )
    paths += [
        (work / "evidence" / cmd / name, Path(cmd) / name)
        for cmd in commands
        for name in ("stdout.log", "stderr.log", "command.json")
    ]
    paths += [
        (work / "evidence/bundled" / f"{i}.txt", Path("bundled") / f"{i}.txt") for i in range(64)
    ]
    directories = {destination}
    parent = destination.parent
    directories.add(parent)
    while not parent.exists():
        parent = parent.parent
        directories.add(parent)
    paths += [
        (
            work / ("parse-" + revision) / "manifest.json",
            Path("parse-" + revision) / "manifest.json",
        )
        for revision in ("A", "B")
    ]
    total = 0
    for source, name in paths:
        if not source.exists():
            continue
        info = source.lstat()
        assert stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid in {0, 501}
        assert source.resolve(strict=True) == source and info.st_size <= 16777216
        raw = source.read_bytes()
        total += len(raw)
        assert total <= 134217728
        target = destination / name
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        parent = target.parent
        while parent != destination:
            directories.add(parent)
            parent = parent.parent
        existing = target.exists()
        if existing:
            assert target.is_file() and not target.is_symlink() and target.read_bytes() == raw
        with target.open("rb" if existing else "xb") as stream:
            if not existing:
                stream.write(raw)
                stream.flush()
            os.fchmod(stream.fileno(), 0o600)
            os.fsync(stream.fileno())
    # File data/mode barriers precede bottom-up directory-entry barriers, including retries.
    for directory in sorted(directories, key=lambda path: len(path.parts), reverse=True):
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def install_site(work: Path) -> None:
    """Bound diagnostics from the first offline pip command without restricting payload files."""
    from executor_cases import require_success, run_command

    evidence = work / "evidence"
    wheels = sorted(str(path) for path in Path("/tools/artifacts").glob("*.whl"))
    assert len(wheels) == 25
    for name, args in (
        (
            "pip-install",
            (
                "install",
                "--no-index",
                "--no-deps",
                "--no-cache-dir",
                "--no-compile",
                "--target",
                str(work / "site"),
                *wheels,
            ),
        ),
        ("pip-check", ("check",)),
    ):
        record = run_command((sys.executable, "-m", "pip", *args), evidence, name, dict(os.environ))
        require_success(record)


def guarded_imports(root: Path) -> None:
    """Guard exact current-source imports and reuse real SQLite bootstrap before any native service."""
    from unittest.mock import patch

    import duckdb
    from native_workspaces import check_imports

    assert sys.version_info[:3] == (3, 14, 10) and duckdb.__version__ == "2.0.0"
    with (
        patch("socket.socket", side_effect=AssertionError("Import network IO")),
        patch("sqlite3.connect", side_effect=AssertionError("Import SQLite IO")),
        patch("duckdb.connect", side_effect=AssertionError("Import native IO")),
        patch("subprocess.Popen", side_effect=AssertionError("Import process IO")),
    ):
        from dango.transformation import artifacts, executor, executor_prepare, executor_records

        modules = (artifacts, executor, executor_prepare, executor_records)
        assert all(
            Path(module.__file__).resolve().is_relative_to(Path("/source/dango"))
            for module in modules
        )
    check_imports(root)
    path = root.parent / "target-import.json"
    value = json.loads(path.read_text())
    value.update(executor_import_guarded=True, source_root="/source", warehouse_connections=False)
    path.write_text(json.dumps(value))


def run_host(work: Path, commit: str, phase: str) -> None:
    """Exercise host placement/preparation only; the incomplete run_candidate is not invoked."""
    from executor_cases import (
        create_fixture,
        fixture_plan,
        installed_runtime,
        require_success,
        run_command,
    )
    from executor_host import check_placement

    assert (
        sys.version_info[:3] == (3, 14, 10)
        and platform.system() == "Linux"
        and platform.machine() == "x86_64"
    )
    provenance = json.loads((work / "source-binding.json").read_text())
    assert provenance["commit"] == commit
    for name, expected in provenance["files"].items():
        assert hashlib.sha256((Path("/source") / name).read_bytes()).hexdigest() == expected
    import time

    deadline = time.monotonic() + 60
    while not Path("/gate/release-" + phase).exists():
        assert time.monotonic() < deadline
        time.sleep(0.05)
    check_placement(work, phase)
    if phase == "bootstrap":
        install_site(work)
        guarded_imports(work / "import-project")
        installed_runtime(work / "site", Path("/tools"), work, work / "evidence")
        from dango.transformation.executor_prepare import committed_project, stage_project

        fixture_commit = create_fixture(Path("/fixture"), work / "evidence")
        inventories = {}
        for revision, amount in (("A", 200), ("B", 210)):
            files = committed_project(Path("/fixture"), fixture_plan(fixture_commit, revision))
            assert files["models/base.sql"] == f"select {amount}::INTEGER amount\n".encode()
            assert set(files) == {
                "dbt_project.yml",
                "profiles.yml",
                "models/base.sql",
                "models/child.sql",
            }
            destination = Path("/staged") / revision
            destination.mkdir(mode=0o700)
            inventories[revision] = stage_project(destination, files)
        (work / "evidence/fixture-staging.json").write_text(
            json.dumps({"commit": fixture_commit, "inventories": inventories})
        )
        for path in (work / "site/.t06b-readonly", work / "adbc/.t06b-readonly"):
            path.write_text("owned read-only boundary probe")
        return
    from dango.transformation.artifacts import ArtifactEvidence, inspect_project_inventory
    from dango.transformation.executor_prepare import committed_project, verify_stage
    from dango.transformation.executor_records import InstalledRuntime

    runtime = InstalledRuntime.model_validate_json(
        (work / "evidence/installed-runtime.json").read_text()
    )
    runtime.verify()
    original = json.loads((work / "evidence/fixture-staging.json").read_text())
    observed = {}
    for revision, amount in (("A", 200), ("B", 210)):
        files = committed_project(Path("/fixture"), fixture_plan(original["commit"], revision))
        inventory = {name: hashlib.sha256(raw).hexdigest() for name, raw in files.items()}
        assert inventory == original["inventories"][revision]
        assert files["models/base.sql"] == f"select {amount}::INTEGER amount\n".encode()
        project = Path("/staged") / revision
        verify_stage(project, inventory)
        target = work / ("parse-" + revision)
        target.mkdir(mode=0o700)
        argv = (
            runtime.launcher.path,
            "parse",
            "--project-dir",
            str(project),
            "--profiles-dir",
            str(project),
            "--target-path",
            str(target),
            "--log-path",
            str(work / ("logs-" + revision)),
            "--log-level-file",
            "off",
            "--packages-install-path",
            str(work / "packages"),
            "--write-json",
            "--no-manage-state",
            "--no-version-check",
            "--no-send-anonymous-usage-stats",
        )
        record = run_command(argv, work / "evidence", "parse-" + revision.lower(), dict(os.environ))
        require_success(record)
        raw = (target / "manifest.json").read_bytes()
        evidence = ArtifactEvidence(
            evidence_ref="private:manifest.json",
            byte_length=len(raw),
            sha256=hashlib.sha256(raw).hexdigest(),
        )
        features = inspect_project_inventory(raw, evidence, inventory)
        manifest = json.loads(raw)
        assert len(manifest["macros"]) == 523 and all(
            f.disposition == "observed_admitted" for f in features
        )
        assert set(manifest["nodes"]) == {"model.t06b_probe.base", "model.t06b_probe.child"}
        assert (
            manifest["nodes"]["model.t06b_probe.base"]["raw_code"]
            == f"select {amount}::INTEGER amount"
        )
        assert manifest["parent_map"]["model.t06b_probe.child"] == ["model.t06b_probe.base"]
        verify_stage(project, inventory)
        runtime.verify()
        observed[revision] = {
            "manifest": evidence.model_dump(),
            "support": [f.model_dump() for f in features],
            "invocation_id": manifest["metadata"]["invocation_id"],
            "inventory": inventory,
        }
    check_placement(work, phase)
    (work / "evidence/host-result.json").write_text(
        json.dumps(
            {
                "status": "PASS_HOST_PLACEMENT_PREPARATION",
                "commit": commit,
                "fixture_commit": original["commit"],
                "preparation": observed,
                "warehouse_connections": False,
                "native_services_started": False,
                "warehouse_rows": dict.fromkeys(("1", "2", "3", "4"), "UNRUN"),
                "claims": "manifest/DAG preparation only; no native selection/build/run_candidate acceptance",
            }
        )
    )


def main() -> None:
    """Expose only bounded acquisition, guarded import or installed inspection; never default native IO."""
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--acquire", type=Path)
    group.add_argument("--check-imports", type=Path)
    group.add_argument("--host-bootstrap", type=Path)
    group.add_argument("--host-prepare", type=Path)
    group.add_argument("--host-bindings", type=Path)
    parser.add_argument("--unit-prefix")
    group.add_argument("--install-site", type=Path)
    group.add_argument("--export", type=Path, nargs=2)
    parser.add_argument("--commit")
    args = parser.parse_args()
    if args.export:
        export_evidence(*args.export)
    elif args.acquire:
        acquire(args.acquire)
    elif args.install_site:
        install_site(args.install_site)
    elif args.host_bindings:
        from executor_host import host_bindings

        host_bindings(args.host_bindings, args.unit_prefix)
    elif args.check_imports:
        guarded_imports(args.check_imports)
    else:
        assert args.commit
        work = args.host_bootstrap or args.host_prepare
        try:
            run_host(work, args.commit, "bootstrap" if args.host_bootstrap else "prepare")
        except Exception as error:
            (work / "component-error.json").write_text(
                json.dumps(
                    {
                        "status": "FAILED_HOST_COMPONENT",
                        "error_type": type(error).__name__,
                        "warehouse_rows": dict.fromkeys(("1", "2", "3", "4"), "UNRUN"),
                    }
                )
            )
            raise


if __name__ == "__main__":
    main()
