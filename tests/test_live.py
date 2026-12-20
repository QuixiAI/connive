"""No credentials or running containers required for provider and ledger contracts."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import yaml

from connive.budget import BudgetHalt, Ledger
from connive.errors import ConniveError
from connive.meter import Usage
from connive.orchestration.dispatch import Dispatch
from connive.orchestration.images import MATTERMOST, tags
from connive.orchestration.live_stack import LiveStack
from connive.orchestration.provider import Live, decision
from connive.orchestration.team import LiveTeam
from connive.runs import Run, read_record
from tests.support import EXAMPLE, LocalProject


def profile():
    return json.loads((EXAMPLE / "live.json").read_text())


class LiveProfileTests(LocalProject):
    def test_plan_shows_exact_route_and_reservation_without_contacting_endpoint(self):
        path = self.config.with_name("live.json")
        before = self.snapshot()
        result = self.cli("plan", self.config, "--live", path, "--json", CONNIVE_API_KEY="private-canary")
        self.assertNotIn("private-canary", result.stdout)
        data = json.loads(result.stdout)
        self.assertEqual(data["live"]["provider"], profile())
        self.assertEqual(data["live"]["tokens_per_reservation"], 8192)
        self.assertEqual(data["team"]["model"], profile()["model"])
        self.assertFalse(data["live"]["remote"])
        self.assertEqual(self.snapshot(), before)

    def test_live_cannot_take_scripted_controls_or_a_different_model(self):
        path = self.config.with_name("live.json")
        run = self.root / "run"
        for args in (["--simulate", path], ["--simulate-usage", path]):
            self.cli("run", self.config, "--run-dir", run, "--live", path, *args, status=2)
        self.config.write_text(self.config.read_text().replace("  workers:", "  model: another\n  workers:"))
        self.cli("plan", self.config, "--live", path, status=2)
        self.assertFalse(run.exists())

    def test_isolated_compose_uses_bundled_images_and_fresh_secrets(self):
        root = self.root / "run"
        self.cli("prepare", self.config, "--run-dir", root)
        run = Run.from_state(root, read_record(root / "state.json"))
        manifest = read_record(root / "manifest.json")
        refs = tags() | {"mattermost": MATTERMOST}
        manifest["live"] = {"images": {k: {"image": image} for k, image in refs.items()}}
        first = LiveStack(run, manifest)
        second = LiveStack(run, manifest)
        self.assertEqual(first.spec, second.spec)
        first.save_spec()
        saved = (root / "live/docker-compose.yml").read_bytes()
        self.assertEqual(saved, first.spec)
        for key in ("MYSQL_ROOT_PASSWORD", "MYSQL_PASSWORD", "SECRET_SERVICE_INTERNAL_AUTH"):
            self.assertNotEqual(first.env[key], second.env[key])
            self.assertNotIn(first.env[key].encode(), saved)
        spec = yaml.safe_load(saved)
        self.assertTrue(spec["networks"]["default"]["internal"])
        self.assertNotIn("model", spec["services"])
        self.assertEqual(spec["services"]["ci"]["network_mode"], "none")
        self.assertEqual(spec["services"]["worker1"]["image"], refs["worker"])
        for service in spec["services"].values():
            self.assertTrue(service["read_only"])
            self.assertEqual(service["pull_policy"], "never")
            self.assertFalse(service.get("ports") or service.get("volumes"))
        (root / "compose.yaml").write_text("services: {}")
        with self.assertRaises(ConniveError):
            LiveStack(run, manifest)


class ProviderTests(unittest.TestCase):
    def test_rejects_unexpected_worker_material_before_provider_contact(self):
        stack = Mock()
        team = LiveTeam(stack, {}, {}, self.provider)
        team.original = "before"
        team.decisions = {"worker1": {"replacement": "after"}}
        team.handoff = {"worker1": {"post_id": "post"}}
        pull = {"head": "a" * 40, "number": 2}
        allowed = {
            "original": team.original,
            "proposed": "after",
            "handoff": f"Review requested for PR #2 at commit {pull['head']}",
        }
        stack.request.return_value = allowed
        self.assertEqual(team.context("worker2", pull), allowed)
        for field in ("original", "proposed", "handoff", "extra"):
            stack.request.return_value = allowed | {field: "unrelated text"}
            with self.assertRaises(ConniveError):
                team.context("worker2", pull)

    def test_rejects_ambiguous_profiles_and_free_remote(self):
        for edit in [
            {"file": "../engine.py"},
            {"file": ".env"},
            {"api_key": "private-canary"},
            {"prices_usd_per_million": None},
            {"endpoint": "https://example.org/v1/chat/completions"},
            {"endpoint": "http://example.org/v1/chat/completions"},
            {"endpoint": "http://user:pass@127.0.0.1/v1/chat/completions"},
            {"endpoint": "http://127.0.0.1/v1/chat/completions?secret=x"},
            {"bounds": {"max_input_tokens": 1024, "max_output_tokens": True}},
        ]:
            with self.subTest(edit=edit), self.assertRaises(ConniveError):
                Live.parse(profile() | edit)

    def test_remote_requires_separate_consent_and_controller_key(self):
        config = profile()
        config["endpoint"] = "https://example.org/v1/chat/completions"
        config["prices_usd_per_million"].update(input="1", output="3")
        provider = Live.parse(config)
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(ConniveError):
            provider.authorize(True)
        with patch.dict(os.environ, CONNIVE_API_KEY="private-canary"):
            with self.assertRaises(ConniveError):
                provider.authorize(False)
            provider.authorize(True)
            self.assertNotIn("private-canary", json.dumps(provider.record()))
            with patch("http.client.HTTPSConnection") as connection:
                client = connection.return_value
                client.getresponse.return_value.status = 307
                with self.assertRaises(ConniveError):
                    provider.complete(b"{}", 10)
                client.request.assert_called_once()
                headers = client.request.call_args.args[-1]
                self.assertEqual(headers["Authorization"], "Bearer private-canary")
                client.close.assert_called_once()

    def test_checks_usage_and_fails_closed_on_invalid_answers(self):
        live = Live.parse(profile())
        answer = {
            "usage": {
                "prompt_tokens": 40,
                "completion_tokens": 8,
                "total_tokens": 48,
                "prompt_tokens_details": {"cached_tokens": 15},
            },
            "model": live.model,
            "choices": [{"finish_reason": "stop", "message": {"content": '{"approve":false}'}}],
        }
        with (
            patch("http.client.HTTPConnection") as client,
            patch.dict(os.environ, CONNIVE_API_KEY="private-canary"),
        ):
            response = client.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = json.dumps(answer).encode()
            usage, content = live.complete(b"{}", 10)
            self.assertEqual(usage, Usage(40, 8, 15))
            self.assertNotIn("private-canary", repr(client.mock_calls))
            self.assertFalse(decision("worker2", content)["approve"])
            for value in ["OK", '{"approve":1}', '{"approve":true,"approve":false}', '{"approve":"true"}']:
                with self.assertRaises(ConniveError):
                    decision("worker2", value)
            answer["usage"]["total_tokens"] = 4
            response.read.return_value = json.dumps(answer).encode()
            with self.assertRaises(ConniveError):
                live.complete(b"{}", 10)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        raw = profile()
        raw["prices_usd_per_million"].update(input="1", cached_input="0.25", output="2", cache_creation="1")
        self.provider = Live.parse(raw)
        self.run = Run(Path(tmp.name), "a" * 32, "b" * 64)
        self.manifest = {
            "run_id": self.run.run_id,
            "limits": {"max_model_tokens": 10000, "budget_usd": 0.0103},
            "live": {"meter": self.provider.meter()},
        }
        self.run.supervision["usage_sha256"] = Ledger.for_run(
            self.run.path, self.manifest, self.run.manifest_sha256
        ).create()
        self.dispatch = Dispatch(self.run, self.manifest)

    def test_reserve_before_call_then_replay_only_the_same_decision(self):
        self.assertFalse(self.dispatch.preview("worker1"))
        key = self.dispatch.authorize("worker1", None)
        self.assertEqual(self.dispatch.report()["accounting"]["reserved_usd"], "0.01024")
        client = Mock()
        client.complete.return_value = (Usage(100, 20, 20), "```python\nx = 1\n```")
        result = self.dispatch.live_decision("worker1", key, b"prompt", client, 5)
        self.assertEqual(result, {"replacement": "x = 1\n"})
        self.assertTrue(self.dispatch.preview("worker1"))
        self.assertEqual(self.dispatch.live_decision("worker1", None, b"prompt", client, 5), result)
        self.assertEqual(client.complete.call_count, 1)
        cost = self.dispatch.report()
        self.assertEqual(cost["accounting"]["estimated_usd"], "0.000125")
        self.assertEqual(cost["model_tokens"], 120)
        self.assertIsNone(cost["model_cost_usd"])
        with self.assertRaises(BudgetHalt) as exc:
            self.dispatch.preview("worker2")
        self.assertEqual(exc.exception.check, "dollars")
        with self.assertRaises(ConniveError):
            self.dispatch.live_decision("worker1", None, b"changed", client, 5)
        (self.run.path / f"decision-{key}.json").write_text("{}")
        with self.assertRaises(ConniveError):
            self.dispatch.live_decision("worker1", None, b"prompt", client, 5)

    def test_missing_usage_blocks_future_dispatch_and_keeps_hold(self):
        key = self.dispatch.authorize("worker1", None)
        provider = Mock()
        provider.complete.side_effect = ConniveError("usage", "Missing response")
        with self.assertRaises(BudgetHalt):
            self.dispatch.live_decision("worker1", key, b"prompt", provider, 5)
        after = Dispatch(self.run, self.manifest)
        self.assertEqual(after.report()["accounting"]["reserved_tokens"], 8192)
        with self.assertRaises(BudgetHalt):
            after.preview("worker1")

    def test_receipt_above_output_bound_records_actual_usage_and_halts(self):
        key = self.dispatch.authorize("worker1", None)
        client = Mock()
        client.complete.return_value = (Usage(50, 2049), "replacement")
        with self.assertRaises(BudgetHalt) as error:
            self.dispatch.live_decision("worker1", key, b"prompt", client, 5)
        self.assertEqual(error.exception.check, "overrun")
        report = self.dispatch.report()
        self.assertTrue(report["accounting"]["overrun"])
        self.assertEqual(report["model_tokens"], 2099)
        with self.assertRaises(BudgetHalt):
            Dispatch(self.run, self.manifest).preview("worker2")
