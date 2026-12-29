#!/usr/bin/env python3
"""Unit & integration tests for ThinkingData tracking verification, runner wiring, linter & report rendering."""

import base64
import io
import json
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

RUNNER_SCRIPTS = Path(__file__).resolve().parent
SKILLS_ROOT = RUNNER_SCRIPTS.parents[1]
REVIEW_SCRIPTS = SKILLS_ROOT / "app-test-review" / "scripts"
REPORT_SCRIPTS = SKILLS_ROOT / "app-test-report" / "scripts"

for p in (RUNNER_SCRIPTS, REVIEW_SCRIPTS, REPORT_SCRIPTS):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import build_report as br
import lint_cases as lc
import local_device as ld
import tracking_verifier as tv


def _tiny_png_b64() -> str:
    """Build a valid 1x1 RGB PNG encoded as base64."""
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack("!IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\xff\x00\x00")
    raw = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")
    return base64.b64encode(raw).decode("ascii")


def _sample_spec() -> dict:
    return {
        "schema": "tracking-spec-v1",
        "source": "wishly-1.8.0-sheet",
        "version": "1.8.0",
        "common_properties": {
            "app_version": {"type": "string", "required": True, "non_empty": True},
        },
        "identity_rules": {
            "distinct_id_required": True,
            "account_id_when_logged_in": True,
        },
        "events": [
            {
                "id": "TRK-001",
                "event_name": "home_view",
                "event_type": "track",
                "case_ids": ["TC-001"],
                "min_count": 1,
                "max_count": 1,
                "properties": {
                    "tab": {"type": "string", "required": True, "enum": ["home", "explore"]},
                },
            },
            {
                "id": "TRK-002",
                "event_name": "audio_play_start",
                "event_type": "track",
                "case_ids": ["TC-001"],
                "min_count": 1,
                "max_count": 1,
                "order_after": ["home_view"],
                "properties": {
                    "track_id": {"type": "string", "required": True, "non_empty": True, "regex": r"^trk_[0-9]+$"},
                    "duration_sec": {"type": "int", "required": True, "min": 1, "max": 3600},
                    "is_vip": {"type": "bool", "required": True},
                },
            },
            {
                "id": "TRK-003",
                "event_name": "paywall_error",
                "event_type": "track",
                "case_ids": ["TC-001"],
                "min_count": 0,
                "max_count": 0,
                "properties": {},
            },
        ],
    }


def _make_event(
    name: str,
    props: dict,
    *,
    uuid: str = "u-1",
    distinct_id: str = "did-1",
    account_id: str = "acc-1",
    ev_type: str = "track",
) -> dict:
    return {
        "event_name": name,
        "type": ev_type,
        "time": "2026-12-29 10:00:00.000",
        "uuid": uuid,
        "distinct_id": distinct_id,
        "account_id": account_id,
        "properties": props,
    }


