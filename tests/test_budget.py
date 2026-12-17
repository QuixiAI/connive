"""Exercise actual interprocess locks, journal replay and exact arithmetic."""

import json
import os
import tempfile
import time
import unittest
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from multiprocessing import get_context
from pathlib import Path

from connive.budget import FINAL, BudgetHalt, Ledger
from connive.errors import ConniveError
from connive.meter import Bounds, Meter, Prices, Usage, units, usd
from tests.support import EXAMPLE

CENT = Prices(*([units("0.01")] * 4))


def ledger(root, *, tokens=100, dollars=1, prices=CENT):
    return Ledger(
        root,
        {"limits": {"max_model_tokens": tokens, "budget_usd": dollars}, "run_id": "a" * 32},
        "f" * 64,
        prices,
    )


def race(directory, number):
    root = Path(directory)
    book = ledger(root, tokens=1000, dollars="0.30")
    (root / f"ready-{number}").touch()
    deadline = time.monotonic() + 15
    while not (root / "go").exists():
        if time.monotonic() > deadline:
            raise TimeoutError
        time.sleep(0.01)
    try:
        return book.reserve(f"worker{number}", Bounds(6, 4))
    except BudgetHalt as exc:
        return exc.check


def drop_request(directory):
    book = ledger(Path(directory))
    key = book.reserve("worker1", Bounds(80, 20))
    book.dispatch(key)
    os._exit(17)


class LedgerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.book = ledger(self.root)

    def test_processes_cannot_race_past_the_dollar_cap(self):
        book = ledger(self.root, tokens=1000, dollars="0.30")
        book.create()
        with ProcessPoolExecutor(8, mp_context=get_context("spawn")) as pool:
            results = [pool.submit(race, self.root, i) for i in range(1, 9)]
            deadline = time.monotonic() + 20
            while len(list(self.root.glob("ready-*"))) < 8 and time.monotonic() < deadline:
                time.sleep(0.01)
            (self.root / "go").touch()
            self.assertEqual(len(list(self.root.glob("ready-*"))), 8)
            self.assertEqual(sum(task.result() == "dollars" for task in results), 5)
        result = book.snapshot().summary()
        self.assertEqual(result["reserved_usd"], "0.3")
        self.assertEqual(result["reserved_tokens"], 30)

    def test_threads_share_one_token_limit_and_release_unused_allowance(self):
        book = ledger(self.root, tokens=100, dollars=100)
        book.create()

        def attempt(i):
            try:
                return book.reserve(f"worker{i}", Bounds(7, 3))
            except BudgetHalt as exc:
                self.assertEqual(exc.check, "tokens")
                return None

        with ThreadPoolExecutor(max_workers=16) as pool:
            keys = [key for key in pool.map(attempt, range(1, 33)) if key]
        self.assertEqual(len(keys), 10)
        for key in keys:
            book.dispatch(key)
            book.measure(key, Usage(4, 1, 1, 1))
        key = book.reserve(FINAL, Bounds(20, 30))
        with self.assertRaisesRegex(BudgetHalt, "token limit"):
            book.reserve("worker2", Bounds(1, 0))
        book.dispatch(key)
        book.measure(key, Usage(19, 30))
        totals = book.snapshot().summary()
        self.assertEqual(totals["used_tokens"], 99)
        self.assertEqual(totals["team"]["used_tokens"], 50)
        self.assertEqual(totals[FINAL]["used_tokens"], 49)
        self.assertEqual(totals["reserved_tokens"], 0)
        self.assertEqual(totals["accounted_usd"], "0.99")

    def test_crash_retains_holds_and_unreported_usage_blocks_dispatch(self):
        header = self.book.create()
        proc = get_context("spawn").Process(target=drop_request, args=(self.root,))
        proc.start()
        proc.join(15)
        self.assertEqual(proc.exitcode, 17)
        state = self.book.snapshot(header)
        self.assertEqual(state.summary()["reserved_usd"], "1")
        (key,) = state.requests
        with self.assertRaises(ConniveError):
            self.book.release(key)
        with self.assertRaises(BudgetHalt):
            self.book.reserve("worker2", Bounds(1, 0))
        with self.assertRaisesRegex(BudgetHalt, "Missing usage"):
            self.book.measure(key, None)
        self.assertEqual(ledger(self.root).snapshot().summary()["reserved_tokens"], 100)
        with self.assertRaisesRegex(BudgetHalt, "Missing usage"):
            ledger(self.root).reserve("worker2", Bounds(0, 0))
        self.book.measure(key, Usage(20, 10))
        self.assertEqual(self.book.snapshot().summary()["accounted_usd"], "0.3")
        next_key = self.book.reserve("worker2", Bounds(70, 0))
        self.book.release(next_key)
        self.assertEqual(self.book.snapshot().summary()["reserved_tokens"], 0)

    def test_billing_replaces_estimate_and_is_idempotent(self):
        self.book.create()
        key = self.book.reserve("worker1", Bounds(90, 10), expect_bill=True)
        self.book.dispatch(key)
        self.book.measure(key, Usage(10, 10))
        self.assertEqual(self.book.snapshot().summary()["reserved_usd"], "0.8")
        with self.assertRaisesRegex(BudgetHalt, "dollar limit"):
            self.book.reserve(FINAL, Bounds(1, 1))
        self.book.reconcile(key, units("0.21"))
        tip = self.book.snapshot().sha256
        self.book.measure(key, Usage(10, 10))
        self.book.reconcile(key, units("0.21"))
        self.assertEqual(self.book.snapshot().sha256, tip)
        for action in (
            lambda: self.book.dispatch(key),
            lambda: self.book.measure(key, Usage(0, 0)),
            lambda: self.book.reconcile(key, 0),
            lambda: self.book.release(key, confirmed_unused=True),
        ):
            with self.assertRaises(ConniveError):
                action()
        summary = self.book.snapshot().summary()
        self.assertEqual(summary["billed_usd"], "0.21")
        self.assertEqual(summary["estimated_usd"], "0")
        self.assertEqual(summary["reserved_usd"], "0")
        self.book.reserve(FINAL, Bounds(70, 9))

    def test_unknown_price_denies_before_any_dispatch(self):
        book = ledger(self.root, prices=None)
        book.create()
        with self.assertRaisesRegex(BudgetHalt, "Missing prices"):
            book.reserve("worker1", Bounds(1, 1))
        self.assertFalse(book.snapshot().requests)

    def test_overrun_is_recorded_in_full_and_stops_future_dispatch(self):
        self.book.create()
        key = self.book.reserve("worker1", Bounds(10, 1))
        self.book.dispatch(key)
        with self.assertRaisesRegex(BudgetHalt, "exceeded"):
            self.book.measure(key, Usage(15, 1))
        self.assertEqual(self.book.snapshot().summary()["used_tokens"], 16)
        with self.assertRaises(BudgetHalt):
            self.book.reserve("worker2", Bounds(1, 1))

    def test_corrupt_or_rolled_back_ledger_cannot_reopen_capacity(self):
        header = self.book.create()
        key = self.book.reserve("worker1", Bounds(50, 5))
        first = self.book.path.read_bytes()
        self.book.dispatch(key)
        end = self.book.snapshot(header).sha256
        raw = self.book.path.read_bytes()
        self.book.path.write_bytes(first)
        with self.assertRaises(ConniveError):
            self.book.snapshot(end)
        for data in (
            raw[:-1],
            raw.replace(b"worker1", b"worker2"),
            raw + b"invalid\n",
            raw.splitlines()[0] + b"\n" + raw,
        ):
            self.book.path.write_bytes(data)
            with self.assertRaises(ConniveError):
                self.book.reserve("worker1", Bounds(1, 1))
        self.book.path.unlink()
        outside = self.root / "outside"
        outside.write_bytes(raw)
        self.book.path.symlink_to(outside)
        with self.assertRaises(ConniveError):
            self.book.snapshot()
        self.assertEqual(raw, outside.read_bytes())

    def test_cached_costs_and_decimal_units_are_exact(self):
        meter = Meter.load(EXAMPLE / "usage.json")
        self.assertEqual(meter, Meter.parse(meter.record()))
        first = meter.requests["worker1"]
        self.assertEqual(usd(meter.prices.maximum(first.bounds)), "0.005")
        self.assertEqual(usd(meter.prices.estimate(first.usage)), "0.002275")
        self.assertEqual(usd(units("0.000000000001")), "0.000000000001")
        for value in (True, "0.0000000000001", -1, float("inf"), "NaN"):
            with self.assertRaises((ValueError, TypeError)):
                units(value)

    def test_invalid_or_over_limit_simulated_receipts_are_rejected(self):
        src = json.loads((EXAMPLE / "usage.json").read_text())
        path = self.root / "input"
        for changes in (
            {"usage": {"input_tokens": 5, "output_tokens": 1, "cached_input_tokens": 6}},
            {"max_input_tokens": True},
            {"max_output_tokens": 1},
            {"bill_usd": 1},
            {"authorization": "private-canary"},
            {"usage": {"input_tokens": -1, "output_tokens": 0}},
        ):
            path.write_text(
                json.dumps(
                    src | {"requests": src["requests"] | {"worker1": src["requests"]["worker1"] | changes}}
                )
            )
            with self.assertRaises(ConniveError) as caught:
                Meter.load(path)
            self.assertNotIn("private-canary", str(caught.exception))
