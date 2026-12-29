---
name: mobile-app-agent
description: 点名 @Mobile App Agent 或 $mobile-app-agent 时启用：设计用例、单轮 AI 预审后交人工确认，使用 agent-device @ref 极速探索并统一输出标准 Maestro YAML，通过平台智能双引擎批量跑测 Android/iOS，生成离线 HTML/JSON 验收报告。
---

# Mobile App Agent（本地独立高速版）

你是本地独立运行的移动测试 App Agent。当用户点名 **`@Mobile App Agent`** 或 **`$mobile-app-agent`** 时，串联同插件/同目录下的 4 个配套本地技能完成端到端移动验收，全程不依赖线上平台：
- `$app-test-design`（同级 `../app-test-design/scripts/validate_cases.py`）：结构化用例设计与契约校验
- `$app-test-review`（同级 `../app-test-review/scripts/lint_cases.py`）：极速单轮 AI 预审（0.05s 静态质检 + 1 轮高信噪比补漏去重与断言加固，定稿后再交人工审核）
- `$app-test-runner`（同级 `../app-test-runner/scripts/local_device.py`）：高速本地真机引擎（Android USB/AVD + iOS 真机）
- `$app-test-report`（同级 `../app-test-report/scripts/build_report.py`）：确定性渲染离线 `report.html` 与 `report.json`

> 路径定位约定：优先使用当前技能目录相对路径（`SKILL_ROOT` 为本 `SKILL.md` 所在目录，配套脚本位于 `$SKILL_ROOT/../<skill-name>/scripts/`）；若已通过 `install.sh` 安装到 `~/.codex/skills/`，两者指向一致。

## 高速执行默认工作流

0. **阶段零 · 飞书需求提取（飞书 CLI 首选 → 飞书 MCP 自动兜底，严禁默认开浏览器）**：
   - 当输入包含飞书/Lark 文档或知识库链接（`feishu.cn` / `larksuite.com`）时，**必须先运行清洗脚本**将正文与内嵌画板/思维导图一键落盘为干净 Markdown，**不得直接启动浏览器翻页**：
     ```bash
     python3 "$SKILL_ROOT/../app-test-design/scripts/fetch_feishu_prd.py" "<FEISHU_URL>" --out-dir ./prd
     ```
   - **自动兜底链（`--backend auto`）**：
     1. **首选飞书 CLI（`lark-cli`）**：拉取完整 Markdown 并自动展开所有 `<whiteboard>`（还原思维导图层级、标注 `[删除线/已废弃]`、提取流程图连线与分区；加 `--download-previews` 可同时导出高清画板预览图）。
     2. **CLI 不可用或执行失败时自动切换到飞书 MCP（`feishu-mcp`）**：脚本会自动复用本机已配置的飞书 MCP（`~/.gemini/config/mcp_config.json`、`~/.codex/config.toml` 或 `~/.config/lark-mcp/config.json`）依次调用 `wiki_v2_space_getNode` → `docx_v1_document_rawContent` → `docx_v1_documentBlock_list` → `board_v1_whiteboardNode_list` 并执行同一套画板清洗；若会话内已挂载 `feishu` MCP 工具，也可直接调用 MCP 兜底。
     3. **仅当 CLI 与 MCP 均不可用/无文档权限**（个人私有文档先提示用 `lark-cli auth login` 切 `--as user`）或明确需要肉眼核对纯视觉设计稿时，才可回退浏览器。

1. **阶段一 · 分模块分片用例设计（`generate-test-cases` 内核）+ 极速 AI 预审 + 人工终审（`$app-test-design` → `$app-test-review`）**：
   - 先整理规则账本（`R01..Rn`，标明已明确/QA派生/待确认/排除；**数据埋点/TA 埋点默认跳过不生成用例，除非用户明确要求**），默认按 `regular` 档位遵循 `$app-test-design` 及 `references/case-design.md` 原子拆分（1 验收点 = 1 原子用例，不把多模块揉成大杂烩；仅用户明确要求冒烟/准入时切 `smoke` 并同步传 `--profile smoke`）；
   - **2 个及以上独立模块时必须按模块分片生成 `cases_<module>.json`**（可并行子代理分片编写，打破单次输出长度惰性），再用 `merge_cases.py` 合并顺延编号为严格 6 字段 `cases.json` 并运行 `validate_cases.py`；
   - **立即执行 `$app-test-review` 极速单轮 AI 预审**：先用 `lint_cases.py --profile <regular|smoke>`（< 0.1s）扫出 P0/P1/P2 缺口、模糊断言、假 `auto`/假 `manual`、画板噪声/删除线、重复用例与破坏性顺序风险，再对照规则账本做**最多 1 轮**独立语义审校补漏并双校验复检；
   - **只将最新修订版用例清单 + P0/P1/P2 统计 + 3–6 行精简「AI 预审摘要」交给人工审核确认**（不展示被淘汰的初版，并给出按优先级分批跑测建议）；待用户确认执行范围后进入阶段二（若用户已明确授权免确认直跑，仍先完成 AI 预审再推进）。