class TestThinkingDataLogParserAndCollector(unittest.TestCase):
    def test_parse_android_logcat_and_batch_data(self):
        log_text = "\n".join([
            "12-29 10:00:00.123  1234  5678 I ThinkingAnalytics.DataHandle: Enqueue data: "
            + json.dumps({
                "#type": "track",
                "#event_name": "audio_play_start",
                "#time": "2026-12-29 10:00:00.123",
                "#uuid": "uuid-1",
                "#distinct_id": "did-01",
                "#account_id": "uid-99",
                "properties": {"track_id": "trk_101", "duration_sec": 300, "is_vip": True},
            }),
            "12-29 10:00:01.000  1234  5678 I OtherTag: unrelated noise {not json}",
            "12-29 10:00:02.000  1234  5678 D TDAnalytics: Flush data "
            + json.dumps({
                "data": [
                    {"#type": "user_set", "#uuid": "uuid-2", "#distinct_id": "did-01", "properties": {"vip": False}}
                ]
            }),
        ])
        events = tv.parse_thinkingdata_log_text(log_text)
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["event_name"], "audio_play_start")
        self.assertEqual(events[0]["properties"]["is_vip"], True)
        self.assertEqual(events[1]["type"], "user_set")

    def test_parse_real_multiline_android_thinkinganalytics_datahandle_logcat(self):
        real_log = "\n".join([
            "12-29 11:09:52.825  4710  4816 I ThinkingAnalytics.DataHandle: [ThinkingData] Info: Enqueue data(2381):",
            "12-29 11:09:52.825  4710  4816 I ThinkingAnalytics.DataHandle: {",
            '12-29 11:09:52.825  4710  4816 I ThinkingAnalytics.DataHandle:     "#type": "track",',
            '12-29 11:09:52.825  4710  4816 I ThinkingAnalytics.DataHandle:     "#time": "2026-12-29 11:09:52.704",',
            '12-29 11:09:52.825  4710  4816 I ThinkingAnalytics.DataHandle:     "#distinct_id": "12bd092a-eab0-440b-9dec-f2cb876abd74",',
            '12-29 11:09:52.825  4710  4816 I ThinkingAnalytics.DataHandle:     "#event_name": "home_tag_click",',
            '12-29 11:09:52.825  4710  4816 I ThinkingAnalytics.DataHandle:     "properties": {',
            "12-29 11:09:52.826  4710  4999 D OtherNoise: interleaved unrelated line",
            '12-29 11:09:52.825  4710  4816 I ThinkingAnalytics.DataHandle:         "tag_name": "library",',
            '12-29 11:09:52.825  4710  4816 I ThinkingAnalytics.DataHandle:         "#simulator": true',
            "12-29 11:09:52.825  4710  4816 I ThinkingAnalytics.DataHandle:     },",
            '12-29 11:09:52.825  4710  4816 I ThinkingAnalytics.DataHandle:     "#uuid": "0b679f48-09b4-4ca8-8c0d-deec730289ad"',
            "12-29 11:09:52.825  4710  4816 I ThinkingAnalytics.DataHandle: }",
        ])
        events = tv.parse_thinkingdata_log_text(real_log)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event_name"], "home_tag_click")
        self.assertEqual(events[0]["properties"]["tag_name"], "library")
        self.assertEqual(events[0]["properties"]["#simulator"], True)
        self.assertEqual(events[0]["uuid"], "0b679f48-09b4-4ca8-8c0d-deec730289ad")

    def test_android_collector_baselines_and_dedups(self):
        old_line = 'I ThinkingAnalytics: Enqueue data: {"#type":"track","#event_name":"old_ev","#uuid":"u-old","properties":{}}'
        new_line = 'I ThinkingAnalytics: Enqueue data: {"#type":"track","#event_name":"new_ev","#uuid":"u-new","properties":{"k":"v"}}'

        calls = [
            ld.CmdOut(0, old_line, ""),
            ld.CmdOut(0, old_line + "\n" + new_line, ""),
        ]
        collector = tv.TrackingSessionCollector(
            platform="android",
            serial="emulator-5554",
            adb_bin="/usr/bin/adb",
            run_cmd=lambda cmd, timeout=8.0: calls.pop(0),
            settle_wait_s=0.0,
        )
        collector.begin_case()
        captured = collector.end_case()
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["event_name"], "new_ev")

    def test_ios_collector_reports_unavailable_honestly(self):
        with mock.patch("shutil.which", return_value=None):
            collector = tv.TrackingSessionCollector(platform="ios", serial="udid-1", settle_wait_s=0.0)
        self.assertEqual(collector.capture_status, "unavailable")
        collector.begin_case()
        self.assertEqual(collector.end_case(), [])


