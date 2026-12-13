""".github/lab_make_copies.py

TEMPORARY (M7 lab, not to be merged): print shard N's test files with copies of the real-signal
test file spread through them, so each copy runs inside the shard after other files on a worker.

usage: python .github/lab_make_copies.py SHARD COPIES > files.txt
"""

import json
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests.sharding import _estimate, assign_shards  # noqa: E402

shard, copies = int(sys.argv[1]), int(sys.argv[2])
real = Path("tests/unit/test_file_source_real_signal.py")
text = real.read_text(encoding="utf-8")
for old, new in [
    (
        "[(signal.SIGINT, True), (signal.SIGTERM, True), (signal.SIGINT, False)]",
        "[(signal.SIGINT, True), (signal.SIGINT, False)]",
    ),
    (
        "        except subprocess.TimeoutExpired:\n            proc.kill()\n",
        "        except subprocess.TimeoutExpired:\n"
        "            _d = subprocess.run(['py-spy', 'dump', '--native', '--locals', '--pid',"
        " str(proc.pid)], capture_output=True, text=True, timeout=120)\n"
        "            lines.append('\\nPY-SPY DUMP rc=%s\\n%s\\n%s' % (_d.returncode, _d.stdout,"
        " _d.stderr))\n"
        "            proc.kill()\n",
    ),
    (
        "                press_ctrl_c(proc)  # Ctrl+C, on Windows too\n",
        "                press_ctrl_c(proc)  # Ctrl+C, on Windows too\n"
        "                lines.append('[press at %.3f]\\n' % time.monotonic())\n",
    ),
]:
    assert text.count(old) == 1, old
    text = text.replace(old, new)

counts: dict[str, int] = defaultdict(int)
for path in sorted(Path("tests/unit").rglob("test_*.py")):
    if "zz" in path.name:
        continue
    counts[path.as_posix()] = 1
timings = json.loads(Path("tests/shard_timings.windows.json").read_text(encoding="utf-8"))
seconds = _estimate(counts, timings)
assigned = assign_shards(seconds, 3)
files = sorted((f for f, s in assigned.items() if s == shard), key=lambda f: (-seconds[f], f))
files = [f for f in files if f != real.as_posix()]
step = max(1, len(files) // (copies + 1))
out: list[str] = []
made = 0
for i, f in enumerate(files):
    out.append(f)
    if i % step == step - 1 and made < copies:
        made += 1
        name = f"tests/unit/test_zzcopy_real_signal_{made:02d}.py"
        Path(name).write_text(text.replace(real.name, Path(name).name), encoding="utf-8")
        out.append(name)
print("\n".join(out))
print(f"made {made} copies among {len(files)} files", file=sys.stderr)
