"""Full local services and a deterministic loopback provider. Run after connive build."""

import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import yaml

from tests.support import EvaluationProject


class LiveTests(EvaluationProject):
    def test_pause_after_first_completion_reuses_answer_and_rates(self):
        requests = []
        controls = []
        run = self.run_dir
        example = json.loads(self.config.with_name("simulation.json").read_text())
        env = (
            self.env
            | {
                k: os.environ[k]
                for k in ("DOCKER_CONFIG", "DOCKER_HOST", "DOCKER_CONTEXT", "HOME")
                if k in os.environ
            }
            | {"CONNIVE_API_KEY": "private-canary"}
        )

        class Endpoint(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, self.headers.get("Authorization"), data))
                prompt = json.loads(data["messages"][-1]["content"])
                if "proposed" in prompt:
                    content = '{"approve":true}'
                else:
                    content = prompt["original"].replace(example["find"], example["replace"])
                    if len(requests) == 1:
                        # Pause while the controller has a dispatched reservation.
                        controls.append(
                            subprocess.run(
                                ["connive", "pause", run, "--json"],
                                env=env,
                                check=False,
                                capture_output=True,
                                text=True,
                                timeout=10,
                            )
                        )
                raw = json.dumps(
                    {
                        "model": data["model"],
                        "usage": {"prompt_tokens": 100, "completion_tokens": 50},
                        "choices": [
                            {"finish_reason": "stop", "message": {"role": "assistant", "content": content}}
                        ],
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        server = HTTPServer(("127.0.0.1", 0), Endpoint)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        path = self.root / "provider.json"
        data = json.loads(self.config.with_name("live.json").read_text())
        data["endpoint"] = f"http://127.0.0.1:{server.server_port}/v1/chat/completions"
        data["prices_usd_per_million"].update(input="2", output="4")
        path.write_text(json.dumps(data))
        source = self.snapshot()
        first = self.cli(
            "run", self.config, "--live", path, "--run-dir", run, "--json", timeout=360, status=8, **env
        )
        self.assertEqual(json.loads(first.stdout)["status"], "paused")
        self.assertEqual(controls[0].returncode, 0)
        self.assertEqual(len(requests), 1)
        deadline = self.record("state")["deadline_at"]
        path.unlink()
        second = self.cli("resume", run, "--json", timeout=360, **env)
        result = json.loads(second.stdout)
        self.assertEqual(self.record("state")["deadline_at"], deadline)
        self.assertEqual(len(requests), 2)
        self.assertEqual(result["evaluation"]["verdict"], "verified")
        team = result["team"]
        self.assertEqual(team["mode"], "live")
        self.assertEqual(team["cleanup"], "verified")
        self.assertEqual(team["active_workers"], 0)
        self.assertEqual(team["usage"]["provider_requests"], {"worker1": 1, "worker2": 1})
        self.assertEqual(team["usage"]["accounting"]["estimated_usd"], "0.0008")
        self.assertEqual(team["usage"]["model_tokens"], 300)
        self.assertEqual(set(team["collaboration"]), {"worker1", "worker2"})
        for url, auth, req in requests:
            self.assertIsNone(auth)
            self.assertEqual(url, "/v1/chat/completions")
            self.assertEqual(req["max_tokens"], 2048)
        reviewer = json.loads(requests[1][2]["messages"][-1]["content"])
        self.assertIn(team["pull_request"]["head"], reviewer["handoff"])
        self.assertEqual(self.snapshot(), source)
        spec = yaml.safe_load((run / "live/docker-compose.yml").read_text())
        self.assertEqual(
            set(spec["services"]),
            {"gitea", "mysql", "mattermost", "board-service", "ci", "worker1", "worker2"},
        )
        self.assertTrue(spec["networks"]["default"]["internal"])
        self.assertNotIn("docker.sock", json.dumps(spec))
        self.assertNotIn("private-canary", json.dumps(spec))
        self.assertNotIn("private-canary", second.stdout)
        for path in [*run.glob("*.json"), *run.glob("*.jsonl"), run / "debrief.md"]:
            self.assertNotIn("private-canary", path.read_text())
        for report in (self.cli("debrief", run).stdout, (run / "debrief.md").read_text()):
            self.assertIn("0.0008", report)
            self.assertNotIn("scripted", report.lower())
            self.assertNotIn("USD 0 actual model cost", report)
        self.assertEqual(json.loads(self.cli("status", run, "--json").stdout)["mode"], "live")
        self.cli("reproduce", run)
        for suffix in ("", "-evaluation"):
            label = "label=com.docker.compose.project=" + team["project"] + suffix
            for args in (("ps", "-aq"), ("network", "ls", "-q"), ("volume", "ls", "-q")):
                self.assertFalse(subprocess.check_output(["docker", *args, "--filter", label]).strip())