class TestSevenDimensionVerifier(unittest.TestCase):
    def test_all_seven_dimensions_pass_cleanly(self):
        spec = _sample_spec()
        captured = {
            "TC-001": [
                _make_event("home_view", {"tab": "home", "app_version": "1.8.0"}, uuid="u1"),
                _make_event(
                    "audio_play_start",
                    {"track_id": "trk_123", "duration_sec": 120, "is_vip": False, "app_version": "1.8.0"},
                    uuid="u2",
                ),
            ]
        }
        summary = tv.verify_tracking_events(spec, captured)
        self.assertEqual(summary["metrics"]["passed"], 3)
        self.assertEqual(summary["metrics"]["failed"], 0)
        self.assertEqual(summary["metrics"]["raw_captured_count"], 2)

    def test_detects_missing_overfired_order_type_bool_vs_int_value_and_identity(self):
        spec = _sample_spec()
        # Deliberately break every dimension:
        # - audio_play_start appears BEFORE home_view (order_violation)
        # - duration_sec is True (bool, NOT int -> strict type_mismatch!)
        # - track_id is "" (empty_property)
        # - is_vip missing (missing_property)
        # - account_id empty (identity_mismatch)
        # - app_version missing (common_properties missing_property)
        # - home_view fired twice (over_fired) & wrong enum 'bad_tab' (value_mismatch)
        # - paywall_error fired once when max_count == 0 (over_fired)
        captured = {
            "TC-001": [
                _make_event(
                    "audio_play_start",
                    {"track_id": "   ", "duration_sec": True},
                    uuid="u1",
                    distinct_id="did-1",
                    account_id="",
                ),
                _make_event("home_view", {"tab": "bad_tab", "app_version": "1.8.0"}, uuid="u2"),
                _make_event("home_view", {"tab": "home", "app_version": "1.8.0"}, uuid="u3"),
                _make_event("paywall_error", {"app_version": "1.8.0"}, uuid="u4"),
            ]
        }
        summary = tv.verify_tracking_events(spec, captured)
        self.assertEqual(summary["metrics"]["failed"], 3)
        self.assertEqual(summary["metrics"]["over_fired_events"], 2)

        by_id = {ev["id"]: ev for ev in summary["events"]}
        codes_1 = {i["code"] for i in by_id["TRK-001"]["issues"]}
        codes_2 = {i["code"] for i in by_id["TRK-002"]["issues"]}
        codes_3 = {i["code"] for i in by_id["TRK-003"]["issues"]}

        self.assertIn("over_fired", codes_1)
        self.assertIn("value_mismatch", codes_1)

        self.assertIn("order_violation", codes_2)
        self.assertIn("empty_property", codes_2)
        self.assertIn("type_mismatch", codes_2)  # bool rejected as int
        self.assertIn("missing_property", codes_2)  # is_vip + app_version
        self.assertIn("identity_mismatch", codes_2)  # missing account_id

        self.assertIn("over_fired", codes_3)

    def test_unavailable_capture_never_fakes_pass(self):
        summary = tv.verify_tracking_events(
            _sample_spec(), {}, capture_status="unavailable", capture_note="no idevicesyslog"
        )
        self.assertEqual(summary["metrics"]["passed"], 0)
        self.assertEqual(summary["metrics"]["unavailable"], 3)
        self.assertTrue(all(ev["status"] == "unavailable" for ev in summary["events"]))


