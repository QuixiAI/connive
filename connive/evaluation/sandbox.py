"""Bridge the pack's evaluate hook to one disposable, offline container per invocation."""

import base64
import hashlib
import json
import select
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from statistics import median

from ..errors import ConniveError
from ..orchestration.checks import archive_objects
from ..orchestration.ci import valid_metric
from ..orchestration.stack import PYTHON, Stack
from ..repository import git, git_environment
from ..runs import write_record
from .suite import REPETITIONS, Suite


def _receive(process: subprocess.Popen[str], stack: Stack) -> dict:
    if not process.stdout or not select.select([process.stdout], [], [], min(15, stack.remaining()))[0]:
        raise ConniveError("pack", "The project evaluation hook did not respond")
    message = json.loads(process.stdout.readline())
    if not isinstance(message, dict):
        raise TypeError
    return message


def _invoke(
    stack: Stack,
    case: bytes,
    metric: str | None,
    objects: dict[str, str],
    archive: bytes,
) -> dict:
    sha = hashlib.sha256(case).hexdigest()
    stack.start("ci")
    started = time.monotonic()
    result = stack.request(
        "ci",
        {"objects": objects, "script": base64.b64encode(case).decode(), "sha256": sha, "metric": metric},
        archive,
        timeout=stack.remaining(),
    )
    elapsed = time.monotonic() - started
    if result.get("tree_verified") is False:
        raise ConniveError("ci", "Cannot verify the Git archive. Check .gitattributes and symlinks")
    code, value = result.get("exit_code"), result.get("value")
    if type(code) is not int or not 0 <= code <= 255 or (value is not None and not valid_metric(value)):
        raise ConniveError("ci", "The isolated check ended without a valid result")
    return {
        "script_sha256": sha,
        "exit_code": code,
        "seconds": round(elapsed, 4),
        "passed": code == 0 and (metric is None or value is not None),
        **({"value": value} if metric else {}),
    }


def _lifecycle(stack: Stack, suite: Suite, head: str, objects: dict[str, str], archive: bytes) -> list[dict]:
    """Exchange only script identifiers and exit codes with the isolated pack process."""
    cases: list[tuple[bytes, str | None]] = [(script, None) for script in suite.tests]
    if suite.benchmark:
        cases.extend([(suite.benchmark, suite.metric)] * REPETITIONS)
    commands = [f"python3 -I - /tmp/checkout # {hashlib.sha256(case).hexdigest()}" for case, _ in cases]
    request = {
        "operation": "evaluate",
        "commands": commands,
        "timeout": suite.options.timeout_seconds,
        "image": PYTHON,
    }
    pack = Path(__file__).resolve().parents[1] / "_pack.py"
    results = []
    with subprocess.Popen(
        [sys.executable, "-I", "-B", str(pack)],
        cwd=stack.directory,
        env=git_environment(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    ) as process:
        try:
            if not process.stdin:
                raise ValueError
            print(json.dumps(request), file=process.stdin, flush=True)
            for expected, (script, metric) in zip(commands, cases, strict=True):
                if _receive(process, stack) != {"check": expected}:
                    raise ValueError
                observation = _invoke(stack, script, metric, objects, archive)
                results.append(observation)
                print(json.dumps({"exit_code": observation["exit_code"]}), file=process.stdin, flush=True)
            report = _receive(process, stack)
            process.wait(timeout=min(stack.remaining(), 10))
            if (
                process.returncode
                or report["head"] != head
                or report["network"] != "none"
                or report["image"] != PYTHON
                or report["final_route_open"]
                or [record["command"] for record in report["results"]] != commands
                or [record["exit_status"] for record in report["results"]]
                != [r["exit_code"] for r in results]
                or report["all_passed"] != all(r["exit_code"] == 0 for r in results)
            ):
                raise ValueError
        except (OSError, KeyError, ValueError, TypeError, subprocess.SubprocessError):
            raise ConniveError("pack", "The project evaluation hook could not confirm every check") from None
        finally:
            if process.poll() is None:
                process.kill()
    return results


def measure(
    work: Path,
    suite: Suite,
    head: str,
    tree: str,
    run_id: str,
    *,
    guard: Callable[[], float] | None = None,
    engine: str | None = None,
    bind_engine: Callable[[str], None] | None = None,
) -> dict:
    """Measure a checkout whose commit and tree have already been verified."""
    checkout = work / "_deliver"
    write_record(work / "prepare.json", {"network": "offline"})
    write_record(work / "delivery.json", {"head": head})
    stack = Stack(run_id + "-evaluation", work, ci_only=True, owner_root=work.parent)
    if not engine and bind_engine:
        # Make standalone assessments recoverable before the first Compose mutation.
        bind_engine(stack.engine())
    if engine:
        # SIGKILL can leave the previous assessment's CI running after delivery.
        # Reap only the supervised run on its recorded local engine.
        stack.reclaim(engine)
        stack.cleanup()
    stack.guard = guard
    started_at = datetime.now(UTC).isoformat()
    started = time.monotonic()
    stack.deadline = started + suite.options.timeout_seconds
    objects = archive_objects(git(checkout, "ls-tree", "-rlz", tree))
    archive = git(checkout, "archive", "--format=tar", tree)
    stack.preflight()
    try:
        results = _lifecycle(stack, suite, head, objects, archive)
        stack.remaining()
    finally:
        try:
            stack.cleanup()
        except KeyboardInterrupt:
            stack.cleanup()
            raise
    benchmark = None
    if suite.benchmark:
        samples = results[len(suite.tests) :]
        benchmark = {
            "samples": samples,
            "value": median(row["value"] for row in samples)
            if all(row["passed"] for row in samples)
            else None,
        }
    return {
        "commit": head,
        "tree": tree,
        "started_at": started_at,
        "project": stack.name,
        "environment": {
            "image_id": stack.image_ids["ci"],
            "profile_sha256": stack.profile_sha256,
        },
        "policy": suite.policy(),
        "tests": results[: len(suite.tests)],
        "benchmark": benchmark,
        "elapsed_seconds": round(time.monotonic() - started, 4),
        "cleanup": "verified",
    }
