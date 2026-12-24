#!/usr/bin/env python3
"""Deterministic, zero-dependency review document exporter for mobile-app-agent v1.3.1.

Renders human-friendly Markdown (`cases.md`) and XMind-importable Markdown outline
(`cases-xmind.md`) from strict 6-field `cases.json`, optionally enriched with
`review-manifest.json` (`case-review-v1`) and `test-plan.json` (feature points,
test points, and open questions). Never mutates `cases.json`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any


MAX_BYTES = 1024 * 1024
PRIORITIES = ("P0", "P1", "P2", "P3")
MODES = {"auto", "manual"}
READINESS_LABELS = {
    "ready": "🟢 第一组：可直接自动跑（ready）",
    "needs_confirmation": "🟡 第二组：需确认前置账号与测试数据（needs_confirmation）",
    "blocked": "🔴 第三组：执行阻塞需调整方式（blocked）",
    "manual": "🔵 第四组：人工验证项（manual）",
}


class ExportError(ValueError):
    """Raised when inputs fail consistency or schema validation."""


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ExportError(f"duplicate JSON key: {k}")
        out[k] = v
    return out


def _read_json(path: Path, label: str) -> tuple[Any, str]:
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise ExportError(f"{label} not found: {resolved}")
    raw = resolved.read_bytes()
    if len(raw) > MAX_BYTES:
        raise ExportError(f"{label} exceeds {MAX_BYTES // 1024} KiB")
    digest = hashlib.sha256(raw).hexdigest()
    try:
        parsed = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ExportError(f"invalid {label} JSON: {exc}") from None
    return parsed, digest


def _validate_cases_input(cases: Any) -> list[dict[str, Any]]:
    if not isinstance(cases, list) or not cases:
        raise ExportError("cases.json must be a non-empty JSON array")
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(cases):
        if not isinstance(item, dict):
            raise ExportError(f"cases[{idx}] must be an object")
        cid = str(item.get("id") or "").strip()
        title = str(item.get("title") or "").strip()
        priority = str(item.get("priority") or "").strip()
        mode = str(item.get("mode") or "").strip()
        reqs = item.get("requirement_ids")
        steps = item.get("steps")
        if not cid or cid in seen:
            raise ExportError(f"cases[{idx}].id missing or duplicate: {cid!r}")
        if not title:
            raise ExportError(f"cases[{idx}].title is required")
        if priority not in PRIORITIES:
            raise ExportError(f"cases[{idx}].priority invalid: {priority!r}")
        if mode not in MODES:
            raise ExportError(f"cases[{idx}].mode invalid: {mode!r}")
        if not isinstance(reqs, list) or not reqs or not all(isinstance(r, str) and r.strip() for r in reqs):
            raise ExportError(f"cases[{idx}].requirement_ids must be a non-empty string array")
        if not isinstance(steps, list) or not steps:
            raise ExportError(f"cases[{idx}].steps must be a non-empty array")
        for s_idx, step in enumerate(steps):
            if not isinstance(step, dict) or not str(step.get("action") or "").strip() or not str(step.get("expected") or "").strip():
                raise ExportError(f"cases[{idx}].steps[{s_idx}] requires non-empty action and expected")
        seen.add(cid)
        out.append(item)
    return out


def _validate_review(review: Any, cases: list[dict[str, Any]], cases_digest: str) -> dict[str, dict[str, Any]]:
    if not isinstance(review, dict) or review.get("schema") != "case-review-v1":
        raise ExportError("review manifest schema must be 'case-review-v1'")
    if review.get("cases_digest") != cases_digest:
        raise ExportError("review manifest cases_digest does not match cases.json; re-run lint_cases.py first")
    items = review.get("items")
    if not isinstance(items, list):
        raise ExportError("review manifest items must be a list")
    by_id: dict[str, dict[str, Any]] = {}
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise ExportError(f"review.items[{idx}] must be an object")
        cid = str(item.get("case_id") or "")
        if not cid or cid in by_id:
            raise ExportError(f"review.items[{idx}].case_id missing or duplicate")
        by_id[cid] = item
    case_ids = {c["id"] for c in cases}
    if set(by_id) != case_ids:
        raise ExportError("review manifest case_ids do not match cases.json")
    return by_id


def _validate_plan(plan: Any, cases: list[dict[str, Any]], cases_digest: str) -> dict[str, Any]:
    if not isinstance(plan, dict):
        raise ExportError("test-plan.json must be a JSON object")
    if plan.get("cases_digest") and plan.get("cases_digest") != cases_digest:
        raise ExportError("test-plan.json cases_digest does not match current cases.json")
    case_ids = {c["id"] for c in cases}
    for idx, tp in enumerate(plan.get("test_points") or []):
        if not isinstance(tp, dict):
            raise ExportError(f"test_points[{idx}] must be an object")
        for ref in tp.get("case_ids") or []:
            if ref not in case_ids:
                raise ExportError(f"test_points[{idx}] references unknown case_id: {ref}")
    return plan


def _md_escape_cell(text: str) -> str:
    return " ".join(str(text).replace("|", "\\|").splitlines()).strip()


def _md_escape_inline(text: str) -> str:
    return " ".join(str(text).splitlines()).strip()


def render_review_markdown(
    cases: list[dict[str, Any]],
    *,
    cases_digest: str,
    title: str = "",
    review: dict[str, Any] | None = None,
    review_by_id: dict[str, dict[str, Any]] | None = None,
    plan: dict[str, Any] | None = None,
) -> str:
    reqs = sorted({r for c in cases for r in c["requirement_ids"]})
    prio_counts = {p: sum(1 for c in cases if c["priority"] == p) for p in PRIORITIES}
    auto_count = sum(1 for c in cases if c["mode"] == "auto")
    manual_count = len(cases) - auto_count
    doc_title = title.strip() or (plan.get("title") if isinstance(plan, dict) else "") or f"移动端测试用例评审清单（{', '.join(reqs)}）"
    profile = str((review or {}).get("profile") or (plan or {}).get("profile") or "regular")

    lines: list[str] = [
        f"# {doc_title}",
        "",
        "> 提示：本文档由 `cases.json` 确定性导出，仅用于人工评审与选跑确认，不代表 App 已测试通过。",
        "",
        "## 一、用例概览与优先级分布",
        "",
        f"- **覆盖需求**：`{', '.join(reqs)}`",
        f"- **设计档位**：`{profile}`",
        f"- **用例总计**：**{len(cases)} 条**（`auto` {auto_count} 条 / `manual` {manual_count} 条）",
        f"- **优先级分布**：`P0`: **{prio_counts['P0']}** ｜ `P1`: **{prio_counts['P1']}** ｜ `P2`: **{prio_counts['P2']}** ｜ `P3`: **{prio_counts['P3']}**",
        f"- **源文件摘要 (`cases_digest`)**：`{cases_digest}`",
    ]

    if review is None:
        lines.append("- **预审状态**：⚠️ 未关联 `review-manifest.json`（尚未完成 AI 静态预审，不得直接推断为 `ready`）")
    else:
        triage_counts = {k: sum(1 for v in (review_by_id or {}).values() if v.get("readiness") == k) for k in READINESS_LABELS}
        lines.append(
            f"- **预审就绪分流**：🟢 ready {triage_counts['ready']} ｜ 🟡 needs_confirmation {triage_counts['needs_confirmation']} ｜ "
            f"🔴 blocked {triage_counts['blocked']} ｜ 🔵 manual {triage_counts['manual']}"
        )
        recommended_ids = [
            c["id"] for c in cases
            if (review_by_id or {}).get(c["id"], {}).get("readiness") == "ready" and c["priority"] in {"P0", "P1"}
        ]
        optional_p2_ids = [
            c["id"] for c in cases
            if (review_by_id or {}).get(c["id"], {}).get("readiness") == "ready" and c["priority"] in {"P2", "P3"}
        ]
        if recommended_ids:
            lines.append(f"- **推荐首轮勾跑（P0+P1 ready）**：`{', '.join(recommended_ids)}`")
        if optional_p2_ids:
            lines.append(f"- **按需增跑（P2/P3 ready）**：`{', '.join(optional_p2_ids)}`")
        if review.get("global_blockers"):
            lines.append(f"- **全局阻塞项**：`{', '.join(review['global_blockers'])}`")

    if isinstance(plan, dict):
        open_q = plan.get("open_questions") or []
        if open_q:
            lines.extend(["", "## 二、待确认歧义与假设边界", ""])
            for item in open_q:
                lines.append(f"- {_md_escape_inline(item)}")

        tps = plan.get("test_points") or []
        if tps:
            lines.extend([
                "",
                "## 三、功能点与测试点规划矩阵",
                "",
                "| 测试点 ID | 模块 / 功能点 | 测试点说明 | 设计方法 | 关联用例 |",
                "| :--- | :--- | :--- | :--- | :--- |",
            ])
            for tp in tps:
                tid = _md_escape_cell(tp.get("id") or "-")
                mod = _md_escape_cell(tp.get("module") or tp.get("feature_id") or "-")
                desc = _md_escape_cell(tp.get("title") or tp.get("description") or "-")
                method = _md_escape_cell(tp.get("method") or tp.get("design_method") or "-")
                cids = ", ".join(tp.get("case_ids") or []) or "-"
                lines.append(f"| `{tid}` | {mod} | {desc} | {method} | `{_md_escape_cell(cids)}` |")

    if review_by_id is not None:
        lines.extend(["", "## 四、执行就绪度分组（人工勾选区）", ""])
        for bucket in ("ready", "needs_confirmation", "blocked", "manual"):
            bucket_cases = [c for c in cases if review_by_id[c["id"]].get("readiness") == bucket]
            if not bucket_cases:
                continue
            lines.extend([
                f"### {READINESS_LABELS[bucket]}（{len(bucket_cases)} 条）",
                "",
                "| 编号 | 优先级 | 模式 | 路由 | 标题 | 前置条件 / 阻塞说明 |",
                "| :--- | :---: | :---: | :---: | :--- | :--- |",
            ])
            for c in bucket_cases:
                meta = review_by_id[c["id"]]
                notes: list[str] = []
                for pre in meta.get("preconditions") or []:
                    notes.append(f"`{pre.get('id')}`: {pre.get('message')}")
                for blk in meta.get("blockers") or []:
                    notes.append(f"阻塞: `{blk}`")
                note_text = _md_escape_cell("; ".join(notes)) if notes else "-"
                lines.append(
                    f"| `{c['id']}` | `{c['priority']}` | `{c['mode']}` | `{meta.get('route', '-')}` | "
                    f"{_md_escape_cell(c['title'])} | {note_text} |"
                )
            lines.append("")

    # Build optional case -> module mapping from test_plan.json
    case_module: dict[str, str] = {}
    if isinstance(plan, dict):
        for tp in plan.get("test_points") or []:
            mod = str(tp.get("module") or tp.get("feature_id") or "").strip()
            if mod:
                for cid in tp.get("case_ids") or []:
                    case_module.setdefault(cid, mod)

    lines.extend(["## 详细用例步骤与预期（按优先级分层）", ""])
    for prio in PRIORITIES:
        group = [c for c in cases if c["priority"] == prio]
        if not group:
            continue
        lines.extend([f"### {prio} 用例（{len(group)} 条）", ""])
        for c in group:
            mod_tag = f" · {case_module[c['id']]}" if c["id"] in case_module else ""
            readiness_tag = ""
            if review_by_id is not None:
                readiness_tag = f" · `{review_by_id[c['id']].get('readiness')}`"
            lines.append(f"#### `{c['id']}` [{c['priority']}][`{c['mode']}`]{readiness_tag}{mod_tag} {c['title']}")
            lines.append(f"- **需求追溯**：`{', '.join(c['requirement_ids'])}`")
            if review_by_id is not None:
                pres = review_by_id[c["id"]].get("preconditions") or []
                if pres:
                    lines.append("- **需确认前置**：" + "；".join(f"`{p.get('id')}` {p.get('message')}" for p in pres))
            lines.append("- **执行步骤与可观测预期**：")
            for idx, step in enumerate(c["steps"], 1):
                lines.append(f"  {idx}. **操作**：{_md_escape_inline(step['action'])}")
                lines.append(f"     - **预期**：{_md_escape_inline(step['expected'])}")
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def render_xmind_outline(
    cases: list[dict[str, Any]],
    *,
    title: str = "",
    review_by_id: dict[str, dict[str, Any]] | None = None,
    plan: dict[str, Any] | None = None,
) -> str:
    """Render an XMind-importable hierarchical Markdown outline (File -> Import -> Markdown)."""
    reqs = sorted({r for c in cases for r in c["requirement_ids"]})
    root_title = title.strip() or (plan.get("title") if isinstance(plan, dict) else "") or f"测试用例-{'_'.join(reqs)}"

    case_module: dict[str, str] = {}
    module_order: list[str] = []
    if isinstance(plan, dict):
        for tp in plan.get("test_points") or []:
            mod = str(tp.get("module") or tp.get("feature_id") or "").strip()
            if mod:
                if mod not in module_order:
                    module_order.append(mod)
                for cid in tp.get("case_ids") or []:
                    case_module.setdefault(cid, mod)

    lines: list[str] = [f"# {_md_escape_inline(root_title)}", ""]

    if module_order:
        grouped: dict[str, list[dict[str, Any]]] = {m: [] for m in module_order}
        unmapped: list[dict[str, Any]] = []
        for c in cases:
            mod = case_module.get(c["id"])
            if mod in grouped:
                grouped[mod].append(c)
            else:
                unmapped.append(c)
        if unmapped:
            grouped["未分组用例"] = unmapped
        sections = [(m, cs) for m, cs in grouped.items() if cs]
    else:
        sections = [(f"{p} 用例", [c for c in cases if c["priority"] == p]) for p in PRIORITIES]
        sections = [(m, cs) for m, cs in sections if cs]

    for sec_name, sec_cases in sections:
        lines.append(f"## {_md_escape_inline(sec_name)}")
        lines.append("")
        for prio in PRIORITIES:
            p_cases = [c for c in sec_cases if c["priority"] == prio]
            if not p_cases:
                continue
            lines.append(f"### {prio}（{len(p_cases)} 条）")
            lines.append("")
            for c in p_cases:
                r_tag = f"[{review_by_id[c['id']].get('readiness')}]" if review_by_id is not None else ""
                lines.append(f"#### [{c['id']}][{c['priority']}][{c['mode']}]{r_tag} {_md_escape_inline(c['title'])}")
                for idx, step in enumerate(c["steps"], 1):
                    lines.append(f"- 步骤 {idx}：{_md_escape_inline(step['action'])}")
                    lines.append(f"  - 预期：{_md_escape_inline(step['expected'])}")
                lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def export_review_docs(
    cases_path: Path,
    *,
    review_path: Path | None = None,
    plan_path: Path | None = None,
    out_md: Path,
    out_xmind_md: Path | None = None,
    title: str = "",
) -> dict[str, Any]:
    raw_cases, cases_digest = _read_json(cases_path, "cases.json")
    cases = _validate_cases_input(raw_cases)

    review_doc: dict[str, Any] | None = None
    review_by_id: dict[str, dict[str, Any]] | None = None
    if review_path is not None:
        raw_review, _ = _read_json(review_path, "review-manifest.json")
        review_by_id = _validate_review(raw_review, cases, cases_digest)
        review_doc = raw_review

    plan_doc: dict[str, Any] | None = None
    if plan_path is not None:
        raw_plan, _ = _read_json(plan_path, "test-plan.json")
        plan_doc = _validate_plan(raw_plan, cases, cases_digest)

    md_text = render_review_markdown(
        cases,
        cases_digest=cases_digest,
        title=title,
        review=review_doc,
        review_by_id=review_by_id,
        plan=plan_doc,
    )
    resolved_md = out_md.expanduser().resolve()
    resolved_md.parent.mkdir(parents=True, exist_ok=True)
    resolved_md.write_text(md_text, encoding="utf-8")

    outputs = {"cases_md": str(resolved_md)}
    if out_xmind_md is not None:
        xmind_text = render_xmind_outline(
            cases,
            title=title,
            review_by_id=review_by_id,
            plan=plan_doc,
        )
        resolved_xmind = out_xmind_md.expanduser().resolve()
        resolved_xmind.parent.mkdir(parents=True, exist_ok=True)
        resolved_xmind.write_text(xmind_text, encoding="utf-8")
        outputs["cases_xmind_md"] = str(resolved_xmind)

    return {
        "ok": True,
        "case_count": len(cases),
        "cases_digest": cases_digest,
        "priority_counts": {p: sum(1 for c in cases if c["priority"] == p) for p in PRIORITIES},
        "review_bound": review_doc is not None,
        "plan_bound": plan_doc is not None,
        "outputs": outputs,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", type=Path, help="Path to 6-field cases.json")
    parser.add_argument("--review", type=Path, default=None, help="Optional case-review-v1 review-manifest.json")
    parser.add_argument("--plan", type=Path, default=None, help="Optional test-plan.json (feature/test points + open questions)")
    parser.add_argument("--out-md", type=Path, required=True, help="Output path for human review Markdown (cases.md)")
    parser.add_argument("--out-xmind-md", type=Path, default=None, help="Optional output path for XMind-importable Markdown outline (cases-xmind.md)")
    parser.add_argument("--title", default="", help="Optional custom document title")
    args = parser.parse_args()
    try:
        summary = export_review_docs(
            args.cases,
            review_path=args.review,
            plan_path=args.plan,
            out_md=args.out_md,
            out_xmind_md=args.out_xmind_md,
            title=args.title,
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    except ExportError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
