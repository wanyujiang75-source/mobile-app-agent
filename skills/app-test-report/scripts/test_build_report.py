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
    def test_diagnosis_contract_and_inconclusive_reproduction(self):
        manifest = base_manifest()
        case = manifest["cases"][1]
        case.update(diagnosis="business_assertion", needs_diagnosis=True,
                    defect_label="pending_confirmation", reproduction_status="inconclusive")
        report = mod.build_report(manifest)
        self.assertEqual(report["metrics"]["pending_defects"], 1)
        self.assertEqual(report["metrics"]["confirmed_defects"], 0)
        html = mod.render_html(report, compress_images=False)
        for label in ("待确认 · 复现受阻", "待诊断 · 需分析现场", "业务断言失败", "1 条用例待诊断"):
            self.assertIn(label, html)
        self.assertNotIn("待确认 · 二次未复现", html)
        for key, bad in (("diagnosis", "other"), ("diagnosis", None), ("diagnosis", []),
                         ("needs_diagnosis", 1), ("needs_diagnosis", "true"), ("needs_diagnosis", None),
                         ("defect_label", "confirmed_defect"), ("reproduction_status", "unknown")):
            with self.subTest(key=key, bad=bad):
                invalid = {**manifest, "cases": [{**case, key: bad}]}
                with self.assertRaises(mod.ContractError):
                    mod.build_report(invalid)

    def test_diagnosis_executive_rows_and_verdict(self):
        manifest = base_manifest()
        case = manifest["cases"][1]
        for key in mod.REPRODUCTION_FIELDS:
            del case[key]
        case.update(diagnosis="locator_or_interaction", needs_diagnosis=True)
        report = mod.build_report(manifest)
        row, = mod._auto_executive_rows(report["cases"], "defects")
        self.assertEqual(row["category"], "待诊断交互失败")
        self.assertFalse(row["confirmed"])
        self.assertIn("待诊断交互失败", mod.render_html(report, compress_images=False))
        for status in ("blocked", "error"):
            for kind in mod.DIAGNOSIS_LABELS:
                with self.subTest(status=status, kind=kind):
                    issue = {**case, "status": status, "diagnosis": kind, "log": "UNAVAILABLE"}
                    row, = mod._auto_executive_rows([issue], "execution_issues")
                    expected = "system_error" if kind in {"script_syntax", "transient_infra", "evidence_missing"} else "needs_review"
                    self.assertEqual(row["judgment"], expected)
        manifest.update(run_status="passed", cases=[manifest["cases"][0]])
        manifest["cases"][0]["needs_diagnosis"] = True
        report = mod.build_report(manifest)
        report["summary_notes"] = [{"level": "ok", "title": "自定义", "body": "说明"}]
        html = mod.render_html(report, compress_images=False)
        self.assertIn("1 条用例待诊断", html)
        self.assertNotIn(">验收通过<", html)

    def test_recovery_framing_only_filtered_from_summary(self):
        manifest = base_manifest()
        case = manifest["cases"][1]
        case["log"] = "真实现场\n[Recovery: agent-session-reset]\n[Attempt 2 (error-retry): error]"
        report = mod.build_report(manifest)
        self.assertEqual(mod._derive_case_summary(report["cases"][1]), "真实现场")
        self.assertIn(case["log"], mod.render_html(report, compress_images=False))
        self.assertNotIn("diagnosis", report["cases"][1])

    def test_summary_ignores_optional_warnings_and_boilerplate_but_preserves_log(self):
        manifest = base_manifest()
        case = manifest["cases"][1]
        case["log"] = "\n".join([
            "Warning: Element not found: Text matching regex: 稍后",
            'Tap on (Optional) "稍后"... WARNED', "WARNED Element not found",
            "Possible causes:", "- Element selector not found", "- Element may be not visible",
            "- This could be a real regression", "==== Debug output",
            "Assertion 'Later' failed. Check the UI hierarchy",
            "[Attempt 1: failed] [Attempt 2: failed]", "--- 原始日志", "--- Raw error",
            'Assert that "首页" is not visible... COMPLETED',
            'Assert that "确认" is visible... FAILED', "Command failed (tcp:123): closed",
        ])
        report = mod.build_report(manifest)
        summary = mod._derive_case_summary(report["cases"][1])
        self.assertIn("页面未出现预期内容「确认」", summary)
        self.assertNotIn("稍后", summary)
        html = mod.render_html(report)
        self.assertIn('Warning: Element not found: Text matching regex: 稍后', html)
        self.assertIn('Assert that &quot;确认&quot; is visible... FAILED', html)
        self.assertNotIn("稍后", html.split("<h2>逐项结果</h2>")[0])
        case["log"] = "真实现场\nWarning: Element not found: 稍后\nTap on (Optional) WARNED"
        self.assertIn("真实现场", mod._derive_case_summary(case))
        case["log"] = "Warning: Element not found: 稍后\nWARNED"
        self.assertNotIn("稍后", mod._derive_case_summary(case))

    def test_explicit_summary_then_qa_review_takes_priority(self):
        case = base_manifest()["cases"][1]
        case["log"] = "Parsing Failed\n  [QA 复核：确认键被遮挡]  \nWarning: Element not found"
        self.assertEqual(mod._derive_case_summary(case), "QA 复核：确认键被遮挡")
        case["summary"] = "已人工核对"
        self.assertEqual(mod._derive_case_summary(case), "已人工核对")
        del case["summary"]
        case["log"] = "[QA Audit: checked] more detail"
        self.assertEqual(mod._derive_case_summary(case), case["log"])
        case["log"] = "[QA Audit: " + "a" * 250 + "]"
        self.assertEqual(len(mod._derive_case_summary(case)), 220)

    def test_humanize_tool_errors(self):
        for line, expected in (
            ('Assertion is false: "首页" is visible', "页面未出现预期内容「首页」"),
            ('Assert that "首页" is visible... FAILED', "页面未出现预期内容「首页」"),
            ('Assertion is false: "弹窗" is not visible', "页面仍残留不应出现的内容「弹窗」"),
            ('Assert that "弹窗" is not visible... FAILED', "页面仍残留不应出现的内容「弹窗」"),
            ('Tap on "确定"... FAILED', "未找到可点击控件「确定」"),
            ("command timed out after 12.5s", "执行超时（12.5s），设备响应过慢或流程阻塞"),
            ("Parsing Failed", "自动化脚本语法解析失败（非 App 产品缺陷）"),
            ("io.grpc.StatusRuntimeException: UNAVAILABLE", "真机 USB/ADB 或测试驱动连接中断"),
            ("Command failed (tcp:123): closed", "真机 USB/ADB 或测试驱动连接中断"),
            ("error: device 'D1' not found", "真机 USB/ADB 或测试驱动连接中断"),
            ("No attributable failed screenshot", "未采集到有效真机截图证据"),
            ("FAIL tapOn target missing: {'text': '返回'}", "未找到可点击控件「返回」"),
            ("FAIL assertVisible {'id': 'home'}", "页面未出现预期内容「home」"),
            ("FAIL assertNotVisible {'text': '弹窗'}", "页面仍残留不应出现的内容「弹窗」"),
            ("iOS execution error: WDA request POST /session failed: closed", "iOS 测试驱动请求失败，请检查 WDA 连接"),
            ("   Other error   ", "Other error"),
        ):
            with self.subTest(line=line):
                self.assertEqual(mod._humanize_error_line(line), expected)
        self.assertEqual(len(mod._humanize_error_line("x" * 200)), 180)

    def test_explicit_tables_are_escaped_and_do_not_recalculate_metrics(self):
        manifest = base_manifest()
        baseline = mod.build_report(manifest)
        manifest["defects"] = [{
            "id": "DEF-11", "severity": "P0", "category": "功能阻断",
            "description": "点击 `<img src=x onerror=alert(1)>` 后 <script>bad()</script>",
            "case_ids": ["TC-002", "TC-003"], "case_scope": "全部同步用例",
            "evidence": [{"label": "现场.png", "case_id": "TC-002"}, "<svg/onload=bad()>"],
            "status": "pending",
        }]
        manifest["execution_issues"] = [{
            "id": "ERR-09", "category": "脚本定位", "description": "未找到 `登录`",
            "case_ids": ["TC-003", '"><script>bad()</script>'],
            "suggestion": "检查 token=secret-value <b>定位</b>",
            "evidence": [{"label": "日志", "case_id": "TC-003"}, {"label": "未关联"}],
        }]
        report = mod.build_report(manifest)
        self.assertEqual(report["metrics"], baseline["metrics"])
        self.assertEqual(report["cases"], baseline["cases"])
        self.assertNotIn("secret-value", json.dumps(report))
        html = mod.render_html(report)
        headings = ["验收判断", "缺陷跟踪总表", "执行异常与边界汇总表", "逐项结果"]
        positions = [html.index(f"<h2>{heading}</h2>") for heading in headings]
        self.assertEqual(positions, sorted(positions))
        tables = html[positions[1]:positions[-1]]
        for value in ("DEF-11", "ERR-09", "P0", "功能阻断", "待确认", "全部同步用例",
                      "脚本定位", "现场.png", "日志", "未关联", "[redacted]"):
            self.assertIn(value, tables)
        self.assertNotIn("DEF-01", tables)
        self.assertNotIn("secret-value", tables)
        self.assertNotIn("<script>bad()", html)
        self.assertNotIn("<svg", html)
        self.assertNotIn("<b>定位", html)
        self.assertNotIn("<img src=x", html)
        self.assertIn('<code class="inline-code">&lt;img src=x onerror=alert(1)&gt;</code>', tables)
        self.assertIn('<code class="inline-code">登录</code>', tables)
        for cid in ("TC-002", "TC-003"):
            self.assertIn(f'id="case-{cid}"', html)
            self.assertIn(f'href="#case-{cid}"', tables)
        self.assertNotIn('href="#case-&quot;', tables)
        self.assertIn('class="case"', html)

    def test_auto_tables_and_explicit_empty_lists(self):
        manifest = base_manifest()
        manifest["cases"][1].update(log='Tap on "登录"... FAILED', priority="P2")
        manifest["cases"][2].update(status="blocked", summary="账号未授权")
        manifest["cases"].append({
            **manifest["cases"][0], "id": "TC-004", "status": "error", "screenshot": "",
            "log": "command timed out after 15s",
        })
        report = mod.build_report(manifest)
        self.assertNotIn("defects", report)
        self.assertNotIn("execution_issues", report)
        tables = mod.render_html(report).split("<h2>逐项结果</h2>")[0]
        for value in ("DEF-01", "P2", "功能断言失败", "未找到可点击控件「登录」",
                      "TC-002_failure.png", "ERR-01", "ERR-02", "账号未授权",
                      "执行超时（15s）", "TC-004.log"):
            self.assertIn(value, tables)
        self.assertNotIn("DEF-02", tables)
        manifest.update(defects=[], execution_issues=[])
        report = mod.build_report(manifest)
        self.assertEqual(report["defects"], [])
        self.assertEqual(report["execution_issues"], [])
        tables = mod.render_html(report).split("<h2>逐项结果</h2>")[0]
        self.assertIn("本轮实测未发现确认产品缺陷（0 条）。", tables)
        self.assertNotIn("DEF-01", tables)
        self.assertIn("执行异常与边界汇总表", tables)
        self.assertNotIn("ERR-01", tables)

    def test_execution_issue_judgment_distinguishes_system_error_review_and_defect(self):
        manifest = base_manifest()
        manifest["cases"][2].update(status="blocked", summary="账号前置未就绪")
        manifest["cases"].append({
            **manifest["cases"][0], "id": "TC-004", "status": "error", "screenshot": "",
            "log": "command timed out after 15s",
        })
        manifest["cases"].append({
            **manifest["cases"][0], "id": "TC-005", "status": "error", "screenshot": "",
            "log": "App crashed with SIGABRT",
        })
        manifest["execution_issues"] = [
            {
                "id": "ERR-01",
                "judgment": "system_error",
                "category": "驱动超时",
                "case_ids": ["TC-004"],
                "description": "ColorOS 冷启 15s 超时（非产品缺陷）",
            },
            {
                "id": "ERR-02",
                "judgment": "needs_review",
                "category": "前置状态未归零",
                "case_ids": ["TC-003"],
                "description": "受前序用例残留影响，需人工补验",
            },
            {
                "id": "ERR-03",
                "judgment": "product_defect",
                "category": "闪退崩溃",
                "case_ids": ["TC-005"],
                "description": "复核确认 App 触发 SIGABRT 闪退，已同步登记缺陷表",
            },
        ]
        report = mod.build_report(manifest)
        self.assertEqual([r["judgment"] for r in report["execution_issues"]],
                         ["system_error", "needs_review", "product_defect"])
        html = mod.render_html(report, compress_images=False)
        tables, cards = html.split("<h2>逐项结果</h2>", 1)
        self.assertIn('<th scope="col">性质判定</th>', tables)
        self.assertIn("性质判定汇总：", tables)
        for label in ("系统执行异常（非产品缺陷）", "执行异常 · 待人工确认", "判定为真实缺陷"):
            self.assertIn(label, tables)
            self.assertIn(label, cards)
        self.assertIn('class="tag judgment-system">系统执行异常（非产品缺陷）</span>', cards)
        self.assertIn('class="tag judgment-review">执行异常 · 待人工确认</span>', cards)
        self.assertIn('class="tag judgment-defect">判定为真实缺陷</span>', cards)

    def test_pending_defect_defaults_to_p1_and_links_to_log(self):
        manifest = base_manifest()
        case = manifest["cases"][1]
        case.update(defect_label="pending_confirmation", reproduction_status="not_reproduced",
                    screenshot="", summary="点击后未跳转")
        tables = mod.render_html(mod.build_report(manifest)).split("<h2>逐项结果</h2>")[0]
        self.assertIn("待确认缺陷", tables)
        self.assertIn("点击后未跳转", tables)
        self.assertIn('class="tag severity-P1">P1', tables)
        self.assertIn('href="#case-TC-002">TC-002.log</a>', tables)
        self.assertNotIn("执行异常与边界汇总表", tables)

    def test_empty_defects_without_manifest_override(self):
        manifest = base_manifest()
        manifest["cases"] = [manifest["cases"][0]]
        html = mod.render_html(mod.build_report(manifest))
        self.assertIn("缺陷跟踪总表", html)
        self.assertIn("本轮实测未发现确认产品缺陷（0 条）。", html)
        self.assertNotIn("执行异常与边界汇总表", html)

    def test_executive_fields_reject_invalid_rows_and_nested_evidence(self):
        for key in ("defects", "execution_issues"):
            row = {"id": "A", "category": "类型", "description": "现象"}
            if key == "defects":
                row["severity"] = "P1"
            invalid = [
                None, {}, [row] * 101, [None], [{}],
                *[[{**row, field: value}] for field, value in (
                    ("unknown", True), ("id", "x" * 65), ("id", " "), ("category", "x" * 121),
                    ("description", "x" * 2401), ("case_ids", ["a"] * 51),
                    ("case_ids", ["x" * 65]), ("case_ids", [1]), ("evidence", ["a"] * 21),
                    ("evidence", ["x" * 241]), ("evidence", [{"case_id": "A"}]),
                    ("evidence", [{"label": "A", "other": 1}]), ("evidence", [{"label": 1}]),
                    ("evidence", [{"label": "A", "case_id": "x" * 65}]),
                )],
            ]
            if key == "defects":
                invalid.extend([[{**row, field: value}] for field, value in (
                    ("severity", "P4"), ("confirmed", 1), ("status", "closed"), ("case_scope", "x" * 241),
                )])
            else:
                invalid.extend([[{**row, field: value}] for field, value in (
                    ("suggestion", "x" * 601), ("judgment", "invalid_kind"), ("judgment", 1),
                )])
            for value in invalid:
                with self.subTest(key=key, value=str(value)[:80]), self.assertRaises(mod.ContractError):
                    mod.build_report({**base_manifest(), key: value})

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
            manifest = base_manifest()
            manifest["execution_issues"] = [
                {"id": "ERR-03", "category": "输入法", "description": "无法输入中文"}
            ]
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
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
            self.assertEqual(rep_json["execution_issues"], manifest["execution_issues"])
            self.assertNotIn("defects", rep_json)
            self.assertIn("ERR-03", html)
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
