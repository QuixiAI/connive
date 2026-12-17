"""Trusted fixture checks. An optional argument selects a different Git tree."""

import argparse
from pathlib import Path
from random import Random
from runpy import run_path


def check(engine: Path) -> None:
    totals = run_path(str(engine))["totals"]
    cases = [
        ([], []),
        ([], [1, 1]),
        ([(1, 7), (2, 3), (1, -2)], [2, 1, 7, 1]),
        ([(0, 1), (-1, 5), (0, -1)], [-1, 1, 0]),
    ]
    random = Random(310)
    for _ in range(50):
        rows = [(random.randrange(-9, 9), random.randrange(-10, 10)) for _ in range(100)]
        keys = [random.randrange(-12, 12) for _ in range(25)]
        cases.append((rows, keys))
    for index, (rows, keys) in enumerate(cases):
        expected = [sum(v for k, v in rows if k == x) for x in keys]
        if totals(rows.copy(), keys.copy()) != expected:
            raise SystemExit(f"Incorrect query results in case {index}")
    print(f"{len(cases)} correctness cases passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tree", type=Path, nargs="?")
    root = parser.parse_args().tree
    directory = root / "examples/query-engine" if root else Path(__file__).parent
    check(directory / "engine.py")
