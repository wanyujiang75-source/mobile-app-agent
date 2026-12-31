# Mobile App Agent v1.2.2（Codex / Antigravity / Claude Code 三端通用本地版）

面向 **OpenAI Codex**、**Antigravity** 与 **Claude Code** 的本地移动端测试插件与技能套件，**无需部署线上平台**即可在本地完成：
1. **飞书需求清洗 + 埋点提取 + 分模块用例设计**（`app-test-design`，`generate-test-cases` 内核）：`fetch_feishu_prd.py` 优先走官方 `lark-cli`（不可用自动兜底飞书 MCP），按模块分片生成 P0/P1/P2 原子用例（常规功能回归默认跳过埋点），经 `merge_cases.py` 与 `validate_cases.py` 合并校验为严格 6 字段 `cases.json`；需要测数数埋点时，通过 `fetch_feishu_tracking.py` 提取飞书文档/表格/多维表格埋点规范，并经 `validate_tracking_spec.py` 生成标准 `tracking_spec.json`；
2. **极速 AI 预审 + 人工终审**（`app-test-review`）：先运行 `< 0.1s` 静态质检脚本 `lint_cases.py --profile regular`（检查 P0/P1/P2 分层均衡、模糊断言、假 `auto`/假 `manual`、画板噪声/删除线、重复用例、破坏性顺序；支持 `--tracking-spec` 与 `--scenario` 精准豁免已绑定埋点与场景用例），再做**最多 1 轮**独立语义审校，只将**最新修订版 + P0/P1/P2 统计 + 精简预审摘要**交给人工确认；
3. **Android / iOS 真机高速批量执行**（`app-test-runner`）：
   - **极速探索 + 统一 YAML**：探索阶段优先用 [callstack/agent-device](https://github.com/callstack/agent-device) 的 `@ref` 精简快照（省 90%+ Token），统一输出干净通用的标准 **Maestro `.yaml`**（同时向后兼容 `.ad`）；
   - **平台智能双引擎（`--engine auto`）**：Android `.yaml` 优先走更快的 Maestro 2.12.1（含 `--no-reinstall-driver` 避免反复重装驱动，缺 Maestro 时自动走 `agent-device`）；iOS `.yaml` 优先走 `agent-device --maestro` 共享单会话（无需预启动 WDA），遇超子集语法自动单条回退 WDA；
   - 两条路径均遵守 `launch-v1`，每次尝试前重启 App 且不清登录态。断言失败默认复现一次，根据失败现场 PNG 区分 `confirmed_defect` 与 `pending_confirmation`；
   - **数数（ThinkingData）三层埋点自动化验收（`run-suite --tracking-spec`）**：在 Android 跑测期间同步运行实时流式采集与对账：
     - **Layer 1（端侧 7 维核验）**：实时捕获 `ThinkingAnalytics.DataHandle` 事件 JSON，校验事件触发、次数、必传属性、类型、枚举、正则及异常重复；
     - **Layer 2（网络上报回执）**：监听 `ThinkingAnalytics.HttpService` `/sync` 回执与上报目标域名/AppID，套件结束自动切后台触发 Flush；
     - **Layer 3（数数平台数据库直查对账）**：读取本机私有配置 `~/.config/mobile-app-agent/thinkingdata.local.json`（权限 `0600`，严禁入库），通过数数 OpenAPI `/querySql` 按 `#uuid` 直查 `ta.v_event_<id>` 与 `ta.v_user_<id>`，核验真实入库并识别字段静默丢弃（客户端有值、平台为 `NULL` 或类型漂移）；iOS 无 syslog 时诚实标记 `unavailable` 绝不伪造通过；
   - **多账号有状态交易双模式编排（`run-scenario`）**：针对“用户 A 发起交易/提案 → 传递动态 `${order_id}` → 用户 B 接受/确认 → 验收终态”，同时支持：
     - **跨端双机模式（`multi_device`）**：支持 Android 真机/模拟器与 iOS 真机/模拟器任意 16 种有序双机组合，提供 `device_lease.py` 全局设备/账号排他锁、写前四态防串号核验、阶段保活（`scenario-launch-v1`）、SQLite 持久写日志（`write_once` 后严禁自动重试）与双端并行取证；
     - **单机切号模式（`single_device_switch`）**：仅有单台设备时，按 `switch_account` / `navigate` 与 `account_check.probe_flow` 自动完成“A 发起 → 切号 B 验收 → 末阶段自动切回 A 恢复环境”，同样受 `write_once` 防重发保护；
   - **Bombadil 属性探索测试（`explore-fuzz`）**：可选对目标 App 执行带状态机约束的随机交互与异常边界探索，发现未覆盖的崩溃与交互死锁；
4. **精装离线验收报告**（`app-test-report`）：从 `manifest.json`（可选附 `--cases cases.json`）或 `scenario-manifest.json`（`scenario-report-v1`）渲染单文件离线 `report.html` 与结构化 `report.json`；启用数数埋点验收时自动渲染 **`tracking-report-v1` 三层埋点验收总表**（含 Layer 1/2/3 状态条、逐点位异常明细与脱敏事件 JSON，任一层失败自动降级顶部结论）。

---

## 安装方式（任选其一）

### 方式一：一键脚本安装（推荐，同时安装 `@Mobile App Agent` 插件、自定义 Agent 与 5 个 Skills）

```bash
# 从 Git 仓库安装
git clone https://github.com/wanyujiang75-source/mobile-app-agent.git
cd mobile-app-agent
bash install.sh
```

若收到离线压缩包 `mobile-app-agent-v1.2.2.tar.gz`：

```bash
tar -xzf mobile-app-agent-v1.2.2.tar.gz
cd mobile-app-agent
bash install.sh
```

> `install.sh` 会自动备份原有的 `~/.codex/config.toml`（为 `config.toml.bak_mobile_app_agent`），写入 Codex Skills/Agent/插件缓存，并**自动检测同步 Antigravity（`~/.gemini/config/plugins/mobile-app-agent`）与 Claude Code（`~/.claude/skills/`）**，最后执行全套脚本自检。

### 方式二：通过插件市场直接安装

本仓库已内置三端清单：`.codex-plugin/plugin.json`、`.antigravity-plugin/plugin.json`、`.claude-plugin/plugin.json` 与 `.agents/plugins/marketplace.json`：
1. 在 Codex App 打开 **Plugins → Add Marketplace**（或 Claude Code / Antigravity 插件管理），填入仓库地址：
   `https://github.com/wanyujiang75-source/mobile-app-agent.git`
2. 安装并启用 **`Mobile App Agent`**。

---

## 使用方式

安装完成后**重启 Codex App（或新开一个 `codex` 会话）**，在输入框直接点名：
- **`@Mobile App Agent`**（输入框打 `@Mobile` 自动弹出）
- 或 **`$mobile-app-agent`**（也可单独调用 `$app-test-design` / `$app-test-review` / `$app-test-runner` / `$app-test-report`）

示例提示词：
> `@Mobile App Agent 按这份需求文档生成用例并先做极速 AI 预审，把最新一版给我确认，确认后在本地真机用 run-suite 批量跑测并输出离线 HTML 验收报告。`
> `@Mobile App Agent 提取这份飞书文档里的数数埋点规范并校验，在本地 Android 设备执行三层埋点验收（含数数库 /querySql 入库对账）并生成离线报告。`

---

## 本机环境依赖

| 能力 | 依赖工具 |
| --- | --- |
| 基础（用例校验 + 报告生成） | Python 3.11+（零第三方依赖） |
| 飞书 PRD / 埋点表拉取（推荐） | 官方飞书 CLI [`@larksuite/cli`](https://github.com/larksuite/cli)（首选）+ 飞书 MCP（`lark-mcp` 自动兜底），通过 `fetch_feishu_prd.py` / `fetch_feishu_tracking.py` 秒级提取 Wiki/Docx、多维表格与画板 |
| 数数（ThinkingData）Layer 3 查库（可选） | 本机私有配置 `~/.config/mobile-app-agent/thinkingdata.local.json`（`chmod 600`，含 OpenAPI 地址与 Root Key，仅在本地查库、严禁入库） |
| Android 真机 / 本地模拟器 | `adb`（Android Platform Tools）；legacy 还需 Maestro 2.12.1 + Java |
| iOS 真机（macOS） | Xcode（`xcrun devicectl` + `xcodebuild` + 登录有效 Apple ID）；legacy 还需 `appium-webdriveragent`（`WebDriverAgent.xcodeproj`），可选 `iproxy` |
| 可选高速引擎 | [Node.js 22.12+](https://github.com/callstack/agent-device#quick-start)、agent-device ≥ 0.22.8 及相应回放插件 |

### 启用高速引擎（可选）

```bash
npm install -g agent-device
agent-device plugins add @agent-device/replay @agent-device/maestro
```

不装 Node 或 agent-device 也能安装本插件。用 `devices --fast` 查看 `tools.agent_device` 和 `tools.agent_device_plugins`。为确保 YAML 可以自动回退，请保留对应平台的 legacy 依赖。

| `--engine` | `.yaml` / `.yml`（推荐统一格式） | `.ad`（向后兼容） |
| --- | --- | --- |
| `auto`（默认） | **Android**：已装 Maestro 时直走更快的 Maestro（全语法支持），否则走 `agent-device --maestro`；**iOS**：优先 `agent-device --maestro` 共享单会话，缺插件或遇设备状态命令自动回退 WDA | 必须有 `agent-device` + `@agent-device/replay` |
| `agent-device` | 强制走 `@agent-device/maestro`（不自动回退） | 原生回放 |
| `legacy` | 强制走 Android Maestro / iOS WDA | 不支持，请改用 YAML |

若 `auto` 回放 YAML 时发现不支持的命令、字段或缺失插件，该条用例自动改走 legacy，日志中记录 `[engine-fallback: agent-device -> legacy]`。真实断言失败不切换引擎。用 `run-flow` 的 `result.engine` 和 `run-suite` 的 `engines_used` 查看执行路径。

## 常用本地命令速查

示例使用脚本安装后的路径，请先设置实际 Android 设备号 `SERIAL` 和应用包名 `APP_ID`。用例经 AI 预审并由人工确认后再操作设备。

```bash
# 0a. 可选：一键提取并清洗飞书 Wiki/Docx 需求与内嵌画板（优先飞书 CLI，不可用自动兜底飞书 MCP）
python3 ~/.codex/skills/app-test-design/scripts/fetch_feishu_prd.py "<FEISHU_URL>" --out-dir ./prd

# 0b. 多模块分片合并 + 契约校验 + 质量静态预审（regular 检查 P0/P1/P2 分层）
python3 ~/.codex/skills/app-test-design/scripts/merge_cases.py ./shards/cases_*.json -o cases.json \
  && python3 ~/.codex/skills/app-test-design/scripts/validate_cases.py cases.json --requirement-id REQ-001 \
  && python3 ~/.codex/skills/app-test-review/scripts/lint_cases.py cases.json --requirement-id REQ-001 --profile regular --strict

# 1. 查看在线设备和可用引擎
RUNNER="$HOME/.codex/skills/app-test-runner/scripts/local_device.py"
python3 "$RUNNER" devices --fast

# 2. 可选：用 agent-device 极速探索真实页面 @ref，探明控件后写成标准 ./flows/TC-001.yaml
mkdir -p ./flows
agent-device open "$APP_ID" --platform android --serial "$SERIAL" --session explore-001
agent-device press @e3 --settle --session explore-001
agent-device close --session explore-001

# 3. 可选：只调试单条 YAML
python3 "$RUNNER" run-flow --engine auto --platform android --serial "$SERIAL" \
  --app-id "$APP_ID" --flow ./flows/TC-001.yaml --case-id TC-001

# 4. 按文件名排序批量执行 .yaml / .yml（兼容 .ad），增量生成 manifest.json
python3 "$RUNNER" run-suite --engine auto --platform android --serial "$SERIAL" \
  --app-id "$APP_ID" --flows-dir ./flows --out ./artifacts/suite-01

# 4a. 可选：数数（ThinkingData）三层埋点验收（提取埋点表 -> 校验 -> 带 --tracking-spec 跑测并直查数数库）
python3 ~/.codex/skills/app-test-design/scripts/fetch_feishu_tracking.py "<FEISHU_URL>" --out-dir ./prd
python3 ~/.codex/skills/app-test-design/scripts/validate_tracking_spec.py ./prd/tracking_spec.json
python3 "$RUNNER" run-suite --engine auto --platform android --serial "$SERIAL" \
  --app-id "$APP_ID" --flows-dir ./flows --tracking-spec ./prd/tracking_spec.json \
  --ta-table ta.v_event_1 --out ./artifacts/tracking-01

# 4b. 可选：多账号交易编排（支持 multi_device 跨端双机与 single_device_switch 单机切号）
python3 "$RUNNER" run-scenario --scenario ./scenario/scenario.json \
  --bindings ~/.config/mobile-app-agent/bindings.local.json --validate-only
python3 "$RUNNER" run-scenario --scenario ./scenario/scenario.json \
  --bindings ~/.config/mobile-app-agent/bindings.local.json --out ./artifacts/scenario-01

# 4c. 可选：Bombadil 属性探索测试
python3 "$RUNNER" explore-fuzz --platform android --serial "$SERIAL" \
  --app-id "$APP_ID" --out ./artifacts/fuzz-01

# 5. 生成离线精装 HTML / JSON 报告（单机/埋点套件可附 --cases cases.json；多账号场景传 scenario-manifest.json）
python3 ~/.codex/skills/app-test-report/scripts/build_report.py ./artifacts/suite-01/manifest.json --cases cases.json --output-dir ./qa-report
```

### 数数平台私有配置模板（可选，仅用于 Layer 3 `/querySql` 查库）

在 `~/.config/mobile-app-agent/thinkingdata.local.json` 创建（执行 `chmod 600`，切勿提交至任何代码仓库；执行 `run-suite --tracking-spec ... --ta-table ta.v_event_<id>` 时会自动读取）：

```json
{
  "query_url": "https://ta.example.invalid",
  "token": "<YOUR_THINKINGDATA_ROOT_KEY>"
}
```

直接调用 agent-device 时，iOS 用 `--platform ios --udid "$UDID"`；Python 执行器则用 `--platform ios --serial "$UDID"`。仅 legacy iOS 需要 WDA。录制、导出 YAML 和 legacy 探查示例见 [app-test-runner](skills/app-test-runner/SKILL.md)。

每份报告不限用例条数（同一需求下唯一用例 ID），单张 PNG 超 2 MiB 自动派生缩图，清单安全上限 512 MiB。不要把同名的录制文件和导出的 YAML 放在同一套件目录。禁止清除应用数据；同账号写入场景禁止用 `--serials` 并发。
