"""Run-local reservations. Check the whole shared balance under the same lock as the write."""

import fcntl
import hashlib
import json
import os
import re
import stat
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from .errors import ConniveError
from .meter import Bounds, Meter, Prices, Usage, team_profile, units, usd

FINAL = "final-evaluation"


class BudgetHalt(ConniveError):
    """The controller must stop dispatching, even if a worker would retry."""

    @property
    def status(self) -> str:
        return "budget_exhausted" if self.check in {"tokens", "dollars"} else "paused"


@dataclass
class Reservation:
    agent: str
    bounds: Bounds
    maximum: int
    expect_bill: bool
    state: str = "reserved"
    usage: Usage | None = None
    estimate: int = 0
    bill: int | None = None
    receipt_sha256: str | None = None

    @property
    def outstanding(self) -> bool:
        return self.state in {"reserved", "dispatched", "unknown", "awaiting_bill"}

    @property
    def hold(self) -> int:
        return max(0, self.maximum - self.charge) if self.outstanding else 0

    @property
    def overrun(self) -> bool:
        return bool(
            self.usage
            and (
                self.usage.input_tokens > self.bounds.max_input_tokens
                or self.usage.output_tokens > self.bounds.max_output_tokens
                or (self.bill is not None and self.bill > self.maximum)
            )
        )

    @property
    def charge(self) -> int:
        return self.estimate if self.bill is None else self.bill


@dataclass
class Balance:
    token_limit: int
    dollar_limit: int
    prices: Prices | None
    requests: dict[str, Reservation] = field(default_factory=dict)
    sha256: str = ""

    def totals(self, scope: str | None = None) -> dict:
        entries = [
            r for r in self.requests.values() if scope is None or (r.agent == FINAL) == (scope == FINAL)
        ]
        spent = [r for r in entries if r.usage]
        holds = [r for r in entries if r.outstanding]
        return {
            "requests": len(spent),
            "used_tokens": sum(r.usage.tokens for r in spent if r.usage),
            "reserved_tokens": sum(r.bounds.tokens for r in holds if not r.usage),
            "reserved_usd": usd(sum(r.hold for r in holds)),
            "estimated_usd": usd(sum(r.estimate for r in spent if r.bill is None)),
            "billed_usd": usd(sum(r.bill or 0 for r in spent))
            if any(r.bill is not None for r in spent)
            else None,
            "accounted_usd": usd(sum(r.charge for r in spent)),
        }

    def summary(self) -> dict:
        return {
            **self.totals(),
            "team": self.totals("team"),
            FINAL: self.totals(FINAL),
            "unknown_usage": sum(r.state == "unknown" for r in self.requests.values()),
            "unconfirmed_dispatches": sum(r.state == "dispatched" for r in self.requests.values()),
            "open_reservations": sum(r.outstanding for r in self.requests.values()),
            "prices_available": self.prices is not None,
            "overrun": any(r.overrun for r in self.requests.values()),
            "token_limit": self.token_limit,
            "budget_usd": usd(self.dollar_limit),
        }

    def check(self, bounds: Bounds) -> int:
        if self.prices is None:
            raise BudgetHalt("prices", "Missing prices. No metered request was authorized")
        if any(r.overrun for r in self.requests.values()):
            raise BudgetHalt("overrun", "Usage exceeded a reservation. Further dispatch is blocked")
        if any(r.state == "unknown" for r in self.requests.values()):
            raise BudgetHalt("usage", "Missing usage. The full reservation remains held")
        maximum = self.prices.maximum(bounds)
        tokens, amount = bounds.tokens, maximum
        for entry in self.requests.values():
            amount += entry.hold + entry.charge
            if entry.usage:
                tokens += entry.usage.tokens
            elif entry.outstanding:
                tokens += entry.bounds.tokens
        if tokens > self.token_limit:
            raise BudgetHalt("tokens", "The next request would exceed the shared token limit")
        if amount > self.dollar_limit:
            raise BudgetHalt("dollars", "The next request would exceed the shared dollar limit")
        return maximum

    def apply(self, event: dict) -> None:
        """Replay a validated transition. Releases never erase an uncertain charge."""
        kind, key = event["event"], event["request_id"]
        if not re.fullmatch(r"[0-9a-f]{32}", key):
            raise ValueError
        if kind == "reserved":
            agent = event["agent"]
            if key in self.requests or not re.fullmatch(r"worker[1-9]\d{0,5}|final-evaluation", agent):
                raise ValueError
            bounds = Bounds(**event["bounds"])
            maximum = self.check(bounds)
            if type(event["expect_bill"]) is not bool or event["reserved_usd"] != usd(maximum):
                raise ValueError
            self.requests[key] = Reservation(agent, bounds, maximum, event["expect_bill"])
            return
        entry = self.requests[key]
        if kind == "dispatched" and entry.state == "reserved":
            self.check(Bounds(0, 0))
            entry.state = "dispatched"
        elif kind == "released" and (
            entry.state == "reserved"
            or (entry.state == "dispatched" and event.get("confirmed_unused") is True)
        ):
            entry.state = "released"
        elif kind == "unknown" and entry.state == "dispatched":
            entry.state = "unknown"
        elif kind == "measured" and entry.state in {"dispatched", "unknown"} and self.prices:
            if "receipt_sha256" in event:
                if not re.fullmatch("[0-9a-f]{64}", event["receipt_sha256"]):
                    raise ValueError
                entry.receipt_sha256 = event["receipt_sha256"]
            entry.usage = Usage(**event["usage"])
            entry.estimate = self.prices.estimate(entry.usage)
            if event["estimated_usd"] != usd(entry.estimate):
                raise ValueError
            entry.state = "awaiting_bill" if entry.expect_bill else "measured"
        elif kind == "billed" and entry.state in {"measured", "awaiting_bill"}:
            entry.bill = units(event["bill_usd"])
            entry.state = "billed"
        else:
            raise ValueError


