"""tests/factories/failure_kill_points.py

Which recorded points a hard-kill case is run at (``failure_injection.Point``). A kill throws away what
is not committed, so most points that repeat give the same disk and warehouse state; these choose the
ones that do not.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tests.factories.failure_injection import Point


def kill_points(points: list[Point]) -> list[Point]:
    """The points where a hard kill can leave a different warehouse or disk state.

    A kill throws away what is not committed, so a kill inside an explicit transaction (its COMMIT
    included) leaves the same as a kill just before its BEGIN. A later occurrence of a key is left
    out only while no transaction has committed (on any connection) since the last one chosen: the
    same code with the same committed state around it. Once one has, the warehouse differs, and the
    later occurrence is a point of its own (V4-5: "the same state around them" was assumed for every
    later occurrence, which a COMMIT in between makes untrue).
    """
    chosen_at: dict[str, int] = {}  # key -> commits seen when its last occurrence was chosen
    commits = 0
    chosen = []
    for point in points:
        is_commit = point.kind == "sql" and point.key.split("sql:", 1)[1].startswith("COMMIT")
        if is_commit:
            commits += 1
        if point.in_transaction or is_commit or chosen_at.get(point.key) == commits:
            continue
        chosen_at[point.key] = commits
        chosen.append(point)
    return chosen


def kill_points_first_and_last(points: list[Point]) -> list[Point]:
    """`kill_points()`, keeping of each key only its first and its last occurrence.

    For the file scenarios, whose loader repeats the same writes once per file, each file in a
    transaction of its own: every repetition is a point of `kill_points()` (30 to 50 cases more per
    scenario). The first is the state before that code ran at all, the last the state with all but
    one file done; the ones between differ from these only in how many files are done. Every one of
    them was run once with a kill (V4 audit, `csv-full-refresh` and `csv-plain-sync`: 106 cases, none
    failed); the cases kept here are the edges of each loop.
    """
    chosen = kill_points(points)
    first: dict[str, Point] = {}
    last: dict[str, Point] = {}
    for point in chosen:
        first.setdefault(point.key, point)
        last[point.key] = point
    return [p for p in chosen if first[p.key] is p or last[p.key] is p]
