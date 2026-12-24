#!/usr/bin/env python3
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import fetch_feishu_prd as mod  # noqa: E402


class FetchFeishuPrdTests(unittest.TestCase):
    def test_parse_cli_json_strips_proxy_warning_prefix(self) -> None:
        raw = '[lark-cli] [WARN] proxy detected: https_proxy=http://127.0.0.1:7897\n{"ok": true, "data": {"a": 1}}'
        parsed = mod.parse_cli_json(raw)
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["data"]["a"], 1)

    def test_render_mindmap_and_strikethrough_hierarchy(self) -> None:
        nodes = [
            {
                "id": "m1",
                "type": "mind_map",
                "x": 0,
                "y": 0,
                "mind_map": {"parent_id": ""},
                "text": {"text": "Frequencies", "line_through": False},
            },
            {
                "id": "m3",
                "type": "mind_map",
                "x": 100,
                "y": 200,
                "mind_map": {"parent_id": "m1"},
                "text": {"text": "旧版入口", "line_through": True},
            },
            {
                "id": "m2",
                "type": "mind_map",
                "x": 100,
                "y": 50,
                "mind_map": {"parent_id": "m1"},
                "text": {"text": "置顶逻辑", "line_through": False},
            },
            {
                "id": "m2a",
                "type": "mind_map",
                "x": 200,
                "y": 60,
                "mind_map": {"parent_id": "m2"},
                "text": {"text": "最多置顶3条", "line_through": False},
            },
        ]
        md, stats = mod.render_whiteboard_markdown("WB001", nodes)
        self.assertEqual(stats["mind_map_count"], 4)
        self.assertIn("- Frequencies", md)
        self.assertIn("  - 置顶逻辑", md)
        self.assertIn("    - 最多置顶3条", md)
        self.assertIn("  - ~~旧版入口~~ [删除线/已废弃]", md)
        self.assertLess(md.index("置顶逻辑"), md.index("旧版入口"))

    def test_render_flowchart_sections_and_connectors(self) -> None:
        nodes = [
            {
                "id": "s1",
                "type": "section",
                "section": {"title": "草稿"},
                "children": ["n2"],
            },
            {
                "id": "n1",
                "type": "composite_shape",
                "x": 10,
                "y": 10,
                "text": {"text": "首页点击Library", "line_through": False},
            },
            {
                "id": "n2",
                "type": "composite_shape",
                "x": 10,
                "y": 100,
                "text": {"text": "进入音频列表", "line_through": False},
            },
            {
                "id": "c1",
                "type": "connector",
                "connector": {
                    "start": {"attached_object": {"id": "n1"}},
                    "end": {"attached_object": {"id": "n2"}},
                    "captions": {"data": [{"text": "已登录\n校验通过"}]},
                },
            },
            {
                "id": "i1",
                "type": "image",
                "image": {"token": "IMG_TOK_1"},
            },
        ]
        md, stats = mod.render_whiteboard_markdown("WB002", nodes)
        self.assertEqual(stats["edge_count"], 1)
        self.assertEqual(stats["image_count"], 1)
        self.assertIn("**分区：草稿**", md)
        self.assertIn("首页点击Library --[已登录 / 校验通过]--> 进入音频列表", md)

    def test_fetch_feishu_prd_inlines_whiteboard_and_writes_files(self) -> None:
        doc_payload = {
            "ok": True,
            "identity": "bot",
            "data": {
                "document": {
                    "content": (
                        "# 示例需求\n\n"
                        "正文描述\n\n"
                        '<whiteboard token="WB123"></whiteboard>\n\n'
                        '<cite doc-id="SHT1" file-type="sheets" title="音频总表" type="doc"></cite>\n'
                        "![图](https://feishu.cn/file/FILE99)\n"
                    )
                }
            },
        }
        wb_payload = {
            "ok": True,
            "data": {
                "nodes": [
                    {
                        "id": "r1",
                        "type": "mind_map",
                        "x": 0,
                        "y": 0,
                        "mind_map": {"parent_id": ""},
                        "text": {"text": "核心流程", "line_through": False},
                    }
                ]
            },
        }

        def fake_run(_cli: str, args: list[str], **_kwargs: object) -> dict[str, object]:
            if args[:2] == ["docs", "+fetch"]:
                return doc_payload
            if args[:2] == ["whiteboard", "+export"]:
                return wb_payload
            raise AssertionError(f"unexpected args: {args}")

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "prd"
            with mock.patch.object(mod, "run_lark_cli", side_effect=fake_run):
                meta = mod.fetch_feishu_prd(
                    "https://example.feishu.cn/wiki/ABC",
                    out_dir=out_dir,
                    cli_bin="/fake/lark-cli",
                )
            self.assertEqual(meta["backend"], "lark-cli")
            self.assertEqual(meta["title"], "示例需求")
            self.assertEqual(meta["whiteboards_extracted"], 1)
            self.assertEqual(len(meta["citations"]), 1)
            self.assertEqual(meta["file_tokens"], ["FILE99"])
            prd_text = (out_dir / "prd.md").read_text(encoding="utf-8")
            self.assertIn("- 核心流程", prd_text)
            self.assertNotIn("<whiteboard", prd_text)
            self.assertTrue((out_dir / "whiteboards" / "WB123.md").is_file())
            saved_meta = json.loads((out_dir / "prd-meta.json").read_text(encoding="utf-8"))
            self.assertEqual(saved_meta["title"], "示例需求")

    def test_auto_backend_falls_back_to_mcp_when_cli_fails(self) -> None:
        fake_mcp_result = {
            "backend": "feishu-mcp",
            "source": "https://example.feishu.cn/wiki/ABC",
            "title": "MCP兜底需求",
            "identity": "mcp",
            "raw_markdown_chars": 12,
            "combined_markdown_chars": 20,
            "whiteboard_count": 1,
            "whiteboards_extracted": 1,
            "whiteboards": [{"token": "WB1"}],
            "citations": [],
            "file_tokens": [],
            "markdown": "# MCP兜底需求\n\n正文\n",
        }
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "prd"
            with (
                mock.patch.object(mod, "find_lark_cli", return_value="/fake/lark-cli"),
                mock.patch.object(mod, "_fetch_via_cli", side_effect=RuntimeError("cli broken")),
                mock.patch.object(mod, "find_mcp_command", return_value=(["node", "fake.js"], {})),
                mock.patch.object(mod, "_fetch_via_mcp", return_value=dict(fake_mcp_result)),
            ):
                meta = mod.fetch_feishu_prd(
                    "https://example.feishu.cn/wiki/ABC",
                    out_dir=out_dir,
                    backend="auto",
                )
            self.assertEqual(meta["backend"], "feishu-mcp")
            self.assertIn("cli broken", meta["fallback_reason"])
            self.assertIn("MCP兜底需求", (out_dir / "prd.md").read_text(encoding="utf-8"))

    def test_auto_backend_falls_back_to_mcp_when_cli_missing(self) -> None:
        fake_mcp_result = {
            "backend": "feishu-mcp",
            "source": "https://example.feishu.cn/wiki/ABC",
            "title": "无CLI走MCP",
            "identity": "mcp",
            "raw_markdown_chars": 10,
            "combined_markdown_chars": 10,
            "whiteboard_count": 0,
            "whiteboards_extracted": 0,
            "whiteboards": [],
            "citations": [],
            "file_tokens": [],
            "markdown": "# 无CLI走MCP\n",
        }
        with (
            mock.patch.object(mod, "find_lark_cli", return_value=None),
            mock.patch.object(mod, "find_mcp_command", return_value=(["node", "fake.js"], {})),
            mock.patch.object(mod, "_fetch_via_mcp", return_value=dict(fake_mcp_result)),
        ):
            meta = mod.fetch_feishu_prd("https://example.feishu.cn/wiki/ABC", backend="auto")
        self.assertEqual(meta["backend"], "feishu-mcp")
        self.assertIn("lark-cli", meta["fallback_reason"])

    def test_both_cli_and_mcp_missing_raises_clear_hint(self) -> None:
        with (
            mock.patch.object(mod, "find_lark_cli", return_value=None),
            mock.patch.object(mod, "find_mcp_command", return_value=None),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                mod.fetch_feishu_prd("https://example.feishu.cn/wiki/ABC", backend="auto")
        self.assertIn("@larksuite/cli", str(ctx.exception))
        self.assertIn("MCP", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