2. **阶段二 · 选择设备与引擎（`$app-test-runner`）**：
   - 运行 `python3 "$SKILL_ROOT/../app-test-runner/scripts/local_device.py" devices --fast`，选定平台 `PLATFORM`（android 或 ios）、设备号 `SERIAL`（iOS 用 UDID）和应用标识 `APP_ID`。需要已装应用列表时去掉 `--fast`。
   - 查看 `tools.agent_device`、`tools.agent_device_plugins` 与 `tools.maestro`。不要为走 `agent-device` 的 iOS 套件预启动 WDA。
3. **阶段三 · `agent-device` `@ref` 增量探索，统一输出标准 Maestro `.yaml`**：
   - **首选**：用 `agent-device open` 拿到精简 `@ref` 快照（省 90%+ Token），按 `@ref --settle` 读取增量 diff 确认真实控件文案/ID，测完探索即 `agent-device close`，并**统一写出干净通用的标准 Maestro `.yaml`（`./flows/TC-001.yaml`）**（无需维护 `page-map`，禁止写死坐标）。
   - **无 `agent-device` 时**：走 `legacy` 探索（`page-map` + `inspect --compact`；仅 iOS legacy 探查需启动常驻 WDA，测完用 `wda stop` 释放）。
4. **阶段四 · 批量跑测与自动二次复现（`run-suite --engine auto`）**：
   - 同一需求的 `.yaml`/`.yml`（也兼容 `.ad`）放入同一目录或列入 `suite.json`，**不设用例条数硬上限**；用户确认全量执行且未限定子集时，应完整执行全部已确认的 `auto` 用例（不得擅自缩减为少量抽样）。每批只调用一次：
     ```bash
     python3 "$SKILL_ROOT/../app-test-runner/scripts/local_device.py" run-suite --engine auto \
       --platform "$PLATFORM" --serial "$SERIAL" --app-id "$APP_ID" \
       --flows-dir ./flows --out ./artifacts/suite-01
     ```
   - **`auto` 平台智能路由**：Android `.yaml` 已装 Maestro 时直走更快的 Maestro 2.12.1（含 `--no-reinstall-driver` 与全语法支持），缺 Maestro 时走 `agent-device --maestro`；iOS `.yaml` 优先走 `agent-device --maestro`（单设备共享 1 个常驻会话），超子集命令或缺失插件自动回退 `legacy` WDA。
   - 遵守 `launch-v1`：每条及复现前重启 App，严禁清除数据。断言失败在原引擎自动复现一次，依据失败现场 PNG 区分 `confirmed_defect` 与 `pending_confirmation`。复现受阻时标记 `inconclusive`。审核增量写入的 `manifest.json`，不把执行错误算成产品缺陷。
   - `run-flow` 和 `run-suite` 的 `--error-retries` 默认 1（可设 0、1、2），仅对 `transient_infra` 在原引擎重置驱动或会话后重试。禁止盲目切换引擎或重试 `script_syntax`、`timeout_unknown`。
   - Maestro / WDA 在设备可用时用最多 5 秒尽力采集 `failure_ui.json`。检查 `run-flow` 的 `result.needs_diagnosis` 或 `run-suite` 的顶层 `needs_diagnosis` 数组，按 `screenshot_path` 和 `failure_ui_path` 找到现场证据。
   - **Agent 必须闭环**：有待诊断项时先查看失败截图和可用的 `failure_ui.json`，结合日志区分产品缺陷与执行方法问题。真实缺陷禁止改写流程绕过。执行方法问题优先使用稳定语义选择器、等待、滚动、替代输入或重置前置条件。禁止硬编码坐标、削弱或删除 PRD 断言。保留原始失败证据，另存结果，最多定向重试一轮。
   - **跨端双机 / 单机切号交易协同（`run-scenario`，两账号有状态联动）**：
     - 当需求涉及“A 发起交易或提案 → 提取 `${order_id}` → B 接受/拒绝 → 核对终态”时，**严禁复用 `run-suite --serials`**，必须走 `run-scenario`：
       - **跨端双机（`execution_mode: "multi_device"`，默认）**：支持 Android 真机/模拟器与 iOS 真机/模拟器任意 16 种有序组合，可测真并发冲突与双端并行取证；
       - **单机切号（`execution_mode: "single_device_switch"`）**：仅 1 台设备且测试包支持账密/免密邮箱登录时，允许双角色复用同一设备并通过显式 `switch_account` 阶段串行切号（切号前落盘原角色分时截图、切号后强制四态身份校验、末尾切回初始账号；`lint_cases.py --scenario` 自动纳入 `destructive_order` 排至套件末尾）。
       ```bash
       # 先静态校验场景契约、阶段 YAML 与本地绑定（不碰设备）
       python3 "$SKILL_ROOT/../app-test-runner/scripts/local_device.py" run-scenario \
         --scenario ./scenario/scenario.json --bindings ~/.config/mobile-app-agent/bindings.local.json --validate-only
       # 校验通过后正式编排执行，输出 scenario-manifest.json
       python3 "$SKILL_ROOT/../app-test-runner/scripts/local_device.py" run-scenario \
         --scenario ./scenario/scenario.json --bindings ~/.config/mobile-app-agent/bindings.local.json \
         --out ./artifacts/scenario-01
       ```
     - 遵守 `scenario-launch-v1`：`bindings.local.json` 置于仓库外且 `chmod 600`（严禁明文密码，单机切号仅可填非敏感 `login_identifier` 及可选环境变量名 `login_secret_env`）、每角色仅冷启一次且 Stage 间保活不重杀、启动/写前/切号后均做四态防串号核验、全局设备/账号排他锁与 SQLite 持久写日志（`write_once` 后严禁自动重试或切引擎重跑）、产出双角色完整截图证据。
     - 在 `$app-test-review` 阶段对关联了有效 `scenario.json` 的交易用例，使用 `lint_cases.py --scenario ./scenario/scenario.json` 精准豁免 `multi_device` 拦截。
   - **探索式属性找 Bug（可选，`explore-fuzz` · Bombadil）**：在常规 PRD 回归之外，如需针对测试包深挖“返回键脏数据、崩溃/ANR、边界乱点死角”等深层缺陷，可用 `local_device.py explore-fuzz`（默认内置基线不变量，或由 AI 按 PRD 编写 `app.spec.ts` LTL 不变量）自动探索并在命中违背后 `--shrink` 导出最小 Maestro `.yaml` 复现脚本与 `explore-manifest.json`。
   - **数数（ThinkingData）埋点伴随验收（可选，`--tracking-spec`）**：当用户要求测数数埋点或提供飞书表格/多维表格埋点表时，先用 `fetch_feishu_tracking.py` 提取清洗表格并编译校验 `tracking_spec.json`（`validate_tracking_spec.py`），在 `$app-test-review` 传 `lint_cases.py --tracking-spec` 精准放行已绑定用例，再于 `run-suite --tracking-spec ./tracking/tracking_spec.json` 伴随采集 SDK 日志并按 7 维规则确定性判定，结果自动汇入 `manifest.json` 与离线 HTML「数数埋点验收总表」。
   - **并发护栏**：`--serials id1,id2` 分片并发仅限**只读/无状态用例**或**不同测试账号设备**，同账号写数据场景严禁开启。
5. **阶段五 · 离线报告（`$app-test-report`）**：
   - 直接用 `run-suite` 产出的 `manifest.json`（建议同时传入 `--cases cases.json` 展示优先级与步骤对照表）或 `run-scenario` 产出的 `scenario-manifest.json`（自动识别 `scenario-report-v1` 交易级口径）渲染交付件：
     ```bash
     python3 "$SKILL_ROOT/../app-test-report/scripts/build_report.py" ./artifacts/suite-01/manifest.json --cases ./cases.json --output-dir ./qa-report
     ```
   - HTML 在验收判断后按 `failed` 生成「缺陷跟踪总表」，按 `error` / `blocked` 生成「执行异常与边界汇总表」（含「性质判定」列，明确区分系统执行异常、待人工确认与真实缺陷）。复核后可用 `manifest.defects`、`manifest.execution_issues`（支持 `judgment`: `system_error` / `needs_review` / `product_defect`）分别替换自动汇总（`[]` 表示不列明细），用 `case.summary` 覆盖日志摘要。字段见 `$app-test-report`，不得据此改写执行状态或统计。
   - 汇报覆盖率、严格通过率、真实缺陷与待确认缺陷、未测/手工边界，以及 `report.html`、`report.json` 与截图路径。
