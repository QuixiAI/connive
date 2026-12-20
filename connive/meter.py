"""Shared request limits, usage counts, operator rates and optional simulated receipts."""

import json
import re
from dataclasses import asdict, dataclass
from decimal import Decimal
from pathlib import Path

from .errors import ConniveError

# One millionth of a dollar per million tokens is one trillionth of a
# dollar per token. Keep all products and sums in these integer units.
USD = 10**12
MILLION = 10**6
MAX_COUNT = 2**53 - 1
WORKER_NAMES = ("worker1", "worker2")


def units(value: object, scale: int = USD) -> int:
    if not isinstance(value, (int, float, Decimal, str)) or isinstance(value, bool):
        raise TypeError
    if isinstance(value, str) and not re.fullmatch(r"[0-9]{1,16}(\.[0-9]{1,12})?", value):
        raise ValueError
    number = Decimal(str(value))
    if not number.is_finite() or not 0 <= number <= MAX_COUNT:
        raise ValueError
    # Compare as an integer ratio, without decimal context rounding.
    if number.is_zero():
        return 0
    if number.adjusted() < -12:
        raise ValueError
    numerator, denominator = number.as_integer_ratio()
    result, remainder = divmod(numerator * scale, denominator)
    if remainder:
        raise ValueError
    return result


def usd(value: int, scale: int = USD) -> str:
    whole, fraction = divmod(abs(value), scale)
    return (
        (("-" if value < 0 else "") + f"{whole}.{fraction:0{len(str(scale)) - 1}d}").rstrip("0").rstrip(".")
    )


def _counts(*values: int) -> None:
    if any(type(n) is not int or not 0 <= n <= MAX_COUNT for n in values):
        raise ValueError


@dataclass(frozen=True)
class Bounds:
    max_input_tokens: int
    max_output_tokens: int

    def __post_init__(self) -> None:
        _counts(self.max_input_tokens, self.max_output_tokens)

    @property
    def tokens(self) -> int:
        return self.max_input_tokens + self.max_output_tokens


@dataclass(frozen=True)
class Usage:
    """Match core/proxy/usage_meter.py. Both cache counts are subsets of input."""

    input_tokens: int
    output_tokens: int
    cached_input_tokens: int = 0
    cache_creation_input_tokens: int = 0

    def __post_init__(self) -> None:
        _counts(
            self.input_tokens, self.output_tokens, self.cached_input_tokens, self.cache_creation_input_tokens
        )
        if self.cached_input_tokens + self.cache_creation_input_tokens > self.input_tokens:
            raise ValueError

    @property
    def tokens(self) -> int:
        return self.input_tokens + self.output_tokens


@dataclass(frozen=True)
class Prices:
    """Integer millionths of USD per million tokens, indexed by billing category."""

    input: int
    cached_input: int
    cache_creation: int
    output: int

    def __post_init__(self) -> None:
        if any(type(n) is not int or not 0 <= n <= MAX_COUNT * MILLION for n in asdict(self).values()):
            raise ValueError

    def maximum(self, bounds: Bounds) -> int:
        worst = max(self.input, self.cached_input, self.cache_creation)
        return bounds.max_input_tokens * worst + bounds.max_output_tokens * self.output

    def estimate(self, usage: Usage) -> int:
        plain = usage.input_tokens - usage.cached_input_tokens - usage.cache_creation_input_tokens
        return (
            plain * self.input
            + usage.cached_input_tokens * self.cached_input
            + usage.cache_creation_input_tokens * self.cache_creation
            + usage.output_tokens * self.output
        )

    def record(self) -> dict:
        return {name: usd(n, MILLION) for name, n in asdict(self).items()}


@dataclass(frozen=True)
class Request:
    bounds: Bounds
    usage: Usage | None
    bill: int | None = None

    @classmethod
    def parse(cls, value: dict) -> "Request":
        fields = dict(value)
        data = fields.pop("usage")
        usage = None if data is None else Usage(**data)
        bill = units(fields.pop("bill_usd")) if "bill_usd" in fields else None
        bounds = Bounds(**fields)
        if usage and (
            usage.input_tokens > bounds.max_input_tokens or usage.output_tokens > bounds.max_output_tokens
        ):
            raise ValueError
        return cls(bounds, usage, bill)

    def record(self) -> dict:
        data = {**asdict(self.bounds), "usage": asdict(self.usage) if self.usage else None}
        if self.bill is not None:
            data["bill_usd"] = usd(self.bill)
        return data


def _unique(pairs: list[tuple[str, object]]) -> dict:
    if len(dict(pairs)) != len(pairs):
        raise ValueError
    return dict(pairs)


@dataclass(frozen=True)
class Meter:
    prices: Prices | None
    requests: dict[str, Request]
    simulated: bool

    @classmethod
    def parse(cls, data: dict) -> "Meter":
        if not isinstance(data, dict) or set(data) != {"prices_usd_per_million", "requests"}:
            raise ValueError
        raw = data["prices_usd_per_million"]
        if raw is not None and not isinstance(raw, dict):
            raise ValueError
        prices = None if raw is None else Prices(**{k: units(v, MILLION) for k, v in raw.items()})
        entries = data["requests"]
        if not isinstance(entries, dict) or set(entries) != set(WORKER_NAMES):
            raise ValueError
        if any(not isinstance(v, dict) for v in entries.values()):
            raise ValueError
        requests = {key: Request.parse(value) for key, value in entries.items()}
        for request in requests.values():
            if prices and request.bill is not None and request.bill > prices.maximum(request.bounds):
                raise ValueError
        return cls(prices, requests, True)

    @classmethod
    def free(cls) -> "Meter":
        empty = Request(Bounds(0, 0), Usage(0, 0))
        return cls(Prices(0, 0, 0, 0), {name: empty for name in WORKER_NAMES}, False)

    @classmethod
    def load(cls, path: Path | None) -> "Meter":
        if path is None:
            return cls.free()
        try:
            with path.open("rb") as stream:
                raw = stream.read(65537)
            if len(raw) > 65536:
                raise ValueError
            return cls.parse(json.loads(raw.decode(), parse_float=Decimal, object_pairs_hook=_unique))
        except (OSError, ValueError, TypeError, KeyError, ArithmeticError, RecursionError):
            raise ConniveError(
                "configuration",
                "Invalid --simulate-usage fixture. Supply prices_usd_per_million and bounded worker1 and "
                "worker2 requests. See examples/query-engine/usage.json",
            ) from None

    def record(self) -> dict | None:
        if not self.simulated:
            return None
        return {
            "prices_usd_per_million": self.prices.record() if self.prices else None,
            "requests": {name: request.record() for name, request in self.requests.items()},
        }


def team_profile(manifest: dict) -> dict:
    """Old runs keep their original simulation manifest and journal layout."""
    return manifest.get("live", manifest.get("simulation", {}))
