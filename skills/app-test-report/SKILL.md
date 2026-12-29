---
name: app-test-report
description: Local deterministic mobile QA report generator for Codex. Use when a mobile test run has finished and needs a downloadable offline report.html and report.json bound to the frozen requirement, execution logs, base64 PNG evidence, and confirmed/pending defect classifications.
---

# 移动测试报告生成（Codex 本地版）

将本机执行的测试结果整理为冻结清单 `manifest.json`，使用本技能目录下的 `scripts/build_report.py` 生成离线可打开的 `report.html` 与结构化 `report.json`。

## 报告口径与防造假护栏

1. 每条用例须包含：`id`、`title`、`mode`（`auto`/`manual`）、`requirement_ids`、`status`（`passed`/`failed`/`flaky`/`error`/`blocked`/`unknown`/`skipped`/`not_run`/`canceled`/`interrupted`）。
2. 已完成的 `auto` 用例须附真实执行日志 `log`（自动脱敏 Bearer/Token/Secret）；`passed` / `failed` 必须附有效 Base64 PNG `screenshot`，缺失证据会被明确标为「证据不完整」，严禁补造截图或日志。
3. 保留二次复现字段：`defect_label`（`confirmed_defect` / `pending_confirmation`）、`reproduction_status`（`reproduced` / `not_reproduced`）、`reproduction_attempts`（`2`），不从日志倒推篡改。
4. 通过率指标：
   - **严格通过率**：证据齐全的 `passed` 数 / 有终态的 `auto` 用例数；
   - **执行覆盖率**：有终态的 `auto` 用例数 / 全部 `auto` 用例数；
   - `confirmed_defects` 统计自动归类为真实缺陷或人工确认的缺陷数，`pending_defects` 统计待确认缺陷数。

## 验收判断后的两张汇总表

- **缺陷跟踪总表**始终显示。可选 `manifest.defects` 每条须有 `id`、`severity`（P0–P3）、`category`、`description`，可加 `case_scope`、`status`（`confirmed` / `pending`）或 `confirmed`（布尔值，默认 true）。省略时按 `failed` 用例生成，未确认的标为待确认；空表显示零缺陷提示。
- **执行异常与边界汇总表**在有异常明细或 `error` / `blocked` 用例时显示。可选 `manifest.execution_issues` 每条须有 `id`、`category`、`description`，可加 `judgment`（`system_error` 系统执行异常非产品缺陷 / `needs_review` 执行异常待人工确认 / `product_defect` 判定为真实缺陷）与 `suggestion`。省略 `judgment` 时按工具日志与上下文自动推断，并在表格上方汇总三类计数、同时在对应异常用例卡片打标；若判定为 `product_defect`，应同步在 `manifest.defects` 中登记跟踪。
- 两表各最多 100 条，每条可附 `case_ids`（最多 50 个）和 `evidence`（最多 20 个文件名或 `{"label":"现场.png","case_id":"TC-001"}`）。点击用例编号展开详情，点击关联证据放大截图；无截图时跳至用例。描述支持反引号标记行内代码。
- 显式列表（含 `[]`）优先，脱敏后写入 `report.json`；自动汇总仅用于 HTML，不改变统计。可选 `case.summary`（最多 600 字）优先于日志中的 QA 复核及自动提炼的中文摘要。原始日志保留在折叠详情中并脱敏。
- **数数埋点验收总表（可选 `manifest.tracking_summary`）**：当 `run-suite --tracking-spec` 生成 `tracking_summary`（`schema: tracking-report-v1`）时，`build_report.py` 自动脱敏并保留在 `report.json`，在 HTML 报告「执行异常与边界汇总表」后渲染「数数埋点验收总表」（Layer 2 SDK 上报回执状态条、可选 Layer 3 平台入库对账状态条、4 格 KPI、逐点位 7 维异常明细、关联用例锚点跳转、折叠脱敏原始事件 JSON）；若有任一点位、Layer 2 上报回执或 Layer 3 平台对账失败/采集不可用，顶栏结论与验收判断会自动降级告警，绝不误判为「验收通过」。

## 生成命令

```bash
# 单机套件报告（manifest.json）
python3 <本技能目录>/scripts/build_report.py manifest.json --cases cases.json --output-dir ./qa-report

# 跨端双机交易报告（run-scenario 产出的 scenario-manifest.json，自动识别 scenario-report-v1）
python3 <本技能目录>/scripts/build_report.py ./artifacts/scenario-01/scenario-manifest.json --output-dir ./qa-report

# 属性探索测试报告（explore-fuzz 产出的 explore-manifest.json，自动识别 explore-report-v1）
python3 <本技能目录>/scripts/build_report.py ./artifacts/explore-01/explore-manifest.json --output-dir ./qa-report
```

- `--cases cases.json`（可选，推荐）：自动为 HTML 报告补齐每条用例的 `P0–P3` 优先级标签、P0 筛选按钮与「确认版步骤与预期」双列对照表。
- 若省略 `--output-dir`，默认写入 `manifest.json` 同级目录（或 `$WEKNORA_SKILL_OUTPUT_DIR`）。产物为：
  - `report.html`：单文件离线精装 HTML 报告（深蓝结论顶栏、4 宫格 KPI、红/橙/绿验收判断卡片、状态/模式/P0 筛选与关键词搜索、紧凑用例卡、步骤对照表、306px 横向截图画廊 + 点击灯箱放大、自动缩图控体积与打印样式）
  - `report.json`：不含大体积 Base64 图片的结构化指标与逐例摘要 JSON（仍绑定原始 PNG 的 `screenshot_sha256`）
