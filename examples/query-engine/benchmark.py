"""Measure a fixed workload. Timing varies with the machine and load."""

import argparse
import json
import subprocess
import sys
from pathlib import Path
from random import Random
from statistics import median
from time import perf_counter_ns

# Keep the timer and expected answers outside the candidate's interpreter.
# Load the workload once, then time one request and response per sample.
DRIVER = """
import json, sys
from runpy import run_path

totals = run_path(sys.argv[1])["totals"]
rows, keys = json.loads(sys.stdin.readline())
rows = list(map(tuple, rows))
print("ready", flush=True)
for _ in sys.stdin:
    print(json.dumps(totals(rows, keys)), flush=True)
"""


def benchmark(engine: Path) -> dict:
    rng = Random(41)
    rows = [(rng.randrange(200), rng.randrange(-9, 100)) for _ in range(4096)]
    keys = [rng.randrange(220) for _ in range(256)]
    expected = [sum(v for k, v in rows if k == x) for x in keys]
    samples = []
    with subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", DRIVER, str(engine)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    ) as child:
        assert child.stdin and child.stdout
        try:
            print(json.dumps([rows, keys]), file=child.stdin, flush=True)
            if child.stdout.readline(128) != "ready\n":
                raise ValueError
            for _ in range(7):
                start = perf_counter_ns()
                print("run", file=child.stdin, flush=True)
                response = child.stdout.readline(65536)
                elapsed = perf_counter_ns() - start
                result = json.loads(response)
                if result != expected or not all(type(value) is int for value in result):
                    raise ValueError
                samples.append(round(len(keys) * 1e9 / elapsed, 2))
        except (BrokenPipeError, ValueError, RecursionError):
            raise SystemExit("Workload returned incorrect results") from None
        finally:
            child.kill()
    return {"queries_per_second": median(samples), "samples": samples, "queries_per_sample": len(keys)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tree", type=Path, nargs="?")
    root = parser.parse_args().tree
    directory = root / "examples/query-engine" if root else Path(__file__).parent
    print(json.dumps(benchmark(directory / "engine.py")))
