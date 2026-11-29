"""tests/integration/executor_cases.py

Inspect one pinned installed component; no warehouse connections, project builds or matrix acceptance.
"""

from __future__ import annotations

import ast
import base64
import configparser
import csv
import hashlib
import io
import json
import os
import re
import stat
import sys
import zipfile
from pathlib import Path

FIXTURE_HASH = "b6879d50f7220b8afa1a1b6b6266e27db6c3492a8fa2bc71747656c6411af449"
DBT_WHEEL = "dbt_oss-2.0.8-cp310-abi3-manylinux_2_28_x86_64.whl"
DBT_HASH = "6a9df409a6953b33af6f9827d8663e5b55a84b5ae84b2a453154a9c58097f9e6"


def digest(path: Path) -> str:
    """Hash file content in bounded chunks; no native import is necessary."""
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def frozen_components() -> dict:
    """Read only the immutable admitted development evidence, never promote its profile."""
    raw = (Path(__file__).parents[1] / "fixtures/runtime_profiles.json").read_bytes()
    assert hashlib.sha256(raw).hexdigest() == FIXTURE_HASH
    value = json.loads(raw)
    assert value["profile"]["status"] == "candidate"
    return {row["component"]["component_id"]: row for row in value["artifacts"]}


def wheel_members(path: Path) -> dict[str, bytes]:
    """Verify the exact frozen wheel and its RECORD before inspecting fixed contained members."""
    assert path.name == DBT_WHEEL and path.stat().st_size == 69149130 and digest(path) == DBT_HASH
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        assert len(names) == len(set(names)) <= 4096
        assert sum(info.file_size for info in archive.infolist()) <= 218804224
        for info in archive.infolist():
            assert not info.filename.startswith("/") and ".." not in Path(info.filename).parts
            assert not stat.S_ISLNK(info.external_attr >> 16) and not info.flag_bits & 1
        records = [name for name in names if name.endswith(".dist-info/RECORD")]
        assert len(records) == 1
        rows = list(csv.reader(io.StringIO(archive.read(records[0]).decode())))
        result = {}
        for name, expected, size in rows:
            assert name in names and name not in result
            raw = archive.read(name)
            if name != records[0]:
                actual = (
                    base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).rstrip(b"=").decode()
                )
                assert expected == "sha256=" + actual and int(size) == len(raw)
            else:
                assert expected == size == ""
            result[name] = raw
        assert set(result) == {name for name in names if not name.endswith("/")}
        return result


def require_success(record: dict) -> None:
    """An interrupted or uncertain zero exit is never a successful component command."""
    wait = record["wait"]
    assert type(wait["exit_code"]) is int and wait["exit_code"] == 0
    assert wait["known_exit"] and wait["group_exited"] and not wait["timed_out"]
    assert not wait["recovery_required"] and not record["overflow"]


