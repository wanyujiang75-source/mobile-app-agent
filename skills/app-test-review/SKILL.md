---
name: app-test-review
description: Fast 1-pass AI pre-review and quality lint for mobile test cases (cases.json) before human sign-off. Runs a zero-latency static linter plus a single high-signal audit against PRD/UI specs to ensure balanced P0/P1/P2 coverage, fix vague assertions, enforce auto/manual triage and state-restoration safety, and emit review-manifest.json without bloating execution time.
---

# 移动测试用例极速 AI 预审（v1.3.2 · 人工终审前门禁）

在初版 `cases.json` 生成后、**交给人工审核之前**执行本技能（也可被用户单独 `$app-test-review` 调用以评审已有用例）。目标是用**单轮、秒级**预审消化硬伤、漏测与真机雷区，再将**最新修订版（含 `cases.md` / `cases-xmind.md`）+ 精简预审摘要**交付人工确认。

## 极速执行纪律（保覆盖、防拖慢、防凑数）

1. **严格单轮，禁止多轮反复自审**：
   - 步骤 1：运行 0.05s 静态质检脚本 `scripts/lint_cases.py --profile regular|smoke --emit-review-manifest review-manifest.json`；
   - 步骤 2：结合静态报告、测试点规划与原始 PRD/UI 资料，一次性原地修订 `cases.json`；
   - 步骤 3：一条命令复跑契约校验与静态质检确认清零，并更新 `review-manifest.json` 与 `cases.md` / `cases-xmind.md`。
2. **零硬伤且覆盖完整时直接放行**：若 `lint_cases.py` 无 `high`/`warning` 且对照 PRD 无高价值 P0/P1/P2 缺口，**零修改直接通过**。
3. **质控红线（取代旧版机械 +30%/+6 卡死）**：
   - 若初版明显偏薄（如仅有 P0 或漏掉 PRD 涉及的异常/边界/回归/兼容点），本轮**允许直接补全 P0/P1/P2 缺口**（总条数严格 ≤ 100 条，超过 80 条触发膨胀告警）；
   - 若本轮净增超过原数量 30%，须在预审摘要中简述每批新增对应的真实风险；**每条新增 P2 必须说明相对已有 P0/P1 的增量价值**，严禁无意义同义拆分、机械笛卡尔积或脱离需求的臆造用例。

## 五大审核维度

1. **PRD / 飞书 / Figma 防噪声与事实对齐**
   - 剔除画板「仅参考-勿生成用例」/竞品截图/旧版草图/待定草图以及 `~~删除线~~` 废弃内容；
   - 存在 Figma 等「UI 定稿基准」时，文案与可见元素以定稿 UI 为准；不把示例占位数据写成死板断言；未定义规则入 `open_questions` 而不编造预期。
2. **P0 / P1 / P2 全层漏测补齐（`regular` 模式）**
   - 核对关键模块是否遗漏：**P0** 核心主链路、**P1** 高危异常/空态/临界容量/不同入口与取消/`launch-v1` 冷启持久化/权限拒绝/状态互斥与关联回归、**P2** 弱网断网恢复/连点防重/长页滚动与布局/旧版升级/多语言/抓包与埋点（`smoke` 模式聚焦 P0+核心 P1）。
3. **断言可观测性与单条自恢复（提升一次通过率）**
   - 把“显示正常 / 页面正常 / 体验流畅 / 符合预期”改写成设备可直接断言的具体文本、控件状态、角标数值或页面跳转；
   - 核查改态 `auto` 用例是否含**本条自恢复原值步骤**，无法安全自恢复的改标 `needs_confirmation`（独立测试账号）或 `manual`。
4. **`auto` / `manual` 精准分流与三类执行就绪分级**
   - 强制校验每条用例具备合法 `mode`（`auto`/`manual`）与 `priority`（`P0`–`P3`），缺失/非法一律判 `high` + `blocked`；
   - **🔴 硬阻断（`blocked`，`high` 级）**：真实商店/第三方支付扣费、验证码/生物识别、真实相机拍摄外部实物、桌面 Widget/锁屏组件、系统通知栏 Push 回调、第三方外部授权登录/分享、真实蓝牙/定位硬件、不可逆销户/切生产环境、埋点/数据库校验、纯视觉动效，以及未关联通过校验的 `scenario.json` 的多端/双机联动——一律改 `manual` 或绑定合规 `run-scenario`；
   - **🟡 前置条件待确认（`needs_confirmation`，`warning` + `execution_ready: false`）**：取消待支付订单、申请退款、使用 VIP 权益、编辑/删除历史数据、重复领取每日奖励、从系统相册选图、查看已绑定第三方账号——保留 `auto`，但必须交人工确认测试账号/前置数据已就绪；
   - **🟢 捞回假 `manual`（`ready`）**：杀进程冷启（`stopApp`+`launchApp`）、断网切飞行模式、长页滚动、横竖屏切换由 `$app-test-runner` 原生支持，应优先标为 `auto`。
5. **去重与防状态污染排序**
   - 合并高度重合的参数变体；
   - 破坏性/清空类 `auto` 用例（登出、注销、删号、清缓存、全部移除/清空清单等，排除“取消全部移除/取消清空”类验证）统一移至 `auto` 序列末尾（并在 `--suite suite.json` 中显式固定顺序）或改标 `needs_confirmation` / `manual`。

## 执行命令

```bash
# 1. 一键静态质检并生成含 profile 与 priority_counts 的三类分流清单（0.05s）
python3 <本技能目录>/scripts/lint_cases.py cases.json --requirement-id REQ-001 \
  --profile regular --emit-review-manifest review-manifest.json

# 2. 按需原地修订 cases.json 后，一条命令完成契约 + 质量双复检并刷新 review-manifest.json
python3 <app-test-design>/scripts/validate_cases.py cases.json --requirement-id REQ-001 \
  && python3 <本技能目录>/scripts/lint_cases.py cases.json --requirement-id REQ-001 \
     --profile regular --emit-review-manifest review-manifest.json --strict
```

## 交付给人工终审的呈现规范（严禁跳过暂停）

- 使用 `app-test-design/scripts/export_review_docs.py` 生成同源 `cases.md` 与 `cases-xmind.md`（若改过 `cases.json` 必须同步重跑 `lint_cases.py` 与导出器）；
- 顶部附 **3–6 行精简「AI 预审摘要」**、**P0 / P1 / P2 优先级分布统计**、**待确认歧义清单（若有）** 与 **推荐勾跑策略**（默认建议自动化首轮先跑 **P0 + P1 的 `ready` 用例**，P2 按需勾选）；
- **强制按执行就绪度分组呈现**：
  - **🟢 第一组：可直接自动跑（`ready`）**（标明 `P0/P1/P2` 与 `run-suite` / `run-scenario`）
  - **🟡 第二组：需人工确认前置账号与数据（`needs_confirmation`）**（列出前置条件 ID 如 `PC-TC-008-pending_order`）
  - **🔴 第三组：执行阻塞需调整方式（`blocked` / `manual`）**（说明阻塞原因与建议改 `manual` 或关联 `run-scenario`）
- **必须暂停等待用户明确确认**：用户可增删改用例、勾选要执行的用例 ID 并确认前置条件；收到用户明确确认后进入阶段三探索并生成最终流程，再生成绑定最终流程摘要的 `approval.json` 传入执行器。
