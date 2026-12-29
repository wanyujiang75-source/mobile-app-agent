---
name: app-test-design
description: Local mobile test case design (powered by generate-test-cases workflow) with 6-field cases.json contract validation, Feishu CLI/MCP PRD extraction, and multi-module sharded merging. Use when turning a PRD or feature requirement into thorough, traceable P0/P1/P2 mobile test cases (cases.json) with auto/manual classification before running device tests.
---

# 需求 → 移动可执行测试用例（`generate-test-cases` 内核 + 6 字段 `cases.json` 契约）

把已读需求（飞书 PRD / 画板 / 表格 / 明确变更点）转化为**规则可追溯、按模块分片充分展开、P0/P1/P2 分层立体**的结构化测试用例，严格输出当前统一的 **6 字段 `cases.json`** 契约，无缝衔接 `$app-test-review`、`$app-test-runner` 与 `$app-test-report`。

## 一、先确定用例类型（设计与执行解耦）

| 意图 / 档位 | 本轮范围 |
| --- | --- |
| 测试人员、常规、完整测试用例；无进一步限定的“生成用例” | **`regular`（默认）**：覆盖完整 **P0 / P1 / P2**（主流程、明确边界、重要异常恢复、关键状态组合、冷启持久化、相关兼容），按风险自然展开，不机械穷举，也**不为了省真机时间而阉割 P1/P2**（执行时再按优先级勾选分批跑测）；**数据埋点/统计上报（TA/GA/Firebase 等事件与用户属性埋点）默认跳过不生成用例**（仅在规则摘要说明已跳过，用户明确要求测埋点时再纳入） |
| 准入、提测前、开发自测、冒烟、showcase | **`smoke` / `admission`**：正向主流程和主要功能路径，通常约 15–25 条作起点，小需求更少、大需求按模块适量扩展；不默认塞入弱网、崩溃恢复、复杂兼容或埋点核验（需求本身要求时例外） |
| 只调整已有用例或用户指定数量/格式 | 保持现有范围，只做请求的修订；不擅自切换成完整回归 |

## 二、飞书 PRD 提取（飞书 CLI 首选，不可用自动切换飞书 MCP）

遇到飞书/Lark 文档或知识库链接时，**必须先运行自带脚本提取并清洗正文与内嵌画板**（默认 `--backend auto`：官方 `lark-cli` 首选，CLI 不可用或失败时自动兜底切换本机飞书 MCP），不要直接开浏览器翻页：

```bash
python3 <本技能目录>/scripts/fetch_feishu_prd.py "<FEISHU_URL>" --out-dir ./prd
```

- 自动输出 `./prd/prd.md`（正文 Markdown + 内嵌画板思维导图层级树、`[删除线/已废弃]` 标记与流程图连线）、`./prd/prd-meta.json` 和 `./prd/whiteboards/*.md`。
- 如需画板预览图，加 `--download-previews`；如需单张文档配图，用 `lark-cli docs +media-download --token <FILE_TOKEN> --type media --output ./prd/assets/`；私有文档无权限时先 `lark-cli auth login` 再传 `--as user`。
- 需求读取与取证细则见 [references/source-reading.md](references/source-reading.md)。

### 数数（ThinkingData）埋点表提取与规格校验（用户要求测埋点时启用）

当用户明确要求验证数数埋点，或提供了飞书电子表格（`/sheets/`）、飞书多维表格（`/base/`）、飞书知识库埋点表或本地 CSV/JSON 时，使用自带脚本自动提取清洗并编译校验 `tracking_spec.json`（`schema: tracking-spec-v1`）：

```bash
# 1. 拉取并清洗飞书表格 / 多维表格 / 本地 CSV（自动合并单元格下填、过滤废弃/删除线行、支持 --sheet 与 --version）
python3 <本技能目录>/scripts/fetch_feishu_tracking.py "<FEISHU_SHEET_OR_BITABLE_URL>" --out-dir ./tracking [--version "1.8.0"]

# 2. 基于 ./tracking/tracking_table.md 编写 ./tracking/tracking_spec.json 并严格静态校验
python3 <本技能目录>/scripts/validate_tracking_spec.py ./tracking/tracking_spec.json --cases ./cases.json
```

## 三、核心工作流程（规则账本 → 分模块分片编写 → 合并去重）

