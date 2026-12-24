#!/usr/bin/env python3
from __future__ import annotations

import sys
import unittest
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import lint_cases as mod  # noqa: E402


def make_case(idx: int, priority: str, mode: str = "auto", title: str | None = None) -> dict:
    return {
        "id": f"TC-{idx:03d}",
        "title": title or f"模块{idx}功能验证与断言{idx}",
        "priority": priority,
        "mode": mode,
        "requirement_ids": ["REQ-001"],
        "steps": [
            {
                "action": f"进入页面{idx}并点击按钮{idx}",
                "expected": f"页面显示标题「结果{idx}」且按钮可见",
            }
        ],
    }


class LintCasesPriorityCoverageTests(unittest.TestCase):
    def test_regular_profile_flags_missing_p1_and_p2_and_p0_imbalance(self) -> None:
        cases = [make_case(i, "P0") for i in range(1, 11)]
        res = mod.lint_cases(cases, ["REQ-001"], profile="regular")
        codes = {f["code"] for f in res["findings"]}
        self.assertIn("missing_p1_coverage", codes)
        self.assertIn("missing_p2_coverage", codes)
        self.assertIn("p0_heavy_imbalance", codes)
        self.assertGreaterEqual(res["warning_count"], 3)
        self.assertFalse(res["fast_pass"])
        self.assertEqual(res["priority_counts"]["P0"], 10)

    def test_regular_profile_flags_low_p2_ratio_on_larger_suite(self) -> None:
        cases = [make_case(i, "P0") for i in range(1, 5)]
        cases += [make_case(i, "P1") for i in range(5, 14)]
        cases.append(make_case(14, "P2", title="弱网断网恢复后重新加载列表"))
        res = mod.lint_cases(cases, ["REQ-001"], profile="regular")
        codes = {f["code"] for f in res["findings"]}
        self.assertIn("low_p2_coverage", codes)

    def test_balanced_regular_suite_fast_passes(self) -> None:
        specs = [
            ("P0", "首页顶部 Personal 与 Library 标签切换", "切换首页顶部分栏", "显示对应分栏标题且选中态切换"),
            ("P0", "Daily Manifesting 九大分区的音频列表渲染", "进入每日显化二级页", "页面展示全部九个分区标签与音频卡片"),
            ("P0", "Guided Meditations 音频起播与暂停控制", "点击引导冥想音频卡片", "播放器弹出并显示暂停按钮与进度条"),
            ("P1", "Frequencies 置顶第四条触发上限提示", "在频率列表连续置顶四条", "弹出上限拦截 Toast 且原置顶顺序不变"),
            ("P1", "Customize Library 调整板块顺序后冷启持久化", "拖动排序后保存并重启 App", "重启后首页仍保持新板块顺序"),
            ("P1", "Customize Library 重置默认排序恢复原顺序", "打开排序面板点击重置默认", "四个板块恢复默认排列顺序"),
            ("P1", "无内容空态页面展示占位引导文案", "筛选无匹配主题分类", "页面显示空态占位文案而非空白报错"),
            ("P1", "未登录访客进入个人显化输入页拦截登录", "访客点击提交自定义显化", "弹出登录引导弹窗且不丢失草稿"),
            ("P2", "断网切换飞行模式后恢复网络重试加载", "开启飞行模式并刷新后恢复网络", "先提示网络异常恢复后自动重新加载"),
            ("P2", "连续快速双击置顶按钮防重复提交", "快速连点同一频率置顶图标", "状态保持唯一不出现重复卡片"),
            ("P2", "长列表滚动到底部后点击 Home 一键回顶", "向下滑动到底部并点击底部 Home", "列表平滑滚回顶部且当前分栏不变"),
        ]
        cases = [
            {
                "id": f"TC-{i:03d}",
                "title": title,
                "priority": prio,
                "mode": "auto",
                "requirement_ids": ["REQ-001"],
                "steps": [{"action": act, "expected": exp}],
            }
            for i, (prio, title, act, exp) in enumerate(specs, 1)
        ]
        res = mod.lint_cases(cases, ["REQ-001"], profile="regular")
        self.assertEqual(res["high_count"], 0)
        self.assertEqual(res["warning_count"], 0)
        self.assertTrue(res["fast_pass"])
        self.assertEqual(res["priority_counts"], {"P0": 3, "P1": 5, "P2": 3, "P3": 0})

    def test_smoke_profile_allows_p0_p1_without_p2_warnings(self) -> None:
        cases = [make_case(i, "P0") for i in range(1, 5)]
        cases += [make_case(i, "P1", title=f"核心异常拦截{i}") for i in range(5, 7)]
        for prof in ("smoke", "admission"):
            res = mod.lint_cases(cases, ["REQ-001"], profile=prof)
            codes = {f["code"] for f in res["findings"]}
            self.assertNotIn("missing_p2_coverage", codes)
            self.assertNotIn("p0_heavy_imbalance", codes)
            self.assertEqual(res["profile"], "smoke")

    def test_empty_cases_and_missing_p0_are_flagged_and_same_action_diff_expected_not_dup(self) -> None:
        empty_res = mod.lint_cases([], ["REQ-001"], profile="regular")
        self.assertFalse(empty_res["ok"])
        self.assertIn("empty_cases", {f["code"] for f in empty_res["findings"]})

        no_p0 = [make_case(1, "P1"), make_case(2, "P2")]
        res_no_p0 = mod.lint_cases(no_p0, ["REQ-001"], profile="regular")
        self.assertIn("missing_p0_coverage", {f["code"] for f in res_no_p0["findings"]})

        c1 = {
            "id": "TC-001",
            "title": "登录态下提交表单",
            "priority": "P0",
            "mode": "auto",
            "requirement_ids": ["REQ-001"],
            "steps": [{"action": "点击提交按钮", "expected": "弹出创建成功提示并跳转列表页"}],
        }
        c2 = {
            "id": "TC-002",
            "title": "未登录态下提交表单",
            "priority": "P1",
            "mode": "auto",
            "requirement_ids": ["REQ-001"],
            "steps": [{"action": "点击提交按钮", "expected": "拦截操作并拉起登录弹窗"}],
        }
        res_diff = mod.lint_cases([c1, c2], ["REQ-001"], profile="smoke")
        self.assertNotIn("suspected_duplicate", {f["code"] for f in res_diff["findings"]})

    def test_terse_title_triggers_warning_while_descriptive_title_passes(self) -> None:
        short_case = make_case(1, "P0", title="【播放 R13】暂停与续播")
        long_case = make_case(2, "P1", title="【播放 R13】音频播放页点击暂停后进度停留并支持从原位置续播")
        res = mod.lint_cases([short_case, long_case], ["REQ-001"], profile="smoke")
        terse = [f for f in res["findings"] if f["code"] == "terse_title"]
        self.assertEqual([f["case_id"] for f in terse], ["TC-001"])


if __name__ == "__main__":
    unittest.main()
