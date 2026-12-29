#!/usr/bin/env python3
"""Fast deterministic quality linter for mobile test cases (cases.json).

Runs in <50ms with zero third-party dependencies so the AI reviewer can focus
only on high-signal semantic gaps instead of wasting reasoning tokens on
mechanical checks.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any


VAGUE_EXPECTED_PATTERNS = [
    re.compile(r"(?:显示|展示|页面|界面|功能|工作|运行|跳转|加载|渲染)正常"),
    re.compile(r"(?:体验|交互|操作)流畅"),
    re.compile(r"(?:样式|界面|UI|布局)(?:美观|合理|良好|无误)"),
    re.compile(r"符合(?:预期|设计|要求|需求)"),
    re.compile(r"无(?:异常|报错|问题|错乱)$"),
    re.compile(r"^(?:正常|成功|通过|ok|OK|pass|PASS)[。.!！]?$"),
    re.compile(r"\b(?:looks good|works properly|displays normally|as expected)\b", re.IGNORECASE),
]

CONCRETE_OBSERVABLE_HINTS = re.compile(
    r"[「」『』“”\"'`]"
    r"|提示|弹窗|文案|按钮|图标|徽标|角标|列表|卡片|标题|金额|价格|数量|数字|进度|百分比"
    r"|可见|不可见|隐藏|消失|置灰|禁用|可点击|选中|未选中|勾选|展开|收起"
    r"|进入.+页|跳转.+页|返回.+页|停留在.+页|打开.+弹窗|关闭.+弹窗"
    r"|\b(?:toast|dialog|modal|visible|hidden|disabled|enabled|selected|badge|count|page|tab)\b",
    re.IGNORECASE,
)

UNAUTOMATABLE_AUTO_RULES = [
    (
        "real_payment",
        re.compile(
            r"真实(?:支付|扣费|扣款|购买|资金|提现|转账)|App\s*Store\s*(?:支付|扣费)|Apple\s*Pay|"
            r"Google\s*Play\s*(?:支付|扣费)|微信支付|支付宝支付|内购扣款|完成真实付款|"
            r"(?:银行卡|信用卡|借记卡|储蓄卡|银联|PayPal|Stripe).{0,16}(?:支付|扣款|扣费|付款|密码)|"
            r"(?:输入|验证)支付密码.{0,12}(?:扣款|扣费|支付|付款|确认)",
            re.IGNORECASE,
        ),
        "涉及真实商店/银行卡/第三方支付扣费或资金划转，单机自动化不可控，建议改为 manual 或限定到拉起支付面板前",
    ),
    ("otp_sms", re.compile(r"短信验证码|邮箱验证码|图形验证码|滑块验证|人脸识别|指纹识别|Face\s*ID|Touch\s*ID", re.IGNORECASE),
     "涉及外部验证码或生物识别，真机自动化通常受阻，建议改为 manual 或使用固定测试白名单账号"),
    (
        "multi_device",
        re.compile(
            r"多端(?:同步|协同|联动|交易)|另一(?:台|部)?(?:手机|设备)|双机|双端|跨端|两(?:台|部)(?:手机|设备)|"
            r"不同(?:手机|设备)|跨设备(?:同步|交易|联动)|PC端.*同步|Web端.*同步|"
            r"[A甲]\s*设备.{0,40}[B乙]\s*设备|设备\s*[A甲].{0,40}设备\s*[B乙]|"
            r"(?:[A甲]\s*用户|用户\s*[A甲]).{0,32}(?:[B乙]\s*用户|用户\s*[B乙]).{0,24}(?:交易|接受|确认|收款|同意)",
            re.IGNORECASE,
        ),
        "涉及多端/双机协同，未关联通过校验的 scenario.json 时无法单机闭环，请改为 manual 或绑定 run-scenario",
    ),
    ("backend_or_analytics", re.compile(r"埋点|上报事件|事件参数|打点|后端日志|服务端日志|数据库(?:记录|字段|落库)|BI报表", re.IGNORECASE),
     "涉及埋点上报或后端数据库校验，设备 UI 不可直接观测，建议拆分为 manual 或绑定通过校验的 tracking_spec.json 自动验收"),
    ("pure_visual", re.compile(r"像素级|视觉还原度|色值|字号间距|动效丝滑|过渡自然|审美|肉眼观察"),
     "涉及主观视觉/动效评估，建议划为 manual"),
]

AUTOMATABLE_MANUAL_HINTS = re.compile(
    r"冷启|重启|杀进程|重新打开|断网|无网|离线|飞行模式|横竖屏|旋转屏幕|长列表|滚动到底|上拉加载|下拉刷新"
)

MANUAL_JUSTIFICATION_HINTS = re.compile(
    r"支付|扣费|扣款|银行卡|验证码|埋点|上报|视觉|动效|多端|另一台|双机|双端|跨端|A\s*设备|B\s*设备|第三方|微信|支付宝|通知栏|推送|小组件|Widget|锁屏|桌面|生物识别|Face\s*ID|Touch\s*ID|相机拍照|蓝牙|定位欺骗",
    re.IGNORECASE,
)

NOISE_PATTERNS = [
    ("strikethrough", re.compile(r"~~.+?~~"), "包含 Markdown 删除线（~~...~~），疑似已废弃需求被误写入用例"),
    ("reference_noise", re.compile(r"仅参考|勿生成用例|非目标界面|竞品(?:截图|调研|参考)|旧版现状图|待定草图"),
     "包含画板参考/竞品/草图噪声标记，请核对是否误将非目标界面写成用例"),
]

DESTRUCTIVE_PATTERNS = re.compile(
    r"退出登录|登出|注销账号|删除账号|销户|解绑账号|清除(?:全部|所有)?(?:数据|缓存)|恢复出厂|切换(?:测试|生产|正式)环境|\blogout\b|\bsign\s*out\b|\bdelete\s+account\b",
    re.IGNORECASE,
)

EXCEPTION_COVERAGE_HINTS = re.compile(
    r"异常|失败|错误|空态|为空|无数据|边界|超长|非法|无效|断网|无网|弱网|离线|取消|返回|拒绝|冷启|重启|杀进程|权限|重试|超时|重复点击|并发",
    re.IGNORECASE,
)

MIN_DESCRIPTIVE_TITLE_CHARS = 10
MODULE_PREFIX_RE = re.compile(r"^(?:【[^】]+】|\[[^\]]+\])\s*")
MAX_RECOMMENDED_CASES = None
MAX_HARD_CASES = None
VALID_PRIORITIES = ("P0", "P1", "P2", "P3")
VALID_PROFILES = ("regular", "smoke", "admission")


def _tokenize(text: str) -> set[str]:
    cleaned = re.sub(r"\s+", "", text.lower())
    cleaned = re.sub(r"[^\w\u4e00-\u9fff]+", "", cleaned)
    if len(cleaned) < 2:
        return {cleaned} if cleaned else set()
    return {cleaned[i : i + 2] for i in range(len(cleaned) - 1)}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    union = len(a | b)
    return len(a & b) / union if union else 0.0


def lint_cases(
    cases: Any,
    requirement_ids: list[str] | None = None,
    profile: str = "regular",
    *,
    scenario_bindings: dict[str, set[str]] | None = None,
    scenario_case_ids: set[str] | None = None,
    single_device_switch_case_ids: set[str] | None = None,
    tracking_case_ids: set[str] | None = None,
) -> dict[str, Any]:
    if not isinstance(cases, list):
        raise ValueError("cases.json root must be a JSON array")
    if profile not in VALID_PROFILES:
        raise ValueError(f"unsupported profile: {profile}")
    effective_profile = "smoke" if profile == "admission" else profile

    sc_map: dict[str, set[str] | None] = {}
    for cid in (scenario_case_ids or set()):
        sc_map[cid] = None
    for cid, reqs in (scenario_bindings or {}).items():
        sc_map[cid] = set(reqs)
    switch_bound_ids: set[str] = set(single_device_switch_case_ids or set())
    tracking_bound_ids: set[str] = set(tracking_case_ids or set())

    findings: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    covered_reqs: set[str] = set()
    case_tokens: list[tuple[str, set[str], str, str]] = []
    auto_indices: list[int] = []
    destructive_auto_indices: list[tuple[int, str]] = []
    has_exception_case = False
    priority_counts: dict[str, int] = {p: 0 for p in VALID_PRIORITIES}

    if not cases:
        findings.append({
            "severity": "high",
            "code": "empty_cases",
            "case_id": "*",
            "message": "cases.json 为空数组，至少需要 1 条有效用例",
        })

    for idx, case in enumerate(cases):
        if not isinstance(case, dict):
            findings.append({
                "severity": "high",
                "code": "invalid_case_object",
                "case_id": f"cases[{idx}]",
                "message": "用例项必须是 JSON 对象",
            })
            continue

        cid = str(case.get("id") or f"cases[{idx}]")
        title = str(case.get("title") or "")
        mode = str(case.get("mode") or "")
        priority = str(case.get("priority") or "")
        steps = case.get("steps") if isinstance(case.get("steps"), list) else []
        reqs = case.get("requirement_ids") if isinstance(case.get("requirement_ids"), list) else []

        if cid in seen_ids:
            findings.append({
                "severity": "high",
                "code": "duplicate_case_id",
                "case_id": cid,
                "message": f"重复的用例 ID: {cid}",
            })
        seen_ids.add(cid)
        for req in reqs:
            if isinstance(req, str):
                covered_reqs.add(req)
        if requirement_ids:
            req_set = set(requirement_ids)
            missing_req = [r for r in reqs if isinstance(r, str) and r not in req_set]
            if missing_req:
                findings.append({
                    "severity": "high",
                    "code": "unknown_requirement_id",
                    "case_id": cid,
                    "message": f"引用了未声明的需求 ID: {missing_req}",
                })

        if mode == "auto":
            auto_indices.append(idx)

        # 0. Descriptive title check (readable when folded in XMind/review lists)
        core_title = MODULE_PREFIX_RE.sub("", title).strip()
        if core_title and len(core_title) < MIN_DESCRIPTIVE_TITLE_CHARS:
            findings.append({
                "severity": "warning",
                "code": "terse_title",
                "case_id": cid,
                "message": f"用例标题过于简略（核心仅 {len(core_title)} 字：“{core_title}”），建议补充「入口/场景 + 关键操作 + 核心预期」（18–55 字）便于折叠态直接审阅",
            })

        combined_parts = [title]
        for s_idx, step in enumerate(steps):
            if not isinstance(step, dict):
                continue
            action = str(step.get("action") or "")
            expected = str(step.get("expected") or "")
            combined_parts.append(action)
            combined_parts.append(expected)

            # 1. Vague expected check (especially critical for auto cases)
            if any(p.search(expected) for p in VAGUE_EXPECTED_PATTERNS) and not CONCRETE_OBSERVABLE_HINTS.search(expected):
                findings.append({
                    "severity": "warning" if mode != "auto" else "high",
                    "code": "vague_expected",
                    "case_id": cid,
                    "step_index": s_idx + 1,
                    "message": f"第 {s_idx + 1} 步预期过于模糊（“{expected[:40]}”），请改为具体可见文案/控件状态/页面跳转",
                })

        combined = " ".join(combined_parts)

        # 2. Noise / strikethrough check
        for rule_name, pattern, msg in NOISE_PATTERNS:
            if pattern.search(combined):
                findings.append({
                    "severity": "high",
                    "code": rule_name,
                    "case_id": cid,
                    "message": msg,
                })

        # 3. auto vs manual sanity check (never early-break so multiple blockers stay visible)
        bound_scenario = False
        if cid in sc_map:
            allowed_reqs = sc_map[cid]
            if allowed_reqs is None or bool(set(r for r in reqs if isinstance(r, str)) & allowed_reqs):
                bound_scenario = True

        if mode == "auto":
            for rule_name, pattern, msg in UNAUTOMATABLE_AUTO_RULES:
                if rule_name == "multi_device" and bound_scenario:
                    continue
                if rule_name == "backend_or_analytics" and cid in tracking_bound_ids:
                    continue
                if pattern.search(combined):
                    findings.append({
                        "severity": "high",
                        "code": f"unautomatable_auto:{rule_name}",
                        "case_id": cid,
                        "message": msg,
                    })
            if DESTRUCTIVE_PATTERNS.search(combined) or (bound_scenario and cid in switch_bound_ids):
                destructive_auto_indices.append((idx, cid))
        elif mode == "manual":
            if AUTOMATABLE_MANUAL_HINTS.search(combined) and not MANUAL_JUSTIFICATION_HINTS.search(combined):
                findings.append({
                    "severity": "info",
                    "code": "automatable_manual",
                    "case_id": cid,
                    "message": "该 manual 用例涉及冷启/断网/滚动/横竖屏等 app-test-runner 原生支持能力，请确认是否可改为 auto",
                })

        if EXCEPTION_COVERAGE_HINTS.search(combined):
            has_exception_case = True

        # Tokenize title + actions + expected for duplicate detection (different expected != duplicate!)
        action_sig = "|".join(
            re.sub(r"\s+", "", str(s.get("action") or "").lower())
            for s in steps
            if isinstance(s, dict)
        )
        expected_sig = "|".join(
            re.sub(r"\s+", "", str(s.get("expected") or "").lower())
            for s in steps
            if isinstance(s, dict)
        )
        dup_basis = title + " " + " ".join(
            f"{s.get('action', '')} {s.get('expected', '')}" for s in steps if isinstance(s, dict)
        )
        case_tokens.append((cid, _tokenize(dup_basis), action_sig, expected_sig))

        if priority in priority_counts:
            priority_counts[priority] += 1
        else:
            findings.append({
                "severity": "high",
                "code": "invalid_priority",
                "case_id": cid,
                "message": f"用例优先级缺失或非法（{priority!r}），必须为 P0/P1/P2/P3 之一",
            })

        if priority == "P0" and not steps:
            findings.append({
                "severity": "high",
                "code": "empty_steps",
                "case_id": cid,
                "message": "P0 用例缺少执行步骤",
            })

    # 4. Requirement coverage check if provided
    if requirement_ids:
        missing = sorted(set(requirement_ids) - covered_reqs)
        if missing:
            findings.append({
                "severity": "high",
                "code": "uncovered_requirements",
                "case_id": "*",
                "message": f"以下需求 ID 未被任何用例覆盖: {', '.join(missing)}",
            })

    # 5. Suspected duplicate pairs (preserve same-action cases with different expected outcomes)
    for i in range(len(case_tokens)):
        cid_a, tok_a, sig_a, exp_a = case_tokens[i]
        for j in range(i + 1, len(case_tokens)):
            cid_b, tok_b, sig_b, exp_b = case_tokens[j]
            sim = _jaccard(tok_a, tok_b)
            same_steps = bool(sig_a) and sig_a == sig_b and exp_a == exp_b
            if sim >= 0.65 or same_steps:
                findings.append({
                    "severity": "warning",
                    "code": "suspected_duplicate",
                    "case_id": f"{cid_a},{cid_b}",
                    "message": f"{cid_a} 与 {cid_b} 高度相似（{'操作与预期完全一致' if same_steps else f'相似度 {sim:.2f}'}），建议合并去重以节省真机执行时间",
                })

    # 6. Destructive auto case ordering (launch-v1 preserves app state)
    if auto_indices and destructive_auto_indices:
        last_non_destructive = max(
            (i for i in auto_indices if i not in {d[0] for d in destructive_auto_indices}),
            default=-1,
        )
        for d_idx, d_cid in destructive_auto_indices:
            if d_idx < last_non_destructive:
                findings.append({
                    "severity": "warning",
                    "code": "destructive_order",
                    "case_id": d_cid,
                    "message": "破坏性/清态用例（如登出/删号/清缓存）排在其他 auto 用例之前，launch-v1 会保留状态并污染后续用例，建议移至套件末尾",
                })

    # 7. Exception/boundary & P0/P1/P2 layered coverage checks
    if len(cases) >= 4 and not has_exception_case:
        findings.append({
            "severity": "info",
            "code": "missing_exception_coverage",
            "case_id": "*",
            "message": "当前用例疑似全为正向主流程，请快速核对 PRD 是否需要补齐高价值异常/边界/空态/冷启持久化用例",
        })

    if cases and priority_counts["P0"] == 0:
        findings.append({
            "severity": "warning",
            "code": "missing_p0_coverage",
            "case_id": "*",
            "message": "当前用例中 P0 数量为 0，请确认核心主链路已标为 P0",
        })

    if effective_profile == "regular":
        total = len(cases)
        p0_cnt = priority_counts["P0"]
        p1_cnt = priority_counts["P1"]
        p2_cnt = priority_counts["P2"]
        if total >= 6 and p1_cnt == 0:
            findings.append({
                "severity": "warning",
                "code": "missing_p1_coverage",
                "case_id": "*",
                "message": f"regular 档位下缺少 P1 用例（当前 P0:{p0_cnt} P1:0 P2:{p2_cnt}），请按规则账本补齐边界、异常拦截与冷启持久化用例",
            })
        elif total >= 8 and p1_cnt < p0_cnt:
            findings.append({
                "severity": "warning",
                "code": "p1_fewer_than_p0",
                "case_id": "*",
                "message": f"regular 档位下 P1 数量少于 P0（P0:{p0_cnt} / P1:{p1_cnt}），请核对各模块是否遗漏边界、异常、状态联动或冷启持久化用例",
            })
        if total >= 6 and p2_cnt == 0:
            findings.append({
                "severity": "warning",
                "code": "missing_p2_coverage",
                "case_id": "*",
                "message": f"regular 档位下缺少 P2 用例（当前 P0:{p0_cnt} P1:{p1_cnt} P2:0），请补充弱网恢复、连点防重、滚动/布局边界、升级或多语言等 P2 覆盖",
            })
        elif total >= 10 and (p2_cnt / total) < 0.20:
            findings.append({
                "severity": "warning",
                "code": "low_p2_coverage",
                "case_id": "*",
                "message": f"regular 档位下 P2 占比偏低（仅 {p2_cnt}/{total}，{p2_cnt / total:.0%}；建议 ≥ 20%），请核对是否遗漏交互细节、环境容错或长尾边界用例",
            })
        if total >= 10 and (p0_cnt / total) > 0.45:
            findings.append({
                "severity": "warning",
                "code": "p0_heavy_imbalance",
                "case_id": "*",
                "message": f"P0 占比过高（{p0_cnt}/{total}，{p0_cnt / total:.0%}，建议 ≤ 45%），疑似未充分展开 P1/P2 或将 P1/P2 全标成 P0，请按模块分层补齐",
            })

    # 8. Optional bloat guard (disabled when unlimited)
    if MAX_HARD_CASES is not None and len(cases) > MAX_HARD_CASES:
        findings.append({
            "severity": "high",
            "code": "exceeds_contract_limit",
            "case_id": "*",
            "message": f"用例总数 {len(cases)} 超过契约上限 {MAX_HARD_CASES} 条，必须精简合并",
        })
    elif MAX_RECOMMENDED_CASES is not None and len(cases) > MAX_RECOMMENDED_CASES:
        findings.append({
            "severity": "warning",
            "code": "bloat_risk",
            "case_id": "*",
            "message": f"用例总数 {len(cases)} 接近上限（建议 ≤ {MAX_RECOMMENDED_CASES} 条），请检查是否存在同义重复拆分",
        })

    high_count = sum(1 for f in findings if f["severity"] == "high")
    warning_count = sum(1 for f in findings if f["severity"] == "warning")
    info_count = sum(1 for f in findings if f["severity"] == "info")
    auto_count = len(auto_indices)
    manual_count = sum(1 for c in cases if isinstance(c, dict) and c.get("mode") == "manual")

    return {
        "ok": high_count == 0,
        "profile": effective_profile,
        "case_count": len(cases),
        "auto_count": auto_count,
        "manual_count": manual_count,
        "priority_counts": priority_counts,
        "high_count": high_count,
        "warning_count": warning_count,
        "info_count": info_count,
        "fast_pass": high_count == 0 and warning_count == 0,
        "summary": (
            f"{len(cases)} cases ({auto_count} auto, {manual_count} manual | "
            f"P0:{priority_counts['P0']} P1:{priority_counts['P1']} P2:{priority_counts['P2']} P3:{priority_counts['P3']}): "
            f"{high_count} high, {warning_count} warning, {info_count} info"
        ),
        "findings": findings,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Path to cases.json")
    parser.add_argument("--requirement-id", action="append", dest="requirements", help="Expected requirement ID (repeatable)")
    parser.add_argument(
        "--profile",
        choices=VALID_PROFILES,
        default="regular",
        help="Coverage profile: regular (default, checks P0/P1/P2 balance) or smoke (P0 + core P1)",
    )
    parser.add_argument(
        "--scenario",
        action="append",
        dest="scenarios",
        type=Path,
        help="Optional validated scenario-v1 JSON path(s); exempts multi_device rule ONLY when case_id & requirement_id match",
    )
    parser.add_argument(
        "--tracking-spec",
        type=Path,
        default=None,
        help="Optional validated tracking-spec-v1 JSON path; exempts backend_or_analytics rule ONLY for bound case_ids",
    )
    parser.add_argument("--strict", action="store_true", help="Exit 1 when any high-severity finding exists")
    args = parser.parse_args()

    try:
        raw = args.source.read_text(encoding="utf-8")
        data = json.loads(raw)

        scenario_bindings: dict[str, set[str]] = {}
        single_device_switch_case_ids: set[str] = set()
        extra_errors: list[dict[str, Any]] = []
        if args.scenarios:
            runner_scripts = Path(__file__).resolve().parents[2] / "app-test-runner" / "scripts"
            if str(runner_scripts) not in sys.path:
                sys.path.insert(0, str(runner_scripts))
            from scenario_contract import ScenarioContractError, load_and_validate_scenario

            seen_scenario_cases: set[str] = set()
            for sc_path in args.scenarios:
                try:
                    compiled = load_and_validate_scenario(sc_path)
                    if compiled.case_id in seen_scenario_cases:
                        raise ScenarioContractError(f"multiple scenarios bound to same case_id '{compiled.case_id}'")
                    seen_scenario_cases.add(compiled.case_id)
                    scenario_bindings.setdefault(compiled.case_id, set()).add(compiled.requirement_id)
                    if compiled.execution_mode == "single_device_switch":
                        single_device_switch_case_ids.add(compiled.case_id)
                except ScenarioContractError as exc:
                    extra_errors.append({
                        "severity": "high",
                        "code": "invalid_scenario_contract",
                        "case_id": "*",
                        "message": f"关联场景 {sc_path.name} 静态校验失败：{exc}",
                    })

        tracking_case_ids: set[str] = set()
        if args.tracking_spec:
            design_scripts = Path(__file__).resolve().parents[2] / "app-test-design" / "scripts"
            if str(design_scripts) not in sys.path:
                sys.path.insert(0, str(design_scripts))
            from validate_tracking_spec import validate_tracking_spec

            try:
                spec_data = json.loads(args.tracking_spec.read_text(encoding="utf-8"))
                ok_spec, spec_errs = validate_tracking_spec(spec_data)
                if not ok_spec:
                    extra_errors.append({
                        "severity": "high",
                        "code": "invalid_tracking_spec",
                        "case_id": "*",
                        "message": f"关联埋点规格 {args.tracking_spec.name} 静态校验失败：{'; '.join(spec_errs)}",
                    })
                else:
                    for ev in spec_data.get("events") or []:
                        for cid in ev.get("case_ids") or []:
                            if isinstance(cid, str) and cid.strip():
                                tracking_case_ids.add(cid.strip())
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                extra_errors.append({
                    "severity": "high",
                    "code": "invalid_tracking_spec",
                    "case_id": "*",
                    "message": f"关联埋点规格 {args.tracking_spec.name} 读取或解析失败：{exc}",
                })

        result = lint_cases(
            data,
            args.requirements,
            profile=args.profile,
            scenario_bindings=scenario_bindings,
            single_device_switch_case_ids=single_device_switch_case_ids,
            tracking_case_ids=tracking_case_ids,
        )
        if extra_errors:
            result["findings"].extend(extra_errors)
            result["high_count"] += len(extra_errors)
            result["ok"] = False
            result["fast_pass"] = False
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2

    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.strict and result["high_count"] > 0:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
