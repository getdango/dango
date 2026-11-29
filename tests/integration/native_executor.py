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
    )
    evidence_names = (
        "installed-runtime.json",
        "launcher-observation.json",
        "wheel-layout.json",
        "wheel-provenance.json",
        "client-git.json",
        "installed-result.json",
    )
    paths = [(work / name, Path(name)) for name in root_names]
    paths += [(work / "evidence" / name, Path(name)) for name in evidence_names]
    commands = (
        "dbc-install",
        "pip-install",
        "pip-check",
        "git-pinned-client-image",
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


def git_provenance(destination: Path, label: str) -> dict:
    """Observe actual Git in this environment; missing Git is unresolved, never an install fallback."""
    import shutil
    import stat

    from executor_cases import digest

    found = shutil.which("git")
    if found is None:
        value = {"status": "UNRESOLVED", "environment": label, "reason": "git_not_installed"}
    else:
        path = Path(found).resolve(strict=True)
        info = path.stat()
        assert stat.S_ISREG(info.st_mode)
        from executor_cases import require_success, run_command

        record = run_command(
            (str(path), "--version"),
            destination.parent,
            "git-" + label.replace("_", "-"),
            dict(os.environ),
        )
        require_success(record)
        result = destination.parent / ("git-" + label.replace("_", "-"))
        value = {
            "status": "OBSERVED",
            "environment": label,
            "path": str(path),
            "sha256": digest(path),
            "device": info.st_dev,
            "inode": info.st_ino,
            "links": info.st_nlink,
            "uid": info.st_uid,
            "mode": info.st_mode,
            "exit_code": record["wait"]["exit_code"],
            "stdout": (result / "stdout.log").read_text(),
            "stderr": (result / "stderr.log").read_text(),
        }
    destination.write_text(json.dumps(value))
    return value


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


def run(work: Path, commit: str) -> None:
    """Inspect only an explicitly owned Linuxamd64 runtime; no warehouse/profile credentials exist."""
    from executor_cases import inspect_component

    assert sys.version_info[:3] == (3, 14, 10)
    assert platform.system() == "Linux" and platform.machine() == "x86_64" and os.getuid() == 501
    assert len(commit) == 40 and all(c in "0123456789abcdef" for c in commit)
    provenance = json.loads((work / "source-binding.json").read_text())
    assert provenance["commit"] == commit
    for name, expected in provenance["files"].items():
        assert hashlib.sha256((Path("/source") / name).read_bytes()).hexdigest() == expected
    (work / "component-stage.json").write_text(json.dumps({"phase": "guarded_import_bootstrap"}))
    try:
        guarded_imports(work / "import-project")
        result = inspect_component(work, Path("/tools"), commit)
    except Exception as error:
        import traceback

        frames = [
            {"file": Path(frame.filename).name, "line": frame.lineno, "function": frame.name}
            for frame in traceback.extract_tb(error.__traceback__)
        ]
        (work / "component-error.json").write_text(
            json.dumps(
                {
                    "status": "FAILED_COMPONENT",
                    "error_type": type(error).__name__,
                    "frames": frames,
                    "warehouse_rows": {str(i): "UNRUN" for i in range(1, 5)},
                }
            )
        )
        raise
    assert result["warehouse_rows"] == {str(i): "UNRUN" for i in range(1, 5)}


def main() -> None:
    """Expose only bounded acquisition, guarded import or installed inspection; never default native IO."""
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--acquire", type=Path)
    group.add_argument("--runner-git", type=Path)
    group.add_argument("--check-imports", type=Path)
    group.add_argument("--installed", type=Path)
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
    elif args.runner_git:
        git_provenance(args.runner_git, "actions_runner")
    elif args.check_imports:
        guarded_imports(args.check_imports)
    else:
        assert args.commit
        run(args.installed, args.commit)


if __name__ == "__main__":
    main()
