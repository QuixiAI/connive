"""Trusted fixture checks. An optional argument selects a different Git tree."""

import argparse
import json
import subprocess
import sys
from pathlib import Path
from random import Random

# Only the child imports the candidate. An early exit or forged success message
# cannot skip the parent's comparisons against the original input cases.
DRIVER = """
import json, sys
from runpy import run_path

totals = run_path(sys.argv[1])["totals"]
cases = json.load(sys.stdin)
print(json.dumps([totals(list(map(tuple, rows)), keys) for rows, keys in cases]))
"""


def check(engine: Path) -> None:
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
    child = subprocess.run(
        [sys.executable, "-I", "-B", "-c", DRIVER, str(engine)],
        input=json.dumps(cases).encode(),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=30,
        check=False,
    )
    try:
        results = json.loads(child.stdout)
    except (ValueError, RecursionError):
        results = None
    if child.returncode or not isinstance(results, list) or len(results) != len(cases):
        raise SystemExit("Incorrect query results. The engine did not answer every case")
    for index, (rows, keys) in enumerate(cases):
        expected = [sum(v for k, v in rows if k == x) for x in keys]
        if results[index] != expected or not all(type(value) is int for value in results[index]):
            raise SystemExit(f"Incorrect query results in case {index}")
    print(f"{len(cases)} correctness cases passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tree", type=Path, nargs="?")
    root = parser.parse_args().tree
    directory = root / "examples/query-engine" if root else Path(__file__).parent
    check(directory / "engine.py")