1. **记录来源与范围**：明确本轮来源、版本、模式（`regular` / `smoke`）、输出位置与排除项。
2. **读全正文、表格与画板**：通读 `./prd/prd.md` 与所有 `whiteboards/*.md`（含表格、功能图、删除线、版本备注）；仅明确要求结合代码时只读指定仓库并记录路径/行号，不把当前实现误当最终需求。
3. **整理规则账本（`R01..Rn`）**：将范围内已读规则整理为稳定 ID（`R01`, `R02`, ...）并记录来源位置（章节/画板分支/表格行），分别标记「已明确 / QA 派生 / 待确认 / 排除 / 未读」；**竞品截图、删除线取消项、未来版本严禁并入确定需求；数据埋点/事件上报/用户属性埋点（TA/GA 等）默认归入「排除（按默认口径跳过）」，除非用户明确要求测埋点**。
4. **按 [references/case-design.md](references/case-design.md) 编写用例（核心提量与原子拆分）**：
   - **1 个独立验收点 = 1 条原子用例**：禁止把多页面、多规则或“进入 + 切换 + 置顶 + 播放 + 返回”揉进一条大杂烩用例；
   - **每个模块三层展开**（`regular` 档）：逐模块覆盖 **P0 核心主链路**、**P1 主要功能与边界/异常/冷启持久化/多入口**、**P2 交互容错/弱网断网/连点防重/长页布局/多语言/小组件**（不设 P3；埋点默认跳过）。
5. **两个及以上独立模块必须按模块分片生成（打破单次输出惰性）**：
   - 主代理先完成来源阅读与规则账本，再按功能模块切分有界规则，**按模块分别编写（或并行子代理分别编写）独立的 `cases_<module>.json`**（每个分片严格遵守下方 6 字段契约，禁止跨模块省略或偷懒压缩）；
   - 单模块需求可直接编写 `cases.json`。不设用例总条数硬上限，按真实需求风险自然展开。
6. **合并、去重与语义审校**：
   - 用 `scripts/merge_cases.py` 确定性合并全部 `cases_*.json`、复用 `validate_cases.py` 严格校验 6 字段格式、合并完全结构重复项（自动保留最高优先级并合并 `requirement_ids`）并统一顺延编号为 `TC-001..TC-N`（不设条数上限）：
     ```bash
     python3 <本技能目录>/scripts/merge_cases.py ./shards/cases_*.json -o cases.json
     ```
   - **语义审校与去重**：完全相同的前置/步骤/预期冲突必须合并；**相同动作但不同前置、状态或预期不自动删除**。重点核查：新增/编辑/取消/确认不同入口、保存/冷启重入、临界容量（少于/等于/多于剩余）、Undo/Redo 基线、事件点击/成功/曝光时机。
7. **契约校验 + 交由 `$app-test-review` 预审定稿**：
   ```bash
   python3 <本技能目录>/scripts/validate_cases.py cases.json --requirement-id REQ-001
   ```
   多需求可重复传入 `--requirement-id`。校验通过后交由 `$app-test-review` 完成静态质检与单轮语义预审，最终只将**最新定稿版用例清单 + P0/P1/P2 分布统计 + 精简预审摘要**交给人工确认，确认后交 `$app-test-runner` 执行。

## 四、`cases.json` 严格 6 字段数据契约（与执行器/报告器完全兼容）

`cases.json` 为非空 JSON 数组（不限条数），每条**严格只允许以下 6 个字段**（不允许额外字段）：

| 字段 | 约束 |
| --- | --- |
| `id` | 唯一稳定标识（字母/数字/`_`/`-`，1–64 字符，如 `TC-001`） |
| `title` | 清晰完整的测试目的（**推荐 18–55 字**，上限 120 字符；格式建议 `【模块 Rxx】入口/场景 + 关键操作 + 核心预期`，确保在 XMind/列表折叠状态下不展开步骤也能一眼看懂测什么；禁止仅写“暂停与续播”“断网失败与恢复”等过短词组） |
| `priority` | `P0`、`P1` 或 `P2`（契约兼容 `P3`，常规设计只用 `P0`/`P1`/`P2`） |
| `mode` | `auto` 或 `manual` |
| `requirement_ids` | 覆盖的输入需求 ID 非空数组（如 `["REQ-001"]`） |
| `steps` | 按执行顺序排列的对象数组（1–30 步，单条推荐 2–6 步保持原子性），每步含 `action` 和 `expected`（各 ≤ 500 字符）；**前置条件与测试数据写在第一步 `action` 开头** |

### `auto` 与 `manual` 划分口径
- **`auto`**：在当前设备与被测 App 内可直接操作并可观测断言的场景（常规交互、点击播放/暂停、慢网等待 `extendedWaitUntil`、长页滚动 `scrollUntilVisible`、保留数据冷重启 `stopApp`+`launchApp`；**断网切换 `setAirplaneMode` 与横竖屏 `setOrientation` 在 Android Maestro 下原生支持，在 iOS legacy WDA 路径不支持，涉及 iOS 请按目标引擎能力归为 `manual` 或标注仅 Android 自动**）。改态用例末尾附恢复原状态步骤。
- **`manual`**：真实商店扣费、短信/生物识别、多端切号/双机联动、系统桌面/锁屏小组件、旧版覆盖安装、埋点/服务端日志与数据库校验、纯主观音画视觉评估等单机 UI 无法闭环的验证项，并在标题或步骤中注明依赖条件。
- 需求存在影响可观察结果的歧义时，先记录待确认项或向用户澄清，严禁编造 PRD 未定义的文案、阈值或跳转。
