---
name: app-test-review
description: Fast 1-pass AI pre-review and quality lint for mobile test cases (cases.json) before human sign-off. Runs a zero-latency static linter plus a single high-signal audit against PRD/UI specs to fix vague assertions, auto/manual misclassifications, noise/duplicates, state-polluting order, and critical P0/P1 gaps without bloating execution time.
---

# 移动测试用例极速 AI 预审（人工终审前门禁）

在初版 `cases.json` 生成后、**交给人工审核之前**执行本技能（也可被用户单独 `$app-test-review` 调用以评审已有用例）。目标是用**最低延迟（单轮、秒级）**把低级硬伤、漏测高危项与真机跑测雷区提前消化掉，只将**最新修订版 + 精简变更摘要**交付人工确认。

## 极速执行纪律（防拖慢、防膨胀）

1. **严格单轮，禁止多轮反复自审**：
   - 步骤 1：运行 0.05s 静态质检脚本 `scripts/lint_cases.py`（零 LLM 耗时先扫出机械硬伤）；
   - 步骤 2：结合静态报告与原始 PRD/UI 资料，一次性原地修订 `cases.json`；
   - 步骤 3：一条命令复跑契约校验与静态质检确认清零。
2. **零硬伤直接快速放行**：若 `lint_cases.py` 返回 `fast_pass: true` 且快速核对 PRD 无 P0/P1 漏测，**零修改直接通过**，不要为了“显得评审过”强行改写。
3. **反膨胀红线（保真机速度）**：
   - 本轮新增用例数**不超过原数量的 30%（且最多 +6 条）**，总条数严格 ≤ 100 条；
   - 优先通过**合并重复路径**来腾出预算，严禁堆砌低价值 P2/P3 理论边界用例拖慢真机执行。

## 五大审核维度

1. **PRD / 飞书 / Figma 防噪声与事实对齐**
   - 剔除画板「仅参考-勿生成用例」/竞品截图（含其他 App 名称）/旧版草图/待定草图以及 `~~删除线~~` 废弃内容；
   - 存在 Figma 等「UI 定稿基准」时，按钮文案、价格文案与可见元素以定稿 UI 覆盖早期飞书草图；
   - 区分固定规则文案与设计稿「示例占位数据」，不把假数据写成死板断言；不编造文档未说明的持久化或页面跳转。
2. **高价值漏测补齐（仅限 PRD 涉及的 P0/P1）**
   - 核对关键模块是否遗漏高危异常/边界：空态、非法或边界输入、弱网/断网恢复、`launch-v1` 杀进程冷启持久化、系统权限拒绝、中途取消返回。
3. **断言可观测性（提升真机一次通过率）**
   - 把“显示正常 / 页面正常 / 体验流畅 / 符合预期”改写成设备可直接断言的具体文本、控件状态、角标数值或页面跳转结果；
   - 显式标出隐式前置条件（如账号登录态、会员等级、VPN、已有测试数据）。
4. **`auto` / `manual` 精准分流与三类执行就绪分级**
   - **🔴 硬阻断（`blocked`，`high` 级）**：真实商店/第三方支付扣费、验证码/生物识别、真实相机拍摄外部实物、桌面 Widget/锁屏组件、系统通知栏 Push 回调、第三方外部授权登录/分享、真实蓝牙/定位硬件、不可逆销户/切生产环境、埋点/数据库校验、纯视觉动效，以及未关联通过校验的 `scenario.json` 的多端/双机联动——一律改 `manual` 或绑定合规 `run-scenario`（`lint_cases.py --scenario <scenario.json>` 仅在 `case_id` 与 `requirement_id` 均匹配时豁免 `multi_device`，且继续检查支付等全部其他规则）；
   - **🟡 前置条件待确认（`needs_confirmation`，`warning` + `execution_ready: false`）**：取消待支付订单、申请退款、使用 VIP 权益、编辑/删除已有草稿或历史数据、重复领取每日奖励、从系统相册选图、查看已绑定第三方账号——保留 `auto`，但必须交人工确认测试账号/前置数据已就绪后才能执行；
   - **🟢 捞回假 `manual`（`ready`）**：杀进程冷启（`stopApp`+`launchApp`）、断网切飞行模式、长页滚动、横竖屏切换均由 `$app-test-runner` 原生支持，应优先标为 `auto`。
5. **去重与防状态污染排序**
   - 合并高度重合的用例；
   - 破坏性/改态 `auto` 用例（如退出登录、注销、删号、清缓存、切环境）统一移至 `auto` 序列末尾或标明需独立账号，防止 `launch-v1` 保留状态污染后续用例。

## 执行命令

```bash
# 1. 一键静态质检并生成三类分流清单（0.05s）
python3 <本技能目录>/scripts/lint_cases.py cases.json --requirement-id REQ-001 \
  --emit-review-manifest review-manifest.json

# 2. 按需原地修订 cases.json 后，一条命令完成契约 + 质量双复检并刷新 review-manifest.json
python3 <app-test-design>/scripts/validate_cases.py cases.json --requirement-id REQ-001 \
  && python3 <本技能目录>/scripts/lint_cases.py cases.json --requirement-id REQ-001 \
     --emit-review-manifest review-manifest.json --strict
```

## 交付给人工终审的呈现规范（严禁跳过暂停）

- **只呈现最新定稿版用例清单**（不重复贴初版，降低人工审阅成本）；
- 顶部附 **3–6 行精简「AI 预审摘要」**；
- **强制按三类执行就绪度分组呈现**：
  - **🟢 第一组：可直接自动跑（`ready`）**（标明 `run-suite` 或 `run-scenario`）
  - **🟡 第二组：需人工确认前置账号与数据（`needs_confirmation`）**（列出每条的前置条件 ID 如 `PC-TC-008-pending_order`）
  - **🔴 第三组：执行阻塞需调整方式（`blocked` / `manual`）**（说明阻塞原因与建议改 `manual` 或关联 `run-scenario`）
- **必须暂停等待用户明确确认**：用户可增删改用例、勾选要执行的用例 ID 并确认前置条件；收到用户明确确认后，生成 `approval.json` 传入执行器（未勾选用例与未确认项一律拒绝执行）。
