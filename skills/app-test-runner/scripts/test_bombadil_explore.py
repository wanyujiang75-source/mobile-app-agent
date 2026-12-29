#!/usr/bin/env python3
"""Unit & real-Bombadil integration tests for Bombadil external mobile exploration."""

from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
REPORT_SCRIPTS = HERE.parents[1] / "app-test-report" / "scripts"
for p in (HERE, REPORT_SCRIPTS):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import bombadil_mobile_driver as drv
import build_report as br
import explore_fuzz as ef

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


class BombadilDriverUnitTests(unittest.TestCase):
    def test_protocol_v0_ndjson_and_raw_binary_blob_framing(self):
        buf = io.BytesIO()
        drv.write_protocol_message(
            buf,
            {"type": "state", "state": {"ok": True}, "settled": True},
            blob_bytes=PNG_1X1,
        )
        raw = buf.getvalue()
        nl = raw.index(b"\n")
        header = json.loads(raw[:nl].decode("utf-8"))
        self.assertEqual(header["type"], "state")
        self.assertEqual(header["blobs"], [{"name": "screenshot", "media_type": "image/png", "bytes": len(PNG_1X1)}])
        self.assertEqual(raw[nl + 1:], PNG_1X1)

    def test_normalize_snapshot_filters_denied_actions_and_preserves_stable_occurrences(self):
        payload = {
            "success": True,
            "data": {
                "nodes": [
                    {"ref": "@e1", "role": "button", "label": "画集 13", "clickable": True},
                    {"ref": "@e2", "role": "button", "label": "画集 13", "clickable": True},
                    {"ref": "@e3", "role": "button", "label": "注销账号", "clickable": True},
                    {"ref": "@e4", "role": "button", "label": "退出登录", "clickable": True},
                    {"ref": "@e5", "role": "button", "label": "微信支付", "clickable": True},
                    {"ref": "@e6", "role": "TextField", "label": "搜索贴纸", "editable": True},
                ]
            },
        }
        nodes, texts, errors, fp = drv.normalize_snapshot(payload, allow_logout=False, focus_texts=("画集 13",))
        self.assertEqual(errors, [])
        self.assertNotEqual(fp, "empty")
        # Denied buttons are hidden from actions, but visible_texts still preserves screen text
        labels = [n.label for n in nodes]
        self.assertEqual(labels, ["画集 13", "画集 13", "搜索贴纸"])
        self.assertEqual([n.occurrence for n in nodes[:2]], [0, 1])
        self.assertTrue(nodes[0].focused_scope)
        self.assertFalse(nodes[2].focused_scope)
        self.assertIn("注销账号", texts)

        # allow_logout=True exposes 退出登录 while STILL blocking 注销账号 & 微信支付
        nodes2, _, _, _ = drv.normalize_snapshot(payload, allow_logout=True)
        self.assertIn("退出登录", [n.label for n in nodes2])
        self.assertNotIn("注销账号", [n.label for n in nodes2])
        self.assertNotIn("微信支付", [n.label for n in nodes2])

    def test_snapshot_text_line_fallback_and_semantic_resolution(self):
        text_snap = {
            "success": True,
            "data": {
                "snapshot": (
                    '@e10 [button] "确认提案" id="btn_confirm" clickable\n'
                    '@e11 [TextField] "备注" id="edt_note" editable\n'
                )
            },
        }
        nodes, _, _, _ = drv.normalize_snapshot(text_snap)
        self.assertEqual(len(nodes), 2)
        t1 = drv.resolve_semantic_target(nodes, {"resource_id": "btn_confirm"})
        self.assertIsNotNone(t1)
        self.assertEqual(t1.ref, "@e10")
        t_miss = drv.resolve_semantic_target(nodes, {"label": "不存在的按钮"})
        self.assertIsNone(t_miss)

    def test_android_crash_and_thinkingdata_logcat_parsers(self):
        crash_log = (
            "12-28 15:00:01.100 1234 1234 E AndroidRuntime: FATAL EXCEPTION: main\n"
            "12-28 15:00:01.101 1234 1234 E AndroidRuntime: Process: com.example.app, PID: 1234\n"
            "12-28 15:00:01.102 1234 1234 E AndroidRuntime: java.lang.NullPointerException: boom\n"
            "12-28 15:00:02.200 1000 1001 E ActivityManager: ANR in com.example.app\n"
            "12-28 15:00:02.201 1000 1001 E ActivityManager: Reason: Input dispatching timed out\n"
        )
        crashes = drv.parse_android_crashes(crash_log)
        self.assertEqual(len(crashes), 2)
        self.assertEqual(crashes[0]["type"], "crash")
        self.assertEqual(crashes[0]["process"], "com.example.app")
        self.assertIn("NullPointerException", crashes[0]["summary"])
        self.assertEqual(crashes[1]["type"], "anr")
        self.assertIn("Input dispatching timed out", crashes[1]["summary"])

        ta_log = (
            '12-28 15:01:00.001 1234 1250 I ThinkingAnalytics.DataHandle: Enqueue data: '
            '{"#type":"track","#event_name":"trade_confirm","#time":"2026-12-28 15:01:00.001",'
            '"#uuid":"u-1","#distinct_id":"dev-1","#account_id":"uid-9","properties":{"is_super":true,"count":2}}\n'
        )
        events = drv.parse_thinkingdata_logcat(ta_log)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event_name"], "trade_confirm")
        self.assertEqual(events[0]["account_id"], "uid-9")
        self.assertEqual(events[0]["properties"], {"is_super": True, "count": 2})

    def test_driver_serve_loop_not_applied_and_monotonic_timestamps(self):
        calls: list[list[str]] = []

        def fake_run(args, timeout=25.0):
            calls.append(args)
            cmd = args[1] if len(args) > 1 else ""
            if cmd == "open":
                return drv.CmdResult(0, '{"success":true}', "")
            if cmd == "snapshot":
                return drv.CmdResult(
                    0,
                    json.dumps({
                        "success": True,
                        "data": {"nodes": [{"ref": "@e1", "role": "button", "label": "画集 13", "clickable": True}]},
                    }),
                    "",
                )
            if cmd in {"press", "close"}:
                return drv.CmdResult(0, '{"success":true}', "")
            if cmd == "screenshot":
                Path(args[2]).write_bytes(PNG_1X1)
                return drv.CmdResult(0, '{"success":true}', "")
            if "dumpsys" in args:
                return drv.CmdResult(0, "mCurrentFocus=Window{1 u0 com.example.app/.MainActivity}", "")
            return drv.CmdResult(0, "", "")

        driver = drv.MobileExternalDriver(
            platform="android",
            serial="emu-5554",
            app_id="com.example.app",
            agent_device_bin="agent-device",
            adb_bin="adb",
            run_cmd=fake_run,
        )
        stdin = io.BytesIO(
            b'{"type":"apply_action","action":{"Tap":{"label":"\xe4\xb8\x8d\xe5\xad\x98\xe5\x9c\xa8"}}}\n'
            b'{"type":"apply_action","action":{"Tap":{"label":"\xe7\x94\xbb\xe9\x9b\x86 13"}}}\n'
            b'{"type":"apply_action","action":null}\n'
            b'{"type":"terminate"}\n'
        )
        stdout = io.BytesIO()
        code = driver.serve(stdin, stdout)
        self.assertEqual(code, 0)

        # Parse back protocol messages + raw blobs from stdout
        stream = io.BytesIO(stdout.getvalue())
        msgs = []
        blobs = []
        while True:
            line = stream.readline()
            if not line:
                break
            obj = json.loads(line.decode("utf-8"))
            msgs.append(obj)
            for b in obj.get("blobs") or []:
                blobs.append(stream.read(b["bytes"]))

        self.assertEqual([m["type"] for m in msgs], ["initialized", "state", "state", "state", "state"])
        self.assertEqual(msgs[0]["protocol"], 0)
        self.assertIn("tap_target_not_found", msgs[2].get("not_applied", ""))
        self.assertNotIn("not_applied", msgs[3])
        # Timestamps strictly non-decreasing
        ts_list = [m["timestamp_us"] for m in msgs[1:]]
        self.assertEqual(ts_list, sorted(ts_list))
        # Every screenshot blob is valid PNG
        self.assertGreaterEqual(len(blobs), 2)
        for b in blobs:
            self.assertEqual(b, PNG_1X1)

    def test_trace_to_maestro_yaml_is_launch_v1_clean(self):
        yaml_text = ef.trace_to_maestro_yaml(
            "com.example.app",
            [
                {"Tap": {"label": "画集 13", "occurrence": 0}},
                {"TypeText": {"resource_id": "search_box", "text": "Super"}},
                {"Scroll": {"direction": "down"}},
                "Back",
                "Relaunch",
            ],
            property_name="noCrashOrAnr",
            note="crash detected",
        )
        self.assertIn("appId: com.example.app", yaml_text)
        self.assertIn("stopApp: true", yaml_text)
        self.assertNotIn("clearState", yaml_text)
        self.assertIn('- tapOn: "画集 13"', yaml_text)
        self.assertIn('id: "search_box"', yaml_text)
        self.assertIn('- inputText: "Super"', yaml_text)
        self.assertIn("- scroll", yaml_text)
        self.assertIn("- back", yaml_text)


