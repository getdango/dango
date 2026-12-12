"""tests/unit/test_ssh_stream_drain.py

SSHManager.exec_command against a real in-process paramiko server (no network).
"""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock

import paramiko
import pytest

from dango.exceptions import CloudSSHError
from dango.platform.cloud.ssh import SSHManager

# Well above paramiko's default 2 MiB channel window.
LARGE = 3_000_000

Script = Callable[[Any], None]


class _Server(paramiko.ServerInterface):
    def __init__(self, script: Script) -> None:
        self._script = script

    def check_auth_password(self, username: str, password: str) -> int:
        return int(paramiko.AUTH_SUCCESSFUL)

    def check_channel_request(self, kind: str, chanid: int) -> int:
        return int(paramiko.OPEN_SUCCEEDED)

    def check_channel_exec_request(self, channel: Any, command: bytes) -> bool:
        threading.Thread(target=self._run, args=(channel,), daemon=True).start()
        return True

    def _run(self, channel: Any) -> None:
        time.sleep(0.05)  # let the exec reply go out before any data
        try:
            self._script(channel)
        except OSError:
            pass  # the client gave up and the test closed the connection


@contextmanager
def _remote(script: Script) -> Iterator[SSHManager]:
    """Yield a connected SSHManager whose every command runs *script* on the server side."""
    client_sock, server_sock = socket.socketpair()
    server = paramiko.Transport(server_sock)
    server.add_server_key(paramiko.ECDSAKey.generate())
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        server.start_server(event=threading.Event(), server=_Server(script))
        client.connect(
            "stream-test",
            username="u",
            password="p",
            sock=client_sock,
            allow_agent=False,
            look_for_keys=False,
        )
        manager = SSHManager()
        manager._client = client
        yield manager
    finally:
        client.close()
        server.close()
        client_sock.close()
        server_sock.close()


def _finish(channel: Any, code: int = 0) -> None:
    channel.send_exit_status(code)
    channel.close()


def _drain_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "ssh-stderr-drain"]


@pytest.mark.unit
class TestBothStreamsAreRead:
    def test_large_stderr_before_stdout_does_not_stall(self):
        def script(channel: Any) -> None:
            channel.sendall_stderr(b"e" * LARGE)
            channel.sendall(b'{"status": "success"}\n')
            _finish(channel)

        with _remote(script) as ssh:
            result = ssh.exec_command("sync", timeout=5)

        assert result.stdout == '{"status": "success"}\n'
        assert result.stderr == "e" * LARGE
        assert result.exit_code == 0

    def test_both_streams_large_and_interleaved(self):
        def script(channel: Any) -> None:
            for _ in range(60):
                channel.sendall(b"o" * 50_000)
                channel.sendall_stderr(b"e" * 50_000)
            _finish(channel, 3)

        with _remote(script) as ssh:
            result = ssh.exec_command("sync", timeout=5)

        assert result.stdout == "o" * LARGE
        assert result.stderr == "e" * LARGE
        assert result.exit_code == 3

    def test_check_true_reports_large_stderr(self):
        def script(channel: Any) -> None:
            channel.sendall_stderr(b"e" * LARGE + b"the reason\n")
            _finish(channel, 1)

        with _remote(script) as ssh, pytest.raises(CloudSSHError) as caught:
            ssh.exec_command("sync", timeout=5, check=True)

        assert "exit code 1" in str(caught.value)
        assert str(caught.value).endswith("the reason")


@pytest.mark.unit
class TestTimeoutAndDecodingUnchanged:
    def test_stderr_may_be_quiet_longer_than_timeout_while_stdout_is_busy(self):
        timeout = 3.0
        interval = 0.1  # 30x margin: a stall must last 3 s on a loaded runner to trip
        sent: list[int] = []

        def script(channel: Any) -> None:
            channel.sendall_stderr(b"first ")
            quiet_since = time.monotonic()
            # Keep stdout busy until stderr has been quiet for longer than the timeout.
            while time.monotonic() - quiet_since <= timeout * 1.2:
                time.sleep(interval)
                channel.sendall(b".")
                sent.append(1)
            channel.sendall_stderr(b"second")
            _finish(channel)

        with _remote(script) as ssh:
            result = ssh.exec_command("sync", timeout=timeout)

        assert len(sent) >= int(timeout / interval)
        assert result.stdout == "." * len(sent)
        assert result.stderr == "first second"

    @pytest.mark.parametrize("stderr_busy", [False, True])
    def test_quiet_stdout_times_out(self, stderr_busy: bool):
        release = threading.Event()

        def script(channel: Any) -> None:
            while not release.wait(0.1):
                if stderr_busy:
                    channel.sendall_stderr(b"still working\n")

        with _remote(script) as ssh:
            started = time.monotonic()
            try:
                with pytest.raises(CloudSSHError, match="SSH connection failed"):
                    ssh.exec_command("sync", timeout=1)
                assert time.monotonic() - started < 5
            finally:
                release.set()
            # The reader thread ends while the connection is still open.
            for thread in _drain_threads():
                thread.join(5)
            assert _drain_threads() == []

    def test_stderr_that_never_ends_times_out_instead_of_being_cut_short(self):
        from dango.platform.cloud.ssh_streams import read_streams

        def never_ends(size: int) -> bytes:
            time.sleep(0.01)
            raise TimeoutError

        stdout = MagicMock()
        stdout.read.return_value = b"out"
        stderr = MagicMock()
        stderr.read.side_effect = never_ends

        with pytest.raises(TimeoutError):
            read_streams(stdout, stderr, 0.2)

        for thread in _drain_threads():
            thread.join(5)
        assert _drain_threads() == []

    def test_undecodable_and_split_characters(self):
        # The two bytes of the accented letter straddle a 32 KiB boundary.
        payload = b"a" * 32767 + "é".encode() + b"\xff"

        def script(channel: Any) -> None:
            channel.sendall(payload)
            channel.sendall_stderr(payload)
            _finish(channel)

        with _remote(script) as ssh:
            result = ssh.exec_command("sync", timeout=5)

        expected = "a" * 32767 + "é�"
        assert result.stdout == expected
        assert result.stderr == expected

    def test_stderr_read_failure_is_raised(self, monkeypatch: pytest.MonkeyPatch):
        def broken(self: Any, size: int) -> bytes:
            raise OSError("stderr broke")

        monkeypatch.setattr(paramiko.channel.ChannelStderrFile, "_read", broken)

        def script(channel: Any) -> None:
            channel.sendall(b"out")
            _finish(channel)

        with _remote(script) as ssh, pytest.raises(CloudSSHError, match="stderr broke"):
            ssh.exec_command("sync", timeout=5)
