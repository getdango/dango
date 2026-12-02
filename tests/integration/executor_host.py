"""tests/integration/executor_host.py

Observe finite host prerequisites and ordinary namespace isolation; import starts no activity.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import stat
import struct
import zipfile
from pathlib import Path


def file_identity(path: Path, uid: int = 0) -> dict:
    """Snapshot a canonical non-writable host prerequisite without copying its payload."""
    assert path.is_absolute() and path.resolve(strict=True) == path
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        assert stat.S_ISREG(before.st_mode) and before.st_uid == uid
        assert not before.st_mode & 0o6022
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1048576), b""):
            digest.update(chunk)
        after = os.fstat(stream.fileno())
    keys = (
        "st_dev",
        "st_ino",
        "st_uid",
        "st_gid",
        "st_mode",
        "st_size",
        "st_mtime_ns",
        "st_ctime_ns",
    )
    assert all(getattr(before, key) == getattr(after, key) for key in keys)
    return {
        "path": str(path),
        "sha256": digest.hexdigest(),
        **{key: getattr(after, key) for key in keys},
    }


def verify_file(path: Path, expected: dict) -> None:
    """Refuse a substituted or changed prerequisite using its exact recorded identity/content."""
    assert not path.is_symlink()
    actual = file_identity(path.resolve(strict=True), expected["st_uid"])
    assert {k: v for k, v in actual.items() if k != "path"} == {
        k: v for k, v in expected.items() if k != "path"
    }


EXACT_PYTHON_REFERENCE = "$ORIGIN/../lib/libpython3.14.so.1.0"
EXACT_PYTHON_MEMBERS = (
    ("lib/libpython3.so", 8608, "cbddfb799dcb3b732aa88f7ec4fd16f1f7f58ec1308f067b46013ba7e01c572c"),
    (
        "lib/libpython3.14.so.1.0",
        137486728,
        "ee2cd49a8f87f47b1d7682cfd13db1ae43e0c92c69ee34b7e0fd2b5049314572",
    ),
)


def exact_python_reference(raw: bytes, object_key: object, name: str, root: Path) -> dict | None:
    """Admit only the observed pinned Python pair, never search or relax generic path policy."""
    if name != EXACT_PYTHON_REFERENCE or object_key != str(root / EXACT_PYTHON_MEMBERS[0][0]):
        return None
    try:
        assert root.is_absolute() and root.is_dir() and root.resolve(strict=True) == root
        source, target = (root / row[0] for row in EXACT_PYTHON_MEMBERS)
        assert len(raw) == EXACT_PYTHON_MEMBERS[0][1]
        assert hashlib.sha256(raw).hexdigest() == EXACT_PYTHON_MEMBERS[0][2]
        records = []
        for path, (_, size, expected) in zip((source, target), EXACT_PYTHON_MEMBERS, strict=True):
            assert path.is_relative_to(root) and path.resolve(strict=True) == path
            record = file_identity(path)
            assert record["st_size"] == size and record["sha256"] == expected
            records.append(record)
        resolved = (source.parent / "../lib/libpython3.14.so.1.0").resolve(strict=True)
        assert resolved == target and resolved.is_relative_to(root)
        return {"reference": name, "source": records[0], "target": records[1]}
    except (AssertionError, OSError, RuntimeError):
        return None


# Frozen adapter libduckdb.so needs7,830,397B; finite next-power-of-two metadata allowance.
ELF_STRING_TABLE_LIMIT = 8388608


def elf_refusal(raw, object_key, diagnostic, condition, facts, name_bytes=None) -> None:
    """Persist bounded object/condition facts before refusing malformed or unadmitted metadata."""
    if diagnostic is None:
        return
    key = json.dumps(object_key, ensure_ascii=True).encode("ascii")
    record = {
        "phase": "invalid_dt_needed_basename"
        if condition == "needed_basename"
        else "elf_metadata_refusal",
        "condition": condition,
        "facts": facts,
        "object_key_json_ascii_prefix_hex": key[:512].hex(),
        "object_key_bytes": len(key),
        "object_key_sha256": hashlib.sha256(key).hexdigest(),
        "object_key_truncated": len(key) > 512,
        "object_sha256": hashlib.sha256(raw).hexdigest(),
        "object_bytes": len(raw),
    }
    if name_bytes is not None:
        record.update(
            needed_name_ascii_prefix_hex=name_bytes[:256].hex(),
            needed_name_bytes=len(name_bytes),
            needed_name_sha256=hashlib.sha256(name_bytes).hexdigest(),
            needed_name_truncated=len(name_bytes) > 256,
        )
    encoded = json.dumps(record, sort_keys=True).encode("ascii")
    assert len(encoded) <= 4096
    with diagnostic.open("wb") as stream:
        stream.write(encoded)
        stream.flush()
        os.fsync(stream.fileno())
    descriptor = os.open(diagnostic.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def needed_libraries(
    raw: bytes,
    *,
    object_key: object = None,
    diagnostic: Path | None = None,
    python_root: Path | None = None,
    reference_audit: list[dict] | None = None,
) -> tuple[str, ...]:
    """Read finite ELF64 metadata with condition-specific durable refusal, never execute it."""

    def require(ok, condition, name_bytes=None, **facts):
        if not ok:
            elf_refusal(raw, object_key, diagnostic, condition, facts, name_bytes)
            raise AssertionError(condition)

    require(len(raw) >= 64, "header_size", actual=len(raw), minimum=64)
    require(
        raw[:6] == b"\x7fELF\x02\x01",
        "elf_ident",
        magic=int.from_bytes(raw[:4], "little"),
        elf_class=raw[4],
        endian=raw[5],
    )
    machine = struct.unpack_from("<H", raw, 18)[0]
    require(machine == 62, "elf_machine", actual=machine, expected=62)
    offset = struct.unpack_from("<Q", raw, 32)[0]
    size, count = struct.unpack_from("<HH", raw, 54)
    require(size == 56, "program_header_size", actual=size, expected=56)
    require(count <= 128, "program_header_count", actual=count, maximum=128)
    require(
        offset + size * count <= len(raw),
        "program_header_bounds",
        offset=offset,
        count=count,
        file_bytes=len(raw),
    )
    segments = [struct.unpack_from("<IIQQQQQQ", raw, offset + i * size) for i in range(count)]
    dynamic = [row for row in segments if row[0] == 2]
    if not dynamic:
        return ()
    require(len(dynamic) == 1, "dynamic_segment_count", actual=len(dynamic), expected=1)
    start, length = dynamic[0][2], dynamic[0][5]
    require(length <= 65536, "dynamic_segment_size", actual=length, maximum=65536)
    require(length % 16 == 0, "dynamic_entry_alignment", actual=length, alignment=16)
    require(
        start + length <= len(raw),
        "dynamic_segment_bounds",
        offset=start,
        length=length,
        file_bytes=len(raw),
    )
    entries = []
    terminated = False
    for pos in range(start, start + length, 16):
        tag, value = struct.unpack_from("<qQ", raw, pos)
        if tag == 0:
            terminated = True
            break
        entries.append((tag, value))
    require(terminated, "dynamic_termination", entries=len(entries))
    address = [value for tag, value in entries if tag == 5]
    lengths = [value for tag, value in entries if tag == 10]
    require(len(address) == 1, "string_table_address_count", actual=len(address), expected=1)
    require(len(lengths) == 1, "string_table_size_count", actual=len(lengths), expected=1)
    require(
        lengths[0] <= ELF_STRING_TABLE_LIMIT,
        "string_table_size_limit",
        actual=lengths[0],
        maximum=ELF_STRING_TABLE_LIMIT,
    )
    loads = [row for row in segments if row[0] == 1 and row[3] <= address[0] < row[3] + row[5]]
    require(len(loads) == 1, "string_table_mapping", address=address[0], matches=len(loads))
    start = loads[0][2] + address[0] - loads[0][3]
    require(
        start + lengths[0] <= len(raw),
        "string_table_bounds",
        offset=start,
        length=lengths[0],
        file_bytes=len(raw),
    )
    strings = raw[start : start + lengths[0]]
    required = [value for tag, value in entries if tag == 1]
    require(len(required) <= 128, "needed_count", actual=len(required), maximum=128)
    names = []
    for value in required:
        require(value < len(strings), "needed_index", actual=value, table_bytes=len(strings))
        end = strings.find(b"\0", value)
        require(end >= value, "needed_termination", index=value, table_bytes=len(strings))
        name_bytes = strings[value:end]
        require(
            name_bytes.isascii(), "needed_ascii", name_bytes=name_bytes, byte_length=len(name_bytes)
        )
        name = name_bytes.decode("ascii")
        allowed = re.fullmatch(r"[A-Za-z0-9_.+-]{1,255}", name)
        if not allowed and python_root is not None:
            reference = exact_python_reference(raw, object_key, name, python_root)
            if reference is not None:
                if reference_audit is not None:
                    reference_audit.append(reference)
                continue  # Already in the Python tree/ELF scan, never a host-cache lookup.
        require(allowed, "needed_basename", name_bytes=name_bytes, byte_length=len(name_bytes))
        names.append(name)
    return tuple(names)


def host_bindings(payload: Path, unit_prefix: str) -> dict:
    """Bind verified existing Git/helper/loader/library files RO in an owned private view."""
    from executor_cases import frozen_components, require_success, run_command

    assert os.getuid() == 0 and payload.resolve(strict=True) == payload
    assert re.fullmatch(r"t06b-[0-9]+", unit_prefix)
    evidence = payload / "work/evidence"
    evidence.mkdir(mode=0o700, exist_ok=True)
    environment = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
    for handle, argv in (
        ("host-git-version", ("/usr/bin/git", "--version")),
        ("host-git-exec", ("/usr/bin/git", "--exec-path")),
        ("host-ld-cache", ("/sbin/ldconfig", "-p")),
    ):
        file_identity(Path(argv[0]).resolve(strict=True))
        require_success(run_command(argv, evidence, handle, environment))
    execute = Path((evidence / "host-git-exec/stdout.log").read_text().strip()).resolve(strict=True)
    assert execute.is_dir() and str(execute).startswith("/usr/lib/")
    assert execute.stat().st_uid == 0 and not execute.stat().st_mode & 0o022
    helper_files = []
    native = {}
    for path in sorted(execute.rglob("*")):
        if path.is_dir():
            assert (
                not path.is_symlink()
                and path.stat().st_uid == 0
                and not path.stat().st_mode & 0o022
            )
            continue
        resolved = path.resolve(strict=True)
        assert resolved.is_relative_to(execute) or resolved == Path("/usr/bin/git")
        value = file_identity(resolved)
        helper_files.append({"name": str(path.relative_to(execute)), "identity": value})
        raw = resolved.read_bytes()
        if raw.startswith(b"\x7fELF"):
            native.setdefault((value["st_dev"], value["st_ino"]), raw)
    assert len(helper_files) <= 512
    bindings = {str(execute): str(execute)}
    for name in ("/usr/bin/git", "/bin/sh", "/etc/ld.so.cache"):
        resolved = Path(name).resolve(strict=True)
        file_identity(resolved)
        bindings[name] = str(resolved)
        bindings[str(resolved)] = str(resolved)
        raw = resolved.read_bytes()
        if raw.startswith(b"\x7fELF"):
            native[str(resolved)] = raw
    tools = payload / "tools"
    for name in ("python/bin/python3.14", "dbc-tool/dbc"):
        native[str(tools / name)] = (tools / name).read_bytes()
    # Archives were hash/member-verified by acquire(); inspect bytes only, never extract a second site.
    vendored = set()
    for path in sorted((tools / "python").rglob("*.so*")):
        if path.is_file():
            resolved = path.resolve(strict=True)
            assert resolved.is_relative_to(tools / "python")
            raw = resolved.read_bytes()
            if raw.startswith(b"\x7fELF"):
                vendored.add(path.name)
                native[str(resolved)] = raw
    for path in sorted((tools / "artifacts").glob("*.whl")):
        with zipfile.ZipFile(path) as archive:
            for item in archive.infolist():
                if item.filename.endswith(".so") or ".so." in item.filename:
                    assert item.file_size <= 218804224
                    raw = archive.read(item)
                    if raw.startswith(b"\x7fELF"):
                        vendored.add(Path(item.filename).name)
                        native[path.name + ":" + item.filename] = raw
    assert sum(map(len, native.values())) <= 1073741824
    cache = {}
    for line in (evidence / "host-ld-cache/stdout.log").read_text().splitlines():
        match = re.fullmatch(r"\s*(\S+) \(([^)]+)\) => (/\S+)", line)
        if match and "x86-64" in match[2]:
            cache.setdefault(match[1], []).append(match[3])
    diagnostic = payload / "work/host-dependency-stage.json"
    pending = []
    references = []
    for object_key, raw in native.items():
        pending.extend(
            needed_libraries(
                raw,
                object_key=object_key,
                diagnostic=diagnostic,
                python_root=tools / "python",
                reference_audit=references,
            )
        )
    assert len(references) == 1
    seen = set()
    while pending:
        name = pending.pop()
        if name in seen or (name in vendored and name not in cache):
            continue
        seen.add(name)
        candidates = cache.get(name, [])
        stage = json.dumps(
            {"phase": "resolve_existing_library", "name": name, "candidates": candidates}
        )
        assert len(stage.encode()) <= 65536
        (payload / "work/host-dependency-stage.json").write_text(stage)
        assert candidates and len(seen) <= 128
        canonical = {str(Path(value).resolve(strict=True)) for value in candidates}
        assert len(canonical) == 1  # No guessed alternative ABI/search-order fallback.
        source = canonical.pop()
        assert source.startswith(("/usr/lib/", "/lib/", "/lib64/"))
        file_identity(Path(source))
        for target in (*candidates, source):
            bindings[target] = source
        pending.extend(
            needed_libraries(Path(source).read_bytes(), object_key=source, diagnostic=diagnostic)
        )
    # Kernel ELF interpreter is not DT_NEEDED. Admit the existing x86_64 loader explicitly.
    loader = Path("/lib64/ld-linux-x86-64.so.2").resolve(strict=True)
    file_identity(loader)
    bindings["/lib64/ld-linux-x86-64.so.2"] = str(loader)
    bindings[str(loader)] = str(loader)
    rows = []
    for target, source in sorted(bindings.items()):
        assert not re.search(r"[\s:]", target + source)
        rows.append(
            {
                "target": target,
                "source": source,
                "identity": None if Path(source).is_dir() else file_identity(Path(source)),
            }
        )
    value = {
        "bindings": rows,
        "verified_python_reference": references[0],
        "git_helpers": helper_files,
        "unit_prefix": unit_prefix,
        "controller_namespaces": {
            name: os.readlink("/proc/self/ns/" + name) for name in ("mnt", "net")
        },
        "host_tools": {
            name: file_identity(Path(name).resolve(strict=True))
            for name in ("/usr/bin/git", "/sbin/ldconfig")
        },
        "artifacts": "same30; no host prerequisite copied",
        "warehouse_rows": dict.fromkeys(("1", "2", "3", "4"), "UNRUN"),
    }
    raw = json.dumps(value, sort_keys=True).encode()
    assert len(raw) <= 2097152 and frozen_components()
    (payload / "gate/host-bindings.json").write_bytes(raw)
    (payload / "gate/host-bindings.json").chmod(0o644)
    (payload / "work/host-bindings.json").write_bytes(raw)
    return value


def check_placement(work: Path, phase: str) -> dict:
    """Observe actual ordinary filesystem/network/process isolation, without reading credential values."""
    assert phase in {"bootstrap", "prepare"} and os.getuid() == os.getgid() == 501
    assert set(os.getgroups()) <= {501}
    binding = json.loads(Path("/gate/host-bindings.json").read_text())
    status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())
    for name in ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb"):
        assert int(status[name].strip(), 16) == 0
    assert status["NoNewPrivs"].strip() == "1"
    unit = binding["unit_prefix"] + "-" + phase + ".service"
    assert Path("/proc/self/cgroup").read_text().strip() == "0::/t06b.slice/" + unit
    for name, before in binding["controller_namespaces"].items():
        assert os.readlink("/proc/self/ns/" + name) != before
    blocked = (
        "/usr/bin/sudo",
        "/usr/bin/docker",
        "/run/docker.sock",
        "/var/run/docker.sock",
        "/run/containerd/containerd.sock",
        "/home/runner/.ssh",
        "/root/.ssh",
        "/proc/1/root",
    )
    for name in blocked:
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            continue
        else:
            os.close(fd)
            raise AssertionError("host boundary visible")
    assert not set(os.environ) & {
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "SSH_AUTH_SOCK",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "DOCKER_HOST",
    }
    for family in (socket.AF_INET, socket.AF_INET6):
        try:
            candidate = socket.socket(family, socket.SOCK_STREAM)
        except OSError:
            continue
        else:
            candidate.close()
            raise AssertionError("internet socket allowed")
    mounts = {}
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        fields = line.split()
        mounts[fields[4]] = set(fields[5].split(","))
    readonly = ["/", "/source", "/tools"]
    readonly += ["/fixture", "/staged", "/work/site", "/work/adbc"] if phase == "prepare" else []
    assert all("ro" in mounts.get(path, set()) for path in readonly)
    assert "rw" in mounts.get("/work", set())
    if phase == "prepare":
        for path in (
            "/fixture/.git/HEAD",
            "/staged/A/models/base.sql",
            "/work/site/.t06b-readonly",
            "/work/adbc/.t06b-readonly",
        ):
            try:
                fd = os.open(path, os.O_WRONLY)
            except OSError as error:
                assert error.errno == 30  # EROFS, not merely ordinary file-mode denial.
            else:
                os.close(fd)
                raise AssertionError("protected mount writable")
    for row in binding["bindings"]:
        if row["identity"] is not None:
            expected = row["identity"]
            assert expected["st_uid"] == 0
            verify_file(Path(row["target"]), expected)
    for row in binding["git_helpers"]:
        actual = file_identity(Path(row["identity"]["path"]))
        assert actual == row["identity"]
    value = {
        "phase": phase,
        "uid": os.getuid(),
        "gid": os.getgid(),
        "unit": unit,
        "caps_zero": True,
        "no_new_privileges": True,
        "private_namespaces": True,
        "host_access_denied": True,
        "internet_sockets_denied": True,
        "readonly_mounts": readonly,
        "host_prerequisites_unchanged": True,
    }
    (work / "evidence" / ("host-isolation-" + phase + ".json")).write_text(json.dumps(value))
    return value