class RealBombadilIntegrationTests(unittest.TestCase):
    """End-to-end test against the REAL installed `bombadil` v0.9.0 binary + base_mobile.spec.ts."""

    def test_real_bombadil_external_test_shrink_yaml_and_html_report(self):
        bmb = ef.find_bombadil_bin()
        if not bmb:
            self.skipTest("bombadil binary not installed on host")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Fake external mobile driver speaking Protocol v0 that crashes once "TriggerCrash" is tapped!
            fake_driver = root / "fake_mobile_driver.py"
            fake_driver.write_text(
                f"""#!/usr/bin/env python3
import base64, json, sys, time
PNG = base64.b64decode("{base64.b64encode(PNG_1X1).decode('ascii')}")

def send(obj, blob=None):
    if blob:
        obj = dict(obj)
        obj["blobs"] = [{{"name": "screenshot", "media_type": "image/png", "bytes": len(blob)}}]
    sys.stdout.buffer.write((json.dumps(obj, ensure_ascii=False) + "\\n").encode("utf-8"))
    if blob:
        sys.stdout.buffer.write(blob)
    sys.stdout.buffer.flush()

def make_state(step, crashed):
    nodes = [
        {{"key": "button:SafeTab#0", "role": "button", "label": "SafeTab", "text": "SafeTab",
          "resource_id": "", "clickable": True, "editable": False, "enabled": True, "occurrence": 0, "focused_scope": False}},
        {{"key": "button:TriggerCrash#0", "role": "button", "label": "TriggerCrash", "text": "TriggerCrash",
          "resource_id": "btn_crash", "clickable": True, "editable": False, "enabled": True, "occurrence": 0, "focused_scope": True}},
    ]
    crashes = [{{"type": "crash", "process": "com.example.app", "summary": "NullPointerException in TriggerCrash", "time": "12-28 10:00:01"}}] if crashed else []
    return {{
        "type": "state",
        "settled": True,
        "timestamp_us": int(time.time() * 1_000_000) + step,
        "state": {{
            "platform": "android",
            "target_app": "com.example.app",
            "foreground_app": "com.example.app",
            "is_in_target_app": True,
            "screen_fingerprint": "crashed" if crashed else f"screen-{{step % 2}}",
            "node_count": len(nodes),
            "visible_texts": ["SafeTab", "TriggerCrash"],
            "nodes": nodes,
            "crashes": crashes,
            "error_hints": [],
            "tracking_events": [],
        }},
    }}

send({{"type": "initialized", "protocol": 0, "name": "fake-mobile", "stall_timeout_ms": 15000}})
step = 0
crashed = False
send(make_state(step, crashed), PNG)
for raw in sys.stdin:
    msg = json.loads(raw)
    if msg.get("type") == "terminate":
        break
    if msg.get("type") == "apply_action":
        step += 1
        act = msg.get("action")
        if isinstance(act, dict) and isinstance(act.get("Tap"), dict) and act["Tap"].get("label") == "TriggerCrash":
            crashed = True
        send(make_state(step, crashed), PNG)
""",
                encoding="utf-8",
            )
            os.chmod(fake_driver, 0o755)

            out_dir = root / "explore_out"
            code, summary = ef.run_explore_fuzz(
                platform="android",
                serial="fake-serial-01",
                app_id="com.example.app",
                out_dir=out_dir,
                tools={"bombadil": bmb, "agent_device": "agent-device", "adb": ""},
                spec_path=ef.DEFAULT_BASE_SPEC,
                mode="test",
                duration="20s",
                exit_on_violation=True,
                shrink=True,
                shrink_timeout="20s",
                driver_cmd_override=[sys.executable, "-u", str(fake_driver)],
                lock_dir=root / "locks",
            )
            self.assertEqual(code, 1, summary)  # 1 = property violation found
            self.assertEqual(summary["run_status"], "failed")
            self.assertGreaterEqual(summary["metrics"]["violations_count"], 1)
            v0 = summary["violations"][0]
            self.assertEqual(v0["property"], "noCrashOrAnr")
            self.assertTrue(Path(v0["repro_yaml_path"]).is_file())
            repro_yaml = Path(v0["repro_yaml_path"]).read_text(encoding="utf-8")
            self.assertIn("appId: com.example.app", repro_yaml)
            self.assertIn("btn_crash", repro_yaml)

            # Render explore-manifest.json with build_report.py into offline HTML/JSON!
            report_dir = root / "qa_report"
            proc = subprocess.run(
                [sys.executable, "-B", str(REPORT_SCRIPTS / "build_report.py"), summary["manifest_path"], "--output-dir", str(report_dir)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            html = (report_dir / "report.html").read_text(encoding="utf-8")
            rep_json = json.loads((report_dir / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(rep_json["schema"], "explore-report-v1")
            self.assertEqual(rep_json["metrics"]["violations_count"], 1)
            self.assertIn("noCrashOrAnr", html)
            self.assertIn("data:image/", html)
            self.assertIn("btn_crash", html)


if __name__ == "__main__":
    unittest.main()
