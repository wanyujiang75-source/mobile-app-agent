#!/usr/bin/env python3
"""Unit tests for deterministic Markdown & XMind-outline review document export."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REVIEW_DIR = SCRIPT_DIR.parents[1] / "app-test-review" / "scripts"
for p in (SCRIPT_DIR, REVIEW_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import export_review_docs as exporter  # type: ignore
import lint_cases  # type: ignore


def _sample_cases() -> list[dict]:
    return [
        {
            "id": "TC-001",
            "title": "首页主链路进入详情并返回",
            "priority": "P0",
            "mode": "auto",
            "requirement_ids": ["REQ-001"],
            "steps": [
                {"action": "打开首页点击首张卡片", "expected": "进入卡片详情页并显示标题"},
                {"action": "点击返回按钮", "expected": "回到首页列表且顶部导航可见"},
            ],
        },
        {
            "id": "TC-002",
            "title": "修改收藏状态冷启持久化并恢复原值",
            "priority": "P1",
            "mode": "auto",
            "requirement_ids": ["REQ-001"],
            "steps": [
                {"action": "在详情页点击收藏按钮", "expected": "收藏图标高亮"},
                {"action": "杀进程重启后重进详情页", "expected": "收藏图标仍为高亮态"},
                {"action": "再次点击收藏取消恢复原值", "expected": "收藏图标恢复未高亮态"},
            ],
        },
        {
            "id": "TC-003",
            "title": "旧版覆盖升级后抓包确认无旧同步请求",
            "priority": "P2",
            "mode": "manual",
            "requirement_ids": ["REQ-001"],
            "steps": [
                {"action": "覆盖安装新包并抓包遍历核心页", "expected": "抓包中不存在废弃同步接口调用"},
            ],
        },
    ]


class ExportReviewDocsTests(unittest.TestCase):
    def test_exports_cases_md_and_xmind_outline_with_review_and_plan(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cases_path = root / "cases.json"
            cases_bytes = json.dumps(_sample_cases(), ensure_ascii=False, indent=2).encode("utf-8")
            cases_path.write_bytes(cases_bytes)
            digest = hashlib.sha256(cases_bytes).hexdigest()

            lint_res = lint_cases.lint_cases(_sample_cases(), ["REQ-001"], cases_digest=digest, profile="regular")
            review_path = root / "review-manifest.json"
            review_path.write_text(json.dumps(lint_res["review_manifest"], ensure_ascii=False, indent=2), encoding="utf-8")

            plan_path = root / "test-plan.json"
            plan_path.write_text(
                json.dumps(
                    {
                        "title": "示例功能测试方案",
                        "profile": "regular",
                        "cases_digest": digest,
                        "open_questions": ["取消收藏时是否弹二次确认待产品明确"],
                        "test_points": [
                            {
                                "id": "TP-001",
                                "module": "首页与详情",
                                "title": "主链路与收藏持久化",
                                "method": "场景法 / 状态转换",
                                "case_ids": ["TC-001", "TC-002"],
                            },
                            {
                                "id": "TP-002",
                                "module": "升级与兼容",
                                "title": "抓包与旧请求清理",
                                "method": "错误推测",
                                "case_ids": ["TC-003"],
                            },
                        ],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            out_md = root / "cases.md"
            out_xmind = root / "cases-xmind.md"
            summary = exporter.export_review_docs(
                cases_path,
                review_path=review_path,
                plan_path=plan_path,
                out_md=out_md,
                out_xmind_md=out_xmind,
            )
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["case_count"], 3)
            self.assertEqual(summary["priority_counts"], {"P0": 1, "P1": 1, "P2": 1, "P3": 0})

            md = out_md.read_text(encoding="utf-8")
            self.assertIn("示例功能测试方案", md)
            self.assertIn("取消收藏时是否弹二次确认待产品明确", md)
            self.assertIn("TP-001", md)
            self.assertIn("推荐首轮勾跑（P0+P1 ready）", md)
            self.assertIn("TC-001, TC-002", md)
            self.assertIn("第四组：人工验证项", md)

            xmind = out_xmind.read_text(encoding="utf-8")
            self.assertIn("# 示例功能测试方案", xmind)
            self.assertIn("## 首页与详情", xmind)
            self.assertIn("#### [TC-001][P0][auto][ready]", xmind)
            self.assertIn("- 步骤 1：", xmind)
            self.assertIn("  - 预期：", xmind)

    def test_rejects_mismatched_review_digest_and_unknown_plan_case_id(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cases_path = root / "cases.json"
            cases_path.write_text(json.dumps(_sample_cases(), ensure_ascii=False), encoding="utf-8")
            bad_review = root / "review.json"
            bad_review.write_text(
                json.dumps({"schema": "case-review-v1", "cases_digest": "0" * 64, "items": []}, ensure_ascii=False),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(exporter.ExportError, "cases_digest"):
                exporter.export_review_docs(cases_path, review_path=bad_review, out_md=root / "out.md")

            bad_plan = root / "plan.json"
            bad_plan.write_text(
                json.dumps({"test_points": [{"id": "TP-1", "case_ids": ["TC-999"]}]}, ensure_ascii=False),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(exporter.ExportError, "TC-999"):
                exporter.export_review_docs(cases_path, plan_path=bad_plan, out_md=root / "out.md")

    def test_without_review_marks_unreviewed_not_ready(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cases_path = root / "cases.json"
            cases_path.write_text(json.dumps(_sample_cases(), ensure_ascii=False), encoding="utf-8")
            out_md = root / "cases.md"
            proc = subprocess.run(
                [sys.executable, "-B", str(SCRIPT_DIR / "export_review_docs.py"), str(cases_path), "--out-md", str(out_md)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            md = out_md.read_text(encoding="utf-8")
            self.assertIn("尚未完成 AI 静态预审", md)
            self.assertNotIn("推荐首轮勾跑", md)


if __name__ == "__main__":
    unittest.main()