class Ledger:
    """Small append-only journal for a single job. Every process opens its own file descriptor."""

    def __init__(self, root: Path, manifest: dict, manifest_sha256: str, prices: Prices | None):
        self.path = root / "usage.jsonl"
        self.prices = prices
        limits = manifest["limits"]
        self.tokens = limits["max_model_tokens"]
        self.amount = units(limits["budget_usd"])
        self.header = {
            "event": "opened",
            "schema_version": 1,
            "run_id": manifest["run_id"],
            "manifest_sha256": manifest_sha256,
            "max_model_tokens": self.tokens,
            "budget_usd": usd(self.amount),
            "prices_usd_per_million": prices.record() if prices else None,
        }

    @classmethod
    def for_run(cls, root: Path, manifest: dict, checksum: str) -> "Ledger":
        raw = team_profile(manifest)["meter"]
        meter = Meter.free() if raw is None else Meter.parse(raw)
        return cls(root, manifest, checksum, meter.prices)

    @staticmethod
    def _encode(event: dict) -> bytes:
        return (json.dumps(event, sort_keys=True, allow_nan=False) + "\n").encode()

    def create(self) -> str:
        raw = self._encode(self.header)
        with self.path.open("xb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        return hashlib.sha256(raw).hexdigest()

    def _transaction(
        self,
        make: Callable[[Balance], dict | None] | None = None,
        *,
        checkpoint: str | None = None,
        wait: bool = True,
    ) -> Balance:
        flags = (os.O_RDWR | os.O_APPEND if make else os.O_RDONLY) | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            fd = os.open(self.path, flags)
            with os.fdopen(fd, "r+b" if make else "rb") as stream:
                lock = fcntl.LOCK_EX if make else fcntl.LOCK_SH
                fcntl.flock(fd, lock if wait else lock | fcntl.LOCK_NB)
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 8 * 1024**2:
                    raise ValueError
                state = Balance(self.tokens, self.amount, self.prices)
                first = stream.readline()
                if first != self._encode(self.header):
                    raise ValueError
                digest = hashlib.sha256(first)
                seen = checkpoint is None or checkpoint == digest.hexdigest()
                for line in stream:
                    event = json.loads(line)
                    if event["previous_sha256"] != digest.hexdigest() or line != self._encode(event):
                        raise ValueError
                    try:
                        state.apply(event)
                    except BudgetHalt:
                        raise ValueError from None
                    digest.update(line)
                    seen |= checkpoint == digest.hexdigest()
                if not seen:
                    raise ValueError
                if make and (change := make(state)):
                    state.apply(change)
                    change.update(at=datetime.now(UTC).isoformat(), previous_sha256=digest.hexdigest())
                    raw = self._encode(change)
                    if stream.write(raw) != len(raw):
                        raise OSError
                    stream.flush()
                    os.fsync(fd)
                    digest.update(raw)
                state.sha256 = digest.hexdigest()
                return state
        except BlockingIOError:
            raise ConniveError("ledger", "Usage journal is busy. Retry the command") from None
        except (OSError, ArithmeticError, ValueError, KeyError, TypeError, RecursionError):
            raise ConniveError(
                "ledger", "Invalid usage.jsonl or conflicting reservation. Dispatch blocked"
            ) from None

    def snapshot(self, checkpoint: str | None = None, *, wait: bool = True) -> Balance:
        return self._transaction(checkpoint=checkpoint, wait=wait)

    def reserve(self, agent: str, bounds: Bounds, *, expect_bill: bool = False) -> str:
        key = uuid4().hex
        self._transaction(
            lambda state: {
                "event": "reserved",
                "request_id": key,
                "agent": agent,
                "expect_bill": expect_bill,
                "bounds": asdict(bounds),
                "reserved_usd": usd(state.check(bounds)),
            }
        )
        return key

    def dispatch(self, key: str) -> None:
        self._transaction(lambda _: {"event": "dispatched", "request_id": key})

    def release(self, key: str, *, confirmed_unused: bool = False) -> None:
        self._transaction(
            lambda _: {"event": "released", "request_id": key, "confirmed_unused": confirmed_unused}
        )

    def measure(self, key: str, usage: Usage | None, *, receipt_sha256: str | None = None) -> None:
        def record(state: Balance) -> dict | None:
            entry = state.requests[key]
            if entry.usage == usage and entry.state in {"unknown", "measured", "awaiting_bill", "billed"}:
                return None
            if usage is None:
                return {"event": "unknown", "request_id": key}
            if not self.prices:
                raise ValueError
            estimate = self.prices.estimate(usage)
            return {
                "event": "measured",
                "request_id": key,
                "usage": asdict(usage),
                **({"receipt_sha256": receipt_sha256} if receipt_sha256 else {}),
                "estimated_usd": usd(estimate),
                "released_tokens": max(0, entry.bounds.tokens - usage.tokens),
                "released_usd": "0" if entry.expect_bill else usd(max(0, entry.maximum - estimate)),
            }

        self._transaction(record).check(Bounds(0, 0))

    def reconcile(self, key: str, bill: int) -> None:
        def record(state: Balance) -> dict | None:
            if type(bill) is not int or bill < 0:
                raise ValueError
            entry = state.requests[key]
            if entry.bill == bill:
                return None
            return {
                "event": "billed",
                "request_id": key,
                "bill_usd": usd(bill),
                "adjustment_usd": usd(bill - entry.estimate),
            }

        self._transaction(record).check(Bounds(0, 0))