def run_command(
    argv: tuple[str, ...],
    root: Path,
    handle: str,
    environment: dict[str, str],
    *,
    timeout_seconds: float = 60,
) -> dict:
    """Bootstrap-only single-child capture: bounded pipes, actual wait and durable failure records."""
    import selectors
    import signal
    import subprocess
    import threading
    import time
    from datetime import datetime, timezone

    assert re.fullmatch(r"[a-z][a-z0-9-]{0,47}", handle) and timeout_seconds > 0
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = root / handle
    directory.mkdir(mode=0o700)
    stream_cap, diagnostic_cap, metadata_cap = 1048576, 65011712, 8388608
    used = sum(p.stat().st_size for p in root.glob("*/*.log"))
    assert used <= diagnostic_cap
    remaining = diagnostic_cap - used
    record = {
        "argv": list(argv),
        "started_at": datetime.now(timezone.utc).isoformat(),
        "wait": {
            "exit_code": None,
            "known_exit": False,
            "timed_out": False,
            "group_exited": False,
            "recovery_required": True,
        },
        "overflow": False,
        "outputs": {},
        "failure": "launch_pending",
        "budget": {
            "per_stream": stream_cap,
            "aggregate": diagnostic_cap,
            "metadata": metadata_cap,
            "prior_diagnostic_bytes": used,
        },
    }

    def publish():
        raw = json.dumps(record, sort_keys=True).encode()
        assert len(raw) <= 65536
        others = sum(
            p.stat().st_size for p in root.rglob("*.json") if p != directory / "command.json"
        )
        assert others + len(raw) <= metadata_cap
        temporary = directory / "command.pending"
        with temporary.open("wb") as output:
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(directory / "command.json")
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    publish()  # This exists even when Popen or installation fails.
    lock = threading.RLock()
    process = None
    known = lost = False
    outputs = {name: (directory / name).open("wb") for name in ("stdout.log", "stderr.log")}
    counts = {name: {"persisted": 0, "observed": 0, "truncated": False} for name in outputs}
    selector = selectors.DefaultSelector()
    started = time.monotonic()
    interrupted = None
    killed = False

    def collect():
        nonlocal known, lost
        with lock:
            if known or lost:
                return
            if process.returncode is not None:
                lost = True
                return
            try:
                pid, status = os.waitpid(process.pid, os.WNOHANG)
            except ChildProcessError:
                lost = True
                return
            if pid:
                if pid != process.pid or not (os.WIFEXITED(status) or os.WIFSIGNALED(status)):
                    lost = True
                    return
                process.returncode = os.waitstatus_to_exitcode(status)
                record["wait"].update(exit_code=process.returncode, known_exit=True)
                known = True

    def send(sig):
        nonlocal lost
        with lock:
            collect()
            if known or lost:
                return
            try:
                if os.getpgid(process.pid) != process.pid:
                    lost = True
                    return
                os.killpg(process.pid, sig)
            except ProcessLookupError:
                collect()
                if not known:
                    lost = True

    try:
        process = subprocess.Popen(
            argv,
            cwd=directory,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        record.update(pid=process.pid, group=process.pid, failure=None)
        publish()
        for pipe, name in ((process.stdout, "stdout.log"), (process.stderr, "stderr.log")):
            os.set_blocking(pipe.fileno(), False)
            selector.register(pipe, selectors.EVENT_READ, name)
        while True:
            collect()
            now = time.monotonic()
            if now - started >= timeout_seconds and not known:
                record["wait"]["timed_out"] = True
            if (record["overflow"] or record["wait"]["timed_out"]) and interrupted is None:
                interrupted = now
                record["failure"] = "diagnostic_overflow" if record["overflow"] else "timeout"
                publish()  # Preserve the failure before attempting any signal.
                send(signal.SIGTERM)
            if interrupted is not None and now - interrupted >= 2 and not killed:
                send(signal.SIGKILL)
                killed = True
            for key, _ in selector.select(0.025):
                data = os.read(key.fileobj.fileno(), 65536)
                if not data:
                    selector.unregister(key.fileobj)
                    continue
                row = counts[key.data]
                row["observed"] += len(data)
                take = min(len(data), stream_cap - row["persisted"], remaining)
                outputs[key.data].write(data[:take])
                row["persisted"] += take
                remaining -= take
                if take < len(data):
                    row["truncated"] = record["overflow"] = True
            if (known and not selector.get_map()) or lost:
                break
            if (interrupted is not None and now - interrupted >= 5) or (
                known and now - started >= timeout_seconds + 5
            ):
                break
        collect()
        if known:
            with lock:
                try:
                    os.killpg(process.pid, 0)
                except ProcessLookupError:
                    record["wait"]["group_exited"] = True
        record["wait"]["recovery_required"] = not (known and record["wait"]["group_exited"])
        if record["wait"]["recovery_required"]:
            record["failure"] = record["failure"] or "ownership_or_group_unconfirmed"
    except BaseException as error:
        record["failure"] = type(error).__name__
        if process is not None:
            send(signal.SIGTERM)
        raise
    finally:
        selector.close()
        if process is not None:
            for pipe in (process.stdout, process.stderr):
                pipe.close()
        for name, output in outputs.items():
            output.flush()
            os.fsync(output.fileno())
            output.close()
            record["outputs"][name] = counts[name] | {
                "sha256": digest(directory / name),
                "relative_path": handle + "/" + name,
            }
        record["finished_at"] = datetime.now(timezone.utc).isoformat()
        publish()
    return record


def installed_runtime(site: Path, tools: Path, work: Path, evidence: Path):
    """Bind actual installed entrypoint/payload/interpreter and normal local ADBC installation."""
    import tomllib

    from dango.transformation.executor_records import PROFILE, InstalledFile, InstalledRuntime

    members = wheel_members(tools / "artifacts" / DBT_WHEEL)
    entries = [name for name in members if name.endswith(".dist-info/entry_points.txt")]
    (evidence / "wheel-layout.json").write_text(
        json.dumps(
            {
                "members": [
                    {"name": name, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
                    for name, raw in members.items()
                ],
                "entry_points": {name: members[name].decode() for name in entries},
            }
        )
    )
    launcher = site / "bin/dbt"
    assert launcher.is_file() and not launcher.is_symlink()
    with launcher.open("rb") as stream:
        prefix = stream.read(4096)
    (evidence / "launcher-observation.json").write_text(
        json.dumps(
            {
                "path": str(launcher),
                "bytes": launcher.stat().st_size,
                "sha256": digest(launcher),
                "python_shebang": prefix.splitlines()[0].decode()
                if prefix.startswith(b"#!")
                else None,
                "elf": prefix.startswith(b"\x7fELF"),
            }
        )
    )
    payload = []
    verified = []
    for name, raw in members.items():
        if ".dist-info/" in name or ".data/" in name:
            continue
        path = site / name
        assert path.is_file() and not path.is_symlink() and path.read_bytes() == raw
        payload.append(InstalledFile.observe(path.resolve(strict=True)))
        verified.append(
            {"member": name, "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}
        )
    assert entries and len(entries) == 1
    config = configparser.ConfigParser(interpolation=None)
    config.read_string(members[entries[0]].decode())
    entry = config["console_scripts"]["dbt"]
    assert re.fullmatch(r"[A-Za-z0-9_.]+:[A-Za-z0-9_]+", entry)
    module, function = entry.split(":")
    source = launcher.read_text()
    interpreter = Path(source.splitlines()[0].removeprefix("#!")).resolve(strict=True)
    assert interpreter == Path(sys.executable).resolve(strict=True)
    tree = ast.parse(source)
    assert any(
        isinstance(node, ast.ImportFrom)
        and node.module == module
        and any(alias.name == function for alias in node.names)
        for node in ast.walk(tree)
    )
    assert any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == function
        for node in ast.walk(tree)
    )
    assert (
        module.replace(".", "/") + ".py" in members
        or module.replace(".", "/") + "/__init__.py" in members
    )
    components = frozen_components()
    dbc = tools / "dbc-tool/dbc"
    assert digest(dbc) == components["t44a-dbc-linux-amd64-0.3.1.tar.gz"]["native_hashes"]["dbc"]
    environment = dict(os.environ, ADBC_DRIVER_PATH=str(work / "adbc"))
    installation = run_command(
        (str(dbc), "install", str(tools / "artifacts/duckdb_linux_amd64_v2.0.0.tar.gz"), "--json"),
        evidence,
        "dbc-install",
        environment,
    )
    require_success(installation)
    manifests = list((work / "adbc").glob("*.toml"))
    libraries = list((work / "adbc").rglob("libduckdb.so"))
    assert len(manifests) == len(libraries) == 1
    library = libraries[0].resolve(strict=True)
    manifest = tomllib.loads(manifests[0].read_text())
    assert Path(manifest["Driver"]["shared"]["linux_amd64"]).resolve(strict=True) == library
    driver = components["t44a-duckdb_linux_amd64_v2.0.0.tar.gz"]
    assert digest(library) == driver["native_hashes"]["libduckdb.so"]
    extensions = []
    for name in ("ducklake", "postgres_scanner"):
        path = tools / "extensions" / (name + ".duckdb_extension")
        assert digest(path) == components["t44a-extension-" + name]["native_hashes"]["expanded"]
        extensions.append(InstalledFile.observe(path.resolve(strict=True)))
    runtime = InstalledRuntime(
        bundle_id=PROFILE,
        profile_id=PROFILE,
        os="linux",
        architecture="x86_64",
        mode="development_fixture",
        evidence_ref="private:installed-discriminator",
        fixture_sha256=FIXTURE_HASH,
        launcher=InstalledFile.observe(launcher.resolve(strict=True)),
        payload=tuple(payload),
        interpreter=InstalledFile.observe(interpreter),
        adbc_manifest=InstalledFile.observe(manifests[0].resolve(strict=True)),
        adbc_library=InstalledFile.observe(library),
        extensions=tuple(extensions),
        environment={"ADBC_DRIVER_PATH": str(work / "adbc")},
    )
    runtime.verify()
    (evidence / "installed-runtime.json").write_text(runtime.model_dump_json())
    (evidence / "wheel-provenance.json").write_text(
        json.dumps(
            {
                "archive": DBT_WHEEL,
                "sha256": DBT_HASH,
                "entry_point": entry,
                "verified_installed_members": verified,
                "record_verified": True,
                "installed_launcher_ast_matches_entry_point": True,
                "mode": "development_fixture",
            }
        )
    )
    return runtime, members


def inspect_component(work: Path, tools: Path, commit: str) -> dict:
    """Capture only actual version/help/bundled docs; keep every warehouse obligation UNRUN."""
    evidence = work / "evidence"
    from native_executor import git_provenance

    evidence.mkdir(mode=0o700, exist_ok=True)
    git = git_provenance(evidence / "client-git.json", "pinned_client_image")
    runtime, members = installed_runtime(work / "site", tools, work, evidence)
    environment = dict(
        os.environ,
        **dict(runtime.environment),
        DBT_SEND_ANONYMOUS_USAGE_STATS="false",
        DO_NOT_TRACK="1",
        NO_COLOR="1",
    )
    commands = {}
    for name, args in (
        ("version", ("--version",)),
        ("top-help", ("--help",)),
        ("build-help", ("build", "--help")),
        ("snapshot-help", ("snapshot", "--help")),
        ("docs-help", ("docs", "--help")),
    ):
        runtime.verify()
        record = run_command((runtime.launcher.path, *args), evidence, name, environment)
        commands[name] = record
        require_success(record)
    version = (evidence / "version/stdout.log").read_text() + (
        evidence / "version/stderr.log"
    ).read_text()
    assert re.search(r"^dbt-oss 2\.0\.8(?:\s|$)", version, re.MULTILINE)
    help_text = (evidence / "top-help/stdout.log").read_text() + (
        evidence / "top-help/stderr.log"
    ).read_text()
    clean = re.sub(r"\x1b\[[0-9;]*m", "", help_text)
    advertised_parse = bool(re.search(r"^\s*parse\s", clean, re.MULTILINE))
    if advertised_parse:
        runtime.verify()
        commands["parse-help"] = run_command(
            (runtime.launcher.path, "parse", "--help"), evidence, "parse-help", environment
        )
        require_success(commands["parse-help"])
    documents = []
    selected = [
        (name, raw)
        for name, raw in members.items()
        if any(word in name.lower() for word in ("schema", "catalog", "profile", "config"))
        and name.endswith((".json", ".toml", ".md", ".yaml", ".yml"))
        and len(raw) <= 262144
    ]
    assert len(selected) <= 64 and sum(len(raw) for _, raw in selected) <= 4194304
    docs = evidence / "bundled"
    docs.mkdir(mode=0o700)
    for index, (name, raw) in enumerate(selected):
        output = docs / (str(index) + ".txt")
        output.write_bytes(raw)
        documents.append(
            {
                "member": name,
                "sha256": hashlib.sha256(raw).hexdigest(),
                "bytes": len(raw),
                "retained": "bundled/" + output.name,
            }
        )
    result = {
        "status": "PASS_INSTALLED_INSPECTION",
        "commit": commit,
        "phase": "installed_discriminator",
        "profile": runtime.profile_id,
        "native_services_started": False,
        "warehouse_connections": False,
        "warehouse_rows": {str(i): "UNRUN" for i in range(1, 5)},
        "readiness": "UNRESOLVED_NATIVE_BINDINGS",
        "client_git": git,
        "commands": commands,
        "advertised_parse": advertised_parse,
        "bundled_documents": documents,
        "capabilities": dict.fromkeys(
            (
                "actor_metadata_schema",
                "captured_read_only",
                "captured_state_defer",
                "native_selected_closure",
                "read_authorized_preparation",
            ),
            "UNRESOLVED",
        ),
        "claims": "actual component outputs only; no smoke/matrix/support promotion",
    }
    (evidence / "installed-result.json").write_text(json.dumps(result))
    return result
