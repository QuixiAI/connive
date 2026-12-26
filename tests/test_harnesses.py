"""Tests for Connive's Agent Harness Registry, provisioning, probing, MCP bridge, and wizard."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

from connive.errors import ConniveError
from connive.harnesses import (
    MCP_SERVER_NAME,
    SKILL_NAME,
    SKILL_VERSION,
    HarnessSpec,
    build_ori_wrapper,
    custom_spec,
    discover_installed,
    get_harness,
    list_harnesses,
    load_registry,
    preset_spec,
    remove_harness,
    run_wizard,
    unlink_harness,
    upsert_harness,
)
from connive.harnesses.auth import check_auth, ensure_auth, ensure_binary_installed
from connive.harnesses.probe import detect_version, probe_connection, probe_mcp_bridge
from connive.harnesses.provision import (
    check_mcp_installed,
    check_skill_installed,
    ensure_mcp_installed,
    ensure_skill_installed,
    uninstall_mcp,
    uninstall_skill,
)
from connive.mcp_bridge.server import SwarmBridgeServer, serve_stdio


def _fake_completed(
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
    args: list[str] | str = "fake",
) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=args, returncode=returncode, stdout=stdout, stderr=stderr)


def _write_executable(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


class HarnessSchemaAndRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="connive-harness-test-")
        self.root = Path(self._tmp.name)
        self.reg_file = self.root / "config" / "agents.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_all_builtin_presets_validate_and_define_installers(self) -> None:
        for key in ("agy", "claude", "codex", "omp", "opencode", "ori", "pi", "copilot"):
            with self.subTest(preset=key):
                spec = preset_spec(key)
                self.assertEqual(spec.name, key)
                self.assertTrue(spec.install_command, f"{key} should define an install_command")
                self.assertTrue(spec.docs_url, f"{key} should define a docs_url")
                roundtrip = HarnessSpec.from_dict(spec.to_dict())
                self.assertEqual(roundtrip, spec)

    def test_ori_wrapper_delegates_mcp_and_skills_to_wrapped_harness(self) -> None:
        wrapped = build_ori_wrapper("claude", model="anthropic/claude-sonnet-4.6")
        self.assertEqual(wrapped.name, "ori-claude")
        self.assertEqual(wrapped.binary, "ori")
        self.assertEqual(wrapped.wrapped_preset, "claude")
        self.assertEqual(wrapped.protocol, "claude-stream-json")
        self.assertEqual(wrapped.auth_check, ("ori", "auth", "--json"))
        self.assertEqual(wrapped.login_command, ("ori", "login"))
        self.assertEqual(wrapped.mcp.strategy, "cli")
        self.assertEqual(wrapped.mcp.add_command[0], "claude")
        self.assertIn("--model", wrapped.command)
        self.assertIn("anthropic/claude-sonnet-4.6", wrapped.command)

    def test_credential_leak_rejected_in_harness_spec(self) -> None:
        with self.assertRaises(ConniveError):
            custom_spec(
                "leaky",
                command=("my-agent", "--api-key", "sk-secret1234567890"),
                protocol="acp",
            )
        with self.assertRaises(ConniveError):
            custom_spec("Bad_Name", command=("my-agent",))

    def test_registry_atomic_persistence_permissions_and_project_overlay(self) -> None:
        agy = preset_spec("agy")
        claude = preset_spec("claude")
        saved_path = upsert_harness(agy, self.reg_file)
        self.assertEqual(saved_path, self.reg_file.resolve())
        self.assertEqual(stat.S_IMODE(self.reg_file.stat().st_mode), 0o600)
        upsert_harness(claude, self.reg_file)
        self.assertEqual([h.name for h in list_harnesses(self.reg_file)], ["agy", "claude"])

        # Project overlay overrides/adds without mutating user registry.
        project_root = self.root / "project"
        overlay_file = project_root / ".connive" / "agents.json"
        custom = custom_spec("local-bot", command=("local-bot", "acp"), protocol="acp")
        upsert_harness(custom, overlay_file)
        merged = load_registry(self.reg_file, project_root=project_root)
        self.assertEqual(sorted(merged), ["agy", "claude", "local-bot"])
        self.assertIsNone(get_harness("local-bot", self.reg_file))

        removed = remove_harness("agy", self.reg_file)
        self.assertIsNotNone(removed)
        self.assertEqual([h.name for h in list_harnesses(self.reg_file)], ["claude"])

        # Symlink registry must be refused.
        link_reg = self.root / "symlink-agents.json"
        link_reg.symlink_to(self.reg_file)
        with self.assertRaises(ConniveError):
            load_registry(link_reg)

    def test_discover_installed_separates_found_and_missing(self) -> None:
        fake_map = {"agy": "/usr/local/bin/agy", "omp": "/Users/test/.bun/bin/omp"}
        found = discover_installed(
            registered_names={"agy"},
            which_fn=lambda b: fake_map.get(b),
            extra_dirs=(),
        )
        by_name = {item.preset: item for item in found}
        self.assertTrue(by_name["agy"].installed)
        self.assertTrue(by_name["agy"].registered)
        self.assertTrue(by_name["omp"].installed)
        self.assertFalse(by_name["omp"].registered)
        self.assertFalse(by_name["opencode"].installed)
        self.assertTrue(by_name["opencode"].install_command)


class InstallAuthAndProvisionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="connive-prov-test-")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_auto_install_runs_installer_and_rescans_extra_bin_dirs(self) -> None:
        bin_dir = self.root / "bin"
        spec = custom_spec(
            "opencode",
            command=("opencode", "acp"),
            install_command="install-opencode",
        )
        calls: list[tuple[object, bool]] = []

        def fake_runner(cmd, *, shell=False, capture_output=True, timeout=None):
            del capture_output, timeout
            calls.append((cmd, shell))
            _write_executable(bin_dir / "opencode", "#!/bin/sh\necho 1.2.3\n")
            return _fake_completed(0)

        # Non-interactive without auto_install refuses to install and hints --install.
        denied, path = ensure_binary_installed(
            spec,
            interactive=False,
            auto_install=False,
            runner=fake_runner,
            which_fn=lambda _: None,
            extra_dirs=(str(bin_dir),),
        )
        self.assertEqual(denied.status, "failed")
        self.assertIsNone(path)
        self.assertEqual(calls, [])

        # Interactive with user confirmation installs and finds the new binary in extra_dirs.
        outcome, installed_path = ensure_binary_installed(
            spec,
            interactive=True,
            auto_install=False,
            confirm_fn=lambda _p, _d: True,
            runner=fake_runner,
            which_fn=lambda _: None,
            extra_dirs=(str(bin_dir),),
        )
        self.assertEqual(outcome.status, "passed")
        self.assertEqual(outcome.action_taken, "installed:opencode")
        self.assertEqual(installed_path, str(bin_dir / "opencode"))
        self.assertEqual(calls, [("install-opencode", True)])

    def test_auth_check_and_interactive_login_flow(self) -> None:
        spec = preset_spec("codex")
        logged_in = False
        seen: list[list[str]] = []

        def fake_runner(argv, *, capture_output=True, timeout=None):
            nonlocal logged_in
            del capture_output, timeout
            seen.append(list(argv))
            if argv[1:] == ["login", "status"]:
                if logged_in:
                    return _fake_completed(0, stdout="Logged in as user@example.com\n")
                return _fake_completed(1, stderr="Not logged in\n")
            if argv[1:] == ["login"]:
                logged_in = True
                return _fake_completed(0)
            return _fake_completed(1)

        # Non-interactive check fails with login hint.
        fail = check_auth(spec, resolved_bin="/usr/bin/codex", runner=fake_runner)
        self.assertEqual(fail.status, "failed")
        self.assertIn("codex login", fail.detail)

        # Interactive ensure_auth runs login and re-checks.
        ok = ensure_auth(
            spec,
            resolved_bin="/usr/bin/codex",
            interactive=True,
            confirm_fn=lambda _p, _d: True,
            runner=fake_runner,
        )
        self.assertEqual(ok.status, "passed")
        self.assertEqual(ok.action_taken, "logged_in")
        self.assertEqual(
            seen,
            [
                ["/usr/bin/codex", "login", "status"],
                ["/usr/bin/codex", "login", "status"],
                ["/usr/bin/codex", "login"],
                ["/usr/bin/codex", "login", "status"],
            ],
        )

    def test_additive_json_mcp_merge_preserves_existing_user_servers(self) -> None:
        mcp_file = self.root / "omp" / "mcp.json"
        mcp_file.parent.mkdir(parents=True)
        mcp_file.write_text(
            json.dumps(
                {
                    "customTopLevel": True,
                    "mcpServers": {
                        "blender": {"command": "uvx", "args": ["blender-mcp"]},
                        "filesystem": {"command": "npx", "args": ["-y", "fs-mcp"]},
                    },
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        spec = custom_spec("omp-local", command=("omp", "--mode", "rpc"), protocol="pi-rpc", mcp_config=str(mcp_file))
        self.assertEqual(check_mcp_installed(spec).status, "failed")

        res = ensure_mcp_installed(spec, bridge_cmd=("/usr/local/bin/connive", "mcp-bridge"))
        self.assertEqual(res.status, "passed")
        self.assertEqual(check_mcp_installed(spec).status, "passed")

        data = json.loads(mcp_file.read_text(encoding="utf-8"))
        self.assertTrue(data["customTopLevel"])
        self.assertIn("blender", data["mcpServers"])
        self.assertIn("filesystem", data["mcpServers"])
        self.assertEqual(
            data["mcpServers"][MCP_SERVER_NAME],
            {"type": "stdio", "command": "/usr/local/bin/connive", "args": ["mcp-bridge"]},
        )

        # Uninstall removes ONLY connive-swarm.
        rem = uninstall_mcp(spec)
        self.assertEqual(rem.status, "passed")
        after = json.loads(mcp_file.read_text(encoding="utf-8"))
        self.assertNotIn(MCP_SERVER_NAME, after["mcpServers"])
        self.assertIn("blender", after["mcpServers"])
        self.assertIn("filesystem", after["mcpServers"])

    def test_additive_toml_mcp_merge_preserves_user_config_and_comments(self) -> None:
        toml_file = self.root / "custom" / "config.toml"
        toml_file.parent.mkdir(parents=True)
        toml_file.write_text(
            '# User header comment\nmodel = "gpt-5.4"\n\n[mcp_servers.user_tool]\ncommand = "user-mcp"\n',
            encoding="utf-8",
        )
        spec = custom_spec(
            "custom-toml",
            command=("custom-toml", "acp"),
            mcp_config=str(toml_file),
            mcp_servers_key="mcp_servers",
        )
        res = ensure_mcp_installed(spec, bridge_cmd=("/opt/bin/connive", "mcp-bridge"))
        self.assertEqual(res.status, "passed")
        raw = toml_file.read_text(encoding="utf-8")
        self.assertIn("# User header comment", raw)
        parsed = tomllib.loads(raw)
        self.assertEqual(parsed["model"], "gpt-5.4")
        self.assertIn("user_tool", parsed["mcp_servers"])
        self.assertEqual(parsed["mcp_servers"][MCP_SERVER_NAME]["command"], "/opt/bin/connive")
        self.assertEqual(check_mcp_installed(spec).status, "passed")

        # Idempotent re-install does not duplicate blocks.
        ensure_mcp_installed(spec, bridge_cmd=("/opt/bin/connive", "mcp-bridge"))
        self.assertEqual(toml_file.read_text(encoding="utf-8").count(MCP_SERVER_NAME), 3)

        uninstall_mcp(spec)
        after = tomllib.loads(toml_file.read_text(encoding="utf-8"))
        self.assertNotIn(MCP_SERVER_NAME, after["mcp_servers"])
        self.assertIn("user_tool", after["mcp_servers"])

    def test_cli_mcp_provisioning_checks_list_before_add_and_removes_cleanly(self) -> None:
        spec = preset_spec("agy")
        installed = False
        commands: list[list[str]] = []

        def fake_runner(argv, *, capture_output=True, timeout=None):
            nonlocal installed
            del capture_output, timeout
            commands.append(list(argv))
            if argv[1:3] == ["mcp", "list"]:
                return _fake_completed(0, stdout=f"blender\n{MCP_SERVER_NAME}\n" if installed else "blender\n")
            if argv[1:3] == ["mcp", "add"]:
                installed = True
                return _fake_completed(0)
            if argv[1:3] == ["mcp", "remove"]:
                installed = False
                return _fake_completed(0)
            return _fake_completed(1)

        res = ensure_mcp_installed(
            spec,
            resolved_bin="/usr/local/bin/agy",
            bridge_cmd=("/usr/local/bin/connive", "mcp-bridge"),
            runner=fake_runner,
        )
        self.assertEqual(res.status, "passed")
        self.assertEqual(
            commands,
            [
                ["/usr/local/bin/agy", "mcp", "list"],
                ["/usr/local/bin/agy", "mcp", "add", MCP_SERVER_NAME, "--", "/usr/local/bin/connive", "mcp-bridge"],
            ],
        )

        # Second call skips add because list reports connive-swarm already present.
        commands.clear()
        res2 = ensure_mcp_installed(spec, resolved_bin="/usr/local/bin/agy", runner=fake_runner)
        self.assertEqual(res2.status, "passed")
        self.assertEqual(commands, [["/usr/local/bin/agy", "mcp", "list"]])

        uninstall_mcp(spec, resolved_bin="/usr/local/bin/agy", runner=fake_runner)
        self.assertFalse(installed)

    def test_additive_skill_install_preserves_user_skills_and_upgrades_stale(self) -> None:
        skills_a = self.root / "skills-a"
        skills_b = self.root / "skills-b"
        user_skill = skills_a / "my-user-skill" / "SKILL.md"
        user_skill.parent.mkdir(parents=True)
        user_skill.write_text("# user skill\n", encoding="utf-8")

        stale_connive = skills_b / SKILL_NAME / "SKILL.md"
        stale_connive.parent.mkdir(parents=True)
        stale_connive.write_text("---\nconnive-skill-version: 0\n---\nold\n", encoding="utf-8")

        spec = custom_spec(
            "demo",
            command=("demo", "acp"),
            skills_dirs=(str(skills_a), str(skills_b)),
        )
        self.assertEqual(check_skill_installed(spec).status, "failed")

        outcome = ensure_skill_installed(spec)
        self.assertEqual(outcome.status, "passed")
        self.assertEqual(check_skill_installed(spec).status, "passed")
        self.assertEqual(user_skill.read_text(encoding="utf-8"), "# user skill\n")
        self.assertIn(f"connive-skill-version: {SKILL_VERSION}", stale_connive.read_text(encoding="utf-8"))

        uninstall_skill(spec)
        self.assertFalse(stale_connive.exists())
        self.assertTrue(user_skill.exists())


class McpBridgeAndProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="connive-probe-test-")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_mcp_bridge_dormant_vs_probe_session(self) -> None:
        # Dormant mode (no session file): advertises zero tools.
        dormant = SwarmBridgeServer(session_file="")
        self.assertFalse(dormant.active)
        init_res = dormant.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert init_res is not None
        self.assertEqual(init_res["result"]["serverInfo"]["name"], MCP_SERVER_NAME)
        list_res = dormant.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        assert list_res is not None
        self.assertEqual(list_res["result"]["tools"], [])
        call_res = dormant.handle(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "connive_swarm_ping"}}
        )
        assert call_res is not None
        self.assertTrue(call_res["result"]["isError"])

        # Probe mode: advertises and answers connive_swarm_ping over stdio.
        session_file = self.root / "probe.json"
        session_file.write_text(json.dumps({"mode": "probe", "agent": "lead", "run_id": "r1"}), encoding="utf-8")
        reqs = (
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            + "\n"
            + json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "connive_swarm_ping", "arguments": {}},
                }
            )
            + "\n"
        ).encode("utf-8")
        stdout = io.BytesIO()
        code = serve_stdio(io.BytesIO(reqs), stdout, session_file=session_file)
        self.assertEqual(code, 0)
        lines = [json.loads(line) for line in stdout.getvalue().decode("utf-8").splitlines()]
        self.assertEqual([m["id"] for m in lines], [1, 2, 3])
        self.assertEqual([t["name"] for t in lines[1]["result"]["tools"]], ["connive_swarm_ping"])
        payload = json.loads(lines[2]["result"]["content"][0]["text"])
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["agent"], "lead")

    def test_live_probe_mcp_bridge_subprocess(self) -> None:
        outcome = probe_mcp_bridge(bridge_cmd=(sys.executable, "-m", "connive", "mcp-bridge"))
        self.assertEqual(outcome.status, "passed", outcome.detail)

    def test_live_protocol_probes_for_acp_codex_pi_rpc_claude_and_cli_turn(self) -> None:
        mock_acp = _write_executable(
            self.root / "mock-acp",
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "if '--version' in sys.argv: print('mock-acp 2.4.1'); sys.exit(0)\n"
            "req = json.loads(sys.stdin.readline())\n"
            "print(json.dumps({'jsonrpc': '2.0', 'id': req['id'], 'result': {'protocolVersion': 1}}), flush=True)\n",
        )
        acp_spec = custom_spec("mock-acp", command=(str(mock_acp), "acp"), protocol="acp")
        self.assertEqual(detect_version(acp_spec, resolved_bin=str(mock_acp)), "2.4.1")
        self.assertEqual(probe_connection(acp_spec, resolved_bin=str(mock_acp)).status, "passed")

        mock_codex = _write_executable(
            self.root / "mock-codex",
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "req = json.loads(sys.stdin.readline())\n"
            "print(json.dumps({'id': req['id'], 'result': {'server': 'codex'}}), flush=True)\n",
        )
        codex_spec = custom_spec("mock-codex", command=(str(mock_codex), "app-server"), protocol="codex-app-server")
        self.assertEqual(probe_connection(codex_spec, resolved_bin=str(mock_codex)).status, "passed")

        mock_rpc = _write_executable(
            self.root / "mock-omp",
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "req = json.loads(sys.stdin.readline())\n"
            "print(json.dumps({'id': req['id'], 'type': 'response', 'success': True, 'data': {}}), flush=True)\n",
        )
        rpc_spec = custom_spec("mock-omp", command=(str(mock_rpc), "--mode", "rpc"), protocol="pi-rpc")
        self.assertEqual(probe_connection(rpc_spec, resolved_bin=str(mock_rpc)).status, "passed")

        mock_claude = _write_executable(
            self.root / "mock-claude",
            "#!/bin/sh\necho 'usage: claude --input-format stream-json --output-format stream-json'\n",
        )
        claude_spec = custom_spec(
            "mock-claude",
            command=(str(mock_claude), "--print"),
            protocol="claude-stream-json",
        )
        self.assertEqual(probe_connection(claude_spec, resolved_bin=str(mock_claude)).status, "passed")

        mock_cli = _write_executable(self.root / "mock-ori", "#!/bin/sh\necho 'ori help'\n")
        cli_spec = custom_spec("mock-ori", command=(str(mock_cli), "code", "prompt", "{prompt}"), protocol="cli-turn")
        self.assertEqual(probe_connection(cli_spec, resolved_bin=str(mock_cli)).status, "passed")


class WizardAndCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="connive-wizard-test-")
        self.root = Path(self._tmp.name)
        self.reg_file = self.root / "agents.json"
        self.bin_dir = self.root / "bin"
        self.skills_dir = self.root / "skills"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_wizard_installs_missing_harness_logs_in_and_registers_custom(self) -> None:
        # Prepare one already-installed mock `agy` and let `opencode` be installed on demand.
        agy_bin = _write_executable(
            self.bin_dir / "agy",
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "if sys.argv[1:] == ['--version']: print('1.6.4'); sys.exit(0)\n"
            "req = json.loads(sys.stdin.readline())\n"
            "print(json.dumps({'jsonrpc': '2.0', 'id': req['id'], 'result': {'protocolVersion': 1}}), flush=True)\n",
        )
        installed_bins: dict[str, str] = {"agy": str(agy_bin)}
        mcp_registered: set[str] = set()
        authed: set[str] = {"agy"}

        def fake_runner(argv, *, shell=False, capture_output=True, timeout=None):
            del capture_output, timeout
            if shell and isinstance(argv, str) and "opencode.ai/install" in argv:
                oc = _write_executable(
                    self.bin_dir / "opencode",
                    f"#!{sys.executable}\n"
                    "import json, sys\n"
                    "if sys.argv[1:] == ['--version']: print('2.0.0'); sys.exit(0)\n"
                    "req = json.loads(sys.stdin.readline())\n"
                    "print(json.dumps({'jsonrpc': '2.0', 'id': req['id'], 'result': {'protocolVersion': 1}}), flush=True)\n",
                )
                installed_bins["opencode"] = str(oc)
                return _fake_completed(0)
            if isinstance(argv, list):
                name = Path(argv[0]).name
                if argv[1:] == ["--version"]:
                    return _fake_completed(0, stdout="1.6.4\n" if name == "agy" else "2.0.0\n")
                if argv[1:] in (["usage"], ["auth", "list"]):
                    if name in authed:
                        return _fake_completed(0, stdout="active account\n")
                    return _fake_completed(1, stderr="not logged in\n")
                if argv[1:] in (["login"], ["auth", "login"]):
                    authed.add(name)
                    return _fake_completed(0)
                if argv[1:3] == ["mcp", "list"]:
                    return _fake_completed(0, stdout=f"{MCP_SERVER_NAME}\n" if name in mcp_registered else "")
                if argv[1:3] == ["mcp", "add"]:
                    mcp_registered.add(name)
                    return _fake_completed(0)
            return _fake_completed(0)

        # Select both installed `agy` and not-yet-installed `opencode`, then confirm install & login.
        answers = iter(["agy,opencode", "y", "y"])
        output_lines: list[str] = []

        # Redirect HOME so skill installs stay inside temp directory.
        old_home = os.environ.get("HOME")
        os.environ["HOME"] = str(self.root / "home")
        try:
            reports = run_wizard(
                reg_path=self.reg_file,
                input_fn=lambda _p: next(answers),
                output_fn=output_lines.append,
                runner=fake_runner,
                which_fn=lambda b: installed_bins.get(b),
                extra_dirs=(str(self.bin_dir),),
                bridge_cmd=("/usr/local/bin/connive", "mcp-bridge"),
            )
        finally:
            if old_home is not None:
                os.environ["HOME"] = old_home
            else:
                os.environ.pop("HOME", None)

        self.assertEqual([r.spec.name for r in reports], ["agy", "opencode"])
        self.assertTrue(all(r.ok and r.saved for r in reports), "\n".join(output_lines))
        self.assertIn("opencode", installed_bins)
        self.assertIn("opencode", authed)
        self.assertEqual(mcp_registered, {"agy", "opencode"})
        self.assertTrue(
            (self.root / "home" / ".agents" / "skills" / SKILL_NAME / "SKILL.md").is_file()
        )
        saved = load_registry(self.reg_file)
        self.assertEqual(sorted(saved), ["agy", "opencode"])

    def test_cli_agents_add_list_check_fix_and_remove_end_to_end(self) -> None:
        mock_bot = _write_executable(
            self.bin_dir / "my-bot",
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "if sys.argv[1:] == ['--version']: print('0.9.0'); sys.exit(0)\n"
            "req = json.loads(sys.stdin.readline())\n"
            "print(json.dumps({'jsonrpc': '2.0', 'id': req['id'], 'result': {'protocolVersion': 1}}), flush=True)\n",
        )
        mcp_json = self.root / "my-bot-mcp.json"
        mcp_json.write_text(json.dumps({"mcpServers": {"keep-me": {"command": "echo"}}}), encoding="utf-8")

        def run_cli(*argv: str, expect: int = 0) -> dict:
            env = dict(os.environ, HOME=str(self.root / "home"))
            proc = subprocess.run(
                [sys.executable, "-m", "connive", *argv],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(proc.returncode, expect, f"stdout={proc.stdout}\nstderr={proc.stderr}")
            return json.loads(proc.stdout)

        added = run_cli(
            "agents",
            "add",
            "my-bot",
            "--protocol",
            "acp",
            "--command",
            f"{mock_bot} acp",
            "--mcp-config",
            str(mcp_json),
            "--skills-dir",
            str(self.skills_dir),
            "--non-interactive",
            "--registry",
            str(self.reg_file),
            "--json",
        )
        self.assertTrue(added["ok"])
        self.assertTrue(added["saved"])
        self.assertEqual(added["harness"]["version"], "0.9.0")
        self.assertIn("keep-me", json.loads(mcp_json.read_text())["mcpServers"])
        self.assertIn(MCP_SERVER_NAME, json.loads(mcp_json.read_text())["mcpServers"])

        listed = run_cli("agents", "list", "--registry", str(self.reg_file), "--json")
        self.assertEqual([a["name"] for a in listed["agents"]], ["my-bot"])

        # Delete the skill file, verify `check` catches it, then `check --fix` repairs it.
        skill_file = self.skills_dir / SKILL_NAME / "SKILL.md"
        skill_file.unlink()
        broken = run_cli("agents", "check", "my-bot", "--registry", str(self.reg_file), "--json", expect=1)
        self.assertFalse(broken["reports"][0]["ok"])

        fixed = run_cli("agents", "check", "my-bot", "--fix", "--non-interactive", "--registry", str(self.reg_file), "--json")
        self.assertTrue(fixed["reports"][0]["ok"])
        self.assertTrue(skill_file.is_file())

        # Remove cleanly with MCP & skill cleanup; user MCP remains untouched.
        removed = run_cli(
            "agents",
            "remove",
            "my-bot",
            "--uninstall-mcp",
            "--uninstall-skill",
            "--registry",
            str(self.reg_file),
            "--json",
        )
        self.assertEqual(removed["status"], "removed")
        self.assertFalse(skill_file.exists())
        remaining_mcps = json.loads(mcp_json.read_text())["mcpServers"]
        self.assertIn("keep-me", remaining_mcps)
        self.assertNotIn(MCP_SERVER_NAME, remaining_mcps)

        # Unlink on missing harness raises ConniveError.
        with self.assertRaises(ConniveError):
            unlink_harness("my-bot", reg_path=self.reg_file)


if __name__ == "__main__":
    unittest.main()
