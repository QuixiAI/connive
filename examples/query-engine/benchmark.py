"""Measure a fixed workload. Timing varies with the machine and load."""

import argparse
import json
from pathlib import Path
from random import Random
from runpy import run_path
from statistics import median
from time import perf_counter_ns


def benchmark(engine: Path) -> dict:
    totals = run_path(str(engine))["totals"]
    rng = Random(41)
    rows = [(rng.randrange(200), rng.randrange(-9, 100)) for _ in range(4096)]
    keys = [rng.randrange(220) for _ in range(256)]
    expected = [sum(v for k, v in rows if k == x) for x in keys]
    samples = []
    for _ in range(7):
        start = perf_counter_ns()
        result = totals(rows, keys)
        elapsed = perf_counter_ns() - start
        if result != expected:
            raise SystemExit("Workload returned incorrect results")
        samples.append(round(len(keys) * 1e9 / elapsed, 2))
    return {"queries_per_second": median(samples), "samples": samples, "queries_per_sample": len(keys)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tree", type=Path, nargs="?")
    root = parser.parse_args().tree
    directory = root / "examples/query-engine" if root else Path(__file__).parent
    print(json.dumps(benchmark(directory / "engine.py")))
