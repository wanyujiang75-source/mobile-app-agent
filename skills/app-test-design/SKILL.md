---
name: app-test-design
description: Local mobile test case design and contract validation for Codex. Use when turning a PRD or feature requirement into structured, observable mobile test cases (cases.json) with auto/manual classification and verifying schema compliance before running device tests.
---

# 移动测试用例设计（Codex 本地版）

将输入需求（PRD、文档或明确变更点）拆分为可执行、可在设备上直接观察预期的结构化测试用例。至少为每个输入需求 ID 提供一条用例；用户指定选跑范围时保留全量用例并标出执行子集。

## 飞书 PRD 提取（飞书 CLI 首选，不可用自动切换飞书 MCP）

遇到飞书/Lark 文档或知识库链接时，**优先使用本技能自带的 `scripts/fetch_feishu_prd.py` 提取并清洗需求文档**（默认 `--backend auto`：先走官方 `lark-cli`，CLI 缺失或报错时自动兜底切换到本机飞书 MCP，同样清洗画板大 JSON 后落盘），不要直接开浏览器翻页：

```bash
python3 <本技能目录>/scripts/fetch_feishu_prd.py "<FEISHU_URL>" --out-dir ./prd
```

- 自动输出 `./prd/prd.md`（正文 Markdown + 内嵌画板/思维导图层级树与 `[删除线/已废弃]` 标记 + 流程图连线）、`./prd/prd-meta.json`（含 `backend` 与 `fallback_reason`）和 `./prd/whiteboards/*.md`。
- 如需画板预览图，追加 `--download-previews`；如需强制验证或指定通道，可传 `--backend cli` 或 `--backend mcp`。
- 若脚本内 CLI 与 MCP 均失败但当前会话已挂载 `feishu` MCP 工具，优先用会话内 `feishu` MCP 兜底；个人私有文档无权限时先提示 `lark-cli auth login` 再传 `--as user`。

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
