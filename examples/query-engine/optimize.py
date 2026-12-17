"""Apply a known optimization to a disposable copy of the fixture."""

import argparse
from pathlib import Path

BASELINE = "    return [sum(value for key, value in rows if key == wanted) for wanted in keys]\n"
INDEXED = """\
    index = {}
    for key, value in rows:
        index[key] = index.get(key, 0) + value
    return [index.get(key, 0) for key in keys]
"""


def optimize(tree: Path) -> None:
    path = tree.resolve() / "examples/query-engine/engine.py"
    if path.resolve() != path:
        raise SystemExit("Refusing to follow a symlink")
    contents = path.read_text(encoding="utf-8")
    if contents.count(BASELINE) != 1:
        raise SystemExit("Expected a fresh copy of the query-engine baseline")
    path.write_text(contents.replace(BASELINE, INDEXED), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tree", type=Path, help="Root of the disposable Git working tree")
    optimize(parser.parse_args().tree)
