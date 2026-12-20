"""Connect a reservation to one controller-authorized completion."""

from ..budget import Balance, BudgetHalt, Ledger
from ..errors import ConniveError
from ..meter import Bounds, Meter, team_profile
from ..runs import Run, digest, read_record, valid_hex, write_record
from .stack import WORKERS, Stack


class Dispatch:
    def __init__(self, run: Run, manifest: dict):
        self.run = run
        self.live = "live" in manifest
        self.counts = "provider_requests" if self.live else "scripted_requests"
        raw = team_profile(manifest)["meter"]
        self.meter = Meter.free() if raw is None else Meter.parse(raw)
        if not run.manifest_sha256:
            raise ConniveError("ledger", "Missing launch manifest")
        self.ledger = Ledger(run.path, manifest, run.manifest_sha256, self.meter.prices)

    def balance(self, *, wait: bool = True) -> Balance:
        state = self.ledger.snapshot(self.run.supervision["usage_sha256"], wait=wait)
        seen = set()
        for entry in state.requests.values():
            if entry.state == "released":
                continue
            agent = entry.agent
            request = self.meter.requests.get(agent)
            if (
                not request
                or agent in seen
                or entry.bounds != request.bounds
                or entry.expect_bill != (request.bill is not None)
                or (not self.live and entry.usage and entry.usage != request.usage)
                or (entry.bill is not None and entry.bill != request.bill)
            ):
                raise ConniveError("ledger", "The usage journal conflicts with the pinned team policy")
            seen.add(agent)
        self.run.supervision["usage_sha256"] = state.sha256
        return state

    def report(self, *, wait: bool = True) -> dict:
        state = self.balance(wait=wait)
        counts: dict[str, int | None] = {name: 0 for name in WORKERS}
        for entry in state.requests.values():
            if entry.usage or entry.state == "unknown":
                counts[entry.agent] = 1
            elif entry.state == "dispatched":
                counts[entry.agent] = None  # The endpoint might already have consumed the grant.
        return {
            "model_tokens": state.totals()["used_tokens"] if self.live else 0,
            "model_cost_usd": None if self.live else 0,
            self.counts: counts,
            "accounting": {
                "mode": "live" if self.live else ("simulated" if self.meter.simulated else "unmetered"),
                **state.summary(),
            },
            "usage_sha256": state.sha256,
            "host_cpu_seconds": None,
            "host_cost_usd": None,
            "accelerator_seconds": None,
            "accelerator_cost_usd": None,
        }

    def verify_complete(self, report: dict) -> None:
        expected = self.run.supervision.get("usage_sha256")
        if not valid_hex(expected, 64) or self.ledger.snapshot().sha256 != expected:
            raise ConniveError("ledger", "The frozen usage journal changed")
        usage = self.report()
        if (
            report != usage
            or usage["accounting"]["open_reservations"]
            or usage["accounting"]["overrun"]
            or usage[self.counts] != {name: 1 for name in WORKERS}
        ):
            raise ConniveError("ledger", "The team report lacks two reconciled decisions")

    def preview(self, name: str) -> bool:
        """Return true only for a previously measured, deterministic decision."""
        state = self.balance()
        state.check(Bounds(0, 0))
        if any(r.outstanding for r in state.requests.values()):
            raise BudgetHalt("usage", "An unconfirmed dispatch still holds its full reservation")
        if any(r.agent == name and r.usage for r in state.requests.values()):
            return True
        state.check(self.meter.requests[name].bounds)
        return False

    def live_decision(self, name: str, key: str | None, payload: bytes, provider, timeout: float) -> dict:
        """One durable answer per grant. A missing response never permits another request."""
        import hashlib

        from .provider import decision

        fingerprint = hashlib.sha256(payload).hexdigest()
        if key is None:
            state = self.balance()
            for saved, entry in state.requests.items():
                if entry.agent == name and entry.usage and entry.receipt_sha256:
                    data = read_record(self.run.path / f"decision-{saved}.json", entry.receipt_sha256)
                    if data["input_sha256"] == fingerprint and data["worker"] == name:
                        return data["decision"]
            raise ConniveError("recovery", "Cannot replay a missing or mismatched live decision")
        try:
            usage, content = provider.complete(payload, timeout)
        except ConniveError:
            self.ledger.measure(key, None)
            raise
        checksum = None
        try:
            result = decision(name, content)
            path = self.run.path / f"decision-{key}.json"
            write_record(path, {"worker": name, "input_sha256": fingerprint, "decision": result})
            checksum = digest(path)
        finally:
            # Even rejected or truncated answers consume tokens.
            self.ledger.measure(key, usage, receipt_sha256=checksum)
        return result

    def authorize(self, name: str, stack: Stack) -> str:
        request = self.meter.requests[name]
        key = self.ledger.reserve(name, request.bounds, expect_bill=request.bill is not None)
        self.ledger.dispatch(key)
        if self.live:
            return key
        result = stack.request("model", {"action": "authorize", "worker": name, "request_id": key})
        if result != {"authorized": key}:
            raise ConniveError("simulation", "The scripted endpoint did not accept the reservation")
        return key

    @staticmethod
    def receipts(stack: Stack, *, seal: bool) -> dict:
        reply = stack.request("model", {"action": "seal" if seal else "usage"})
        values = reply.get("receipts")
        if (
            reply.get("sealed") is not seal
            or not isinstance(values, dict)
            or any(name not in WORKERS or not valid_hex(key, 32) for name, key in values.items())
        ):
            raise ConniveError("simulation", "The scripted endpoint did not confirm its receipts")
        return values

    def confirm(self, name: str, key: str, stack: Stack) -> None:
        if self.receipts(stack, seal=False).get(name) != key:
            raise ConniveError("simulation", "Missing scripted completion receipt")
        self._settle(name, key)

    def _settle(self, name: str, key: str) -> None:
        request = self.meter.requests[name]
        self.ledger.measure(key, request.usage)
        if request.bill is not None:
            self.ledger.reconcile(key, request.bill)

    def recover(self, stack: Stack) -> None:
        """Fence an abandoned endpoint before releasing any dispatched reservation."""
        state = self.balance()
        for key, entry in state.requests.items():
            if entry.state == "reserved":
                self.ledger.release(key)
                continue
            if entry.state == "dispatched":
                if "model" not in stack.ids:
                    # No proof that the call was free. A retry could double spend.
                    continue
                try:
                    receipt = self.receipts(stack, seal=True).get(entry.agent)
                except ConniveError:
                    # A missing or malformed response cannot prove non-use either.
                    continue
                if receipt is None:
                    self.ledger.release(key, confirmed_unused=True)
                if receipt != key:
                    continue
            elif entry.state != "awaiting_bill":
                continue
            try:
                self._settle(entry.agent, key)
            except BudgetHalt:
                # Preserve the original stop or interruption. Any unknown
                # usage is already journaled and preview will block a retry.
                continue
        self.balance()
