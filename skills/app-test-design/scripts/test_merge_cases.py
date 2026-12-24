#!/usr/bin/env python3
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import merge_cases as mod  # noqa: E402
import validate_cases as vc  # noqa: E402


def sample_case(
    cid: str,
    title: str,
    priority: str = "P0",
    mode: str = "auto",
    action: str = "点按钮",
    expected: str = "显示结果",
    reqs: list[str] | None = None,
) -> dict:
    return {
        "id": cid,
        "title": title,
        "priority": priority,
        "mode": mode,
        "requirement_ids": reqs or ["REQ-001"],
        "steps": [{"action": action, "expected": expected}],
    }


class MergeCasesTests(unittest.TestCase):
    def test_dedup_preserves_highest_priority_and_unions_requirements(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "cases_a.json"
            p2 = Path(tmp) / "cases_b.json"
            p1.write_text(
                json.dumps(
                    [
                        sample_case("A-1", "切换标签", "P2", "auto", "点击 Library", "展示板块", ["REQ-A"]),
                        sample_case("A-2", "输入校验", "P1", "auto", "输入 AB", "提示通过", ["REQ-A"]),
                    ],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            p2.write_text(
                json.dumps(
                    [
                        # Same title/steps as A-1, but higher priority P0 and REQ-B -> merge REQ-B & upgrade to P0!
                        sample_case("B-1", "切换标签", "P0", "auto", "点击 Library", "展示板块", ["REQ-B"]),
                        # Meaningful casing/spacing difference ("a b" != "AB") must NOT be deduped!
                        sample_case("B-2", "输入校验", "P1", "auto", "输入 a b", "提示通过", ["REQ-B"]),
                    ],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            merged, stats = mod.merge_shards([p1, p2])
            self.assertEqual(stats["input_cases"], 4)
            self.assertEqual(stats["duplicates_removed"], 1)
            self.assertEqual(stats["merged_cases"], 3)
            self.assertEqual(merged[0]["priority"], "P0")
            self.assertEqual(merged[0]["requirement_ids"], ["REQ-A", "REQ-B"])
            self.assertEqual(len(stats["dedup_log"]), 1)
            self.assertEqual(stats["dedup_log"][0]["added_requirement_ids"], ["REQ-B"])
            # Both "输入 AB" and "输入 a b" must survive
            self.assertEqual([c["steps"][0]["action"] for c in merged[1:]], ["输入 AB", "输入 a b"])

    def test_rejects_null_fields_overlong_title_and_keep_ids_collision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p_null = Path(tmp) / "null.json"
            bad = sample_case("X-1", "空值测试")
            bad["steps"][0]["action"] = None
            p_null.write_text(json.dumps([bad], ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(vc.ContractError):
                mod.merge_shards([p_null])

            p_long = Path(tmp) / "long.json"
            p_long.write_text(json.dumps([sample_case("X-2", "标" * 121)], ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(vc.ContractError):
                mod.merge_shards([p_long])

            p_dup1 = Path(tmp) / "d1.json"
            p_dup2 = Path(tmp) / "d2.json"
            p_dup1.write_text(json.dumps([sample_case("TC-001", "相同")], ensure_ascii=False), encoding="utf-8")
            p_dup2.write_text(json.dumps([sample_case("TC-001", "相同")], ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(vc.ContractError):
                mod.merge_shards([p_dup1, p_dup2], keep_ids=True)


if __name__ == "__main__":
    unittest.main()
