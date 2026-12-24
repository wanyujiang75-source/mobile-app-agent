"""Unit tests for universal v1.3.2 capabilities:
1. Single-read frozen approval + dual-metric full-requirement reporting & interruption honesty.
2. Complete YAML AST preflight eliminating WDA partial clicks on relational/unsupported selectors.
3. Cross-framework read-only `inspect-locators` diagnostics (iOS/Android XML, JSON, insufficient geometry).
4. Strict read-only iOS multi-certificate & provisioning profile discovery.
"""

from __future__ import annotations

import base64
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import plistlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import call, patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "app-test-report" / "scripts"))

import approval_contract
import build_report
import ios_probe
import local_device as device
import locator_diagnostics


PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
PLUGINS = ["@agent-device/maestro", "@agent-device/replay"]
OK = device.CmdOut(0, '{"success":true,"data":{}}', "")


def _failure(code: str, message: str, **details):
    return device.CmdOut(1, json.dumps({"success": False, "error": {"code": code, "message": message, "details": details}}), "")


def _cli(*argv, expected=0):
    out, err = io.StringIO(), io.StringIO()
    with patch.object(sys, "argv", ["local_device.py", *argv]), redirect_stdout(out), redirect_stderr(err):
        code = device.main()
    if code != expected:
        raise AssertionError(f"exit {code}, expected {expected}: {out.getvalue()} {err.getvalue()}")
    return json.loads(out.getvalue() or err.getvalue())


class DualMetricReportingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=HERE)))
        self.flows = self.root / "flows"
        self.out = self.root / "out"
        self.flows.mkdir()
        self.cases_path = self.root / "cases.json"
        self.review_path = self.root / "review-manifest.json"
        self.approval_path = self.root / "approval.json"
        tools = {"agent_device": "agent-device", "agent_device_plugins": PLUGINS, "adb": "adb", "maestro": "maestro"}
        self.enterContext(patch.object(device, "discover_tools", return_value=tools))
        self.enterContext(patch.object(device.time, "sleep"))
        self.wda = self.enterContext(patch.object(device, "_LocalWdaClient"))
        self.restore = self.enterContext(patch.object(device, "_restore_android_device_state"))
        self.replays = []
        self.run = self.enterContext(patch.object(device, "run_text", side_effect=self._simulate))

    def _simulate(self, args, timeout=15):
        if args[0] == "adb":
            return device.CmdOut(0, "", "")
        if len(args) > 1 and args[1] == "replay" and self.replays:
            val = self.replays.pop(0)
            if isinstance(val, BaseException):
                raise val
            return val
        if len(args) > 1 and args[1] == "screenshot":
            Path(args[2]).write_bytes(PNG)
        return OK

    def _setup_full_requirement_fixture(self):
        cases = [
            {"id": "TC-001", "title": "Core flow A", "priority": "P0", "mode": "auto", "requirement_ids": ["REQ-001"],
             "steps": [{"action": "Open home", "expected": "Home visible"}]},
            {"id": "TC-002", "title": "Shared multi-req flow B", "priority": "P0", "mode": "auto", "requirement_ids": ["REQ-001", "REQ-002"],
             "steps": [{"action": "Open profile", "expected": "Profile visible"}]},
            {"id": "TC-003", "title": "Unselected auto C", "priority": "P1", "mode": "auto", "requirement_ids": ["REQ-001"],
             "steps": [{"action": "Open settings", "expected": "Settings visible"}]},
            {"id": "TC-004", "title": "Manual check D", "priority": "P2", "mode": "manual", "requirement_ids": ["REQ-001"],
             "steps": [{"action": "Check real push", "expected": "Notification arrives"}]},
            {"id": "TC-999", "title": "Other requirement only", "priority": "P0", "mode": "auto", "requirement_ids": ["REQ-002"],
             "steps": [{"action": "Other feature", "expected": "Other screen"}]},
        ]
        self.cases_path.write_text(json.dumps(cases, ensure_ascii=False), encoding="utf-8")
        cases_digest = approval_contract.compute_file_digest(self.cases_path, "cases.json")
        review = {
            "schema": approval_contract.REVIEW_MANIFEST_SCHEMA,
            "cases_digest": cases_digest,
            "policy_version": "execution-policy-v1",
            "global_blockers": [],
            "items": [
                {"case_id": c["id"], "title": c["title"], "priority": c["priority"], "mode": c["mode"],
                 "route": "manual" if c["mode"] == "manual" else "suite",
                 "readiness": "manual" if c["mode"] == "manual" else "ready",
                 "preconditions": [], "blockers": []}
                for c in cases
            ],
        }
        self.review_path.write_text(json.dumps(review, ensure_ascii=False), encoding="utf-8")
        f1 = self.flows / "TC-001.yaml"
        f2 = self.flows / "TC-002.yaml"
        f3 = self.flows / "TC-003.yaml"
        for f in (f1, f2, f3):
            f.write_text("appId: com.example\n---\n- assertVisible: Home\n", encoding="utf-8")
        # Approve 3 cases, but we will only run 2 in the suite to test approved != selected!
        receipt = approval_contract.create_approval_receipt(
            cases_path=self.cases_path,
            review_path=self.review_path,
            selected_case_ids=["TC-001", "TC-002", "TC-003"],
            approved_by="qa-lead",
            allowed_routes=["flow", "suite"],
            flow_map={"TC-001": f1, "TC-002": f2, "TC-003": f3},
        )
        self.approval_path.write_text(json.dumps(receipt, ensure_ascii=False), encoding="utf-8")
        suite_path = self.root / "suite.json"
        suite_path.write_text(json.dumps([
            {"id": "TC-001", "title": "Drifted suite title ignored", "flow": str(f1), "requirement_id": "REQ-001"},
            {"id": "TC-002", "title": "Drifted suite title B", "flow": str(f2), "requirement_id": "REQ-001"},
        ]), encoding="utf-8")
        return suite_path, cases_digest

    def test_verify_approval_reads_cases_strictly_once_and_separates_approved_vs_requested(self):
        _, expected_digest = self._setup_full_requirement_fixture()
        flow_digests = {
            "TC-001": approval_contract.compute_flow_bundle_digest(self.flows / "TC-001.yaml"),
            "TC-002": approval_contract.compute_flow_bundle_digest(self.flows / "TC-002.yaml"),
        }
        read_calls = []
        orig_read = approval_contract.read_bounded_json

        def counted_read(path, label):
            read_calls.append((Path(path).name, label))
            return orig_read(path, label)

        with patch.object(approval_contract, "read_bounded_json", side_effect=counted_read):
            ctx = approval_contract.verify_approval(
                self.approval_path,
                requested_case_ids=["TC-001", "TC-002"],
                route="suite",
                cases_path=self.cases_path,
                requested_flow_digests=flow_digests,
            )

        cases_reads = [c for c in read_calls if c[1] == "cases.json"]
        self.assertEqual(len(cases_reads), 1, f"expected single cases.json read, got {cases_reads}")
        self.assertEqual(ctx["cases_digest"], expected_digest)
        self.assertEqual(ctx["approved_case_ids"], ["TC-001", "TC-002", "TC-003"])
        self.assertEqual(ctx["requested_case_ids"], ["TC-001", "TC-002"])
        self.assertEqual(len(ctx["cases_doc"]), 5)

    def test_partial_suite_merges_full_requirement_excludes_other_req_and_renders_dual_metrics(self):
        suite_path, cases_digest = self._setup_full_requirement_fixture()
        result = _cli(
            "run-suite", "--approval", str(self.approval_path), "--cases", str(self.cases_path),
            "--suite", str(suite_path), "--platform", "ios", "--serial", "SIM-1",
            "--app-id", "com.example", "--requirement-id", "REQ-001", "--out", str(self.out),
        )
        self.assertEqual(result["summary"]["selected"], 2)
        self.assertEqual(result["summary"]["unselected_auto"], 1)
        self.assertEqual(result["summary"]["manual"], 1)
        self.assertEqual(result["summary"]["coverage_scope"], "full_requirement")
        self.assertFalse((self.out / "manifest.partial.json").exists())

        manifest = json.loads((self.out / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["digest"], cases_digest)
        self.assertEqual(manifest["selected_case_ids"], ["TC-001", "TC-002"])
        self.assertEqual([c["id"] for c in manifest["cases"]], ["TC-001", "TC-002", "TC-003", "TC-004"])
        # Frozen title & multi-requirement refs preserved; TC-999 (REQ-002 only) NOT in denominator!
        self.assertEqual(manifest["cases"][0]["title"], "Core flow A")
        self.assertEqual(manifest["cases"][1]["requirement_ids"], ["REQ-001", "REQ-002"])
        self.assertEqual(manifest["cases"][2]["status"], "not_run")
        self.assertEqual(manifest["cases"][3]["status"], "not_run")

        report = build_report.build_report(manifest)
        self.assertTrue(report["complete"])
        self.assertEqual(report["coverage_scope"], "full_requirement")
        self.assertEqual(report["selected_case_ids"], ["TC-001", "TC-002"])
        self.assertEqual(report["metrics"]["selected"], 2)
        self.assertEqual(report["metrics"]["unselected_auto"], 1)
        self.assertEqual(report["metrics"]["automatic"], 3)
        self.assertEqual(report["metrics"]["manual"], 1)
        self.assertAlmostEqual(report["metrics"]["execution_coverage"], 2 / 3)
        self.assertFalse(report["metrics"]["full_auto_coverage"])
        html = build_report.render_html(report)
        self.assertIn("本批证据完整", html)
        self.assertIn("本批已完成 2/2 条", html)
        self.assertIn("全需求视图", html)
        self.assertIn("未选跑 1", html)

    def test_interrupted_suite_marks_unexecuted_selected_interrupted_and_report_rejects_forgery(self):
        suite_path, _ = self._setup_full_requirement_fixture()
        self.replays = [OK, KeyboardInterrupt("ctrl-c")]
        with self.assertRaises(KeyboardInterrupt):
            _cli(
                "run-suite", "--approval", str(self.approval_path), "--cases", str(self.cases_path),
                "--suite", str(suite_path), "--platform", "ios", "--serial", "SIM-1",
                "--app-id", "com.example", "--requirement-id", "REQ-001", "--out", str(self.out),
            )
        manifest = json.loads((self.out / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["run_status"], "interrupted")
        by_id = {c["id"]: c for c in manifest["cases"]}
        self.assertEqual(by_id["TC-001"]["status"], "passed")
        self.assertEqual(by_id["TC-002"]["status"], "interrupted")
        self.assertEqual(by_id["TC-003"]["status"], "not_run")
        self.assertEqual(by_id["TC-004"]["status"], "not_run")

        report = build_report.build_report(manifest)
        self.assertFalse(report["complete"])

        # Forgery checks:
        forged_status = {**manifest, "run_status": "passed"}
        with self.assertRaisesRegex(build_report.ContractError, "contradicts"):
            build_report.build_report(forged_status)

        forged_sel = {**manifest, "selection_digest": "0" * 64}
        with self.assertRaisesRegex(build_report.ContractError, "selection_digest"):
            build_report.build_report(forged_sel)


class ScreenshotScalingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "screenshot.png"
        self.scaled = self.root / "screenshot.scaled.png"
        self.oversized = PNG + b"x" * device.MAX_SCREENSHOT_BYTES

    def test_at_size_limit_encodes_directly_even_without_a_capture_file(self):
        encoded = base64.b64encode(PNG).decode("ascii")
        with patch.object(device, "MAX_SCREENSHOT_BYTES", len(PNG)), patch.object(device, "run_text") as run:
            self.assertEqual(device._encode_png_with_scale(PNG, self.path), (encoded, self.path))
            self.assertFalse(self.path.exists())
            self.path.write_bytes(PNG)
            self.assertEqual(device._encode_png_file(self.path), (encoded, self.path))
        run.assert_not_called()

    def test_retries_oversized_and_invalid_scaling_outputs_without_touching_original(self):
        self.path.write_bytes(self.oversized)
        outputs = {"1280": self.oversized, "800": b"invalid PNG", "640": PNG}

        def simulate(cmd, timeout):
            Path(cmd[-1]).write_bytes(outputs[cmd[2]])
            return OK

        with patch.object(device, "run_text", side_effect=simulate) as run:
            encoded, path = device._encode_png_file(self.path)
        self.assertEqual(run.call_args_list, [
            call(["sips", "-Z", dim, str(self.path), "--out", str(self.scaled)], timeout=20.0)
            for dim in ("1280", "800", "640")
        ])
        self.assertEqual(path, self.scaled)
        self.assertEqual(base64.b64decode(encoded), PNG)
        self.assertEqual(self.scaled.read_bytes(), PNG)
        self.assertEqual(self.path.read_bytes(), self.oversized)

    def test_scaling_failure_does_not_use_stale_derived_file(self):
        self.path.write_bytes(self.oversized)
        self.scaled.write_bytes(PNG)
        failures = [device.CmdOut(127, "", "sips not found"), OK, device.CmdOut(124, "", "timed out")]
        with patch.object(device, "run_text", side_effect=failures) as run:
            with self.assertRaisesRegex(ValueError, "^empty or oversized screenshot$"):
                device._encode_png_with_scale(self.oversized, self.path)
        self.assertEqual(run.call_count, 3)
        self.assertFalse(self.scaled.exists())
        self.assertEqual(self.path.read_bytes(), self.oversized)

    def test_android_attempt_attributes_scaled_screenshot_from_bytes_only_capture(self):
        for attempt, status in enumerate(("passed", "failed"), 1):
            with self.subTest(status=status):
                original = self.root / f"attempt-{attempt}" / "screenshot.png"
                scaled = original.with_name("screenshot.scaled.png")

                def simulate(cmd, timeout):
                    if cmd[0] == "sips":
                        self.assertEqual(cmd, ["sips", "-Z", "1280", str(original), "--out", str(scaled)])
                        self.assertEqual(original.read_bytes(), self.oversized)
                        scaled.write_bytes(PNG)
                    if cmd[0] == "maestro" and status == "failed":
                        return device.CmdOut(1, "", "assertion failed")
                    return OK

                with (
                    patch.object(device, "capture_android_png", return_value=self.oversized),
                    patch.object(device, "run_text", side_effect=simulate),
                    patch.object(device.time, "sleep"),
                ):
                    result = device._run_android_attempt(
                        {"adb": "adb", "maestro": "maestro"}, "android-1", "com.example",
                        self.root / "flow.yaml", self.root, attempt, skip_driver_reinstall=False,
                    )
                self.assertEqual(result["status"], status)
                self.assertEqual(result["screenshot_path"], str(scaled), result["log"])
                self.assertEqual(base64.b64decode(result["screenshot"]), scaled.read_bytes())
                self.assertEqual(original.read_bytes(), self.oversized)


class YamlAstPreflightTests(unittest.TestCase):
    def test_wda_ast_preflight_rejects_relational_selectors_before_any_click_or_relaunch(self):
        relational_yaml = (
            "appId: com.example\n---\n"
            "- tapOn:\n"
            "    text: Confirm\n"
            "    below:\n"
            "      text: Header\n"
        )
        with self.assertRaisesRegex(ValueError, "unsupported WDA field"):
            device._parse_wda_yaml_steps(relational_yaml)

        # Direct legacy attempt MUST NOT call wda.relaunch() or click!
        wda = unittest.mock.MagicMock()
        with tempfile.TemporaryDirectory(dir=HERE) as tmp:
            res = device._run_ios_attempt(wda, relational_yaml, Path(tmp), 1)
        self.assertEqual(res["status"], "error")
        self.assertIn("unsupported WDA field", res["log"])
        wda.relaunch.assert_not_called()
        wda.find_elements.assert_not_called()
        wda._req.assert_not_called()

    def test_wda_ast_preflight_rejects_negative_index_hooks_and_runflow(self):
        for bad in (
            "appId: com.example\nonFlowStart:\n  - tapOn: A\n---\n- assertVisible: Home\n",
            "---\n- tapOn:\n    text: Save\n    index: -1\n",
            "---\n- runFlow: child.yaml\n",
            "---\n- launchApp:\n    clearState: true\n",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    device._parse_wda_yaml_steps(bad)

    def test_ios_auto_fallback_blocks_incompatible_yaml_without_connecting_wda(self):
        with tempfile.TemporaryDirectory(dir=HERE) as tmp:
            root = Path(tmp)
            flow_path = root / "TC-REL.yaml"
            flow_path.write_text(
                "appId: com.example\n---\n- tapOn:\n    text: Confirm\n    below:\n      text: Target\n",
                encoding="utf-8",
            )
            tools = {"agent_device": "agent-device", "agent_device_plugins": PLUGINS}
            flow = device._Flow.load(flow_path, "auto", tools, platform="ios")
            self.assertEqual(flow.engine, "agent-device")
            args = type("Args", (), {"platform": "ios", "app_id": "com.example", "engine": "auto", "repro": True, "wda_url": "", "team_id": ""})()
            worker = device._DeviceWorker(tools, args, "SIM-1")
            with (
                patch.object(worker, "agent_attempt", return_value={"status": "error", "log": "UNSUPPORTED_OPERATION", "screenshot": "", "unsupported": True}),
                patch.object(worker, "legacy_attempt") as legacy_mock,
            ):
                rec, _, engine = device._execute_single_case(
                    worker, case_id="TC-REL", title="Rel", requirement_id="REQ-1", flow=flow, out_dir=root / "out"
                )
            self.assertEqual(rec["status"], "error")
            self.assertEqual(engine, "legacy")
            self.assertIn("[engine-fallback: agent-device -> legacy]", rec["log"])
            self.assertIn("unsupported WDA field", rec["log"])
            legacy_mock.assert_not_called()


class LocatorDiagnosticsTests(unittest.TestCase):
    def test_detects_flutter_ios_container_shadowing_and_recommends_relational_selector(self):
        snapshot = {
            "viewport": {"width": 402, "height": 874},
            "nodes": [
                {"role": "XCUIElementTypeApplication", "label": "", "rect": {"x": 0, "y": 0, "width": 402, "height": 874}},
                {"role": "XCUIElementTypeOther", "label": "Confirm", "parentIndex": 0, "rect": {"x": 0, "y": 0, "width": 402, "height": 874}},
                {"role": "XCUIElementTypeStaticText", "label": "Edit Languages", "parentIndex": 1, "rect": {"x": 20, "y": 100, "width": 200, "height": 30}},
                {"role": "XCUIElementTypeButton", "label": "Confirm", "parentIndex": 1, "rect": {"x": 40, "y": 150, "width": 120, "height": 44}},
            ],
        }
        diag = locator_diagnostics.analyze_ui_snapshot(json_doc=snapshot)
        self.assertEqual(diag["input_quality"], "complete_geometry")
        self.assertEqual(diag["summary"]["container_shadowing_count"], 1)
        self.assertEqual(diag["summary"]["duplicate_label_count"], 1)
        shadow = diag["container_shadowing"][0]
        self.assertTrue(shadow["advisory_only"])
        self.assertEqual(shadow["container_role"], "XCUIElementTypeOther")
        recs = diag["duplicate_labels"][0]["recommendations"]
        self.assertTrue(any(r["strategy"] == "relational_selector" and r["relation"] == "below" and r["wda_compatible"] is False for r in recs))

    def test_detects_android_xml_duplicates_and_regex_metacharacters(self):
        xml = """<?xml version='1.0' encoding='UTF-8'?>
        <hierarchy>
          <node class="android.widget.FrameLayout" bounds="[0,0][1080,2400]" text="" content-desc="">
            <node class="android.widget.TextView" bounds="[40,200][400,260]" text="Section A" content-desc="" clickable="false"/>
            <node class="android.widget.Button" bounds="[40,300][300,400]" text="Add (+1)" resource-id="com.app:id/add_a" clickable="true"/>
            <node class="android.widget.Button" bounds="[40,900][300,1000]" text="Add (+1)" resource-id="" clickable="true"/>
          </node>
        </hierarchy>"""
        diag = locator_diagnostics.analyze_ui_snapshot(raw_text=xml)
        self.assertEqual(diag["input_quality"], "complete_geometry")
        self.assertEqual(diag["summary"]["duplicate_label_count"], 1)
        dup = diag["duplicate_labels"][0]
        self.assertTrue(dup["regex_metacharacters"])
        self.assertTrue(any(r["strategy"] == "unique_id" and r["selector"] == {"id": "com.app:id/add_a"} for r in dup["recommendations"]))

    def test_compact_tree_without_geometry_reports_insufficient_geometry(self):
        compact = [
            {"role": "Button", "text": "Save"},
            {"role": "Other", "text": "Save"},
        ]
        diag = locator_diagnostics.analyze_ui_snapshot(json_doc=compact)
        self.assertEqual(diag["input_quality"], "insufficient_geometry")
        self.assertEqual(diag["summary"]["duplicate_label_count"], 1)
        self.assertEqual(diag["summary"]["container_shadowing_count"], 0)
        self.assertEqual(diag["summary"]["ambiguous_locator_count"], 1)

    def test_cli_inspect_locators_reads_file_and_writes_output(self):
        with tempfile.TemporaryDirectory(dir=HERE) as tmp:
            inp = Path(tmp) / "snap.json"
            out = Path(tmp) / "diag.json"
            inp.write_text(json.dumps({"nodes": [{"role": "Button", "label": "OK"}]}), encoding="utf-8")
            res = _cli("inspect-locators", "--input", str(inp), "--out", str(out))
            self.assertTrue(res["ok"])
            self.assertTrue(out.is_file())


class IosProfileInspectionTests(unittest.TestCase):
    def test_discover_signing_identities_preserves_multiple_certs_under_same_team(self):
        sha1_a = "A" * 40
        sha1_b = "B" * 40
        find_id_out = (
            f'  1) {sha1_a} "Apple Development: Alice (MEMBER0001)"\n'
            f'  2) {sha1_b} "Apple Development: Bob (MEMBER0002)"\n'
        )
        with (
            patch.object(ios_probe.shutil, "which", return_value="/usr/bin/security"),
            patch.object(ios_probe.os.path, "isfile", return_value=True),
            patch.object(ios_probe, "_certificate_teams", return_value={sha1_a: "TEAM123456", sha1_b: "TEAM123456"}),
        ):
            identities = ios_probe.discover_signing_identities(
                lambda cmd, timeout=4.0: device.CmdOut(0, find_id_out, "")
            )
        self.assertEqual(len(identities), 2)
        self.assertEqual({i["sha1"] for i in identities}, {sha1_a, sha1_b})
        self.assertTrue(all(i["team_id"] == "TEAM123456" and i["team_verified"] for i in identities))

    def test_parse_provisioning_profile_validates_team_prefix_udid_and_rejects_enterprise_or_expired(self):
        cert_der = b"fake-der-certificate-bytes"
        cert_sha1 = hashlib.sha1(cert_der).hexdigest().upper()
        identities = [{"sha1": cert_sha1, "team_id": "TEAM123456", "team_verified": True, "name": "Apple Development: Dev"}]
        future = datetime.now(timezone.utc) + timedelta(days=90)
        past = datetime.now(timezone.utc) - timedelta(days=1)

        base_plist = {
            "UUID": "11111111-2222-3333-4444-555555555555",
            "Name": "Team Wildcard Dev",
            "Platform": ["iOS"],
            "TeamIdentifier": ["TEAM123456"],
            "ExpirationDate": future,
            "ProvisionedDevices": ["00008110-00096D8C0C11801E"],
            "DeveloperCertificates": [cert_der],
            "Entitlements": {
                "application-identifier": "PREFIX9999.*",
                "com.apple.developer.team-identifier": "TEAM123456",
                "get-task-allow": True,
            },
        }
        good = ios_probe.parse_provisioning_profile_plist(
            plistlib.dumps(base_plist), udid="00008110-00096D8C0C11801E", identities=identities
        )
        self.assertTrue(good["usable_for_dev_signing"])
        self.assertEqual(good["team_id"], "TEAM123456")
        self.assertEqual(good["app_id_prefix"], "PREFIX9999")
        self.assertEqual(good["bundle_pattern"], "*")
        self.assertTrue(good["is_wildcard"])
        self.assertEqual(good["revocation_status"], "revocation_unknown")

        # Enterprise ProvisionsAllDevices=True MUST be rejected
        ent = ios_probe.parse_provisioning_profile_plist(
            plistlib.dumps({**base_plist, "ProvisionsAllDevices": True}),
            udid="00008110-00096D8C0C11801E", identities=identities,
        )
        self.assertFalse(ent["usable_for_dev_signing"])
        self.assertIn("enterprise_provisions_all_devices", ent["unusable_reasons"])

        # Expired profile MUST be rejected
        exp = ios_probe.parse_provisioning_profile_plist(
            plistlib.dumps({**base_plist, "ExpirationDate": past}),
            udid="00008110-00096D8C0C11801E", identities=identities,
        )
        self.assertFalse(exp["usable_for_dev_signing"])
        self.assertIn("expired", exp["unusable_reasons"])

        # Unprovisioned UDID MUST be rejected
        miss = ios_probe.parse_provisioning_profile_plist(
            plistlib.dumps(base_plist), udid="00008110-OTHERDEVICE", identities=identities
        )
        self.assertFalse(miss["usable_for_dev_signing"])
        self.assertIn("udid_not_provisioned", miss["unusable_reasons"])

        readiness_ok = ios_probe.summarize_device_signing_readiness("00008110-00096D8C0C11801E", identities, [good])
        self.assertEqual(readiness_ok["status"], "manual_wildcard_ready")
        readiness_miss = ios_probe.summarize_device_signing_readiness("00008110-OTHERDEVICE", identities, [good])
        self.assertEqual(readiness_miss["status"], "missing_device_udid")


if __name__ == "__main__":
    unittest.main()
