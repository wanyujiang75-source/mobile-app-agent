"""Offline CLI tests: simulate device tools, but use real flows, PNGs and reports."""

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


class AndroidFailureTests(unittest.TestCase):
    def test_timeout_retains_bounded_partial_output(self):
        for stdout, stderr, expected_out, expected_err in (
            (b"x" * 4000 + b"\xff", "y" * 4001, "x" * 3999 + "�", "y" * 4000 + "\n"),
            ("last step", b"\xff", "last step", "�\n"),
            (None, None, "", ""),
        ):
            with self.subTest(stderr_type=type(stderr)):
                error = subprocess.TimeoutExpired(["maestro"], 180, output=stdout, stderr=stderr)
                with patch.object(subprocess, "run", side_effect=error):
                    self.assertEqual(device.run_text(["maestro"], 180),
                                     device.CmdOut(124, expected_out, expected_err + "command timed out after 180s"))

    def test_diagnosis_priority_and_warning_filter(self):
        examples = {
            "script_syntax": "Parsing Failed\nUNAVAILABLE",
            "evidence_missing": "No attributable failed screenshot\nUNAVAILABLE",
            "transient_infra": "WDA request GET /source failed: command timed out",
            "timeout_unknown": "FAIL assertVisible\nTimeoutExpired",
            "business_assertion": "Element not found\nwait_deadline_exceeded",
            "locator_or_interaction": "FAIL tapOn target missing",
            "unknown": "Warning: Element not found: is not visible\nTap on (Optional) ... WARNED",
        }
        self.assertEqual(set(examples), device.DIAGNOSIS_KINDS)
        for kind, log in examples.items():
            with self.subTest(kind=kind):
                self.assertEqual(device._diagnose_failure("error", log), kind)
                self.assertEqual(device._diagnose_failure("passed", log), "")


    def test_infrastructure_takes_priority_over_assertions(self):
        for error in (
            "Parsing Failed", "command timed out after 180.0s", "TimeoutExpired",
            "io.grpc.StatusRuntimeException", "UNAVAILABLE: connection closed",
            "Command failed (tcp:7001): closed", "Command failed (host:transport:D1): closed",
            "error: device 'D1' not found", "adb server is out of date",
            "unable to connect", "No space left on device",
        ):
            with self.subTest(error=error):
                log = f'Assert that "Home" is visible... FAILED\n{error}'
                self.assertEqual(device._classify_android_failure(log), "error")

    def test_optional_warnings_and_generic_failures_are_not_assertions(self):
        for log in (
            "  Warning: Element not found: Text matching regex: 稍后",
            'Tap on (Optional) "稍后"... WARNED', "  WARNED Element not found",
            'Tap on (Optional) "稍后"... FAILED', "Warning: Element not found: is not visible",
            'Assert that "Home" is not visible... COMPLETED', "Command failed", "Failed", "",
        ):
            with self.subTest(log=log):
                self.assertEqual(device._classify_android_failure(log), "error")

    def test_genuine_failures_survive_optional_warning_filter(self):
        for failure_line in (
            'Assertion is false: "Home" is visible', "Assertion 'Home' failed",
            'Assert that "Home" is not visible... FAILED', 'Tap on "确认"... FAILED',
            "Scroll until visible... FAILED", "Input text 123... FAILED",
            "Element not found: Text matching regex: 确认", "Home is not visible",
            "Home is visible... FAILED",
        ):
            with self.subTest(line=failure_line):
                log = f"Warning: Element not found: 稍后\n{failure_line}"
                self.assertEqual(device._classify_android_failure(log), "failed")


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=HERE)))
        self.flows, self.out = self.root / "flows", self.root / "out"
        self.flows.mkdir()
        tools = {"agent_device": "agent-device", "agent_device_plugins": PLUGINS, "adb": "adb", "maestro": "maestro"}
        self.enterContext(patch.object(device, "discover_tools", return_value=tools))
        self.enterContext(patch.object(device.time, "sleep"))
        self.wda = self.enterContext(patch.object(device, "_LocalWdaClient"))
        self.wda.return_value.find_elements.return_value = ["anchor"]
        self.wda.return_value.screenshot.return_value = PNG
        self.wda.return_value.udid = "D1"
        self.wda.return_value.session_id = "active"
        self.wda.return_value.source.return_value = '<XCUIElementTypeButton visible="true" label="Home"/>'
        self.restore = self.enterContext(patch.object(device, "_restore_android_device_state"))
        self.adb_shot = self.enterContext(patch.object(device, "capture_android_png", return_value=PNG))
        self.run = self.enterContext(patch.object(device, "run_text", side_effect=self.simulate))
        self.replays = []
        self.shots = []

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
        return cli(*args, "--platform", platform, "--serial", "D1", "--app-id", "com.example",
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
        for name in ("A.yaml", "B.yaml", "C.yaml", "D.yaml"):
            self.flow(name)
        cli("run-suite", "--flows-dir", str(self.flows), "--platform", "ios", "--serials", "D1,D2",
            "--app-id", "com.example", "--out", str(self.out))
        sessions = {}
        for cmd in self.commands():
            session = cmd[cmd.index("--session") + 1]
            sessions.setdefault(session, []).append(cmd)
        self.assertEqual(len(sessions), 2)
        devices = set()
        for cmds in sessions.values():
            self.assertEqual([cmd[1] for cmd in cmds], ["open", "replay", "screenshot"] * 2 + ["close"])
            selectors = {cmd[cmd.index("--udid") + 1] for cmd in cmds if "--udid" in cmd}
            self.assertEqual(len(selectors), 1)
            devices.update(selectors)
        self.assertEqual(devices, {"D1", "D2"})

    def test_lost_session_does_not_poison_the_next_case(self):
        self.flow("A.yaml")
        self.flow("B.yaml")
        self.replays = [failure("SESSION_LOST", "daemon stopped"), OK]
        _, cases = self.suite("--error-retries", "0", expected=1)
        self.assertEqual([c["status"] for c in cases], ["error", "passed"])
        self.assertEqual([c[1] for c in self.commands() if c[1] != "screenshot"],
                         ["open", "replay", "open", "replay", "close"])

    def test_agent_recovers_on_same_engine_with_new_session(self):
        self.flow("A.yaml")
        self.replays = [failure("SESSION_LOST", "daemon stopped"), OK]
        summary, cases = self.suite("--error-retries", "1")
        self.assertEqual(summary["engines_used"], ["agent-device"])
        self.assertEqual(summary["needs_diagnosis"], [])
        self.assertEqual(cases[0]["status"], "passed")
        self.assertNotIn("diagnosis", cases[0])
        self.assertIn("[Recovery: agent-session-reset] [Attempt 2 (error-retry): passed]", cases[0]["log"])
        opens = [cmd for cmd in self.commands() if cmd[1] == "open"]
        self.assertEqual(len({cmd[cmd.index("--session") + 1] for cmd in opens}), 2)
        self.wda.assert_not_called()

    def test_recovery_then_reproduction_uses_actual_attempt_numbers(self):
        self.replays = [failure("DEVICE_IN_USE", "busy"), ASSERTION, ASSERTION]
        result = self.execute("run-flow", "--flow", self.flow("A.yaml"), expected=1)["result"]
        self.assertEqual(result["defect_label"], "confirmed_defect")
        self.assertEqual(result["reproduction_attempts"], 2)
        self.assertIn("[Attempt 2: failed] [Attempt 3: failed]", result["log"])
        self.assertIn("attempt-2", result["screenshot_path"])
        self.assertEqual([cmd[1] for cmd in self.commands()].count("close"), 2)

    def test_recovery_guard_rejects_missing_retry_screenshot(self):
        self.replays = [failure("SESSION_LOST", "daemon stopped"), ASSERTION, OK]
        self.shots = [OK, failure("SCREENSHOT_ERROR", "capture unavailable")]
        result = self.execute("run-flow", "--flow", self.flow("A.yaml"), expected=1)["result"]
        self.assertEqual(result["diagnosis"], "evidence_missing")
        self.assertEqual(result["status"], "error")
        self.assertFalse(result["has_screenshot"])
        self.assertEqual(result["screenshot_path"], "")
        self.assertEqual(len(self.replays), 1)

    def test_recovery_limit_and_no_capability_fallback_on_retry(self):
        self.replays = [failure("DEVICE_IN_USE", "busy")] * 2 + [failure("REPLAY_ERROR", "unsupported command")]
        result = self.execute("run-flow", "--error-retries", "2", "--flow", self.flow("A.yaml"),
                              expected=1)["result"]
        self.assertEqual(result["log"].count("[Recovery: agent-session-reset]"), 2)
        self.assertEqual(result["diagnosis"], "unknown")
        self.wda.assert_not_called()

    def test_android_recovery_reinstalls_driver(self):
        replies = [device.CmdOut(1, "UNAVAILABLE", ""), OK]

        def simulate(args, timeout=15):
            return replies.pop(0) if args[0] == "maestro" else self.simulate(args, timeout)

        self.run.side_effect = simulate
        with patch.object(device, "android_maestro_driver_ready", return_value=True):
            result = self.execute("run-flow", "--flow", self.flow("A.yaml"), platform="android")["result"]
        first, second = self.commands("maestro")
        self.assertIn("--no-reinstall-driver", first)
        self.assertIn("--no-reinstall-driver", second)
        self.assertTrue(result["skip_driver_reinstall"])
        self.assertIn("android-driver-reset", result["log"])
        stops = [cmd[-1] for cmd in self.commands("adb") if "force-stop" in cmd]
        self.assertEqual(stops[3:6], ["dev.mobile.maestro.test", "dev.mobile.maestro", "com.example"])

    def test_android_driver_recovery_reinstalls_only_when_package_missing(self):
        replies = [device.CmdOut(1, "UNAVAILABLE: transport closed", ""), OK]

        def simulate(args, timeout=15):
            return replies.pop(0) if args[0] == "maestro" else self.simulate(args, timeout)

        self.run.side_effect = simulate
        with patch.object(device, "android_maestro_driver_ready", side_effect=[True, False]):
            result = self.execute("run-flow", "--flow", self.flow("A.yaml"), platform="android")["result"]
        first, second = self.commands("maestro")
        self.assertIn("--no-reinstall-driver", first)
        self.assertNotIn("--no-reinstall-driver", second)
        self.assertFalse(result["skip_driver_reinstall"])

    def test_maestro_unavailable_hint_is_not_misclassified_as_transient_infra(self):
        log = (
            'Assert that "艾玛·弗罗斯特" is visible... FAILED\n'
            'Assertion is false: "艾玛·弗罗斯特" is visible\n'
            'Possible causes:\n'
            '- Element may be temporarily unavailable due to loading state\n'
        )
        self.assertEqual(device._diagnose_failure("failed", log), "business_assertion")
        self.assertEqual(device._classify_android_failure(log), "failed")

    def test_wda_recovery_reconnects(self):
        self.wda.return_value.relaunch.side_effect = [RuntimeError("WDA error: stale session"), None]
        result = self.execute("run-flow", "--engine", "legacy", "--flow", self.flow("A.yaml"))["result"]
        self.assertEqual(self.wda.call_count, 2)
        self.assertEqual(self.wda.return_value.close.call_count, 2)
        self.assertIn("ios-wda-reconnect", result["log"])

    def test_syntax_and_timeout_do_not_retry(self):
        for log, kind in [("Parsing Failed", "script_syntax"), ("command timed out", "timeout_unknown")]:
            with self.subTest(kind=kind):
                self.replays = [device.CmdOut(124, "step 4", log), OK]
                result = self.execute("run-flow", "--flow", self.flow("A.yaml"), expected=1)["result"]
                self.assertEqual(result["diagnosis"], kind)
                self.assertTrue(result["needs_diagnosis"])
                self.assertEqual(len(self.replays), 1)

    def test_locator_failure_keeps_first_evidence_and_portable_manifest(self):
        self.flow("A.yaml", "---\n- tapOn: Missing\n")
        self.wda.return_value.find_elements.return_value = []
        summary, cases = self.suite("--engine", "legacy", expected=1)
        case = cases[0]
        self.assertEqual(case["status"], "failed")
        self.assertEqual(case["diagnosis"], "locator_or_interaction")
        self.assertTrue(case["needs_diagnosis"])
        self.assertFalse({"defect_label", "reproduction_status", "reproduction_attempts", "failure_ui_path"} & case.keys())
        self.wda.return_value.relaunch.assert_called_once()
        self.assertLessEqual(self.wda.return_value.source.call_args.kwargs["timeout"], 4.0)
        entry, = summary["needs_diagnosis"]
        self.assertEqual(Path(entry["screenshot_path"]).read_bytes(), PNG)
        tree = json.loads(Path(entry["failure_ui_path"]).read_text())
        self.assertEqual(tree["nodes"][0]["label"], "Home")
        self.assertEqual(tree["platform"], "ios")
        self.assertEqual(json.loads((self.out / "A/A_result.json").read_text()), case)

    def test_inconclusive_reproduction_preserves_original_failure(self):
        self.replays = [failure("ASSERTION_FAILED", "wait timed out"), failure("SESSION_LOST", "daemon stopped")]
        result = self.execute("run-flow", "--flow", self.flow("A.yaml"), expected=1)["result"]
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["diagnosis"], "business_assertion")
        self.assertEqual(result["reproduction_status"], "inconclusive")
        self.assertEqual(result["defect_label"], "pending_confirmation")
        self.assertEqual(result["reproduction_attempts"], 2)
        self.assertTrue(result["needs_diagnosis"])
        self.assertIn("attempt-1", result["screenshot_path"])
        self.assertNotIn("[Recovery:", result["log"])

    def test_android_snapshot_order_unique_path_and_timeout(self):
        events = []
        paths = []

        def simulate(args, timeout=15):
            if args[0] == "maestro":
                return device.CmdOut(1, 'Tap on "Home"... FAILED', "")
            if "force-stop" in args:
                events.append(args[-1])
            if "uiautomator" in args:
                events.append("dump")
                paths.append(args[-1])
                self.assertLessEqual(timeout, 5.0)
                return device.CmdOut(124, "", "timeout") if len(paths) == 2 else OK
            if "cat" in args:
                events.append("cat")
                return device.CmdOut(0, '<node text="Home"/>', "")
            if "rm" in args:
                events.append("rm")
            return OK

        self.run.side_effect = simulate
        self.restore.side_effect = lambda *args: events.append("restore")
        for expected in ("ok", "timeout"):
            result = self.execute("run-flow", "--flow", self.flow("A.yaml"), platform="android", expected=1)["result"]
            tree = json.loads(Path(result["failure_ui_path"]).read_text())
            self.assertEqual(tree["capture_status"], expected)
            self.assertEqual(tree["node_count"], int(expected == "ok"))
            self.assertEqual(result["status"], "failed")
        self.assertEqual(events, ["com.example", "dev.mobile.maestro.test", "dev.mobile.maestro",
                                  "dump", "cat", "rm", "restore", "com.example", "dev.mobile.maestro.test",
                                  "dev.mobile.maestro", "dump", "restore"])
        self.assertNotEqual(*paths)
        self.assertRegex(paths[0], r"^/sdcard/mqa_fail_\d+_[a-f0-9]{8}\.xml$")

    def test_snapshot_budget_exhaustion_skips_cat_and_cleanup(self):
        now = 0.0

        def dump(args, timeout):
            nonlocal now
            now = 5.0
            return OK

        self.run.side_effect = dump
        with patch.object(device.time, "monotonic", side_effect=lambda: now):
            path = device._capture_failure_ui_snapshot(self.root, serial="D1", adb="adb")
        self.assertEqual(json.loads(Path(path).read_text())["capture_status"], "timeout")
        self.assertEqual(len(self.commands("adb")), 1)

    def test_snapshot_empty_unavailable_and_truncation(self):
        wda = self.wda.return_value
        for source, expected in (("<root/>", "empty"), (RuntimeError("offline"), "unavailable"),
                                 ("<root>" + '<node visible="true" label="Home"/>' * 181 + "</root>", "ok")):
            with self.subTest(expected=expected):
                wda.source.side_effect = [source]
                path = device._capture_failure_ui_snapshot(self.root, serial="D1", wda=wda)
                tree = json.loads(Path(path).read_text())
                self.assertEqual(tree["capture_status"], expected)
                self.assertEqual(tree["truncated"], expected == "ok")
                self.assertEqual(tree["node_count"], 180 if expected == "ok" else 0)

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
        state_dir = "/tmp/agent-device-replay-daemon-abc123"
        self.replays = [device.CmdOut(0, json.dumps({
            "success": True,
            "data": {"hint": f"pass --state-dir {state_dir} --session X on your next command"},
        }), "")]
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
                result = self.execute("run-flow", "--engine", engine, "--error-retries", "0",
                                      "--flow", self.flow(name), expected=1)["result"]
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

    def test_android_maestro_error_does_not_trigger_reproduction(self):
        log = "Warning: Element not found: 稍后\nParsing Failed"
        self.run.side_effect = lambda args, timeout=15: (
            device.CmdOut(1, log, "") if args[0] == "maestro" else OK
        )
        result = self.execute("run-flow", "--flow", self.flow("A.yaml"), platform="android", expected=1)["result"]
        self.assertEqual(len(self.commands("maestro")), 1)
        self.assertEqual(result["status"], "error")
        self.assertNotIn("defect_label", result)
        self.assertIn(log, result["log"])

    def test_android_uses_full_maestro_output_before_log_truncation(self):
        log = "Parsing Failed\n" + "x" * 7000 + '\nAssert that "Home" is visible... FAILED'
        self.run.side_effect = lambda args, timeout=15: (
            device.CmdOut(1, log, "") if args[0] == "maestro" else OK
        )
        result = self.execute("run-flow", "--flow", self.flow("A.yaml"), platform="android", expected=1)["result"]
        self.assertEqual(result["status"], "error")
        self.assertEqual(len(self.commands("maestro")), 1)
        self.assertEqual(result["diagnosis"], "script_syntax")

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
        self.assertEqual(cases[0]["diagnosis"], "evidence_missing")
        self.assertEqual(len(self.replays), 1)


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

        self.assertIsNone(design.MAX_CASES)
        self.assertEqual(design.MAX_JSON_BYTES, 16 * 1024 * 1024)
        self.assertIsNone(review.MAX_RECOMMENDED_CASES)
        self.assertIsNone(review.MAX_HARD_CASES)
        self.assertIsNone(report.MAX_REPORT_CASES)
        self.assertEqual(report.MAX_MANIFEST_BYTES, 512 * 1024 * 1024)
        self.assertIsNone(device.MAX_REPORT_CASES)
        self.assertEqual(device.MAX_MANIFEST_BYTES, 512 * 1024 * 1024)

        sample = [
            {
                "id": f"TC-{i:03d}",
                "title": f"在模块{i}页面点击对应入口并验证结果卡片展示正常状态",
                "priority": "P1",
                "mode": "auto",
                "requirement_ids": ["REQ-001"],
                "steps": [{"action": f"点击入口 {i}", "expected": f"展示页面 {i} 标题"}],
            }
            for i in range(1, 151)
        ]
        self.assertEqual(len(design.validate_cases(sample, ["REQ-001"])), 150)

        lint_150 = review.lint_cases(sample, ["REQ-001"])
        self.assertEqual(lint_150["high_count"], 0)
        self.assertFalse(any(f["code"] in {"bloat_risk", "exceeds_contract_limit"} for f in lint_150["findings"]))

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
            for i in range(1, 151)
        ]
        built = report.build_report({**manifest_base, "cases": report_cases})
        self.assertEqual(built["metrics"]["total"], 150)
        self.assertTrue(built["complete"])


if __name__ == "__main__":
    unittest.main()
