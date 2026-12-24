#!/usr/bin/env python3
"""Fast deterministic quality linter & 3-bucket execution-blocker triager for cases.json.

Runs in <50ms with zero third-party dependencies so the AI reviewer can focus
only on high-signal semantic gaps while classifying every case into 3 human-review buckets:
  1. ready              - Ready for automated execution once human selects it
  2. needs_confirmation - Has implicit preconditions (existing order, VIP, draft, local photo)
                          requiring human confirmation before execution (`execution_ready: false`)
  3. blocked            - Hard execution blocker (real payment, OTP/biometrics, real camera,
                          home-screen widget, system Push callback, third-party OAuth, external app,
                          or unbound multi-device sync) -> must become `manual` or bind `run-scenario`
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any


REVIEW_MANIFEST_SCHEMA = "case-review-v1"
MAX_JSON_BYTES = 1024 * 1024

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

# Layer A: Hard execution blockers (severity=high, execution_ready=false)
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
        "涉及真实商店/银行卡/第三方支付扣费或资金划转，单机自动化不可控，请改为 manual 或限定到拉起支付面板前",
    ),
    (
        "otp_sms",
        re.compile(r"短信验证码|邮箱验证码|图形验证码|滑块验证|人脸识别|指纹识别|Face\s*ID|Touch\s*ID", re.IGNORECASE),
        "涉及外部验证码或生物识别，真机自动化通常受阻，建议改为 manual 或使用固定测试白名单账号",
    ),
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
    (
        "backend_or_analytics",
        re.compile(r"埋点|上报事件|事件参数|打点|后端日志|服务端日志|数据库(?:记录|字段|落库)|BI报表", re.IGNORECASE),
        "涉及埋点上报或后端数据库校验，设备 UI 不可直接观测，建议拆分为 manual",
    ),
    (
        "pure_visual",
        re.compile(r"像素级|视觉还原度|色值|字号间距|动效丝滑|过渡自然|审美|肉眼观察"),
        "涉及主观视觉/动效评估，建议划为 manual",
    ),
    (
        "camera_real_capture",
        re.compile(r"(?:调用|打开)?(?:真实)?(?:相机|摄像头)(?:拍摄|拍照|扫描)|扫码(?:外部|实物|纸质|二维码实物)"),
        "涉及真实相机拍摄外部实物/外部二维码，真机自动化无法提供外部拍摄对象，建议改为 manual",
    ),
    (
        "system_widget_or_push",
        re.compile(r"(?:添加|长按桌面|桌面)小组件|桌面\s*Widget|锁屏小组件|(?:下拉|点击)?系统通知栏.*推送|点击\s*Push\s*通知跳转", re.IGNORECASE),
        "涉及桌面 Widget 布局或系统通知栏真实 Push 回调，当前执行器无专项适配，建议改为 manual",
    ),
    (
        "third_party_auth_or_external",
        re.compile(
            r"(?:微信|QQ|Apple|Google|微博)(?:授权登录|一键登录|第三方登录)|"
            r"分享给(?:微信|QQ)好友并(?:打开|查看)|跳转(?:外部浏览器|微信小程序|外部\s*App).*完成",
            re.IGNORECASE,
        ),
        "涉及第三方外部应用授权或跨应用业务闭环，建议改为 manual 或仅在 App 内验收拉起面板",
    ),
    (
        "hardware_external",
        re.compile(r"蓝牙(?:外设|硬件|设备)配对|真实地理位置移动|跨区域定位|NFC\s*刷卡", re.IGNORECASE),
        "涉及真实外部硬件连接或物理位移，真机自动化无法模拟，建议改为 manual",
    ),
    (
        "irreversible_account_or_prod",
        re.compile(r"(?:永久)?注销账号|销户|删除账号|切换(?:生产|正式)环境", re.IGNORECASE),
        "涉及不可逆销户或切换生产环境，严禁自动执行，请改为 manual",
    ),
]

# Layer B: Implicit preconditions (severity=warning, execution_ready=false until human confirms fixture/account)
PRECONDITION_AUTO_RULES = [
    (
        "pending_order",
        re.compile(r"(?:取消|关闭|继续支付).{0,8}待支付订单|待付款订单"),
        "需人工确认：当前测试账号下已提前准备至少 1 笔「待支付」测试订单",
    ),
    (
        "existing_order_refund",
        re.compile(r"(?:申请)?退款|售后(?:申请|取消)|核销(?:已有|已完成)订单"),
        "需人工确认：当前测试账号下已存在允许退款/售后的专用测试订单",
    ),
    (
        "vip_or_entitlement",
        re.compile(r"(?:使用|验证|享受)\s*(?:VIP|会员|Pro)\s*(?:专属)?权益|会员续费|消耗(?:权益|点数|次数)", re.IGNORECASE),
        "需人工确认：当前测试账号具备对应 VIP/会员等级及充足测试权益次数",
    ),
    (
        "existing_draft_or_data",
        re.compile(r"(?:编辑|修改|删除)(?:已有|历史|之前保存的)(?:草稿|表单|记录|作品|地址)"),
        "需人工确认：当前测试账号下已预置可编辑/删除的测试草稿或历史数据",
    ),
    (
        "daily_limit_or_state",
        re.compile(r"再次领取(?:每日|今日)|重复签到|达到(?:每日|次数)上限"),
        "需人工确认：当前测试账号处于已领取/临界次数状态",
    ),
    (
        "local_media_or_album",
        re.compile(r"(?:从|打开)(?:系统)?相册(?:选择|选取|挑|上传)(?:图片|照片|视频)|更换头像并(?:上传|保存|提交)"),
        "需人工确认：测试设备相册已预置合规测试图片且已授予相册权限",
    ),
    (
        "prebound_third_party",
        re.compile(r"(?:解绑|查看已绑定)(?:微信|QQ|Apple|手机号|邮箱)", re.IGNORECASE),
        "需人工确认：测试账号已提前完成对应第三方账号绑定",
    ),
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
    r"退出登录|登出|注销账号|删除账号|销户|解绑账号|清除(?:全部|所有)?(?:数据|缓存)|恢复出厂|切换(?:测试|生产|正式)环境|"
    r"全部移除|清空(?:全部|所有)?(?:清单|列表|愿望单|库存)|\blogout\b|\bsign\s*out\b|\bdelete\s+account\b",
    re.IGNORECASE,
)
NEGATED_DESTRUCTIVE_PATTERNS = re.compile(
    rf"(?:取消|不(?:被)?|未|防误)\s*[「『“\"']?\s*(?:{DESTRUCTIVE_PATTERNS.pattern}|清空)",
    re.IGNORECASE,
)
CONFIRMATION_CONTROL = re.compile(r"(?:点击|轻点|选择|按下)\s*[「『“\"']?\s*(取消|确认|确定)")

EXCEPTION_COVERAGE_HINTS = re.compile(
    r"异常|失败|错误|空态|为空|无数据|边界|超长|非法|无效|断网|无网|弱网|离线|取消|返回|拒绝|冷启|重启|杀进程|权限|重试|超时|重复点击|并发",
    re.IGNORECASE,
)

MAX_RECOMMENDED_CASES = 80
MAX_HARD_CASES = 100


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate JSON key: {k}")
        out[k] = v
    return out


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


def _priority_counts(cases: list[Any]) -> dict[str, int]:
    return {
        priority: sum(1 for case in cases if isinstance(case, dict) and case.get("priority") == priority)
        for priority in ("P0", "P1", "P2", "P3")
    }


def _is_destructive_case(title: str, actions: list[str], combined: str) -> bool:
    cancelled = bool(NEGATED_DESTRUCTIVE_PATTERNS.search(combined))
    for index, action in enumerate(actions):
        positive = NEGATED_DESTRUCTIVE_PATTERNS.sub("", action)
        match = DESTRUCTIVE_PATTERNS.search(positive)
        if not match:
            continue
        # Opening a destructive confirmation and then cancelling it is not an
        # applied state change. A later affirmative destructive action still is.
        if re.match(r"(?:点击|轻点|选择|打开)", positive) and not re.search(r"确认|确定|提交|执行", positive[:match.start()]):
            followup = " ".join([positive[match.end():], *actions[index + 1:]])
            decision = CONFIRMATION_CONTROL.search(followup)
            if decision and decision.group(1) == "取消" and not re.search(r"(?:并|后|再)(?:确认|确定|提交|执行)", positive):
                cancelled = True
                continue
        return True
    if any((decision := CONFIRMATION_CONTROL.search(action)) and decision.group(1) == "取消" for action in actions):
        cancelled = True
    return not cancelled and DESTRUCTIVE_PATTERNS.search(title) is not None


def lint_cases(
    cases: Any,
    requirement_ids: list[str] | None = None,
    *,
    scenario_bindings: dict[str, set[str]] | None = None,
    scenario_case_ids: set[str] | None = None,
    cases_digest: str = "",
    profile: str = "regular",
) -> dict[str, Any]:
    if not isinstance(cases, list):
        raise ValueError("cases.json root must be a JSON array")
    if profile not in {"regular", "smoke"}:
        raise ValueError("profile must be regular or smoke")

    # Map case_id -> allowed requirement_ids from validated scenarios (supports legacy scenario_case_ids too)
    sc_map: dict[str, set[str] | None] = {}
    for cid in (scenario_case_ids or set()):
        sc_map[cid] = None
    for cid, reqs in (scenario_bindings or {}).items():
        sc_map[cid] = set(reqs)

    findings: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    case_tokens: list[tuple[str, set[str], str]] = []
    auto_indices: list[int] = []
    destructive_auto_indices: list[tuple[int, str]] = []
    has_exception_case = False
    review_items: list[dict[str, Any]] = []

    for idx, case in enumerate(cases):
        if not isinstance(case, dict):
            findings.append({
                "severity": "high",
                "code": "invalid_case_object",
                "case_id": f"cases[{idx}]",
                "execution_ready": False,
                "message": "用例项必须是 JSON 对象",
            })
            continue

        cid = str(case.get("id") or f"cases[{idx}]")
        title = str(case.get("title") or "")
        mode = str(case.get("mode") or "")
        priority = str(case.get("priority") or "")
        req_ids = [str(r) for r in (case.get("requirement_ids") or []) if isinstance(r, str)]
        steps = case.get("steps") or []
        case_blockers: list[str] = []
        case_preconditions: list[dict[str, str]] = []

        for field, value, allowed in (
            ("mode", mode, {"auto", "manual"}),
            ("priority", priority, {"P0", "P1", "P2", "P3"}),
        ):
            if value not in allowed:
                code = f"invalid_{field}"
                findings.append({
                    "severity": "high",
                    "code": code,
                    "case_id": cid,
                    "execution_ready": False,
                    "message": f"用例 {field} 缺失或无效，必须为 {' / '.join(sorted(allowed))}",
                })
                case_blockers.append(code)

        if cid in seen_ids:
            findings.append({
                "severity": "high",
                "code": "duplicate_id",
                "case_id": cid,
                "execution_ready": False,
                "message": f"用例 ID 重复: {cid}",
            })
            case_blockers.append("duplicate_id")
        seen_ids.add(cid)

        if requirement_ids:
            req_set = set(requirement_ids)
            missing_req = [r for r in req_ids if r not in req_set]
            if missing_req:
                findings.append({
                    "severity": "high",
                    "code": "unknown_requirement_id",
                    "case_id": cid,
                    "execution_ready": False,
                    "message": f"引用了未声明的需求 ID: {missing_req}",
                })
                case_blockers.append("unknown_requirement_id")

        if mode == "auto":
            auto_indices.append(idx)

        combined_parts = [title]
        actions: list[str] = []

        for s_idx, step in enumerate(steps):
            if not isinstance(step, dict):
                continue
            action = str(step.get("action") or "")
            expected = str(step.get("expected") or "")
            actions.append(action)
            combined_parts.append(action)
            combined_parts.append(expected)

            if any(p.search(expected) for p in VAGUE_EXPECTED_PATTERNS) and not CONCRETE_OBSERVABLE_HINTS.search(expected):
                findings.append({
                    "severity": "warning" if mode != "auto" else "high",
                    "code": "vague_expected",
                    "case_id": cid,
                    "step_index": s_idx + 1,
                    "execution_ready": mode != "auto",
                    "message": f"第 {s_idx + 1} 步预期过于模糊（“{expected[:40]}”），请改为具体可见文案/控件状态/页面跳转",
                })
                if mode == "auto":
                    case_blockers.append("vague_expected")

        combined = " ".join(combined_parts)

        # 2. Noise / strikethrough check
        for rule_name, pattern, msg in NOISE_PATTERNS:
            if pattern.search(combined):
                findings.append({
                    "severity": "high",
                    "code": rule_name,
                    "case_id": cid,
                    "execution_ready": False,
                    "message": msg,
                })
                case_blockers.append(rule_name)

        # Check if this case is validly bound to a scenario (both case_id AND requirement_id match!)
        bound_scenario = False
        if cid in sc_map:
            allowed_reqs = sc_map[cid]
            if allowed_reqs is None or bool(set(req_ids) & allowed_reqs):
                bound_scenario = True

        # 3. auto vs manual 4-dimensional blocker + precondition triage (NEVER early-break!)
        if mode == "auto":
            for rule_name, pattern, msg in UNAUTOMATABLE_AUTO_RULES:
                if rule_name == "multi_device" and bound_scenario:
                    continue
                if pattern.search(combined):
                    code = f"unautomatable_auto:{rule_name}"
                    findings.append({
                        "severity": "high",
                        "code": code,
                        "case_id": cid,
                        "execution_ready": False,
                        "message": msg,
                    })
                    case_blockers.append(code)

            for pre_idx, (pre_kind, pattern, msg) in enumerate(PRECONDITION_AUTO_RULES, start=1):
                if pattern.search(combined):
                    pre_id = f"PC-{cid}-{pre_kind}"
                    findings.append({
                        "severity": "warning",
                        "code": f"precondition:{pre_kind}",
                        "case_id": cid,
                        "precondition_id": pre_id,
                        "execution_ready": False,
                        "resolution": "confirm_fixture",
                        "message": msg,
                    })
                    case_preconditions.append({
                        "id": pre_id,
                        "kind": pre_kind,
                        "status": "unverified",
                        "message": msg,
                    })

            if _is_destructive_case(title, actions, combined):
                destructive_auto_indices.append((idx, cid))
        elif mode == "manual":
            if AUTOMATABLE_MANUAL_HINTS.search(combined) and not MANUAL_JUSTIFICATION_HINTS.search(combined):
                findings.append({
                    "severity": "info",
                    "code": "automatable_manual",
                    "case_id": cid,
                    "execution_ready": True,
                    "message": "该 manual 用例涉及冷启/断网/滚动/横竖屏等 app-test-runner 原生支持能力，请确认是否可改为 auto",
                })

        if EXCEPTION_COVERAGE_HINTS.search(combined):
            has_exception_case = True

        action_sig = "|".join(
            re.sub(r"\s+", "", str(s.get("action") or "").lower())
            for s in steps
            if isinstance(s, dict)
        )
        dup_basis = title + " " + " ".join(
            str(s.get("action") or "") for s in steps if isinstance(s, dict)
        )
        case_tokens.append((cid, _tokenize(dup_basis), action_sig))

        if priority == "P0" and not steps:
            findings.append({
                "severity": "high",
                "code": "empty_steps",
                "case_id": cid,
                "execution_ready": False,
                "message": "P0 用例缺少执行步骤",
            })
            case_blockers.append("empty_steps")

        # Determine review-manifest triage bucket for this case
        if mode == "manual":
            route = "manual"
            readiness = "blocked" if "invalid_priority" in case_blockers else "manual"
        elif case_blockers:
            route = "scenario" if bound_scenario else "suite"
            readiness = "blocked"
        elif case_preconditions:
            route = "scenario" if bound_scenario else "suite"
            readiness = "needs_confirmation"
        else:
            route = "scenario" if bound_scenario else "suite"
            readiness = "ready"

        review_items.append({
            "case_id": cid,
            "title": title,
            "priority": priority,
            "mode": mode,
            "route": route,
            "readiness": readiness,
            "preconditions": case_preconditions,
            "blockers": sorted(set(case_blockers)),
        })

    # 5. Near-duplicate detection
    reported_dups: set[tuple[str, str]] = set()
    for i in range(len(case_tokens)):
        cid_a, tok_a, sig_a = case_tokens[i]
        for j in range(i + 1, len(case_tokens)):
            cid_b, tok_b, sig_b = case_tokens[j]
            sim = _jaccard(tok_a, tok_b)
            if (sig_a and sig_a == sig_b) or sim >= 0.72:
                pair = (cid_a, cid_b)
                if pair not in reported_dups:
                    reported_dups.add(pair)
                    findings.append({
                        "severity": "warning",
                        "code": "near_duplicate",
                        "case_id": f"{cid_a},{cid_b}",
                        "execution_ready": True,
                        "message": f"用例 {cid_a} 与 {cid_b} 高度相似（相似度 {sim:.0%}），建议合并以减少真机执行耗时",
                    })

    # 6. Destructive auto case ordering check
    if destructive_auto_indices and auto_indices:
        destructive_idx_set = {i for i, _ in destructive_auto_indices}
        non_destructive_auto = [i for i in auto_indices if i not in destructive_idx_set]
        last_non_destructive = max(non_destructive_auto) if non_destructive_auto else -1
        for d_idx, d_cid in destructive_auto_indices:
            if d_idx < last_non_destructive:
                findings.append({
                    "severity": "warning",
                    "code": "destructive_order",
                    "case_id": d_cid,
                    "execution_ready": True,
                    "message": "破坏性/清态用例（如登出/删号/清缓存）排在其他 auto 用例之前，launch-v1 会保留状态并污染后续用例，建议移至套件末尾",
                })

    # 7. Exception/boundary coverage reminder
    if len(cases) >= 4 and not has_exception_case:
        findings.append({
            "severity": "info",
            "code": "missing_exception_coverage",
            "case_id": "*",
            "execution_ready": True,
            "message": "当前用例疑似全为正向主流程，请快速核对 PRD 是否需要补齐高价值异常/边界/空态/冷启持久化用例",
        })

    if profile == "regular":
        priority_counts = _priority_counts(cases)
        for priority, threshold, message in (
            ("P1", 3, "建议补充 P1 异常、边界、持久化与回归覆盖"),
            ("P2", 6, "建议补充 P2 次要流程、网络与兼容性覆盖"),
        ):
            if len(cases) >= threshold and priority_counts[priority] == 0:
                findings.append({
                    "severity": "info",
                    "code": f"missing_{priority.lower()}_coverage",
                    "case_id": "*",
                    "execution_ready": True,
                    "message": message,
                })

    # 8. Bloat guard
    if len(cases) > MAX_HARD_CASES:
        findings.append({
            "severity": "high",
            "code": "exceeds_contract_limit",
            "case_id": "*",
            "execution_ready": False,
            "message": f"用例总数 {len(cases)} 超过契约上限 {MAX_HARD_CASES} 条，必须精简合并",
        })
    elif len(cases) > MAX_RECOMMENDED_CASES:
        findings.append({
            "severity": "warning",
            "code": "bloat_risk",
            "case_id": "*",
            "execution_ready": True,
            "message": f"用例总数 {len(cases)} 偏多（建议 ≤ {MAX_RECOMMENDED_CASES} 条），请检查低价值 P2/P3 冗余以避免真机耗时过长",
        })

    return _finalize_lint_result(cases, findings, auto_indices, review_items, cases_digest=cases_digest, profile=profile)


def _finalize_lint_result(
    cases: list[Any],
    findings: list[dict[str, Any]],
    auto_indices: list[int],
    review_items: list[dict[str, Any]],
    *,
    cases_digest: str = "",
    profile: str = "regular",
) -> dict[str, Any]:
    if profile not in {"regular", "smoke"}:
        raise ValueError("profile must be regular or smoke")
    priority_counts = _priority_counts(cases)
    high_count = sum(1 for f in findings if f["severity"] == "high")
    warning_count = sum(1 for f in findings if f["severity"] == "warning")
    info_count = sum(1 for f in findings if f["severity"] == "info")
    auto_count = len(auto_indices)
    manual_count = sum(1 for c in cases if isinstance(c, dict) and c.get("mode") == "manual")

    # Also ensure ANY per-case high finding with execution_ready=False blocks that case,
    # and surface global execution_ready=False high findings in review_manifest.global_blockers.
    per_case_high: dict[str, set[str]] = {}
    global_blockers: list[str] = []
    for f in findings:
        if f.get("severity") == "high" and f.get("execution_ready") is False:
            fcid = str(f.get("case_id") or "")
            fcode = str(f.get("code") or "high_finding")
            if fcid == "*" or fcid.startswith("cases["):
                if fcode not in global_blockers:
                    global_blockers.append(fcode)
            else:
                per_case_high.setdefault(fcid, set()).add(fcode)

    for item in review_items:
        extra = per_case_high.get(item["case_id"])
        if extra:
            merged = sorted(set(item.get("blockers") or []) | extra)
            item["blockers"] = merged
            if item["mode"] != "manual":
                item["readiness"] = "blocked"

    triage = {
        "ready": [item["case_id"] for item in review_items if item["readiness"] == "ready"],
        "needs_confirmation": [item["case_id"] for item in review_items if item["readiness"] == "needs_confirmation"],
        "blocked": [item["case_id"] for item in review_items if item["readiness"] == "blocked"],
        "manual": [item["case_id"] for item in review_items if item["readiness"] == "manual"],
    }

    return {
        "ok": high_count == 0,
        "case_count": len(cases),
        "profile": profile,
        "priority_counts": priority_counts,
        "auto_count": auto_count,
        "manual_count": manual_count,
        "high_count": high_count,
        "warning_count": warning_count,
        "info_count": info_count,
        "fast_pass": high_count == 0 and warning_count == 0,
        "summary": (
            f"{len(cases)} cases ({auto_count} auto, {manual_count} manual): "
            f"{high_count} high, {warning_count} warning, {info_count} info | "
            f"triage: {len(triage['ready'])} ready, {len(triage['needs_confirmation'])} needs_confirmation, "
            f"{len(triage['blocked'])} blocked"
        ),
        "triage": triage,
        "review_manifest": {
            "schema": REVIEW_MANIFEST_SCHEMA,
            "cases_digest": cases_digest,
            "profile": profile,
            "priority_counts": priority_counts,
            "policy_version": "execution-policy-v1",
            "global_blockers": global_blockers,
            "items": review_items,
        },
        "findings": findings,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Path to cases.json")
    parser.add_argument("--requirement-id", action="append", dest="requirements", help="Expected requirement ID (repeatable)")
    parser.add_argument(
        "--scenario",
        action="append",
        dest="scenarios",
        type=Path,
        help="Optional validated scenario-v1 JSON path(s); exempts multi_device rule ONLY when case_id & requirement_id match",
    )
    parser.add_argument(
        "--emit-review-manifest",
        type=Path,
        default=None,
        help="Optional output path for case-review-v1 JSON bound to cases_digest",
    )
    parser.add_argument("--strict", action="store_true", help="Exit 1 when any high-severity finding exists")
    parser.add_argument("--profile", choices=("regular", "smoke"), default="regular")
    args = parser.parse_args()

    try:
        with args.source.open("rb") as fh:
            raw_bytes = fh.read(MAX_JSON_BYTES + 1)
        if len(raw_bytes) > MAX_JSON_BYTES:
            raise ValueError(f"cases JSON exceeds {MAX_JSON_BYTES // 1024} KiB")
        cases_digest = hashlib.sha256(raw_bytes).hexdigest()
        data = json.loads(raw_bytes.decode("utf-8"), object_pairs_hook=_unique_object)

        scenario_bindings: dict[str, set[str]] = {}
        scenario_errors: list[dict[str, Any]] = []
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
                except ScenarioContractError as exc:
                    scenario_errors.append({
                        "severity": "high",
                        "code": "invalid_scenario_contract",
                        "case_id": "*",
                        "execution_ready": False,
                        "message": f"关联场景 {sc_path.name} 静态校验失败：{exc}",
                    })

        result = lint_cases(
            data,
            args.requirements,
            scenario_bindings=scenario_bindings,
            cases_digest=cases_digest,
            profile=args.profile,
        )
        if scenario_errors:
            result["findings"].extend(scenario_errors)
            auto_indices = [i for i, c in enumerate(data) if isinstance(c, dict) and c.get("mode") == "auto"]
            result = _finalize_lint_result(
                data,
                result["findings"],
                auto_indices,
                result["review_manifest"]["items"],
                cases_digest=cases_digest,
                profile=args.profile,
            )

        if args.emit_review_manifest is not None:
            out_path = args.emit_review_manifest.expanduser().resolve()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(
                json.dumps(result["review_manifest"], ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2

    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.strict and result["high_count"] > 0:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
