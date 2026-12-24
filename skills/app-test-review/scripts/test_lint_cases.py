"""Offline review policy and manifest compatibility tests."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import lint_cases as lint

HERE = Path(__file__).resolve().parent
RUNNER = HERE.parents[1] / "app-test-runner" / "scripts"
sys.path.insert(0, str(RUNNER))
from approval_contract import load_review_manifest


def cases(count=6):
    actions = ["搜索商品", "切换标签", "修改昵称", "查看价格", "选择排序", "关闭筛选"]
    return [
        {
            "id": f"TC-{i + 1:03}",
            "title": action,
            "mode": "auto",
            "priority": "P0",
            "requirement_ids": ["REQ-001"],
            "steps": [{"action": action, "expected": "显示「完成」文案"}],
        }
        for i, action in enumerate(actions[:count])
    ]


class LintPolicyTests(unittest.TestCase):
    def test_missing_and_invalid_mode_or_priority_are_blocked(self):
        for field, values in (
            ("mode", (None, "", "AUTO", "automatic", 42, [])),
            ("priority", (None, "", "P4", "p0", 1, {})),
        ):
            for value in values:
                for mode in (("auto", "manual") if field == "priority" else ("auto",)):
                    with self.subTest(field=field, value=value, mode=mode):
                        case = cases(1)[0]
                        case["mode"] = mode
                        if value is None:
                            del case[field]
                        else:
                            case[field] = value
                        result = lint.lint_cases([case])
                        code = f"invalid_{field}"
                        finding = next(f for f in result["findings"] if f["code"] == code)
                        self.assertEqual(finding["severity"], "high")
                        self.assertIs(finding["execution_ready"], False)
                        self.assertFalse(result["ok"])
                        self.assertFalse(result["fast_pass"])
                        self.assertEqual(result["triage"]["blocked"], [case["id"]])
                        item = result["review_manifest"]["items"][0]
                        self.assertEqual(item["readiness"], "blocked")
                        self.assertIn(code, item["blockers"])

    def test_regular_profile_coverage_hints_at_exact_thresholds(self):
        for count, expected in (
            (2, set()),
            (3, {"missing_p1_coverage"}),
            (5, {"missing_p1_coverage"}),
            (6, {"missing_p1_coverage", "missing_p2_coverage"}),
        ):
            with self.subTest(count=count):
                result = lint.lint_cases(cases(count))
                coverage = {f["code"]: f for f in result["findings"] if f["code"] in {
                    "missing_p1_coverage", "missing_p2_coverage",
                }}
                self.assertEqual(set(coverage), expected)
                for finding in coverage.values():
                    self.assertEqual(finding["severity"], "info")
                    self.assertEqual(finding["case_id"], "*")
                    self.assertIs(finding["execution_ready"], True)
                self.assertTrue(result["ok"])
                self.assertTrue(result["fast_pass"])
                self.assertEqual(result["profile"], "regular")
                self.assertEqual(result["priority_counts"], {"P0": count, "P1": 0, "P2": 0, "P3": 0})
                self.assertEqual(result["review_manifest"]["global_blockers"], [])

    def test_coverage_present_or_smoke_profile_suppresses_hints(self):
        data = cases()
        smoke = lint.lint_cases(data, profile="smoke")
        self.assertTrue(smoke["fast_pass"])
        self.assertEqual(smoke["profile"], "smoke")
        self.assertFalse(any(f["code"] in {"missing_p1_coverage", "missing_p2_coverage"} for f in smoke["findings"]))
        data[0]["priority"] = "P1"
        data[1]["priority"] = "P2"
        data[2]["priority"] = "P3"
        regular = lint.lint_cases(data)
        self.assertTrue(regular["fast_pass"])
        self.assertFalse(any(f["code"] in {"missing_p1_coverage", "missing_p2_coverage"} for f in regular["findings"]))
        self.assertEqual(regular["priority_counts"], {"P0": 3, "P1": 1, "P2": 1, "P3": 1})
        invalid = lint.lint_cases(data + [None, {"id": "INVALID", "mode": "auto", "priority": "P9"}])
        self.assertEqual(invalid["priority_counts"], regular["priority_counts"])
        with self.assertRaisesRegex(ValueError, "profile"):
            lint.lint_cases(data, profile="unknown")
        with self.assertRaisesRegex(ValueError, "profile"):
            lint._finalize_lint_result(data, [], [], [], profile="unknown")

    def test_destructive_action_order_and_negated_cancel_contexts(self):
        for action, expected, destructive in (
            ("点击全部移除", "商品列表为空", True),
            ("清空所有库存", "库存数量为 0", True),
            ("确认清空全部愿望单", "愿望单列表为空", True),
            ("取消全部移除", "列表不被清空", False),
            ("取消清空", "列表仍可见", False),
            ("不清空列表", "原列表仍可见", False),
            ("确认列表不被清空", "原列表仍可见", False),
            ("确认未清空列表", "原列表仍可见", False),
            ("防误清空库存", "原库存仍可见", False),
            ("点击全部移除后点击取消", "列表仍可见", False),
            ("取消全部移除后确认清空库存", "库存数量为 0", True),
        ):
            with self.subTest(action=action):
                data = cases(2)
                data[0]["title"] = "商品管理"
                data[0]["steps"] = [{"action": action, "expected": expected}]
                result = lint.lint_cases(data)
                findings = [f for f in result["findings"] if f["code"] == "destructive_order"]
                self.assertEqual([f["case_id"] for f in findings], ["TC-001"] if destructive else [])
                if destructive:
                    self.assertEqual(findings[0]["severity"], "warning")
                    self.assertTrue(findings[0]["execution_ready"])

    def test_title_fallback_ignores_negation_and_expected_only_mentions(self):
        for title, action, expected, destructive in (
            ("全部移除商品", "确认操作", "列表为空", True),
            ("全部移除确认弹窗", "点击取消", "列表不被清空", False),
            ("取消全部移除", "点击取消", "列表保留", False),
            ("查看库存", "打开页面", "展示「全部移除」按钮", False),
        ):
            with self.subTest(title=title):
                data = cases(2)
                data[0]["title"] = title
                data[0]["steps"] = [{"action": action, "expected": expected}]
                result = lint.lint_cases(data)
                self.assertEqual(any(f["code"] == "destructive_order" for f in result["findings"]), destructive)

    def test_multi_step_cancel_confirmation_is_not_destructive(self):
        for decision, destructive in (("点击「取消」", False), ("点击「确认」", True)):
            with self.subTest(decision=decision):
                data = cases(2)
                data[0]["title"] = "全部移除确认"
                data[0]["steps"] = [
                    {"action": "点击「全部移除」", "expected": "出现确认弹窗"},
                    {"action": decision, "expected": "显示商品列表"},
                ]
                result = lint.lint_cases(data)
                self.assertEqual(any(f["code"] == "destructive_order" for f in result["findings"]), destructive)


class LintCliTests(unittest.TestCase):
    def test_manifest_profile_and_counts_survive_strict_and_scenario_refinalization(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "cases.json"
            manifest = root / "review.json"
            scenario = root / "invalid-scenario.json"
            scenario.write_text("{}", encoding="utf-8")
            source.write_text(json.dumps(cases(), ensure_ascii=False), encoding="utf-8")
            for profile in ("regular", "smoke"):
                for invalid_scenario in (False, True):
                    with self.subTest(profile=profile, invalid_scenario=invalid_scenario):
                        cmd = [
                            sys.executable, "-B", str(HERE / "lint_cases.py"), str(source),
                            "--strict", "--profile", profile, "--emit-review-manifest", str(manifest),
                        ]
                        if invalid_scenario:
                            cmd.extend(["--scenario", str(scenario)])
                        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
                        self.assertEqual(proc.returncode, int(invalid_scenario), proc.stderr)
                        result = json.loads(proc.stdout)
                        doc, _ = load_review_manifest(manifest, cases_path=source)
                        self.assertEqual(result["profile"], profile)
                        self.assertEqual(result["priority_counts"], {"P0": 6, "P1": 0, "P2": 0, "P3": 0})
                        self.assertEqual(doc["profile"], profile)
                        self.assertEqual(doc["priority_counts"], result["priority_counts"])
                        self.assertEqual(doc["global_blockers"], ["invalid_scenario_contract"] if invalid_scenario else [])
                        self.assertEqual(result["fast_pass"], not invalid_scenario)
                        codes = {f["code"] for f in result["findings"]}
                        self.assertEqual("missing_p1_coverage" in codes, profile == "regular")
                        self.assertEqual("missing_p2_coverage" in codes, profile == "regular")


if __name__ == "__main__":
    unittest.main()
