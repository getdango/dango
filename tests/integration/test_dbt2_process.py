"""tests/integration/test_dbt2_process.py

Observe local POSIX process ownership only; no dbt, DuckDB, warehouse, network or service qualification.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from dango.transformation.artifacts import ArtifactError
from dango.transformation.executor import ProcessPort


@pytest.mark.integration
def test_command_is_pinned_argument_array_no_shell(tmp_path):
    port = ProcessPort()
    marker = "literal;$(touch must-not-exist)"
    result = port.run(
        (
            str(Path(sys.executable).resolve()),
            "-c",
            "import sys,json; print(json.dumps([sys.argv[1:],sys.stdin.read()]))",
            marker,
        ),
        cwd=tmp_path,
        env=dict(os.environ),
        timeout_seconds=5,
        invocation_id="literal-array",
    )
    assert result.exit_code == 0 and result.invocation_id == "literal-array"
    assert json.loads((tmp_path / "stdout.log").read_text()) == [[marker], ""]
    assert not (tmp_path / "must-not-exist").exists()
    assert port.cancel("literal-array") == "already_finished"
    assert port.cancel("unregistered") == "unknown"


CHILD = """import subprocess,sys,signal,time,pathlib
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
def stop(*_):
    child.wait(timeout=2)
    raise SystemExit(0)
