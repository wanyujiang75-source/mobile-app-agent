"""Offline CLI tests: simulate device tools, but use real flows, PNGs and reports."""

import argparse
import base64
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import call, patch

import approval_contract
import local_device as device


HERE = Path(__file__).resolve().parent
REPORT = HERE.parents[1] / "app-test-report" / "scripts" / "build_report.py"
PLUGINS = ["@agent-device/maestro", "@agent-device/replay"]
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
OK = device.CmdOut(0, '{"success":true,"data":{}}', "")


def failure(code, message, **details):
    error = {"code": code, "message": message, "details": details}
    return device.CmdOut(1, json.dumps({"success": False, "error": error}), "")


ASSERTION = failure("ASSERTION_FAILED", "Expected element not visible")


def cli(*argv, expected=0):
    out, err = io.StringIO(), io.StringIO()
    with patch.object(sys, "argv", ["local_device.py", *argv]), redirect_stdout(out), redirect_stderr(err):
        code = device.main()
    if code != expected:
        raise AssertionError(f"exit {code}, expected {expected}: {out.getvalue()} {err.getvalue()}")
    return json.loads(out.getvalue() or err.getvalue())


class DiscoveryAndRoutingTests(unittest.TestCase):
    def test_ignores_known_old_npm_install_without_executing_node(self):
        with tempfile.TemporaryDirectory(dir=HERE) as root, patch.object(device, "run_text") as run:
            package = Path(root) / "node_modules" / "agent-device"
            binary = package / "bin" / "agent-device"
            binary.parent.mkdir(parents=True)
            binary.touch(mode=0o755)
            with patch.object(device.shutil, "which", return_value=str(binary)):
                for version, expected in (("0.22.7", None), ("0.22.8", str(binary)), ("0.23.0", str(binary))):
                    (package / "package.json").write_text(
                        json.dumps({"name": "agent-device", "version": version}), encoding="utf-8",
                    )
                    self.assertEqual(device._find_agent_device(), expected)
            run.assert_not_called()

    def test_fast_discovery_reads_only_plugin_names_without_spawning_node(self):
        with tempfile.TemporaryDirectory(dir=HERE) as root, patch.dict(os.environ, AGENT_DEVICE_STATE_DIR=root):
            config = Path(root) / "config.json"
            self.assertEqual(device.discover_agent_device_plugins(), [])
            for invalid in ("{", "null", '{"plugins": []}'):
                config.write_text(invalid, encoding="utf-8")
                self.assertEqual(device.discover_agent_device_plugins(), [])
            config.write_text(json.dumps({"plugins": dict.fromkeys(reversed(PLUGINS), {})}), encoding="utf-8")
            with (
                patch.object(device, "find_bin", side_effect=lambda name, extra=None: name if name == "agent-device" else None),
                patch.object(device, "discover_wda_project", return_value=None),
                patch.object(device, "run_text") as run,
            ):
                tools = cli("devices", "--fast")["tools"]
                self.assertEqual(tools["agent_device"], "agent-device")
                self.assertEqual(tools["agent_device_plugins"], PLUGINS)
                run.assert_not_called()

    def test_format_engine_and_dependency_matrix(self):
        for ext, engine, binary, plugins, expected in (
            ("ad", "auto", "agent-device", PLUGINS[1:], "agent-device"),
            ("ad", "agent-device", "agent-device", PLUGINS, "agent-device"),
            ("ad", "legacy", "agent-device", PLUGINS, None),
            ("ad", "auto", None, PLUGINS, None),
            ("ad", "auto", "agent-device", PLUGINS[:1], None),
            ("yaml", "auto", "agent-device", PLUGINS[:1], "agent-device"),
            ("yml", "auto", None, PLUGINS, "legacy"),
            ("yaml", "auto", "agent-device", PLUGINS[1:], "legacy"),
            ("yml", "legacy", "agent-device", PLUGINS, "legacy"),
            ("yaml", "agent-device", None, PLUGINS, None),
            ("yml", "agent-device", "agent-device", PLUGINS[1:], None),
        ):
            with self.subTest(ext=ext, engine=engine, plugins=plugins, binary=binary):
                tools = {"agent_device": binary, "agent_device_plugins": plugins}
                args = engine, Path("TC-001." + ext), "", tools
                if expected is None:
                    with self.assertRaisesRegex(ValueError, "agent-device|replay|legacy"):
                        device._resolve_engine(*args)
                else:
                    self.assertEqual(device._resolve_engine(*args), expected)

    def test_android_yaml_auto_prefers_maestro_and_falls_back_to_agent_device(self):
        flow = Path("TC-001.yaml")
        text = "appId: com.example\n---\n- assertVisible: Home\n"
        with_maestro = {"agent_device": "agent-device", "agent_device_plugins": PLUGINS, "maestro": "maestro"}
        no_maestro = {"agent_device": "agent-device", "agent_device_plugins": PLUGINS, "maestro": None}
        # Android YAML: auto picks Maestro when available (faster + full syntax), else agent-device
        self.assertEqual(device._resolve_engine("auto", flow, text, with_maestro, platform="android"), "legacy")
        self.assertEqual(device._resolve_engine("auto", flow, text, no_maestro, platform="android"), "agent-device")
        # Explicit --engine agent-device still forces agent-device on Android
        self.assertEqual(device._resolve_engine("agent-device", flow, text, with_maestro, platform="android"), "agent-device")
        # iOS YAML: auto prefers agent-device even when maestro is installed
        self.assertEqual(device._resolve_engine("auto", flow, text, with_maestro, platform="ios"), "agent-device")

    def test_only_standalone_device_state_commands_prefer_legacy(self):
        tools = {"agent_device": "agent-device", "agent_device_plugins": PLUGINS}
        flow = Path("TC-001.yml")
        for step in (
            "setAirplaneMode: enabled", "toggleAirplaneMode", "setOrientation: LANDSCAPE_LEFT",
            "setDarkMode: enabled", "toggleDarkMode", "assertDarkMode", "assertLightMode",
            "setLocation:", "travel:", "addMedia:", "clearKeychain",
        ):
            with self.subTest(step=step):
                text = f"---\n  - {step}\n"
                self.assertEqual(device._resolve_engine("auto", flow, text, tools), "legacy")
                self.assertEqual(device._resolve_engine("agent-device", flow, text, tools), "agent-device")
        text = "# - setAirplaneMode\n- assertVisible: setOrientation\n"
        self.assertEqual(device._resolve_engine("auto", flow, text, tools), "agent-device")

    def test_launch_guard_recognizes_both_formats(self):
        for step in ("- launchApp:\n    clearState: true", "- clearState", "clearstate com.example",
                     "- clearState: com.example", "- clearState:\n    appId: com.example"):
            with self.subTest(step=step):
                self.assertRegex(step, device.CLEAR_STATE_RE)
        self.assertNotRegex("- launchApp:\n    clearState: false", device.CLEAR_STATE_RE)
        self.assertNotRegex("- assertVisible: clearstate", device.CLEAR_STATE_RE)


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=HERE)))
        self.flows, self.out = self.root / "flows", self.root / "out"
        self.flows.mkdir()
        self.cases_path = self.root / "cases.json"
        self.review_path = self.root / "review-manifest.json"
        self.approval_path = self.root / "approval.json"
        tools = {"agent_device": "agent-device", "agent_device_plugins": PLUGINS, "adb": "adb", "maestro": "maestro"}
        self.enterContext(patch.object(device, "discover_tools", return_value=tools))
        self.enterContext(patch.object(device.time, "sleep"))
        self.wda = self.enterContext(patch.object(device, "_LocalWdaClient"))
        self.wda.return_value.find_elements.return_value = ["anchor"]
        self.wda.return_value.screenshot.return_value = PNG
        self.restore = self.enterContext(patch.object(device, "_restore_android_device_state"))
        self.adb_shot = self.enterContext(patch.object(device, "capture_android_png", return_value=PNG))
        self.run = self.enterContext(patch.object(device, "run_text", side_effect=self.simulate))
        self.replays = []
        self.shots = []

    def _build_approval(self, flow_map: dict[str, Path]) -> Path:
        cases = [
            {
                "id": cid,
                "title": f"Case {cid}",
                "priority": "P1",
                "mode": "auto",
                "requirement_ids": ["REQ-001"],
                "steps": [{"action": "打开首页", "expected": "显示首页标题"}],
            }
            for cid in flow_map
        ]
        self.cases_path.write_text(json.dumps(cases, ensure_ascii=False), encoding="utf-8")
        cases_digest = approval_contract.compute_file_digest(self.cases_path, "cases.json")
        review = {
            "schema": approval_contract.REVIEW_MANIFEST_SCHEMA,
            "cases_digest": cases_digest,
            "policy_version": "execution-policy-v1",
            "global_blockers": [],
            "items": [
                {
                    "case_id": cid,
                    "title": f"Case {cid}",
                    "priority": "P1",
                    "mode": "auto",
                    "route": "suite",
                    "readiness": "ready",
                    "preconditions": [],
                    "blockers": [],
                }
                for cid in flow_map
            ],
        }
        self.review_path.write_text(json.dumps(review, ensure_ascii=False), encoding="utf-8")
        receipt = approval_contract.create_approval_receipt(
            cases_path=self.cases_path,
            review_path=self.review_path,
            selected_case_ids=list(flow_map.keys()),
            approved_by="unit-tester",
            allowed_routes=["flow", "suite"],
            flow_map=flow_map,
        )
        self.approval_path.write_text(json.dumps(receipt, ensure_ascii=False), encoding="utf-8")
        return self.approval_path

    def simulate(self, args, timeout=15):
        if args[0] == "maestro":
            return device.CmdOut(0, "Maestro passed", "")
        if args[0] == "adb":
            return device.CmdOut(0, "", "")
        if args[1] == "replay" and self.replays:
            return self.replays.pop(0)
        if args[1] == "screenshot":
            reply = self.shots.pop(0) if self.shots else OK
            if reply == OK:
                Path(args[2]).write_bytes(PNG)
            return reply
        return OK

    def commands(self, tool="agent-device"):
        return [c.args[0] for c in self.run.call_args_list if c.args[0][0] == tool]

    def flow(self, name, body=None):
        path = self.flows / name
        if body is None:
            body = "snapshot\n" if name.endswith(".ad") else "appId: com.example\n---\n- assertVisible: Home\n"
        path.write_text(body, encoding="utf-8")
        return str(path)

    def execute(self, *args, platform="ios", expected=0):
        fmap: dict[str, Path] = {}
        if args and args[0] == "run-flow" and "--flow" in args:
            flow_path = Path(args[args.index("--flow") + 1])
            cid = args[args.index("--case-id") + 1] if "--case-id" in args else "TC-001"
            fmap[cid] = flow_path
        elif args and args[0] == "run-suite" and "--flows-dir" in args:
            fdir = Path(args[args.index("--flows-dir") + 1])
            for fpath in sorted(p for p in fdir.iterdir() if p.suffix.lower() in device.FLOW_SUFFIXES and p.is_file()):
                fmap[fpath.stem] = fpath
        if fmap:
            self._build_approval(fmap)
        return cli(*args, "--approval", str(self.approval_path), "--platform", platform, "--serial", "D1", "--app-id", "com.example",
                   "--out", str(self.out), expected=expected)

    def suite(self, *args, expected=0):
        summary = self.execute("run-suite", "--flows-dir", str(self.flows), *args, expected=expected)
        manifest = json.loads(Path(summary["manifest_path"]).read_text(encoding="utf-8"))
        return summary, manifest["cases"]

    def test_reject_unsafe_flow_before_any_device_actions(self):
        for name, body in (("a.ad", "clearstate"), ("b.yml", "- clearState"), ("c.yaml", "clearState: true")):
            with self.subTest(name=name):
                error = self.execute("run-flow", "--flow", self.flow(name, body), expected=2)
                self.assertIn("launch-v1", error["error"])
        self.run.assert_not_called()
        self.wda.assert_not_called()

    def test_suite_preflights_included_flows_before_first_device_action(self):
        self.flow("A.ad")
        child = self.flows / "helpers"
        child.mkdir()
        (child / "unsafe.yaml").write_text("- clearState: com.example\n", encoding="utf-8")
        for command in ("runFlow: helpers/unsafe.yaml", "runFlow:\n    file: helpers/unsafe.yaml",
                        "runFlow:\n  file: helpers/unsafe.yaml"):
            with self.subTest(command=command):
                self.flow("B.yml", f"---\n- {command}\n")
                error = self.execute("run-suite", "--flows-dir", str(self.flows), expected=2)
                self.assertIn("launch-v1", error["error"])
        self.run.assert_not_called()
        self.wda.assert_not_called()

    def test_pre_route_includes_device_state_in_child_flow(self):
        self.flow("child.yaml", "- setOrientation: LANDSCAPE_LEFT\n")
        path = self.flow("A.yml", "---\n- runFlow: child.yaml\n")
        result = self.execute("run-flow", "--flow", path, platform="android")["result"]
        self.assertEqual(result["engine"], "legacy")
        self.assertEqual(self.commands(), [])

    def test_mixed_suite_reuses_one_ios_session_and_writes_incrementally(self):
        paths = sorted(self.flow(name) for name in ("C.yml", "B.ad", "A.yaml"))
        self.flow("ignored.txt")
        with patch.object(device, "_write_manifest", wraps=device._write_manifest) as writer:
            summary, cases = self.suite()
        self.assertEqual([c["id"] for c in cases], ["A", "B", "C"])
        self.assertEqual([len(c.kwargs["cases"]) for c in writer.call_args_list[:3]], [1, 2, 3])
        self.assertEqual(summary["engines_used"], ["agent-device"])
        self.wda.assert_not_called()
        cmds = self.commands()
        # A.yaml opens outer session; B.ad closes outer session, runs isolated replay+shot+close;
        # C.yml opens outer session and closes on worker exit.
        self.assertEqual(
            [cmd[1] for cmd in cmds],
            ["open", "replay", "screenshot", "close", "replay", "screenshot", "close", "open", "replay", "screenshot", "close"],
        )
        replays = [cmd for cmd in cmds if cmd[1] == "replay"]
        self.assertIn("--maestro", replays[0])
        self.assertIn("--keep-session", replays[1])
        self.assertNotIn("--maestro", replays[1])
        self.assertIn("--maestro", replays[2])
        for shot in (cmd for cmd in cmds if cmd[1] == "screenshot"):
            self.assertEqual(Path(shot[2]).read_bytes(), PNG)

    def test_workers_do_not_share_sessions_across_devices(self):
        fmap = {}
        for name in ("A.yaml", "B.yaml", "C.yaml", "D.yaml"):
            p = Path(self.flow(name))
            fmap[p.stem] = p
        self._build_approval(fmap)
        cli("run-suite", "--approval", str(self.approval_path), "--flows-dir", str(self.flows), "--platform", "ios", "--serials", "D1,D2",
            "--app-id", "com.example", "--out", str(self.out))
        sessions = {}
        for cmd in self.commands():
            session = cmd[cmd.index("--session") + 1]
            sessions.setdefault(session, []).append(cmd)
        self.assertEqual(len(sessions), 2)
        devices = set()
        state_dirs = set()
        for cmds in sessions.values():
            self.assertEqual([cmd[1] for cmd in cmds], ["open", "replay", "screenshot"] * 2 + ["close"])
            worker_dirs = {cmd[cmd.index("--state-dir") + 1] for cmd in cmds}
            self.assertEqual(len(worker_dirs), 1)
            state_dirs.update(worker_dirs)
            selectors = {cmd[cmd.index("--udid") + 1] for cmd in cmds if "--udid" in cmd}
            self.assertEqual(len(selectors), 1)
            devices.update(selectors)
        self.assertEqual(devices, {"D1", "D2"})
        self.assertEqual(len(state_dirs), 2)
        self.assertTrue(all(not Path(directory).exists() for directory in state_dirs))

    def test_lost_session_does_not_poison_the_next_case(self):
        self.flow("A.yaml")
        self.flow("B.yaml")
        self.replays = [failure("SESSION_LOST", "daemon stopped"), OK]
        _, cases = self.suite(expected=1)
        self.assertEqual([c["status"] for c in cases], ["error", "passed"])
        self.assertEqual([c[1] for c in self.commands() if c[1] != "screenshot"],
                         ["open", "replay", "open", "replay", "close"])

    def test_single_android_flow_restores_per_attempt_and_falls_back_to_adb_screenshot(self):
        self.replays = [ASSERTION, OK]
        self.shots = [failure("SCREENSHOT_ERROR", "capture unavailable")]
        result = self.execute("run-flow", "--engine", "agent-device", "--flow", self.flow("A.yaml"), platform="android", expected=1)["result"]
        self.assertEqual(result["engine"], "agent-device")
        self.assertEqual(result["defect_label"], "pending_confirmation")
        self.assertTrue(result["has_screenshot"])
        self.adb_shot.assert_called_once()
        self.assertEqual(self.restore.call_args_list, [call("adb", "D1")] * 2)
        cmds = self.commands()
        self.assertEqual([cmd[1] for cmd in cmds], ["open", "replay", "screenshot"] * 2 + ["close"])
        self.assertEqual(len({cmd[cmd.index("--session") + 1] for cmd in cmds}), 1)
        for cmd in cmds:
            if cmd[1] in ("open", "replay"):
                self.assertEqual(cmd[cmd.index("--platform"):][:4], ["--platform", "android", "--serial", "D1"])
            if cmd[1] == "open":
                self.assertIn("--relaunch", cmd)

    def test_native_ad_uses_replay_state_dir_for_screenshot_and_close(self):
        self.flow("A.ad")
        state_dir = self.enterContext(tempfile.TemporaryDirectory(prefix="agent-device-replay-daemon-"))
        session_id = device.uuid4()
        self.replays = [device.CmdOut(0, json.dumps({
            "success": True,
            "data": {"hint": f"pass --state-dir {state_dir} --session mobile-{session_id.hex} on your next command"},
        }), "")]
        with patch.object(device, "uuid4", return_value=session_id):
            _, cases = self.suite()
        self.assertEqual(cases[0]["status"], "passed")
        cmds = self.commands()
        self.assertEqual([c[1] for c in cmds], ["replay", "screenshot", "close"])
        self.assertIn("--state-dir", cmds[1])
        self.assertIn(state_dir, cmds[1])
        self.assertIn("--state-dir", cmds[2])
        self.assertIn(state_dir, cmds[2])

    def test_auto_yaml_fallback_connects_wda_only_when_needed(self):
        self.flow("A.ad")
        self.flow("B.yaml")
        self.replays = [OK, failure("UNSUPPORTED_OPERATION", "unsupported command")]
        _, cases = self.suite()
        self.assertEqual([c["status"] for c in cases], ["passed", "passed"])
        self.assertNotIn("engine-fallback", cases[0]["log"])
        self.assertIn("[engine-fallback: agent-device -> legacy]", cases[1]["log"])
        self.wda.return_value.connect.assert_called_once()
        self.wda.return_value.close.assert_called_once()

    def test_ios_legacy_never_silently_passes_unsupported_steps_or_fields(self):
        self.flow("A.yaml", "---\n- assertVisible: Home\n- unsupportedStep\n")
        self.flow("B.yml", "---\n- assertVisible:\n    text: Home\n    unsupportedField: value\n")
        self.replays = [failure("UNSUPPORTED_OPERATION", "unsupported command"),
                        failure("UNSUPPORTED_OPERATION", "unsupported field")]
        _, cases = self.suite(expected=1)
        self.assertEqual([case["status"] for case in cases], ["error", "error"])
        for case in cases:
            self.assertIn("[engine-fallback: agent-device -> legacy]", case["log"])

    def test_android_device_state_pre_routes_without_agent_attempt(self):
        path = self.flow("A.yaml", "appId: com.example\n---\n- setAirplaneMode: enabled\n")
        result = self.execute("run-flow", "--flow", path, platform="android")["result"]
        self.assertEqual(result["engine"], "legacy")
        self.assertEqual(self.commands(), [])
        self.assertEqual(len(self.commands("maestro")), 1)
        self.restore.assert_called_once_with("adb", "D1")

    def test_auto_yaml_switches_on_capability_errors_only(self):
        path = self.flow("A.yml")
        for reason in ("unsupported command", "unsupported field", "unknown command", "plugin-not-installed"):
            with self.subTest(reason=reason):
                self.replays = [failure("REPLAY_ERROR", "cannot replay", reason=reason)]
                result = self.execute("run-flow", "--flow", path, platform="ios")["result"]
                self.assertEqual(result["engine"], "legacy")
                self.assertIn("[engine-fallback: agent-device -> legacy]", result["log"])
        self.assertEqual(self.wda.call_count, 4)

    def test_no_legacy_retry_on_forced_engine_native_or_lost_session(self):
        for name, engine, code in (("A.yml", "agent-device", "UNSUPPORTED_OPERATION"),
                                   ("B.ad", "auto", "UNSUPPORTED_OPERATION"),
                                   ("C.yaml", "auto", "SESSION_LOST")):
            with self.subTest(name=name):
                self.replays = [failure(code, "cannot replay")]
                result = self.execute("run-flow", "--engine", engine, "--flow", self.flow(name), expected=1)["result"]
                self.assertEqual(result["status"], "error")
        self.wda.assert_not_called()

    def test_failed_json_with_zero_exit_and_assertion_text_does_not_fallback(self):
        self.replays = [device.CmdOut(0, failure("ASSERTION_FAILED", "expected 'unsupported command'").stdout, ""), OK]
        result = self.execute("run-flow", "--flow", self.flow("A.yml"), expected=1)["result"]
        self.assertEqual(result["defect_label"], "pending_confirmation")
        self.assertEqual(result["engine"], "agent-device")
        self.wda.assert_not_called()

    def test_structured_replay_divergence_with_assertion_cause_reproduces(self):
        self.replays = [failure("REPLAY_DIVERGENCE", "step 4", divergence={"cause": {"code": "ASSERTION_FAILED"}}), OK]
        result = self.execute("run-flow", "--flow", self.flow("A.ad"), expected=1)["result"]
        self.assertEqual(result["defect_label"], "pending_confirmation")
        self.assertEqual(result["reproduction_attempts"], 2)

    def test_legacy_reproduction_does_not_repeat_failed_capability_probe(self):
        self.replays = [failure("UNSUPPORTED_OPERATION", "unsupported Maestro field")]
        self.wda.return_value.find_elements.return_value = []
        result = self.execute("run-flow", "--flow", self.flow("A.yaml"), expected=1)["result"]
        self.assertEqual(result["defect_label"], "confirmed_defect")
        self.assertEqual(result["engine"], "legacy")
        self.assertEqual([cmd[1] for cmd in self.commands()], ["open", "replay", "screenshot", "close"])
        self.assertEqual(self.wda.return_value.relaunch.call_count, 2)
        self.wda.return_value.connect.assert_called_once()
        self.wda.return_value.close.assert_called_once()

    def test_stale_png_cannot_pass_as_current_evidence(self):
        path = self.flow("A.ad")
        old = self.execute("run-flow", "--flow", path)["result"]["screenshot_path"]
        self.assertTrue(Path(old).is_file())
        # The CLI says success but writes no PNG this time.
        self.shots = [device.CmdOut(0, '{"success":true}', "")]
        result = self.execute("run-flow", "--flow", path, expected=1)["result"]
        self.assertEqual(result["status"], "error")
        self.assertFalse(result["has_screenshot"])

    def test_wait_deadline_and_maestro_failure_trigger_reproduction(self):
        self.flow("A.ad")
        self.flow("B.yaml")
        wait_err = failure("REPLAY_DIVERGENCE", "wait timed out for text: Missing", reason="wait_deadline_exceeded")
        maestro_err = failure("REPLAY_DIVERGENCE", "Maestro visible condition did not match.", reason="maestro-test-failure")
        self.replays = [wait_err, wait_err, maestro_err, maestro_err]
        _, cases = self.suite(expected=1)
        self.wda.assert_not_called()
        self.assertEqual(
            [(c["status"], c["defect_label"], c["reproduction_attempts"]) for c in cases],
            [("failed", "confirmed_defect", 2), ("failed", "confirmed_defect", 2)],
        )

    def test_assertions_reproduce_without_fallback_and_report_accepts_manifest(self):
        self.flow("A.yaml")
        self.flow("B.ad")
        self.replays = [ASSERTION, ASSERTION, ASSERTION, OK]
        _, cases = self.suite(expected=1)
        self.wda.assert_not_called()
        self.assertEqual(
            [c[1] for c in self.commands()],
            ["open", "replay", "screenshot", "open", "replay", "screenshot", "close", "replay", "screenshot", "close", "replay", "screenshot", "close"],
        )
        self.assertEqual([(c["status"], c["defect_label"], c["reproduction_status"], c["reproduction_attempts"])
                          for c in cases], [
            ("failed", "confirmed_defect", "reproduced", 2),
            ("failed", "pending_confirmation", "not_reproduced", 2),
        ])
        proc = subprocess.run(
            [sys.executable, "-B", str(REPORT), str(self.out / "manifest.json"), "--output-dir", str(self.out)],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads((self.out / "report.json").read_text(encoding="utf-8"))
        self.assertTrue(report["complete"])
        self.assertEqual(report["metrics"]["confirmed_defects"], 1)
        self.assertEqual(report["metrics"]["pending_defects"], 1)

    def test_passing_retry_png_cannot_substitute_for_missing_failure_evidence(self):
        self.flow("A.ad")
        self.replays = [ASSERTION, OK]
        self.shots = [failure("SCREENSHOT_ERROR", "capture unavailable"), OK]
        _, cases = self.suite(expected=1)
        self.assertEqual(cases[0]["status"], "error")
        self.assertNotIn("defect_label", cases[0])


class WorkerOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.flow = self.root / "flow.yaml"
        self.flow.write_bytes(b"appId: com.example\n---\n- assertVisible: Home\n")
        self.tools = {"agent_device": "agent-device", "adb": "adb", "xcrun": "xcrun"}
        self.restore = self.enterContext(patch.object(device, "_restore_android_device_state"))

    def worker(self, platform="ios", serial="D1"):
        worker = device._DeviceWorker(self.tools, argparse.Namespace(platform=platform, app_id="com.example"), serial)
        return worker

    def test_yaml_reuses_explicit_worker_state_dir_on_both_platforms(self):
        original = self.flow.read_bytes()
        digest = approval_contract.compute_flow_bundle_digest(self.flow)
        for platform in ("ios", "android"):
            with self.subTest(platform=platform):
                worker = self.worker(platform)
                self.assertEqual(worker.state_dir, "")

                def simulate(cmd, timeout=15):
                    directory = Path(cmd[cmd.index("--state-dir") + 1])
                    self.assertTrue(directory.is_dir(), cmd)
                    if cmd[1] == "screenshot":
                        Path(cmd[2]).write_bytes(PNG)
                    return OK

                with patch.object(device, "run_text", side_effect=simulate) as run:
                    try:
                        for attempt in (1, 2):
                            result = worker.agent_attempt(self.flow, self.root, attempt)
                            self.assertEqual(result["status"], "passed")
                            self.assertEqual(base64.b64decode(result["screenshot"]), PNG)
                        directory = Path(worker.state_dir)
                        self.assertTrue(directory.is_dir())
                    finally:
                        worker.close()
                    commands = [c.args[0] for c in run.call_args_list]
                self.assertEqual([c[1] for c in commands], ["open", "replay", "screenshot"] * 2 + ["close"])
                self.assertEqual({c[c.index("--state-dir") + 1] for c in commands}, {str(directory)})
                self.assertEqual(len({c[c.index("--session") + 1] for c in commands}), 1)
                for cmd in commands:
                    if cmd[1] == "replay":
                        self.assertIn("--maestro", cmd)
                        self.assertNotIn("--keep-session", cmd)
                        self.assertEqual(cmd[2], str(self.flow))
                self.assertFalse(directory.exists())
                self.assertEqual(worker.state_dir, "")
                self.assertEqual(self.flow.read_bytes(), original)
                self.assertEqual(approval_contract.compute_flow_bundle_digest(self.flow), digest)

    def test_foreign_or_live_claim_never_closes_or_retries(self):
        worker = self.worker()
        worker.session = "mobile-" + "a" * 32
        worker.state_dir = str(self.root / "owned")
        Path(worker.state_dir).mkdir()
        foreign = "mobile-" + "b" * 32
        cmd = ["agent-device", "open", "--session", worker.session, "--state-dir", worker.state_dir]
        for reply in (
            failure("DEVICE_IN_USE", f'Device is already in use by session "{foreign}".'),
            failure("DEVICE_IN_USE", f'Device is already in use by session "{worker.session}".',
                    reason="DEVICE_CLAIM_LIVE_OWNER"),
            failure("DEVICE_CLAIM_LIVE_OWNER", f'Session "{worker.session}" has a live owner.'),
            failure("DEVICE_IN_USE", "Device already claimed.", hint=f'Close session "{worker.session}".'),
            failure("DEVICE_IN_USE", f'Device is already in use by session "{foreign}".',
                    hint=f'Close session "{worker.session}".'),
        ):
            with self.subTest(reply=reply), patch.object(device, "run_text", return_value=reply) as run:
                result, error = worker._retry_if_orphan_claim("agent-device", cmd, worker.session, timeout=8)
                self.assertEqual(result, reply)
                self.assertEqual(error, device._agent_error(reply))
                run.assert_called_once_with(cmd, timeout=8)

        with patch.object(device, "run_text") as run:
            worker._close_agent_session(foreign, state_dir=worker.state_dir)
            worker._close_agent_session(worker.session, state_dir=str(self.root / "foreign"))
            run.assert_not_called()

    def test_only_own_orphan_session_can_be_closed_and_retried_once(self):
        worker = self.worker()
        worker.session = "mobile-" + "a" * 32
        worker.state_dir = str(self.root / "owned")
        Path(worker.state_dir).mkdir()
        session = worker.session
        cmd = ["agent-device", "open", "--session", session, "--state-dir", worker.state_dir]
        reply = failure("DEVICE_IN_USE", f'Device is already in use by session "{session}".')
        with patch.object(device, "run_text", side_effect=[reply, OK, reply]) as run:
            result, error = worker._retry_if_orphan_claim("agent-device", cmd, session, timeout=8)
        self.assertEqual(result, reply)
        self.assertIn("DEVICE_IN_USE", error)
        self.assertEqual(worker.session, session)
        self.assertEqual(run.call_args_list, [
            call(cmd, timeout=8),
            call(["agent-device", "close", "--state-dir", worker.state_dir, "--session", session, "--json"], timeout=20.0),
            call(cmd, timeout=8),
        ])

    def test_claim_failure_during_replay_does_not_capture_foreign_evidence(self):
        worker = self.worker()
        reply = failure("DEVICE_IN_USE", 'Device already claimed by another daemon.',
                        reason="DEVICE_CLAIM_LIVE_OWNER")
        with patch.object(device, "run_text", side_effect=[OK, reply, OK]) as run:
            try:
                result = worker.agent_attempt(self.flow, self.root, 1)
            finally:
                worker.close()
        self.assertEqual(result["status"], "error")
        self.assertIn("DEVICE_CLAIM_LIVE_OWNER", result["log"])
        self.assertEqual(result["screenshot"], "")
        self.assertEqual([c.args[0][1] for c in run.call_args_list], ["open", "replay", "close"])

    def test_native_replay_never_uses_unvalidated_state_dir(self):
        native = self.root / "flow.ad"
        native.write_text("snapshot\n", encoding="utf-8")
        worker = self.worker()
        foreign = self.root / "foreign"
        foreign.mkdir()

        def simulate(cmd, timeout=15):
            if cmd[1] == "replay":
                session = cmd[cmd.index("--session") + 1]
                return device.CmdOut(0, json.dumps({
                    "success": True, "data": {"hint": f"pass --state-dir {foreign} --session {session}"},
                }), "")
            if cmd[1] == "screenshot":
                Path(cmd[2]).write_bytes(PNG)
            return OK

        with patch.object(device, "run_text", side_effect=simulate) as run:
            result = worker.agent_attempt(native, self.root, 1)
            worker.close()
        self.assertEqual(result["status"], "passed")
        commands = [c.args[0] for c in run.call_args_list]
        self.assertEqual([c[1] for c in commands], ["replay", "screenshot", "close"])
        directories = {c[c.index("--state-dir") + 1] for c in commands}
        self.assertEqual(len(directories), 1)
        self.assertNotIn(str(foreign), directories)
        self.assertFalse(Path(directories.pop()).exists())
        self.assertTrue(foreign.is_dir())


class SimulatorScreenshotTests(unittest.TestCase):
    BOOTED = "A1111111-1111-1111-1111-111111111111"
    SHUTDOWN = "B2222222-2222-2222-2222-222222222222"
    PHYSICAL = "00008101-0012345678901234"

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "shot.png"
        self.scaled = self.root / "shot.scaled.png"
        self.list_result = device.CmdOut(0, json.dumps({"devices": {
            "com.apple.CoreSimulator.SimRuntime.iOS-18-0": [
                {"name": "iPhone", "udid": self.BOOTED, "state": "Booted", "isAvailable": True},
                {"name": "Other iPhone", "udid": self.SHUTDOWN, "state": "Shutdown", "isAvailable": True},
            ],
        }}), "")
        self.capture = PNG
        self.capture_result = device.CmdOut(0, "", "")

    def worker(self, serial):
        return device._DeviceWorker(
            {"agent_device": "agent-device", "xcrun": "xcrun"},
            argparse.Namespace(platform="ios", app_id="com.example"), serial,
        )

    def simulate(self, cmd, timeout=15):
        if cmd[0] == "agent-device":
            if cmd[1] == "screenshot":
                return failure("SCREENSHOT_ERROR", "capture unavailable")
            return OK
        if cmd[:4] == ["xcrun", "simctl", "list", "devices"]:
            return self.list_result
        if cmd[:3] == ["xcrun", "simctl", "io"]:
            self.assertEqual(cmd[3:5], [self.BOOTED, "screenshot"])
            if self.capture is not None:
                Path(cmd[5]).write_bytes(self.capture)
            return self.capture_result
        if cmd[0] == "sips":
            self.assertIn("--out", cmd)
            self.assertNotEqual(cmd[cmd.index("--out") - 1], cmd[-1])
            Path(cmd[-1]).write_bytes(PNG)
            return device.CmdOut(0, "", "")
        self.fail(f"unexpected command: {cmd}")

    def test_fallback_is_only_for_exact_booted_simulator(self):
        for serial in (self.BOOTED, self.SHUTDOWN, self.PHYSICAL, "booted", self.BOOTED.lower()):
            with self.subTest(serial=serial), patch.object(device, "run_text", side_effect=self.simulate) as run:
                worker = self.worker(serial)
                if serial == self.BOOTED:
                    self.assertEqual(base64.b64decode(worker._screenshot(self.path)), PNG)
                    self.assertEqual(self.path.read_bytes(), PNG)
                else:
                    with self.assertRaisesRegex(RuntimeError, "SCREENSHOT_ERROR"):
                        worker._screenshot(self.path)
                captures = [c.args[0] for c in run.call_args_list if c.args[0][:3] == ["xcrun", "simctl", "io"]]
                self.assertEqual(len(captures), int(serial == self.BOOTED))

    def test_oversized_simulator_capture_uses_derived_evidence_path(self):
        self.capture = PNG + b"x" * device.MAX_SCREENSHOT_BYTES
        worker = self.worker(self.BOOTED)
        flow = self.root / "flow.yaml"
        flow.write_text("---\n- assertVisible: Home\n", encoding="utf-8")
        with patch.object(device, "run_text", side_effect=self.simulate):
            try:
                result = worker.agent_attempt(flow, self.root, 1)
            finally:
                worker.close()
        original = self.root / "attempt-1" / "agent-device.png"
        scaled = original.with_name("agent-device.scaled.png")
        self.assertEqual(result["status"], "passed")
        self.assertEqual(original.read_bytes(), self.capture)
        self.assertEqual(scaled.read_bytes(), PNG)
        self.assertEqual(result["screenshot_path"], str(scaled))
        self.assertEqual(base64.b64decode(result["screenshot"]), PNG)

    def test_simctl_failure_or_missing_fresh_file_is_not_evidence(self):
        for capture, reply in (
            (PNG, device.CmdOut(1, "", "simulator disconnected")),
            (None, device.CmdOut(0, "", "")),
        ):
            with self.subTest(capture=capture, reply=reply):
                self.path.write_bytes(PNG)
                self.capture = capture
                self.capture_result = reply
                with patch.object(device, "run_text", side_effect=self.simulate):
                    with self.assertRaisesRegex(RuntimeError, "simctl screenshot failed"):
                        self.worker(self.BOOTED)._screenshot(self.path)


class Tier2LimitContractTests(unittest.TestCase):
    def test_tier2_limits_aligned_across_design_review_runner_and_report(self):
        import importlib.util

        skills_root = Path(__file__).resolve().parents[2]
        def load_mod(name, rel):
            spec = importlib.util.spec_from_file_location(name, skills_root / rel)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod

        design = load_mod("plugin_validate_cases", "app-test-design/scripts/validate_cases.py")
        review = load_mod("plugin_lint_cases", "app-test-review/scripts/lint_cases.py")
        report = load_mod("plugin_build_report", "app-test-report/scripts/build_report.py")

        self.assertEqual(design.MAX_CASES, 100)
        self.assertEqual(design.MAX_JSON_BYTES, 1024 * 1024)
        self.assertEqual(review.MAX_RECOMMENDED_CASES, 80)
        self.assertEqual(review.MAX_HARD_CASES, 100)
        self.assertEqual(report.MAX_REPORT_CASES, 100)
        self.assertEqual(report.MAX_MANIFEST_BYTES, 64 * 1024 * 1024)
        self.assertEqual(device.MAX_REPORT_CASES, 100)
        self.assertEqual(device.MAX_MANIFEST_BYTES, 64 * 1024 * 1024)

        sample = [
            {
                "id": f"TC-{i:03d}",
                "title": f"检查列表项 {i}",
                "priority": "P1",
                "mode": "auto",
                "requirement_ids": ["REQ-001"],
                "steps": [{"action": f"点击入口 {i}", "expected": f"展示页面 {i} 标题"}],
            }
            for i in range(1, 102)
        ]
        self.assertEqual(len(design.validate_cases(sample[:100], ["REQ-001"])), 100)
        with self.assertRaisesRegex(design.ContractError, "1 to 100"):
            design.validate_cases(sample, ["REQ-001"])

        lint_80 = review.lint_cases(sample[:80], ["REQ-001"])
        self.assertEqual(lint_80["high_count"], 0)
        self.assertFalse(any(f["code"] == "bloat_risk" for f in lint_80["findings"]))
        lint_81 = review.lint_cases(sample[:81], ["REQ-001"])
        self.assertEqual(lint_81["high_count"], 0)
        self.assertTrue(any(f["code"] == "bloat_risk" for f in lint_81["findings"]))
        lint_101 = review.lint_cases(sample, ["REQ-001"])
        self.assertGreater(lint_101["high_count"], 0)
        self.assertTrue(any(f["code"] == "exceeds_contract_limit" for f in lint_101["findings"]))

        manifest_base = {
            "project_id": "proj-1",
            "task_id": "task-1",
            "requirement_id": "REQ-001",
            "case_revision": "rev-1",
            "run_id": "run-1",
            "version_id": "ver-1",
            "digest": "a" * 64,
            "selection_digest": "b" * 64,
            "app_id": "com.example.app",
            "environment_revision": "launch-v1",
            "serial": "emulator-5554",
            "run_status": "passed",
        }
        png_b64 = base64.b64encode(PNG).decode("ascii")
        report_cases = [
            {
                "id": f"TC-{i:03d}",
                "title": f"Case {i}",
                "mode": "auto",
                "requirement_ids": ["REQ-001"],
                "status": "passed",
                "log": "ok",
                "screenshot": png_b64,
            }
            for i in range(1, 102)
        ]
        built = report.build_report({**manifest_base, "cases": report_cases[:100]})
        self.assertEqual(built["metrics"]["total"], 100)
        self.assertTrue(built["complete"])
        with self.assertRaisesRegex(report.ContractError, "1 to 100"):
            report.build_report({**manifest_base, "cases": report_cases})


if __name__ == "__main__":
    unittest.main()
