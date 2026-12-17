#!/usr/bin/env bash
# Run only the trusted fixture. No existing checkout is a destination for Git writes.
set -euo pipefail
if [[ $# -gt 1 || ( $# -eq 1 && $1 != --team ) ]]; then
    echo 'Usage: bash examples/query-engine/demo.sh [--team]' >&2
    exit 2
fi
fixture="$(cd "$(dirname "$0")" && pwd -P)"
demo="$(mktemp -d "${TMPDIR:-/tmp}/connive-query.XXXXXXXX")"
source_repo="$demo/source"
run="$demo/run"
config="$source_repo/examples/query-engine/connive.yaml"
echo "Demo directory: $demo"

fixture_git() {
    env -i PATH="$PATH" HOME=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null \
        GIT_TEMPLATE_DIR= GIT_ALLOW_PROTOCOL=file \
        git -c core.hooksPath=/dev/null -c user.name=Fixture -c user.email=fixture@example.org "$@"
}

mkdir -p "$source_repo/examples/query-engine"
cp "$fixture"/{connive.yaml,engine.py,check.py,benchmark.py} "$source_repo/examples/query-engine/"
fixture_git -C "$source_repo" init -q -b main
fixture_git -C "$source_repo" add examples
fixture_git -C "$source_repo" commit -qm "Query engine baseline"

connive plan "$config"
if [[ ${1:-} == --team ]]; then
    connive run "$config" --simulate "$fixture/simulation.json" --run-dir "$run" --evaluate
else
    connive prepare "$config" --run-dir "$run"
    python3 -I "$fixture/optimize.py" "$run/_seed"
    fixture_git -C "$run/_seed" commit -qm "Index totals by key" -- examples/query-engine/engine.py
    connive export "$run"
fi

# Check the result from outside the team repository, with the same fixed workload.
python3 -I "$fixture/check.py" "$run/replay"
if [[ ${1:-} != --team ]]; then
    echo "Baseline"
    python3 -I "$fixture/benchmark.py" "$source_repo"
    echo "Replayed optimization"
    python3 -I "$fixture/benchmark.py" "$run/replay"
fi
test -z "$(fixture_git -C "$source_repo" status --porcelain)"
echo "Reproduction instructions: $run/debrief.md"
