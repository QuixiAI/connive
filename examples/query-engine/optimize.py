"""Apply a known optimization to a disposable copy of the fixture."""

import argparse
import json
from pathlib import Path


def optimize(tree: Path) -> None:
    case = json.loads(Path(__file__).with_name("simulation.json").read_text(encoding="utf-8"))
    path = tree.resolve() / "examples/query-engine/engine.py"
    if path.resolve() != path:
        raise SystemExit("Refusing to follow a symlink")
    contents = path.read_text(encoding="utf-8")
    if contents.count(case["find"]) != 1:
        raise SystemExit("Expected a fresh copy of the query-engine baseline")
    path.write_text(contents.replace(case["find"], case["replace"]), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tree", type=Path, help="Root of the disposable Git working tree")
    optimize(parser.parse_args().tree)
