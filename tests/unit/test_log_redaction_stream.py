"""tests/unit/test_log_redaction_stream.py

The redacting text stream and log processor: split writes, key blocks, failures, held text.
"""

from __future__ import annotations

import io
from pathlib import Path

import pytest

from dango.utils import log_redaction
from dango.utils.log_redaction import RedactingStream, redaction_processor

CANARY = "canary-stream-77aa11cc33"
KEY_LINES = ["Q0FOQVJZa2V5bGluZW9uZWFhYWFhYWFhYWFh", "Q0FOQVJZa2V5bGluZXR3b2JiYmJiYmJiYmJi"]
BEGIN = "-----BEGIN PRIVATE KEY-----"
END = "-----END PRIVATE KEY-----"


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / ".env").write_text(f"FOO_TOKEN={CANARY}\n", encoding="utf-8")
    return tmp_path


def _stream(root: Path) -> tuple[RedactingStream, io.StringIO]:
    target = io.StringIO()
    return RedactingStream(target, root), target


@pytest.mark.unit
class TestRedactingStream:
    def test_value_split_over_writes_and_a_flush(self, project: Path) -> None:
        stream, target = _stream(project)
        assert stream.write("got " + CANARY[:9]) == 13
        stream.flush()
        assert target.getvalue() == ""
        stream.write(CANARY[9:])
        stream.write("\nnext")
        assert target.getvalue() == "got [REDACTED]\n"
        stream.finish()
        assert target.getvalue() == "got [REDACTED]\nnext"

    def test_carriage_return_ends_a_line(self, project: Path) -> None:
        stream, target = _stream(project)
        stream.write(f"progress {CANARY}\r")
        assert target.getvalue() == "progress [REDACTED]\r"

    def test_after_finish_nothing_is_held_and_text_is_still_masked(self, project: Path) -> None:
        stream, target = _stream(project)
        stream.finish()
        stream.write(f"late {CANARY}")
        assert target.getvalue() == "late [REDACTED]"

    def test_private_key_written_line_by_line(self, project: Path) -> None:
        stream, target = _stream(project)
        stream.writelines(["key follows\n", f"{BEGIN}\n", *[f"{x}\n" for x in KEY_LINES]])
        assert target.getvalue() == "key follows\n"
        stream.write(f"{END}\nafter\n")
        assert target.getvalue() == "key follows\n[REDACTED]\nafter\n"

    def test_a_mention_of_a_key_header_does_not_hold_later_lines(self, project: Path) -> None:
        stream, target = _stream(project)
        stream.write(f"the value must start with {BEGIN}\n")
        stream.write("Error: it did not.\n")
        # released by the next line; the shared key pattern may mask its first word
        assert "it did not." in target.getvalue()

    def test_each_line_of_a_multiline_secret(self, tmp_path: Path) -> None:
        (tmp_path / ".dlt").mkdir()
        (tmp_path / ".dlt" / "secrets.toml").write_text(
            'cert = """first-canary-line-aaaa\nsecond-canary-line-bbbb"""\n', encoding="utf-8"
        )
        stream, target = _stream(tmp_path)
        stream.write("second-canary-line-bbbb\n")
        assert target.getvalue() == "[REDACTED]\n"

    def test_a_line_that_never_ends_is_not_held_for_ever(self, project: Path) -> None:
        stream, target = _stream(project)
        stream.write("x" * (log_redaction._MAX_PENDING + 1))
        assert len(target.getvalue()) == log_redaction._MAX_PENDING + 1

    def test_other_attributes_come_from_the_wrapped_stream(self, project: Path) -> None:
        stream, target = _stream(project)
        assert stream.isatty() is False
        assert stream.encoding == target.encoding
        assert stream.writable()

    def test_nothing_is_written_unmasked_when_redaction_fails(
        self, project: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def broken(text: str, secrets: frozenset[str]) -> str:
            raise ValueError("broken")

        monkeypatch.setattr(log_redaction, "redact_text", broken)
        stream, target = _stream(project)
        stream.write(f"value {CANARY}\n")
        assert CANARY not in target.getvalue()
        assert "withheld" in target.getvalue()


@pytest.mark.unit
class TestRedactionProcessor:
    def test_generated_fields_are_left_alone(self, tmp_path: Path) -> None:
        # a .env value that happens to equal a level or logger name must not change those
        (tmp_path / ".env").write_text("A=warning\nB=dango.web\n", encoding="utf-8")
        event = {"event": "warning", "level": "warning", "logger": "dango.web", "n": None}

        out = redaction_processor(tmp_path)(None, "warning", event)

        assert out == {"event": "[REDACTED]", "level": "warning", "logger": "dango.web", "n": None}

    def test_a_value_that_cannot_be_read_withholds_the_record(self, project: Path) -> None:
        class Broken:
            def __repr__(self) -> str:
                raise RuntimeError(CANARY)

        event = {"event": f"x {CANARY}", "level": "error", "value": Broken()}

        out = redaction_processor(project)(None, "error", event)

        assert out == {"event": "[log text withheld: it could not be redacted]", "level": "error"}
