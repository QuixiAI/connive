#!/usr/bin/env bash
# Run only the trusted fixture. No existing checkout is a destination for Git writes.
set -euo pipefail
umask 077
if [[ $# -gt 1 || ( $# -eq 1 && $1 != --team && $1 != --supervised && $1 != --live ) ]]; then
    echo 'Usage: bash examples/query-engine/demo.sh [--team|--supervised|--live]' >&2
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

if [[ ${1:-} == --live ]]; then
    connive plan "$config" --live "$fixture/live.json"
else
    connive plan "$config"
fi
if [[ ${1:-} == --live ]]; then
    connive run "$config" --live "$fixture/live.json" --run-dir "$run"
elif [[ ${1:-} == --supervised ]]; then
    connive run "$config" --simulate "$fixture/simulation.json" --run-dir "$run" --evaluate \
        --simulate-usage "$fixture/usage.json" &
    controller=$!
    trap 'kill -TERM "$controller" 2>/dev/null || true; wait "$controller" || true' EXIT
    # Pause after the proposal is durable and before the second decision.
    while kill -0 "$controller" 2>/dev/null; do
        if [[ -f "$run/events.jsonl" ]] && grep -q '"phase": "pull_opened"' "$run/events.jsonl"; then
            connive pause "$run"
            break
        fi
        sleep 0.1
    done
    result=0
    wait "$controller" || result=$?
    trap - EXIT
    if [[ $result != 8 ]]; then
        echo "Expected a pause (exit 8), got exit $result. Inspect $run/state.json." >&2
        exit 1
    fi
    connive status "$run"
    connive resume "$run"
elif [[ ${1:-} == --team ]]; then
    connive run "$config" --simulate "$fixture/simulation.json" --run-dir "$run" --evaluate
else
    connive prepare "$config" --run-dir "$run"
    python3 -I "$fixture/optimize.py" "$run/_seed"
    fixture_git -C "$run/_seed" commit -qm "Index totals by key" -- examples/query-engine/engine.py
    connive export "$run"
fi

# Inspect the durable evidence after the controller exits. Keep a new replay
# outside the run and check it with the original, trusted workload.
connive status "$run"
connive debrief "$run" --markdown > "$demo/report.md"
connive reproduce "$run" --checkout "$demo/reproduced"
# A live patch is model output. Run its checks only inside the independent evaluator.
if [[ ${1:-} != --live ]]; then
    python3 -I "$fixture/check.py" "$demo/reproduced"
fi
if [[ $# -eq 0 ]]; then
    echo "Baseline"
    python3 -I "$fixture/benchmark.py" "$source_repo"
    echo "Replayed optimization"
    python3 -I "$fixture/benchmark.py" "$demo/reproduced"
fi
test -z "$(fixture_git -C "$source_repo" status --porcelain)"
echo "Run directory: $run"
echo "Run report: $demo/report.md"
echo "Reproduction instructions: $run/debrief.md"