class TestLinterRunnerAndReportIntegration(unittest.TestCase):
    def test_lint_cases_exempts_only_bound_tracking_case_ids(self):
        cases = [
            {
                "id": "TC-001",
                "title": "【音频 R01】点击首页 Daily 音频卡片起播并校验数数埋点上报参数",
                "priority": "P0",
                "mode": "auto",
                "requirement_ids": ["REQ-001"],
                "steps": [{"action": "在首页点击 Daily 卡片", "expected": "进入播放页显示暂停按钮并上报埋点"}],
            },
            {
                "id": "TC-002",
                "title": "【音频 R02】点击引导页按钮校验未绑定埋点事件参数",
                "priority": "P1",
                "mode": "auto",
                "requirement_ids": ["REQ-001"],
                "steps": [{"action": "点击引导页按钮", "expected": "页面跳转并上报事件参数"}],
            },
        ]
        # Without tracking_case_ids, both trigger backend_or_analytics
        res_plain = lc.lint_cases(cases, ["REQ-001"], profile="smoke")
        flagged_plain = {f["case_id"] for f in res_plain["findings"] if f["code"] == "unautomatable_auto:backend_or_analytics"}
        self.assertEqual(flagged_plain, {"TC-001", "TC-002"})

        # With TC-001 bound in tracking_spec, ONLY TC-001 is exempted
        res_bound = lc.lint_cases(cases, ["REQ-001"], profile="smoke", tracking_case_ids={"TC-001"})
        flagged_bound = {f["case_id"] for f in res_bound["findings"] if f["code"] == "unautomatable_auto:backend_or_analytics"}
        self.assertEqual(flagged_bound, {"TC-002"})

    def test_run_suite_with_tracking_spec_writes_manifest_and_renders_html(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            flow_path = root / "TC-001.yaml"
            flow_path.write_text("appId: com.demo.app\n---\n- assertVisible: Home\n", encoding="utf-8")
            spec_path = root / "tracking_spec.json"
            spec_path.write_text(json.dumps(_sample_spec(), ensure_ascii=False), encoding="utf-8")
            out_dir = root / "suite_out"

            good_logs = "\n".join([
                "I ThinkingAnalytics: Enqueue data: " + json.dumps({
                    "#type": "track",
                    "#event_name": "home_view",
                    "#uuid": "u1",
                    "#distinct_id": "did-1",
                    "#account_id": "acc-1",
                    "properties": {"tab": "home", "app_version": "1.8.0", "token": "SECRET_SHOULD_SCRUB"},
                }),
                "I ThinkingAnalytics: Enqueue data: " + json.dumps({
                    "#type": "track",
                    "#event_name": "audio_play_start",
                    "#uuid": "u2",
                    "#distinct_id": "did-1",
                    "#account_id": "acc-1",
                    "properties": {"track_id": "trk_42", "duration_sec": 60, "is_vip": True, "app_version": "1.8.0"},
                }),
            ])
            logcat_seq = [ld.CmdOut(0, "", ""), ld.CmdOut(0, good_logs, "")]
            png_b64 = _tiny_png_b64()

            def fake_exec(device, *, case_id, title, requirement_id, flow, out_dir):
                return (
                    {
                        "id": case_id,
                        "title": title,
                        "mode": "auto",
                        "requirement_ids": [requirement_id],
                        "status": "passed",
                        "log": "[engine: legacy] passed",
                        "screenshot": png_b64,
                    },
                    str(out_dir / f"{case_id}.png"),
                    "legacy",
                    "",
                )

            args = SimpleNamespace(
                platform="android",
                serial="dev-01",
                serials="",
                app_id="com.demo.app",
                suite="",
                flows_dir=str(root),
                project_id="wishly",
                requirement_id="REQ-180",
                wda_url="",
                team_id="",
                out=str(out_dir),
                repro=False,
                reinstall_driver=False,
                error_retries=0,
                engine="legacy",
                tracking_spec=str(spec_path),
            )

            buf = io.StringIO()
            with (
                mock.patch.object(ld, "discover_tools", return_value={"adb": "/usr/bin/adb", "maestro": "/usr/bin/maestro"}),
                mock.patch.object(ld, "run_text", side_effect=lambda cmd, timeout=8.0: logcat_seq.pop(0)),
                mock.patch.object(ld, "_execute_single_case", side_effect=fake_exec),
                mock.patch.object(ld, "acquire_leases", return_value=mock.MagicMock(__enter__=lambda s: None, __exit__=lambda s, *a: False)),
                mock.patch("time.sleep", return_value=None),
                mock.patch("sys.stdout", buf),
            ):
                rc = ld.cmd_run_suite(args)

            self.assertEqual(rc, 0)
            manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertIn("tracking_summary", manifest)
            self.assertEqual(manifest["tracking_summary"]["metrics"]["passed"], 3)
            self.assertTrue((out_dir / "tracking_events.jsonl").is_file())
            self.assertTrue((out_dir / "tracking_summary.json").is_file())

            # Build report & verify HTML + secret scrubbing
            report = br.build_report(manifest)
            self.assertIn("tracking_summary", report)
            html = br.render_html(report, compress_images=False)
            self.assertIn("数数埋点验收总表", html)
            self.assertIn("audio_play_start", html)
            self.assertIn("验收通过", html)
            self.assertNotIn("SECRET_SHOULD_SCRUB", html)

            # Now simulate failed tracking: verdict MUST NOT say 验收通过!
            failed_manifest = json.loads(json.dumps(manifest))
            failed_manifest["tracking_summary"]["metrics"]["passed"] = 2
            failed_manifest["tracking_summary"]["metrics"]["failed"] = 1
            failed_manifest["tracking_summary"]["metrics"]["missing_events"] = 1
            failed_manifest["tracking_summary"]["events"][1]["status"] = "failed"
            failed_manifest["tracking_summary"]["events"][1]["issues"] = [
                {"code": "missing_event", "property": "", "message": "埋点漏报"}
            ]
            failed_html = br.render_html(br.build_report(failed_manifest), compress_images=False)
            self.assertIn("存在未通过项（待复核）", failed_html)
            self.assertIn("数数埋点校验未通过", failed_html)

            # Simulate unavailable capture: verdict MUST downgrade to 暂缓全量验收
            unavail_manifest = json.loads(json.dumps(manifest))
            unavail_manifest["tracking_summary"]["capture_status"] = "unavailable"
            unavail_manifest["tracking_summary"]["capture_note"] = "no idevicesyslog"
            unavail_manifest["tracking_summary"]["metrics"]["passed"] = 0
            unavail_manifest["tracking_summary"]["metrics"]["unavailable"] = 3
            for ev in unavail_manifest["tracking_summary"]["events"]:
                ev["status"] = "unavailable"
            unavail_html = br.render_html(br.build_report(unavail_manifest), compress_images=False)
            self.assertIn("暂缓全量验收", unavail_html)
            self.assertIn("数数埋点日志采集不可用", unavail_html)

    def test_layer2_upload_receipts_and_layer3_openapi_reconciliation(self):
        real_flush_log = "\n".join([
            "12-29 11:43:11.787  7046  7141 I ThinkingAnalytics.DataHandle: [ThinkingData] Info: Enqueue data(2381):",
            "12-29 11:43:26.334  7046  7140 I ThinkingAnalytics.HttpService: [ThinkingData] Info: post url: https://events.example.invalid/sync",
            "12-29 11:43:26.611  7046  7140 D ThinkingAnalytics.HttpService: ret_code:200",
            "12-29 11:43:26.612  7046  7140 I ThinkingAnalytics.DataHandle: [ThinkingData] Debug: Send event, Response ={",
            '12-29 11:43:26.612  7046  7140 I ThinkingAnalytics.DataHandle:     "code": 0',
            "12-29 11:43:26.612  7046  7140 I ThinkingAnalytics.DataHandle: }",
            "12-29 11:43:26.616  7046  7140 I ThinkingAnalytics.DataHandle: Events flushed. [left = 0]",
        ])
        receipts = tv.parse_thinkingdata_upload_receipts(real_flush_log)
        self.assertEqual(receipts["app_id_suffixes"], ["2381"])
        self.assertEqual(receipts["post_urls"], ["https://events.example.invalid/sync"])
        self.assertEqual(receipts["http_codes"], [200])
        self.assertEqual(receipts["response_codes"], [0])
        self.assertEqual(receipts["flush_count"], 1)
        self.assertEqual(receipts["last_queue_left"], 0)
        self.assertEqual(receipts["errors"], [])

        spec = _sample_spec()
        spec["upload_rules"] = {
            "require_upload_ack": True,
            "expected_server_url_contains": "events.example.invalid",
            "expected_app_id_suffix": "2381",
            "require_queue_empty": True,
        }
        captured = {
            "TC-001": [
                _make_event("home_view", {"tab": "home", "app_version": "1.8.0"}, uuid="uuid_a"),
                _make_event(
                    "audio_play_start",
                    {"track_id": "trk_1", "duration_sec": 30, "is_vip": True, "app_version": "1.8.0"},
                    uuid="uuid_b",
                ),
            ]
        }
        ok_summary = tv.verify_tracking_events(spec, captured, upload_receipts=receipts)
        self.assertEqual(ok_summary["upload_verification"]["status"], "verified")
        self.assertEqual(ok_summary["metrics"]["upload_failed"], 0)

        # Negative test: server rejected with code=-1 & wrong suffix
        bad_log = "\n".join([
            "I ThinkingAnalytics.DataHandle: Enqueue data(9999):",
            "I ThinkingAnalytics.HttpService: post url: https://wrong.example.com/sync",
            "D ThinkingAnalytics.HttpService: ret_code:500",
            'I ThinkingAnalytics.DataHandle: Send event, Response ={"code": -1, "msg": "invalid appid"}',
            "I ThinkingAnalytics.DataHandle: Events flushed. [left = 3]",
        ])
        bad_summary = tv.verify_tracking_events(
            spec, captured, upload_receipts=tv.parse_thinkingdata_upload_receipts(bad_log)
        )
        self.assertEqual(bad_summary["upload_verification"]["status"], "failed")
        self.assertEqual(bad_summary["metrics"]["upload_failed"], 1)
        codes = {i["code"] for i in bad_summary["upload_verification"]["issues"]}
        self.assertIn("upload_error", codes)
        self.assertIn("upload_url_mismatch", codes)
        self.assertIn("upload_app_id_mismatch", codes)
        self.assertIn("upload_queue_not_empty", codes)

        # Layer 3 mocked ThinkingData /querySql reconciliation (event table + property drop detection + user table)
        fake_event_resp = mock.MagicMock()
        fake_event_resp.__enter__.return_value = fake_event_resp
        fake_event_resp.__exit__.return_value = False
        fake_event_resp.read.return_value = (
            '{"return_code":0,"return_message":"success"}\n'
            '{"#uuid":"uuid_a","#event_name":"home_view","tab":null}\n'
        ).encode("utf-8")
        with (
            mock.patch("urllib.request.urlopen", return_value=fake_event_resp),
            mock.patch("time.sleep", return_value=None),
        ):
            rec = tv.reconcile_with_thinkingdata_openapi(
                query_url="https://ta.example.invalid:8992",
                project_token="SUPER_SECRET_TOKEN",
                captured_events=captured["TC-001"],
                table_name="ta.v_event_15",
                spec=spec,
                retry_delays_s=(1.0, 2.0),
            )
        self.assertEqual(rec["status"], "failed")
        self.assertEqual(rec["attempts"], 3)
        self.assertEqual(rec["ingested_uuids"], ["uuid_a"])
        self.assertEqual(rec["missing_uuids"], ["uuid_b"])
        # Must catch silent platform property drop (tab: 'home' locally vs None in platform!)
        self.assertEqual(len(rec["property_mismatches"]), 1)
        self.assertEqual(rec["property_mismatches"][0]["property"], "tab")
        self.assertNotIn("SUPER_SECRET_TOKEN", json.dumps(rec))

        # Smart short-retry: uuid_b arrives on attempt 2 (async ingestion lag) -> verified with attempts=2
        resp1 = mock.MagicMock()
        resp1.__enter__.return_value = resp1
        resp1.__exit__.return_value = False
        resp1.read.return_value = (
            '{"return_code":0,"return_message":"success"}\n'
            '{"#uuid":"uuid_a","#event_name":"home_view","tab":"home"}\n'
        ).encode("utf-8")
        resp2 = mock.MagicMock()
        resp2.__enter__.return_value = resp2
        resp2.__exit__.return_value = False
        resp2.read.return_value = (
            '{"return_code":0,"return_message":"success"}\n'
            '{"#uuid":"uuid_b","#event_name":"audio_play_start","track_id":"trk_1","duration_sec":30,"is_vip":true}\n'
        ).encode("utf-8")
        with (
            mock.patch("urllib.request.urlopen", side_effect=[resp1, resp2]),
            mock.patch("time.sleep", return_value=None),
        ):
            rec_retry = tv.reconcile_with_thinkingdata_openapi(
                query_url="https://ta.example.invalid:8992",
                project_token="SUPER_SECRET_TOKEN",
                captured_events=captured["TC-001"],
                table_name="ta.v_event_15",
                spec=spec,
                retry_delays_s=(5.0, 10.0),
            )
        self.assertEqual(rec_retry["status"], "verified")
        self.assertEqual(rec_retry["attempts"], 2)
        self.assertEqual(rec_retry["missing_uuids"], [])
        self.assertEqual(rec_retry["property_mismatches"], [])

        # Report HTML must downgrade verdict on Layer 2 upload failure & render Layer 2/3 banners
        manifest = {
            "project_id": "wishly",
            "task_id": "t1",
            "requirement_id": "REQ-180",
            "case_revision": "local-v1",
            "run_id": "r1",
            "version_id": "1.8.0",
            "digest": "a" * 64,
            "selection_digest": "a" * 64,
            "app_id": "com.niubi.testapp",
            "environment_revision": "launch-v1",
            "serial": "emulator-5554",
            "run_status": "passed",
            "tracking_summary": {**bad_summary, "platform_reconciliation": rec},
            "cases": [{
                "id": "TC-001", "title": "Test", "mode": "auto", "requirement_ids": ["REQ-180"],
                "status": "passed", "log": "ok", "screenshot": _tiny_png_b64(),
            }],
        }
        html = br.render_html(br.build_report(manifest), compress_images=False)
        self.assertIn("存在未通过项（待复核）", html)
        self.assertIn("Layer 2 · SDK 上报回执异常", html)
        self.assertIn("Layer 3 · 数数平台入库对账", html)


if __name__ == "__main__":
    unittest.main()
