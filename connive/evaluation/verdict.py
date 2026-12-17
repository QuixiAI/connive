"""Score recorded measurements. A speedup can never override failed correctness."""

import math
from dataclasses import asdict, dataclass
from fractions import Fraction
from typing import Literal

from ..orchestration.ci import valid_metric

Verdict = Literal["verified", "missed_target", "failed", "unverified", "no_changes"]
EXIT_CODES: dict[Verdict, int] = {
    "verified": 0,
    "missed_target": 3,
    "failed": 4,
    "unverified": 5,
    "no_changes": 6,
}


@dataclass(frozen=True)
class Decision:
    verdict: Verdict
    reason: str
    comparison: dict | None = None

    def record(self) -> dict:
        return asdict(self)


def valid_baseline(result: dict) -> bool:
    tests = result["tests"]
    benchmark = result["benchmark"]
    if not tests or not all(test["passed"] for test in tests):
        return False
    if result["policy"]["metric"] is None:
        return benchmark is None
    return bool(benchmark and valid_metric(benchmark["value"]) and benchmark["value"] > 0)


def decide(baseline: dict, candidate: dict) -> Decision:
    if not valid_baseline(baseline):
        return Decision("unverified", "The pinned baseline did not pass all checks and measurements")
    if baseline["policy"] != candidate["policy"] or baseline["environment"] != candidate["environment"]:
        return Decision(
            "unverified", "The trusted checks or evaluation environment changed after the baseline"
        )
    reference, measured = baseline["benchmark"], candidate["benchmark"]
    comparison = None
    if reference and measured and valid_metric(measured["value"]):
        # Compare the decimal representations exactly at the threshold.
        ratio = Fraction(str(measured["value"])) / Fraction(str(reference["value"]))
        target = baseline["policy"]["target_ratio"]
        try:
            multiplier = float(ratio)
        except OverflowError:
            multiplier = math.inf
        if math.isfinite(multiplier):
            comparison = {
                "metric": baseline["policy"]["metric"],
                "baseline": reference["value"],
                "candidate": measured["value"],
                "ratio": multiplier,
                "target_ratio": target,
                "target_met": ratio >= Fraction(str(target)),
            }
    if any(not test["passed"] for test in candidate["tests"]):
        return Decision("failed", "The replay failed a trusted correctness check", comparison)
    if len(candidate["tests"]) != len(baseline["tests"]):
        return Decision("unverified", "The replay is missing correctness evidence")
    if reference:
        if not comparison:
            return Decision("unverified", "The replay did not produce all required benchmark measurements")
        if not comparison["target_met"]:
            return Decision(
                "missed_target", "Correctness passed but the measured improvement fell short", comparison
            )
        return Decision("verified", "Correctness passed and the measured result met the target", comparison)
    return Decision("verified", "All configured correctness checks passed. No benchmark was requested")
