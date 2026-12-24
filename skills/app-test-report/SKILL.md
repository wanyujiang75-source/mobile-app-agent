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

## 生成命令

```bash
python3 <本技能目录>/scripts/build_report.py manifest.json --cases cases.json --output-dir ./qa-report
```

- `--cases cases.json`（可选，推荐）：自动为 HTML 报告补齐每条用例的 `P0–P3` 优先级标签、P0 筛选按钮与「确认版步骤与预期」双列对照表。
- 若省略 `--output-dir`，默认写入 `manifest.json` 同级目录（或 `$WEKNORA_SKILL_OUTPUT_DIR`）。产物为：
  - `report.html`：单文件离线精装 HTML 报告（深蓝结论顶栏、4 宫格 KPI、红/橙/绿验收判断卡片、状态/模式/P0 筛选与关键词搜索、紧凑用例卡、步骤对照表、306px 横向截图画廊 + 点击灯箱放大、自动缩图控体积与打印样式）
  - `report.json`：不含大体积 Base64 图片的结构化指标与逐例摘要 JSON（仍绑定原始 PNG 的 `screenshot_sha256`）
