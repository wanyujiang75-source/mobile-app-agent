---
name: app-test-review
description: Fast 1-pass AI pre-review and quality lint for mobile test cases (cases.json) before human sign-off. Runs a zero-latency static linter plus a single high-signal audit against PRD/UI specs to fix vague assertions, auto/manual misclassifications, noise/duplicates, state-polluting order, and critical P0/P1 gaps without bloating execution time.
---

# 移动测试用例极速 AI 预审（人工终审前门禁）

在初版 `cases.json` 生成后、**交给人工审核之前**执行本技能（也可被用户单独 `$app-test-review` 调用以评审已有用例）。目标是用**最低延迟（单轮、秒级）**把低级硬伤、漏测高危项与真机跑测雷区提前消化掉，只将**最新修订版 + 精简变更摘要**交付人工确认。

## 极速执行纪律（防拖慢、保分层完整）

1. **严格单轮，禁止多轮反复自审**：
   - 步骤 1：运行 0.05s 静态质检脚本 `scripts/lint_cases.py --profile regular`（用户明确要求冒烟时用 `--profile smoke`）；
   - 步骤 2：结合静态报告与原始 PRD/UI 资料，一次性原地修订 `cases.json`；
   - 步骤 3：一条命令复跑契约校验与静态质检确认清零。
2. **零硬伤且分层均衡直接快速放行**：若 `lint_cases.py` 返回 `fast_pass: true` 且核对 PRD 无 P0/P1/P2 关键漏测，**零修改直接通过**。
3. **补缺与反膨胀平衡（设计与执行解耦）**：
   - **`regular` 模式（默认）**：若初版用例明显偏少或出现分层失衡（例如 `P1=0`、`P2=0`、`P1 < P0`、`P2 < 20%` 或 `P0 > 45%`），本轮允许**按实际缺口一次性补齐 P1/P2 用例**（不设硬性条数上限），**不要为了省真机执行时间而删减有价值的 P1/P2**；
   - **反注水红线**：每条新增 P1/P2 必须对应明确边界、异常、状态持久化或交互容错价值，严禁同义改写凑数、机械笛卡尔积或编造 PRD 未定义的逻辑；重复路径优先合并。

## 五大审核维度

1. **PRD / 飞书 / Figma 防噪声与事实对齐**
   - 剔除画板「仅参考-勿生成用例」/竞品截图（含其他 App 名称）/旧版草图/待定草图以及 `~~删除线~~` 废弃内容；
   - **默认剔除未要求的埋点用例**：若用户未明确要求测试数据埋点（TA/GA/Firebase 事件与用户属性上报），审校时直接移除埋点用例并在摘要标注「埋点项按默认口径跳过」，把预算聚焦在功能、边界与体验；
   - 存在 Figma 等「UI 定稿基准」时，按钮文案、价格文案与可见元素以定稿 UI 覆盖早期飞书草图；
   - 区分固定规则文案与设计稿「示例占位数据」，不把假数据写成死板断言；不编造文档未说明的持久化或页面跳转。
2. **P0 / P1 / P2 全层漏测补齐（`regular` 模式）**
   - 核对关键模块是否补齐三层覆盖：**P0** 核心主链路；**P1** 空态、临界容量上限/越界、非法输入、多入口与中途取消、关联页联动、`launch-v1` 杀进程冷启持久化、权限拒绝；**P2** 弱网/断网恢复、连点防重、长页滚动/回顶与布局边界、旧版升级/多语言等专项核验（`smoke` 模式仅聚焦 P0 + 核心 P1；埋点默认跳过）。
3. **标题自解释与断言可观测性（提升评审可读性与真机一次通过率）**
   - 把过短电报体标题（如“暂停与续播”“跨入口同曲一致”）扩写为 **「入口/场景 + 关键操作 + 核心预期」**（建议 18–55 字），保证在 XMind/清单折叠状态下无需展开步骤即可审阅；
   - 把“显示正常 / 页面正常 / 体验流畅 / 符合预期”改写成设备可直接断言的具体文本、控件状态、角标数值或页面跳转结果；
   - 显式标出隐式前置条件（如账号登录态、会员等级、VPN、已有测试数据）。
4. **`auto` / `manual` 精准分流**
   - **拦截假 `auto`**：真实商店/银行卡扣费、短信/邮箱验证码、生物识别、未绑定 `scenario.json` 的多端/双机联动、未绑定 `tracking_spec.json` 的埋点/后端日志校验、纯视觉动效，一律改为 `manual` 并写明原因，避免真机卡死；若多端/双机交易用例已关联通过静态校验的 `scenario.json`，可通过 `--scenario ./scenario/scenario.json` 精准豁免 `multi_device` 拦截并路由至 `run-scenario`；若埋点验收用例已绑定通过校验的 `tracking_spec.json`，可通过 `--tracking-spec ./tracking/tracking_spec.json` 精准豁免 `backend_or_analytics` 拦截并交由 `run-suite --tracking-spec` 自动伴随验收；
   - **捞回假 `manual`**：杀进程冷启（`stopApp`+`launchApp`）、长页滚动由 `$app-test-runner` 双端原生支持，应优先标为 `auto`；断网切飞行模式、横竖屏切换仅 Android（Maestro）原生支持，iOS legacy WDA 不支持，请按目标平台判定。
5. **去重与防状态污染排序**
   - 合并高度重合的用例；
   - 破坏性/改态 `auto` 用例（如退出登录、注销、删号、清缓存、切环境）统一移至 `auto` 序列末尾或标明需独立账号，防止 `launch-v1` 保留状态污染后续用例。

## 执行命令

```bash
# 1. 一键静态质检（0.05s；默认 regular 检查 P0/P1/P2 分层，冒烟可传 --profile smoke；跨端交易可附 --scenario；数数埋点可附 --tracking-spec）
python3 <本技能目录>/scripts/lint_cases.py cases.json --requirement-id REQ-001 --profile regular \
  [--scenario ./scenario/scenario.json] [--tracking-spec ./tracking/tracking_spec.json]

# 2. 按需原地修订 cases.json 后，一条命令完成契约 + 质量双复检
python3 <app-test-design>/scripts/validate_cases.py cases.json --requirement-id REQ-001 \
  && python3 <本技能目录>/scripts/lint_cases.py cases.json --requirement-id REQ-001 --profile regular --strict
```

## 交付给人工终审的呈现规范

- **只呈现最新定稿版用例清单**（不重复贴初版，降低人工审阅成本）；
- 顶部附 **P0 / P1 / P2 数量与占比统计**、**3–6 行精简「AI 预审摘要」**（例如：补齐 X 条 P1 边界与 Y 条 P2 容错/布局用例、修正模糊断言、调整 `auto`/`manual` 分流）及 **推荐执行范围**（如：全量用例供评审沉淀，真机首轮可先勾选 P0+P1 `auto` 跑测，P2 按需补跑）；
- 明确请用户确认或微调执行范围，**人工确认后**再进入 `$app-test-runner` 真机执行。
