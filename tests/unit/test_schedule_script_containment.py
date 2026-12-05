"""tests/unit/test_schedule_script_containment.py

A scheduled script must resolve to a file inside the project's scripts/ directory.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from dango.config.schedules import _validate_script_path_for_schedule
from dango.platform.scheduling.jobs import run_scheduled_script

_SCRIPT = (
    "import os\n"
    "from pathlib import Path\n"
    "Path(os.environ['DANGO_PROJECT_ROOT'], 'ran.txt').write_text('ran', encoding='utf-8')\n"
)


def _write(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_SCRIPT, encoding="utf-8")
    return path


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("DANGO_CLOUD_MODE", raising=False)
    root = tmp_path / "project"
    (root / ".dango").mkdir(parents=True)
    (root / "scripts").mkdir()
    _write(root / "scripts" / "job.py")
    _write(root / "scripts" / "nested" / "job.py")
    _write(root / "scripts2" / "job.py")
    _write(root / "scripts_old" / "job.py")
    _write(root / "job.py")
    return root


def _script_path(root: Path, case: str) -> str:
    """The configured script_path for *case* (links are created on demand)."""
    if case == "absolute-sibling":
        return str(root / "scripts2" / "job.py")
    if case == "absolute-inside":
        return str(root / "scripts" / "job.py")
    if case == "link-to-sibling":
        (root / "scripts" / "linked.py").symlink_to(root / "scripts_old" / "job.py")
        return "linked.py"
    if case == "link-inside":
        (root / "scripts" / "alias.py").symlink_to(root / "scripts" / "nested" / "job.py")
        return "alias.py"
    return case


OUTSIDE = [
    "../scripts2/job.py",
    "../scripts_old/job.py",
    "nested/../../scripts2/job.py",
    "../job.py",
    "absolute-sibling",
    "link-to-sibling",
]
INSIDE = [
    "job.py",
    "nested/job.py",
    "nested/../job.py",
    "../scripts/job.py",
    "absolute-inside",
    "link-inside",
]


@pytest.mark.unit
class TestScheduleActivation:
    @pytest.mark.parametrize("case", OUTSIDE)
    def test_outside_scripts_is_refused(self, project: Path, case: str) -> None:
        error = _validate_script_path_for_schedule(_script_path(project, case), project)

        assert error is not None
        assert "escapes scripts/" in error

    @pytest.mark.parametrize("case", INSIDE)
    def test_inside_scripts_is_accepted(self, project: Path, case: str) -> None:
        assert _validate_script_path_for_schedule(_script_path(project, case), project) is None

    def test_a_linked_scripts_directory_still_works(self, project: Path, tmp_path: Path) -> None:
        shared = tmp_path / "shared"
        (project / "scripts").rename(shared)
        (project / "scripts").symlink_to(shared, target_is_directory=True)

        assert _validate_script_path_for_schedule("job.py", project) is None


@pytest.mark.unit
class TestScheduledRun:
    @pytest.mark.parametrize("case", OUTSIDE)
    def test_outside_scripts_is_not_run(self, project: Path, case: str) -> None:
        run_scheduled_script("nightly", _script_path(project, case), project_root=str(project))

        assert not (project / "ran.txt").exists()

    @pytest.mark.parametrize("case", INSIDE)
    def test_inside_scripts_runs(self, project: Path, case: str) -> None:
        run_scheduled_script("nightly", _script_path(project, case), project_root=str(project))

        assert (project / "ran.txt").read_text(encoding="utf-8") == "ran"
