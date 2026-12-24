#!/usr/bin/env python3
"""Merge multi-module sharded cases_*.json files into a single strict 6-field cases.json."""

from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import sys
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import validate_cases as vc  # noqa: E402

PRIORITY_RANK = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}


def _structural_signature(case: dict[str, Any]) -> tuple[Any, ...]:
    """Exact structural signature preserving meaningful casing and internal spacing."""
    steps_sig = tuple(
        (step["action"].strip(), step["expected"].strip())
        for step in case["steps"]
    )
    return (
        case["title"].strip(),
        case["mode"],
        steps_sig,
    )


def _validate_case_shape(case: Any, src_label: str) -> dict[str, Any]:
    vc.object_fields(case, vc.CASE_FIELDS, src_label)
    case_id = case["id"]
    if not isinstance(case_id, str) or not vc.IDENTIFIER.fullmatch(case_id):
        raise vc.ContractError(f"{src_label}.id must be a valid stable identifier (1-64 chars, [A-Za-z0-9_-])")
    vc.string(case["title"], f"{src_label}.title", 120)
    for field, choices in (("priority", vc.PRIORITIES), ("mode", vc.MODES)):
        if not isinstance(case[field], str) or case[field] not in choices:
            raise vc.ContractError(f"{src_label}.{field} must be one of {', '.join(sorted(choices))}")
    refs = case["requirement_ids"]
    if not isinstance(refs, list) or not refs:
        raise vc.ContractError(f"{src_label}.requirement_ids must be a nonempty array of requirement IDs")
    seen_refs: set[str] = set()
    clean_refs: list[str] = []
    for ref_idx, ref in enumerate(refs):
        if not isinstance(ref, str) or not vc.IDENTIFIER.fullmatch(ref):
            raise vc.ContractError(f"{src_label}.requirement_ids[{ref_idx}] must be a valid identifier")
        if ref in seen_refs:
            raise vc.ContractError(f"{src_label}.requirement_ids[{ref_idx}] is duplicated: {ref}")
        seen_refs.add(ref)
        clean_refs.append(ref)
    steps = case["steps"]
    if not isinstance(steps, list) or not 1 <= len(steps) <= vc.MAX_STEPS:
        raise vc.ContractError(f"{src_label}.steps must be a JSON array with 1 to {vc.MAX_STEPS} items")
    cleaned_steps: list[dict[str, str]] = []
    for s_idx, step in enumerate(steps):
        step_path = f"{src_label}.steps[{s_idx}]"
        vc.object_fields(step, ("action", "expected"), step_path)
        for field in ("action", "expected"):
            vc.string(step[field], f"{step_path}.{field}", 500)
        cleaned_steps.append({
            "action": step["action"].strip(),
            "expected": step["expected"].strip(),
        })
    return {
        "id": case_id,
        "title": case["title"].strip(),
        "priority": case["priority"],
        "mode": case["mode"],
        "requirement_ids": clean_refs,
        "steps": cleaned_steps,
    }


def merge_shards(
    shard_paths: list[Path],
    *,
    id_prefix: str = "TC",
    keep_ids: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if not keep_ids and not vc.IDENTIFIER.fullmatch(f"{id_prefix}-001"):
        raise vc.ContractError(f"invalid --id-prefix: {id_prefix!r}")

    merged: list[dict[str, Any]] = []
    sig_to_index: dict[tuple[Any, ...], int] = {}
    raw_seen_ids: set[str] = set()
    dedup_log: list[dict[str, Any]] = []
    total_input = 0

    for path in shard_paths:
        raw_bytes = path.read_bytes()
        raw = vc.decode_json(raw_bytes)
        if not isinstance(raw, list):
            raise vc.ContractError(f"{path}: root must be a JSON array")
        for idx, item in enumerate(raw):
            total_input += 1
            src = f"{path.name}[{idx}]"
            clean = _validate_case_shape(item, src)
            if keep_ids:
                if clean["id"] in raw_seen_ids:
                    raise vc.ContractError(f"duplicate case id across shards when --keep-ids is set: {clean['id']}")
                raw_seen_ids.add(clean["id"])

            sig = _structural_signature(clean)
            if sig in sig_to_index:
                existing = merged[sig_to_index[sig]]
                old_prio = existing["priority"]
                # Preserve highest priority (P0 > P1 > P2 > P3)
                if PRIORITY_RANK[clean["priority"]] < PRIORITY_RANK[existing["priority"]]:
                    existing["priority"] = clean["priority"]
                # Union requirement_ids preserving order
                added_reqs = [r for r in clean["requirement_ids"] if r not in existing["requirement_ids"]]
                if added_reqs:
                    existing["requirement_ids"].extend(added_reqs)
                dedup_log.append({
                    "dropped_source": src,
                    "dropped_id": clean["id"],
                    "merged_into_index": sig_to_index[sig],
                    "priority_before": old_prio,
                    "priority_after": existing["priority"],
                    "added_requirement_ids": added_reqs,
                })
                continue

            sig_to_index[sig] = len(merged)
            merged.append(clean)

    if not merged:
        raise vc.ContractError("merged result is empty")
    if vc.MAX_CASES is not None and len(merged) > vc.MAX_CASES:
        raise vc.ContractError(
            f"merged cases count {len(merged)} exceeds contract max {vc.MAX_CASES}; split into batches by module"
        )

    if not keep_ids:
        for idx, case in enumerate(merged, 1):
            case["id"] = f"{id_prefix}-{idx:03d}"

    # Final validation through validate_cases.py contract
    all_reqs = sorted({r for c in merged for r in c["requirement_ids"]})
    vc.validate_cases(merged, all_reqs)

    prio_counts = Counter(c["priority"] for c in merged)
    mode_counts = Counter(c["mode"] for c in merged)
    stats = {
        "shards": len(shard_paths),
        "input_cases": total_input,
        "duplicates_removed": len(dedup_log),
        "dedup_log": dedup_log,
        "merged_cases": len(merged),
        "requirement_ids": all_reqs,
        "priority_counts": {p: prio_counts.get(p, 0) for p in ("P0", "P1", "P2", "P3")},
        "mode_counts": {m: mode_counts.get(m, 0) for m in ("auto", "manual")},
    }
    return merged, stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="合并多模块分片 cases_*.json 为严格 6 字段 cases.json（复用 validate_cases 契约，去重时合并需求 ID 并保留最高优先级）。"
    )
    parser.add_argument("shards", nargs="+", type=Path, help="输入分片 JSON 文件列表（按参数顺序合并）")
    parser.add_argument("-o", "--output", required=True, type=Path, help="输出 cases.json 路径")
    parser.add_argument("--id-prefix", default="TC", help="重新编号前缀（默认 TC，产出 TC-001..TC-N）")
    parser.add_argument("--keep-ids", action="store_true", help="保留原始用例 ID 而不重新编号（去重前检查重名）")
    args = parser.parse_args(argv)

    try:
        merged, stats = merge_shards(args.shards, id_prefix=args.id_prefix, keep_ids=args.keep_ids)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1

    print(json.dumps({"ok": True, "output": str(args.output), **stats}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
