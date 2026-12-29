#!/usr/bin/env python3
"""Unit tests for fetch_feishu_tracking.py and validate_tracking_spec.py."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import fetch_feishu_tracking as fft
import validate_tracking_spec as vts


class TestFetchFeishuTracking(unittest.TestCase):
    def test_parse_feishu_table_ref(self):
        self.assertEqual(
            fft.parse_feishu_table_ref("https://foo.feishu.cn/sheets/shtcnAbc123?sheet=s1"),
            ("sheets", "shtcnAbc123"),
        )
        self.assertEqual(
            fft.parse_feishu_table_ref("https://foo.feishu.cn/base/bascnXyz999?table=tbl1"),
            ("bitable", "bascnXyz999"),
        )
        self.assertEqual(
            fft.parse_feishu_table_ref("https://foo.feishu.cn/wiki/wikcnDoc777"),
            ("wiki", "wikcnDoc777"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "events.csv"
            csv_path.write_text("事件名,属性名\na,b\n", encoding="utf-8")
            kind, resolved = fft.parse_feishu_table_ref(str(csv_path))
            self.assertEqual(kind, "local")
            self.assertEqual(Path(resolved), csv_path.resolve())
        with self.assertRaises(ValueError):
            fft.parse_feishu_table_ref("https://example.com/unknown")

    def test_parse_csv_and_clean_rows_forward_fill_deprecated_and_version(self):
        csv_text = "\n".join([
            "[row=1] 事件英文名,属性名,属性类型,是否必填,版本,状态",
            "[row=2] play_audio_click,track_id,string,是,1.8.0,上线",
            "[row=3] ,section_name,string,是,1.8.0,上线",
            "[row=4] legacy_event,foo,string,是,1.8.0,已废弃",
            "[row=5] ~~old_click~~,bar,int,否,1.8.0,上线",
            "[row=6] old_ver_event,baz,int,是,1.7.0,上线",
        ])
        headers, rows = fft.parse_csv_rows(csv_text)
        self.assertEqual(headers[0], "事件英文名")
        kept, excluded = fft.clean_tracking_rows(headers, rows, version_filter="1.8.0")
        self.assertEqual(len(kept), 2)
        # Merged cell on row 3 must forward-fill 'play_audio_click'
        self.assertEqual(kept[0]["事件英文名"], "play_audio_click")
        self.assertEqual(kept[1]["事件英文名"], "play_audio_click")
        self.assertEqual(kept[1]["属性名"], "section_name")
        # 3 excluded: legacy_event (deprecated), ~~old_click~~ (strikethrough), old_ver_event (version)
        self.assertEqual(len(excluded), 3)
        reasons = [e["reason"] for e in excluded]
        self.assertTrue(any("deprecated" in r for r in reasons))
        self.assertTrue(any("version_mismatch" in r for r in reasons))

    def test_fetch_local_csv_and_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            csv_file = tmp_path / "wishly_tracking.csv"
            csv_file.write_text(
                "event_name,property,type,version\n"
                "manifest_play,track_id,string,1.8.0\n"
                ",duration_sec,int,1.8.0\n",
                encoding="utf-8",
            )
            res = fft.fetch_feishu_tracking(str(csv_file), out_dir=tmp_path / "out_csv")
            self.assertEqual(res["backend"], "local")
            self.assertEqual(res["total_rows"], 2)
            md_text = Path(res["markdown_path"]).read_text(encoding="utf-8")
            self.assertIn("manifest_play", md_text)
            self.assertIn("duration_sec", md_text)

            json_file = tmp_path / "bitable_export.json"
            json_file.write_text(
                json.dumps([
                    {"事件名": "affirmation_pin", "属性名": "is_pinned", "类型": "bool", "状态": "正常"},
                    {"事件名": "old_pin", "属性名": "x", "类型": "string", "状态": "已下线"},
                ], ensure_ascii=False),
                encoding="utf-8",
            )
            res2 = fft.fetch_feishu_tracking(str(json_file), out_dir=tmp_path / "out_json")
            self.assertEqual(res2["total_rows"], 1)
            self.assertEqual(res2["excluded_rows"], 1)

    def test_fetch_via_cli_sheets_and_bitable_mocked(self):
        def fake_cli(lark_bin, args, **kwargs):
            if args[:2] == ["wiki", "+node-get"]:
                return {"data": {"node": {"obj_type": "sheet", "obj_token": "shtDemo1"}}}
            if args[:2] == ["sheets", "+workbook-info"]:
                return {
                    "sheets": [
                        {"sheet_id": "s1", "title": "1.8.0 埋点", "hidden": False},
                        {"sheet_id": "s2", "title": "历史归档", "hidden": True},
                    ]
                }
            if args[:2] == ["sheets", "+csv-get"]:
                return {
                    "csv": "事件英文名,属性名,类型\naudio_play,track_id,string\n,is_vip,bool\n"
                }
            raise AssertionError(f"unexpected lark-cli args: {args}")

        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(fft, "find_lark_cli", return_value="/usr/local/bin/lark-cli"),
                mock.patch.object(fft, "run_lark_cli", side_effect=fake_cli),
            ):
                res = fft.fetch_feishu_tracking(
                    "https://test.feishu.cn/wiki/wikToken1",
                    out_dir=Path(tmp) / "out",
                    backend="auto",
                )
            self.assertEqual(res["backend"], "lark-cli")
            self.assertEqual(res["table_count"], 1)  # hidden sheet skipped
            self.assertEqual(res["total_rows"], 2)

    def test_fetch_cli_failure_falls_back_to_mcp_bitable(self):
        fake_client = mock.MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.__exit__.return_value = False
        fake_client.call_tool.side_effect = [
            {"data": {"items": [{"table_id": "tbl1", "name": "核心埋点"}]}},
            {"data": {"items": [{"field_name": "事件名"}, {"field_name": "属性名"}]}},
            {"data": {"items": [{"fields": {"事件名": "home_click", "属性名": "tab"}}], "has_more": False}},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(fft, "find_lark_cli", return_value="/usr/local/bin/lark-cli"),
                mock.patch.object(fft, "run_lark_cli", side_effect=RuntimeError("cli auth expired")),
                mock.patch.object(fft, "find_mcp_command", return_value=(["lark-mcp"], {})),
                mock.patch.object(fft, "_StdioMcpClient", return_value=fake_client),
            ):
                res = fft.fetch_feishu_tracking(
                    "https://test.feishu.cn/base/bascnDemo",
                    out_dir=Path(tmp) / "out",
                    backend="auto",
                )
            self.assertEqual(res["backend"], "feishu-mcp")
            self.assertIn("cli auth expired", res["fallback_reason"])
            self.assertEqual(res["total_rows"], 1)
            fake_client.__exit__.assert_called_once()

    def test_grid_merge_expansion_fills_event_and_trigger_columns(self):
        values = [
            ["模块", "事件英文名", "触发时机", "属性名", "类型"],
            ["首页", "home_card_click", "点击音频卡片", "card_id", "string"],
            ["", "", "", "position", "int"],
        ]
        merges = [
            {"start_row_index": 1, "end_row_index": 2, "start_column_index": 0, "end_column_index": 0},
            {"start_row_index": 1, "end_row_index": 2, "start_column_index": 1, "end_column_index": 1},
            {"start_row_index": 1, "end_row_index": 2, "start_column_index": 2, "end_column_index": 2},
        ]
        headers, rows = fft._grid_to_headers_and_rows(values, merges)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["模块"], "首页")
        self.assertEqual(rows[1]["事件英文名"], "home_card_click")
        self.assertEqual(rows[1]["触发时机"], "点击音频卡片")
        self.assertEqual(rows[1]["属性名"], "position")


class TestValidateTrackingSpec(unittest.TestCase):
    def _sample_spec(self):
        return {
            "schema": "tracking-spec-v1",
            "source": "wishly-1.8.0",
            "version": "1.8.0",
            "common_properties": {
                "app_version": {"type": "string", "required": True, "non_empty": True},
            },
            "identity_rules": {"distinct_id_required": True, "account_id_when_logged_in": False},
            "events": [
                {
                    "id": "TRK-001",
                    "event_name": "audio_play_start",
                    "event_type": "track",
                    "case_ids": ["TC-045"],
                    "min_count": 1,
                    "max_count": 1,
                    "order_after": ["home_page_view"],
                    "properties": {
                        "track_id": {"type": "string", "required": True, "regex": r"^[a-z0-9_-]+$"},
                        "duration_sec": {"type": "int", "required": True, "min": 1, "max": 7200},
                        "is_vip": {"type": "bool", "required": True},
                        "section": {"type": "string", "required": True, "enum": ["daily", "guided"]},
                    },
                },
                {
                    "id": "TRK-002",
                    "event_name": "",
                    "event_type": "user_set",
                    "case_ids": ["TC-045"],
                    "min_count": 1,
                    "properties": {"last_section": {"type": "string", "required": True}},
                },
            ],
        }

    def test_valid_spec_passes_with_known_cases(self):
        ok, errs = vts.validate_tracking_spec(self._sample_spec(), known_case_ids={"TC-045", "TC-046"})
        self.assertTrue(ok, errs)
        self.assertEqual(errs, [])

    def test_rejects_invalid_schema_bounds_types_and_unknown_cases(self):
        spec = self._sample_spec()
        spec["schema"] = "wrong-v0"
        spec["events"][0]["min_count"] = True  # bool is not valid int
        spec["events"][0]["properties"]["track_id"]["regex"] = "[unclosed"
        spec["events"][0]["properties"]["duration_sec"]["min"] = 100
        spec["events"][0]["properties"]["duration_sec"]["max"] = 10
        ok, errs = vts.validate_tracking_spec(spec, known_case_ids={"TC-999"})
        self.assertFalse(ok)
        joined = "\n".join(errs)
        self.assertIn("schema must be", joined)
        self.assertIn("min_count", joined)
        self.assertIn("regex invalid", joined)
        self.assertIn("min (100) > max (10)", joined)
        self.assertIn("unknown cases", joined)


if __name__ == "__main__":
    unittest.main()
