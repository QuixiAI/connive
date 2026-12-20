"""Coordinate independent baseline and candidate measurements under the run lock."""

import os
import tempfile
from collections.abc import Callable
from pathlib import Path

from ..errors import ConniveError
from ..orchestration.stack import Stack
from ..runs import Run, digest, locked, read_record, valid_hex, write_record
from ..supervision import Controls
from .evidence import baseline_checkout, check_delivery, completed, manifest_for, replay_checkout
from .report import check_destination, publish, recover_publication
from .sandbox import measure
from .suite import Options, Suite
from .verdict import Decision, decide, valid_baseline

Progress = Callable[[str], None]


def _baseline(
    run: Run,
    manifest: dict,
    suite: Suite,
    *,
    before_team: bool,
    bind_engine: Callable[[str], None] | None = None,
) -> dict:
    path = run.path / "baseline.json"
    pending = run.path / ".baseline.pending.json"
    checksum = run.baseline_sha256
    if not checksum and os.path.lexists(path) and os.path.lexists(pending):
        receipt = read_record(pending)
        if receipt.get("run_id") == run.run_id and valid_hex(receipt.get("sha256"), 64):
            checksum = receipt["sha256"]
    if checksum:
        data = read_record(path, checksum)
        environment = data.get("environment")
        if (
            data.get("schema_version") != 1
            or data.get("run_id") != run.run_id
            or data.get("manifest_sha256") != run.manifest_sha256
            or data.get("commit") != manifest["base_sha"]
            or data.get("tree") != manifest["base_tree"]
            or data.get("policy") != suite.policy()
            or data.get("cleanup") != "verified"
            or not isinstance(environment, dict)
            or not valid_hex(environment.get("profile_sha256"), 64)
            or not environment.get("image_id")
            or not isinstance(data.get("tests"), list)
            or len(data["tests"]) != len(suite.tests)
            or "benchmark" not in data
        ):
            raise ConniveError("baseline", "Use the original trusted scripts and evaluation settings")
        run.baseline_sha256 = checksum
        return data
    if os.path.lexists(path):
        raise ConniveError("baseline", "Refusing to replace an unrecognized baseline.json")
    with tempfile.TemporaryDirectory(prefix=".baseline-", dir=run.path) as tmp:
        work = Path(tmp)
        baseline_checkout(run.path, manifest, work)

        def guard() -> float:
            Controls(run).check()
            return suite.options.timeout_seconds

        data = {
            "schema_version": 1,
            "run_id": run.run_id,
            "manifest_sha256": run.manifest_sha256,
            "before_team": before_team,
            **measure(
                work,
                suite,
                manifest["base_sha"],
                manifest["base_tree"],
                run.run_id,
                guard=guard if before_team else None,
                bind_engine=bind_engine,
                engine=run.supervision.get("engine_sha256"),
            ),
        }
        staged = work / "baseline.json"
        write_record(staged, data)
        checksum = digest(staged)
        write_record(pending, {"run_id": run.run_id, "sha256": checksum})
        staged.replace(path)
        run.baseline_sha256 = checksum
    return data


def before_team(run: Run, options: Options, progress: Progress | None) -> dict | None:
    """An invalid baseline stops the simulation before any team services start."""
    state = {"stage": "running", "status": "failed"}
    reuse = bool(run.baseline_sha256)
    if progress:
        progress("baseline_reused" if reuse else "baseline")
    try:
        manifest = manifest_for(run)
        suite = Suite.resolve(run.path, manifest, options)
        if not reuse:
            # Pin even a partially measured suite. A restart cannot replace the
            # external tests just because no baseline result was published.
            policy = suite.policy_sha256()
            if run.supervision.setdefault("suite_sha256", policy) != policy:
                raise ConniveError("baseline", "Use the original trusted checks")
            if not run.supervision.get("engine_sha256"):
                run.supervision["engine_sha256"] = Stack(run.run_id, run.path).engine()
            run.record("running", phase="baseline_starting")
        baseline = _baseline(run, manifest, suite, before_team=True)
    except ConniveError as error:
        return publish(run, state, Decision("unverified", str(error)), error=error.check)
    passed = valid_baseline(baseline)
    run.record("running", phase="baseline_reused" if reuse else "baseline_measured", passed=passed)
    (run.path / ".baseline.pending.json").unlink(missing_ok=True)
    if passed:
        return None
    return publish(
        run,
        state,
        Decision("unverified", "The pinned baseline failed. No workers started"),
        baseline=baseline,
        error="baseline",
    )


def evaluate_run(directory: Path, options: Options, progress: Progress | None = None) -> dict:
    root = directory.resolve()
    with locked(directory), tempfile.TemporaryDirectory(prefix=".evaluation-", dir=root) as tmp:
        recover_publication(root)
        run, state = completed(root)
        check_destination(root, state)
        work = Path(tmp)
        delivery = baseline = candidate = None
        replayed = False
        error = None

        def phase(name: str) -> None:
            run.record(
                state["status"],
                phase=name,
                **{
                    key: state[key]
                    for key in ("delivered_head", "delivery_sha256", "evaluation_sha256")
                    if key in state
                },
            )
            if progress:
                progress(name)

        def bind_engine(engine: str) -> None:
            run.supervision["engine_sha256"] = engine
            phase("candidate" if run.baseline_sha256 else "baseline")

        try:
            phase("evaluating")
            manifest = manifest_for(run)
            delivery = check_delivery(run, state)
            replay_checkout(run, delivery, work)
            replayed = True
            if delivery["status"] == "no_changes":
                verdict = Decision("no_changes", "The independently replayed tree is identical to the base")
            else:
                suite = Suite.resolve(root, manifest, options)
                if not run.baseline_sha256:
                    phase("baseline")
                baseline = _baseline(run, manifest, suite, before_team=False, bind_engine=bind_engine)
                phase("baseline_confirmed")
                (root / ".baseline.pending.json").unlink(missing_ok=True)
                if valid_baseline(baseline):
                    phase("candidate")
                    candidate = measure(
                        work,
                        suite,
                        delivery["delivered_head"],
                        delivery["delivered_tree"],
                        run.run_id,
                        engine=run.supervision.get("engine_sha256"),
                        bind_engine=bind_engine,
                    )
                    # The lock keeps out other CLI writers. Detect manual changes during measurement too.
                    check_delivery(run, state)
                    read_record(root / "baseline.json", run.baseline_sha256)
                    verdict = decide(baseline, candidate)
                else:
                    verdict = Decision("unverified", "The pinned baseline failed a check or measurement")
        except ConniveError as exc:
            error = exc.check
            verdict = Decision("unverified", str(exc))
        except KeyboardInterrupt:
            phase("evaluation_interrupted")
            raise
        return publish(
            run,
            state,
            verdict,
            delivery=delivery,
            baseline=baseline,
            candidate=candidate,
            replayed=replayed,
            error=error,
        )
