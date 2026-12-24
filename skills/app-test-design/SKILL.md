---
name: app-test-design
description: Local mobile test case design and contract validation for Codex. Use when turning a PRD or feature requirement into structured, observable mobile test cases (cases.json) with auto/manual classification and verifying schema compliance before running device tests.
---

# 移动测试用例设计（Codex 本地版）

将输入需求（PRD、文档或明确变更点）拆分为可执行、可在设备上直接观察预期的结构化测试用例。至少为每个输入需求 ID 提供一条用例；用户指定选跑范围时保留全量用例并标出执行子集。

## `cases.json` 数据契约

`cases.json` 为 JSON 数组（1–100 条），每条包含以下严格字段（不允许额外字段）：

| 字段 | 约束 |
| --- | --- |
| `id` | 唯一稳定标识（字母/数字/`_`/`-`，1–64 字符，如 `TC-001`） |
| `title` | 一句话测试目的（≤ 120 字符） |
| `priority` | `P0`、`P1`、`P2` 或 `P3` |
| `mode` | `auto` 或 `manual` |
| `requirement_ids` | 覆盖的输入需求 ID 非空数组（如 `["REQ-001"]`） |
| `steps` | 按执行顺序排列的对象数组（1–30 步），每步含 `action` 和 `expected`（各 ≤ 500 字符） |

### `auto` 与 `manual` 划分口径
- **`auto`**：在当前设备与被测 App 内可观察、可断言的场景（包含常规交互、慢网等待 `extendedWaitUntil`、长页滚动 `scrollUntilVisible`、保留数据冷重启 `stopApp`+`launchApp`、断网切换 `setAirplaneMode`、横竖屏 `setOrientation`）。
- **`manual`**：主观视觉体验、真实商店扣费/多端切号/第三方回调等本机单设备环境不支持的验证项，需在说明中注明原因。
- 需求存在影响可观察结果的歧义时，先向用户澄清再定稿。

## 契约校验

写出 `cases.json` 后，运行本技能目录下的 `scripts/validate_cases.py` 确认无格式、重复 ID 或遗漏需求问题：

```bash
python3 <本技能目录>/scripts/validate_cases.py cases.json --requirement-id REQ-001
```

多需求时可重复传入 `--requirement-id REQ-001 --requirement-id REQ-002`。校验通过后，先交由 `$app-test-review` 执行极速单轮 AI 预审并产出最新定稿，再将最新版用例清单与精简预审摘要交给用户做人工确认，确认后交由 `$app-test-runner` 执行。
