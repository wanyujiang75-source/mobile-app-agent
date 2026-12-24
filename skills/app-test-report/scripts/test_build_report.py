#!/usr/bin/env python3
from __future__ import annotations

import base64
import json
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import build_report as mod  # noqa: E402


def make_png_b64(width: int = 2, height: int = 2) -> str:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    raw_rows = b"".join(b"\x00" + b"\xff\x00\x00" * width for _ in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw_rows)) + chunk(b"IEND", b"")
    return base64.b64encode(png).decode("ascii")


def base_manifest() -> dict:
    png = make_png_b64()
    return {
        "project_id": "wishly",
        "task_id": "task-1",
        "requirement_id": "WISHLY-180",
        "case_revision": "rev-1",
        "run_id": "run-001",
        "version_id": "1.8.0-build1",
        "digest": "a" * 64,
        "selection_digest": "b" * 64,
        "app_id": "com.niubi.testapp",
        "environment_revision": "launch-v1",
        "serial": "d5f39352",
        "run_status": "failed",
        "cases": [
            {
                "id": "TC-001",
                "title": "首页切换正常",
                "mode": "auto",
                "requirement_ids": ["WISHLY-180"],
                "status": "passed",
                "log": "[engine: legacy]\nAssert that \"Personal\" is visible... COMPLETED\n",
                "screenshot": png,
            },
            {
                "id": "TC-002",
                "title": "置顶上限提示 <script>alert(1)</script>",
                "mode": "auto",
                "requirement_ids": ["WISHLY-180"],
                "status": "failed",
                "log": "Assert failed: toast not found\n/Users/me/.maestro/tests/2026/maestro.log\n",
                "screenshot": png,
                "defect_label": "confirmed_defect",
                "reproduction_status": "reproduced",
                "reproduction_attempts": 2,
            },
            {
                "id": "TC-003",
                "title": "多语言视觉人工核验",
                "mode": "manual",
                "requirement_ids": ["WISHLY-180"],
                "status": "not_run",
            },
        ],
    }


class BuildReportTests(unittest.TestCase):
    def test_polished_html_sections_filters_lightbox_and_xss_escape(self) -> None:
        report = mod.build_report(base_manifest())
        html = mod.render_html(report, compress_images=False)
        self.assertIn("WISHLY-180 真机验收报告", html)
        self.assertIn("<h2>验收判断</h2>", html)
        self.assertIn("<h2>逐项结果</h2>", html)
        self.assertIn("<h2>执行与证据范围</h2>", html)
        self.assertIn("<dialog", html)
        self.assertIn('button data-s="todo"', html)
        self.assertIn("真实缺陷 · 二次复现", html)
        # Must escape raw HTML/script in title
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        # Summary should pick the actual assertion error line, not the .maestro/tests path
        self.assertIn("Assert failed: toast not found", html)
        self.assertNotIn("：<p>/Users/me/.maestro/tests/", html)

    def test_cli_with_optional_cases_json_adds_priority_and_steps_table(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            manifest_path = tmp_dir / "manifest.json"
            cases_path = tmp_dir / "cases.json"
            out_dir = tmp_dir / "out"
            manifest_path.write_text(json.dumps(base_manifest()), encoding="utf-8")
            cases_path.write_text(
                json.dumps(
                    [
                        {
                            "id": "TC-001",
                            "title": "首页切换正常",
                            "priority": "P0",
                            "mode": "auto",
                            "requirement_ids": ["WISHLY-180"],
                            "steps": [
                                {"action": "点击 Personal", "expected": "显示输入框与 For you"}
                            ],
                        }
                    ],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPT_DIR / "build_report.py"),
                    str(manifest_path),
                    "--cases",
                    str(cases_path),
                    "--output-dir",
                    str(out_dir),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            out = json.loads(proc.stdout)
            self.assertTrue(out["ok"])
            html = (out_dir / "report.html").read_text(encoding="utf-8")
            self.assertIn('data-p="P0"', html)
            self.assertIn("确认版步骤与预期", html)
            self.assertIn("点击 Personal", html)
            self.assertIn("显示输入框与 For you", html)
            self.assertIn('button data-s="p0"', html)
            self.assertIn('button data-s="not_run"', html)
            self.assertIn("muted-tag", html)
            rep_json = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(rep_json["metrics"]["verified_passed"], 1)
            self.assertEqual(rep_json["metrics"]["confirmed_defects"], 1)
            # --cases must NOT mutate report.json!
            self.assertNotIn("priority", rep_json["cases"][0])
            self.assertNotIn("steps", rep_json["cases"][0])

    def test_verdict_guards_against_partial_flaky_pending_and_unselected_false_pass(self) -> None:
        png = make_png_b64()
        # 1 passed + 1 not_run must NEVER show 验收通过
        m = base_manifest()
        m["run_status"] = "passed"
        m["cases"] = [
            m["cases"][0],
            {
                "id": "TC-002",
                "title": "未执行自动用例",
                "mode": "auto",
                "requirement_ids": ["WISHLY-180"],
                "status": "not_run",
            },
        ]
        html = mod.render_html(mod.build_report(m), compress_images=False)
        self.assertIn("暂缓全量验收", html)
        self.assertNotIn(">验收通过<", html)

        # 1 passed + 1 flaky must NEVER show 验收通过
        m["cases"][1]["status"] = "flaky"
        m["cases"][1]["log"] = "flaky log"
        m["cases"][1]["screenshot"] = png
        html_flaky = mod.render_html(mod.build_report(m), compress_images=False)
        self.assertIn("暂缓全量验收", html_flaky)
        self.assertNotIn(">验收通过<", html_flaky)

        # pending_confirmation with confirmed_defects=0 must NOT say 发现缺陷
        m_pend = base_manifest()
        m_pend["cases"] = [
            {
                "id": "TC-002",
                "title": "二次未复现",
                "mode": "auto",
                "requirement_ids": ["WISHLY-180"],
                "status": "failed",
                "log": "Assert failed once",
                "screenshot": png,
                "defect_label": "pending_confirmation",
                "reproduction_status": "not_reproduced",
                "reproduction_attempts": 2,
            }
        ]
        html_pend = mod.render_html(mod.build_report(m_pend), compress_images=False)
        self.assertIn("存在未通过项（待复核）", html_pend)
        self.assertNotIn(">发现缺陷<", html_pend)

        # Subset run (1 passed out of 3 designed) must warn about 2 unselected and NOT say 验收通过
        m_sub = base_manifest()
        m_sub["run_status"] = "passed"
        m_sub["cases"] = [m_sub["cases"][0]]
        rep_sub = mod.build_report(m_sub)
        enriched = mod.enrich_report_for_html(
            rep_sub,
            {
                "TC-001": {"priority": "P0", "steps": []},
                "TC-002": {"priority": "P1", "steps": []},
                "TC-003": {"priority": "P2", "steps": []},
            },
        )
        html_sub = mod.render_html(enriched, compress_images=False)
        self.assertIn("未选跑 2 条", html_sub)
        self.assertIn("暂缓全量验收", html_sub)
        self.assertNotIn(">验收通过<", html_sub)


if __name__ == "__main__":
    unittest.main()