signal.signal(signal.SIGTERM, stop)
pathlib.Path(sys.argv[1]).write_text(str(child.pid))
while True: time.sleep(.05)
"""


@pytest.mark.integration
@pytest.mark.parametrize("timeout", [False, True])
def test_cancel_confirms_owned_child_exit_or_reports_unknown(tmp_path, timeout):
    sentinel = subprocess.Popen(
        (str(Path(sys.executable).resolve()), "-c", "import time; time.sleep(60)"),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    port, results, errors = ProcessPort(), [], []
    marker = tmp_path / "child-ready"

    def run():
        try:
            results.append(
                port.run(
                    (str(Path(sys.executable).resolve()), "-c", CHILD, str(marker)),
                    cwd=tmp_path,
                    env=dict(os.environ),
                    timeout_seconds=1 if timeout else 10,
                    invocation_id="owned-group",
                )
            )
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=run)
    try:
        thread.start()
        deadline = time.monotonic() + 5
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert marker.exists(), "owned child never reached populated process slice"
        grandchild = int(marker.read_text())
        if not timeout:
            assert port.cancel("owned-group") == "stopped"
        thread.join(8)
        assert not thread.is_alive() and not errors
        assert len(results) == 1 and results[0].timed_out is timeout
        assert results[0].exit_code == 0
        with pytest.raises(ProcessLookupError):
            os.kill(grandchild, 0)
        assert sentinel.poll() is None, "unrelated process was targeted"
        assert port.cancel("owned-group") == "already_finished"
    finally:
        port.cancel("owned-group")
        thread.join(3)
        sentinel.terminate()
        sentinel.wait(timeout=3)


@pytest.mark.integration
def test_nonzero_child_exit_and_unique_output_refusal(tmp_path):
    port = ProcessPort()
    result = port.run(
        (str(Path(sys.executable).resolve()), "-c", "raise SystemExit(7)"),
        cwd=tmp_path,
        env=dict(os.environ),
        timeout_seconds=5,
        invocation_id="exit7",
    )
    assert result.exit_code == 7
    with pytest.raises(ArtifactError):
        port.run(
            (str(Path(sys.executable).resolve()), "-c", "raise SystemExit(0)"),
            cwd=tmp_path,
            env=dict(os.environ),
            timeout_seconds=5,
            invocation_id="next",
        )
    assert result.invocation_id == "exit7"


@pytest.mark.integration
@pytest.mark.parametrize("replacement_kind", ["commit", "tree", "blob", "environment"])
def test_committed_source_ignores_replacements_and_git_environment(
    tmp_path, monkeypatch, replacement_kind
):
    from dango.transformation.executor_prepare import committed_project
    from tests.unit.test_dbt2_executor import plan

    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.run(
            ("git", "-C", str(repo), *args), check=True, capture_output=True
        ).stdout.strip()

    git("init")
    source = repo / "dbt/A"
    source.mkdir(parents=True)
    (source / "dbt_project.yml").write_text("name: fixture\n")
    (source / "model.sql").write_text("select 200\n")

    def commit(message):
        git("add", "dbt")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@invalid", "commit", "-m", message)
        return git("rev-parse", "HEAD").decode()

    original = commit("original source")
    tree = git("rev-parse", original + "^{tree}").decode()
    blob = git("rev-parse", original + ":dbt/A/model.sql").decode()
    (source / "model.sql").write_text("select 999\n")
    replacement = commit("replacement source")
    new_tree = git("rev-parse", replacement + "^{tree}").decode()
    new_blob = git("rev-parse", replacement + ":dbt/A/model.sql").decode()
    git("update-ref", "HEAD", original)
    if replacement_kind == "environment":
        import shutil

        redirected = tmp_path / "redirected"
        shutil.copytree(repo, redirected)
        subprocess.run(("git", "-C", str(redirected), "replace", original, replacement), check=True)
        monkeypatch.setenv("GIT_DIR", str(redirected / ".git"))
        monkeypatch.setenv("GIT_WORK_TREE", str(redirected))
    else:
        old, new = {
            "commit": (original, replacement),
            "tree": (tree, new_tree),
            "blob": (blob, new_blob),
        }[replacement_kind]
        git("replace", old, new)
    assert git("rev-parse", "HEAD").decode() == original
    assert committed_project(repo, plan(code_commit=original))["model.sql"] == b"select 200\n"


@pytest.mark.integration
def test_installed_fifo_refuses_without_waiting_for_writer(tmp_path):
    fifo = tmp_path / "unexpected-fifo"
    os.mkfifo(fifo)
    code = (
        "from pathlib import Path; import sys; "
        "from dango.transformation.executor_records import InstalledFile; "
        "from dango.transformation.artifacts import ArtifactError; "
        "print('AT_OBSERVE',flush=True); "
        'exec("try:\\n InstalledFile.observe(Path(sys.argv[1]))\\n"'
        '+"except ArtifactError as error:\\n print(error.code,flush=True)\\n")'
    )
    child = subprocess.Popen(
        (sys.executable, "-c", code, str(fifo)), stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    try:
        output, error = child.communicate(timeout=2)
        assert child.returncode == 0 and error == b""
        assert output == b"AT_OBSERVE\nartifact_binding_mismatch\n"
    finally:
        if child.poll() is None:
            child.kill()
        child.communicate(timeout=2)
        assert child.returncode is not None


@pytest.mark.integration
@pytest.mark.parametrize("interleaving", ["term_run", "kill_run", "kill_cancel"])
def test_port_reaper_cannot_run_between_identity_and_signal(tmp_path, monkeypatch, interleaving):
    """Observe real owned waits; intercept positive signals, without PID reuse or rogue reapers."""

    port = ProcessPort()
    ready, finish = tmp_path / "ready", tmp_path / "finish"
    reaped, release_run, peer_started = threading.Event(), threading.Event(), threading.Event()
    events, results, errors = [], [], []
    original_waitpid, original_getpgid, original_killpg = os.waitpid, os.getpgid, os.killpg
    original_wait = subprocess.Popen.wait
    hold_run = interleaving == "kill_cancel"
    target = {"pid": None, "primary_checks": 0}

    def waitpid(pid, options):
        if pid == target["pid"] and hold_run and threading.current_thread().name == "port-run":
            if options & os.WNOHANG:
                return 0, 0
            assert release_run.wait(8)
        result = original_waitpid(pid, options)
        if result[0] == target["pid"]:
            events.append(("reaped", threading.current_thread().name))
            reaped.set()
        return result

    def wait(process, *args, **kwargs):
        if hold_run and threading.current_thread().name == "port-run":
            assert release_run.wait(8)
        return original_wait(process, *args, **kwargs)

    def getpgid(pid):
        group = original_getpgid(pid)
        if pid == target["pid"] and threading.current_thread().name == "port-primary":
            target["primary_checks"] += 1
            expected = 1 if interleaving == "term_run" else 2
            if target["primary_checks"] == expected:
                finish.write_text("exit owned child")
                reaped.wait(0.5)
                events.append(("identity_return", reaped.is_set()))
        return group

    def killpg(group, sig):
        if sig == 0:
            return original_killpg(group, sig)
        assert group == target["pid"], "unexpected process group targeted"
        events.append(("signal", sig, reaped.is_set(), threading.current_thread().name))
        if threading.current_thread().name == "port-peer":
            peer_started.set()
        assert not reaped.is_set(), "port reaped its owned leader before signalling"
        return None  # No positive signal reaches the OS in this scheduling probe.

    def run():
        try:
            results.append(
                port.run(
                    (
                        str(Path(sys.executable).resolve()),
                        "-c",
                        "import pathlib,sys,time; pathlib.Path(sys.argv[1]).write_text('ready'); "
                        "exec('while not pathlib.Path(sys.argv[2]).exists(): time.sleep(.01)')",
                        str(ready),
                        str(finish),
                    ),
                    cwd=tmp_path,
                    env=dict(os.environ),
                    timeout_seconds=10,
                    invocation_id="race",
                )
            )
        except BaseException as error:
            errors.append(error)

    def cancel():
        try:
            results.append(port.cancel("race"))
        except BaseException as error:
            errors.append(error)

    monkeypatch.setattr(os, "waitpid", waitpid)
    monkeypatch.setattr(os, "getpgid", getpgid)
    monkeypatch.setattr(os, "killpg", killpg)
    monkeypatch.setattr(subprocess.Popen, "wait", wait)
    runner = threading.Thread(target=run, name="port-run")
    primary = threading.Thread(target=cancel, name="port-primary")
    peer = threading.Thread(target=cancel, name="port-peer")
    threads = [runner, primary]
    try:
        runner.start()
        deadline = time.monotonic() + 5
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists()
        with port._lock:
            target["pid"] = port._children["race"].process.pid
        if hold_run:
            peer.start()
            threads.append(peer)
            assert peer_started.wait(2)
        primary.start()
        primary.join(6)
        assert not primary.is_alive()
        release_run.set()
        for thread in threads:
            thread.join(5)
        assert all(not thread.is_alive() for thread in threads)
        assert not errors, [str(error) for error in errors]
        assert reaped.is_set()
        assert ("identity_return", False) in events
        assert "stopped" in results or "already_finished" in results
    finally:
        finish.write_text("owned cleanup")
        release_run.set()
        for thread in threads:
            if thread.ident is not None:
                thread.join(5)
        assert all(thread.ident is None or not thread.is_alive() for thread in threads)


@pytest.mark.integration
@pytest.mark.parametrize("free,expected", [(1, "REFUSED"), (4 * 1024**3, "ACCEPTED")])
def test_resource_gate_propagates_in_conditional(tmp_path, free, expected):
    import yaml

    document = yaml.safe_load(
        (Path(__file__).parents[2] / ".github/workflows/t06b-native-executor.yml").read_text()
    )
    block = next(
        s["run"] for s in document["jobs"]["installed-discriminator"]["steps"] if "run" in s
    )
    function = block[block.index("outside_gate() {") : block.index("\ninside_gate() {")]
    (tmp_path / "evidence").mkdir()
    script = (
        f"set -euo pipefail\nTASK_ROOT='{tmp_path}'\nDOCKER_ROOT='{tmp_path}'\nSOURCE='{tmp_path}'\n"
        "HEADROOM=2147483648\nMIN_FREE=9223372036854775807\nRESOURCE_FAILURE=0\n"
        f"free_bytes() {{ echo {free}; }}\n"
        + function
        + "\nif outside_gate 285212672; then echo ACCEPTED; else echo REFUSED; fi\n"
    )
    result = subprocess.run(("/bin/bash",), input=script, text=True, capture_output=True)
    assert result.returncode == 0 and result.stdout.strip() == expected


@pytest.mark.integration
def test_component_over_output_is_actively_bounded_and_recorded(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parent))
    from executor_cases import run_command

    root = tmp_path / "evidence"
    root.mkdir()
    record = run_command(
        (str(Path(sys.executable).resolve()), "-c", "import os;os.write(1,b'x'*(17*1024*1024))"),
        root,
        "dbc-install",
        dict(os.environ),
    )
    assert record["overflow"] is True
    assert record["wait"]["known_exit"] and record["wait"]["group_exited"]
    assert not record["wait"]["recovery_required"]
    assert (root / "dbc-install/stdout.log").stat().st_size <= 1048576
    assert json.loads((root / "dbc-install/command.json").read_text()) == record


@pytest.mark.integration
@pytest.mark.parametrize("handle", ["dbc-install", "parse-help"])
def test_component_timeout_zero_exit_is_not_success(tmp_path, monkeypatch, handle):
    monkeypatch.syspath_prepend(str(Path(__file__).parent))
    import executor_cases

    record = {
        "wait": {
            "exit_code": 0,
            "timed_out": True,
            "known_exit": True,
            "group_exited": True,
            "recovery_required": False,
        },
        "overflow": False,
    }
    monkeypatch.setattr(executor_cases, "run_command", lambda *args, **kwargs: record)
    with pytest.raises((AssertionError, RuntimeError)):
        if handle == "parse-help":

            class Runtime:
                profile_id = "synthetic"
                environment = {}
                launcher = type("Launcher", (), {"path": "/synthetic/dbt"})()

                def verify(self):
                    pass

            monkeypatch.setattr("native_executor.git_provenance", lambda *args: {})
            monkeypatch.setattr(executor_cases, "installed_runtime", lambda *args: (Runtime(), {}))

            def fake_run(argv, root, name, env):
                directory = root / name
                directory.mkdir()
                (directory / "stdout.log").write_text(
                    "dbt-oss 2.0.8\n" if name == "version" else "  parse  Prepare manifest\n"
                )
                (directory / "stderr.log").write_text("")
                return (
                    record
                    if name == "parse-help"
                    else {"wait": record["wait"] | {"timed_out": False}, "overflow": False}
                )

            monkeypatch.setattr(executor_cases, "run_command", fake_run)
            executor_cases.inspect_component(tmp_path, tmp_path, "a" * 40)
        else:
            site = tmp_path / "site"
            site.mkdir()
            (site / "bin").mkdir()
            (site / "bin/dbt").write_text(
                f"#!{Path(sys.executable).resolve()}\nfrom foo import cli\ncli()\n"
            )
            (site / "foo.py").write_bytes(b"fixture")
            tools = tmp_path / "tools"
            (tools / "dbc-tool").mkdir(parents=True)
            dbc = tools / "dbc-tool/dbc"
            dbc.write_bytes(b"synthetic, never executed")
            monkeypatch.setattr(
                executor_cases,
                "wheel_members",
                lambda path: {
                    "foo.py": b"fixture",
                    "fixture.dist-info/entry_points.txt": b"[console_scripts]\ndbt=foo:cli\n",
                },
            )
            monkeypatch.setattr(
                executor_cases,
                "frozen_components",
                lambda: {
                    "t44a-dbc-linux-amd64-0.3.1.tar.gz": {
                        "native_hashes": {"dbc": executor_cases.digest(dbc)}
                    },
                },
            )
            original_glob = Path.glob

            def downstream(path, pattern):
                if path == tmp_path / "adbc":
                    raise ValueError("interrupted installer reached downstream metadata")
                return original_glob(path, pattern)

            monkeypatch.setattr(Path, "glob", downstream)
            executor_cases.installed_runtime(site, tools, tmp_path, tmp_path)


@pytest.mark.integration
@pytest.mark.parametrize("mode", ["payload", "timeout"])
def test_bootstrap_payload_and_actual_timeout_are_distinct(tmp_path, monkeypatch, mode):
    monkeypatch.syspath_prepend(str(Path(__file__).parent))
    from executor_cases import require_success, run_command

    code = (
        "from pathlib import Path;Path('payload').write_bytes(b'p'*(18*1024*1024));print('ok')"
        if mode == "payload"
        else "import signal,time,sys;signal.signal(signal.SIGTERM,lambda *args:sys.exit(0));print('ready',flush=True);time.sleep(10)"
    )
    record = run_command(
        (str(Path(sys.executable).resolve()), "-c", code),
        tmp_path,
        "pip-install",
        dict(os.environ),
        timeout_seconds=0.3 if mode == "timeout" else 5,
    )
    assert record["wait"]["known_exit"] and record["wait"]["group_exited"]
    assert record["wait"]["exit_code"] == 0 and not record["overflow"]
    assert record["outputs"]["stdout.log"]["persisted"] < 1048576
    if mode == "payload":
        require_success(record)
        assert (tmp_path / "pip-install/payload").stat().st_size == 18 * 1024**2
    else:
        assert record["wait"]["timed_out"] and record["failure"] == "timeout"
        with pytest.raises(AssertionError):
            require_success(record)
