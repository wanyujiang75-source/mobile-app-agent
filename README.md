# Mobile App Agent v1.2.2（Codex / Antigravity / Claude Code 三端通用本地版）

面向 **OpenAI Codex**、**Antigravity** 与 **Claude Code** 的本地移动端测试插件与技能套件，**无需部署线上平台**即可在本地完成：
1. **飞书需求清洗 + 分模块用例设计**（`app-test-design`，`generate-test-cases` 内核）：`fetch_feishu_prd.py` 优先走官方 `lark-cli`（不可用自动兜底飞书 MCP），按模块分片生成 P0/P1/P2 原子用例（默认跳过埋点），经 `merge_cases.py` 与 `validate_cases.py` 合并校验为严格 6 字段 `cases.json`；
2. **极速 AI 预审 + 人工终审**（`app-test-review`）：先运行 `< 0.1s` 静态质检脚本 `lint_cases.py --profile regular`（检查 P0/P1/P2 分层均衡、模糊断言、假 `auto`/假 `manual`、画板噪声/删除线、重复用例、破坏性顺序），再做**最多 1 轮**独立语义审校，只将**最新修订版 + P0/P1/P2 统计 + 精简预审摘要**交给人工确认；
3. **Android / iOS 真机高速批量执行**（`app-test-runner`）：
   - **极速探索 + 统一 YAML**：探索阶段优先用 [callstack/agent-device](https://github.com/callstack/agent-device) 的 `@ref` 精简快照（省 90%+ Token），统一输出干净通用的标准 **Maestro `.yaml`**（同时向后兼容 `.ad`）；
   - **平台智能双引擎（`--engine auto`）**：Android `.yaml` 优先走更快的 Maestro 2.12.1（含 `--no-reinstall-driver` 与全语法支持，缺 Maestro 时自动走 `agent-device`）；iOS `.yaml` 优先走 `agent-device --maestro` 共享单会话（无需预启动 WDA），遇超子集语法自动单条回退 WDA；
   - 两条路径均遵守 `launch-v1`，每次尝试前重启 App 且不清登录态。断言失败默认复现一次，根据失败现场 PNG 区分 `confirmed_defect` 与 `pending_confirmation`；
   - **跨端双机多账号交易编排（`run-scenario`）**：针对“用户 A 在设备 A 发起交易/提案 → 传递动态 `${order_id}` → 用户 B 在设备 B 接受/确认 → 设备 A 验收终态”，支持 Android 真机/模拟器与 iOS 真机/模拟器任意 16 种有序双机组合，提供 `device_lease.py` 全局设备/账号排他锁、写前四态防串号核验、阶段保活（`scenario-launch-v1`）、SQLite 持久写日志（`write_once` 后严禁自动重试）与双端并行取证；
4. **精装离线验收报告**（`app-test-report`）：从 `manifest.json`（可选附 `--cases cases.json`）或跨端 `scenario-manifest.json`（`scenario-report-v1`）渲染单文件离线 `report.html` 与结构化 `report.json`。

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

---

## 本机环境依赖

| 能力 | 依赖工具 |
| --- | --- |
| 基础（用例校验 + 报告生成） | Python 3.11+（零第三方依赖） |
| 飞书 PRD 拉取与清洗（推荐） | 官方飞书 CLI [`@larksuite/cli`](https://github.com/larksuite/cli)（首选）+ 飞书 MCP（`lark-mcp` 自动兜底），通过 `fetch_feishu_prd.py --backend auto` 秒级提取 Wiki/Docx 与画板 |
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

# 4b. 可选：跨端双机多账号交易编排（先 --validate-only 静态校验，再正式编排，输出 scenario-manifest.json）
python3 "$RUNNER" run-scenario --scenario ./scenario/scenario.json \
  --bindings ~/.config/mobile-app-agent/bindings.local.json --validate-only
python3 "$RUNNER" run-scenario --scenario ./scenario/scenario.json \
  --bindings ~/.config/mobile-app-agent/bindings.local.json --out ./artifacts/scenario-01

# 5. 生成离线精装 HTML / JSON 报告（单机套件可附 --cases cases.json；跨端直接传 scenario-manifest.json）
python3 ~/.codex/skills/app-test-report/scripts/build_report.py ./artifacts/suite-01/manifest.json --cases cases.json --output-dir ./qa-report
```

直接调用 agent-device 时，iOS 用 `--platform ios --udid "$UDID"`；Python 执行器则用 `--platform ios --serial "$UDID"`。仅 legacy iOS 需要 WDA。录制、导出 YAML 和 legacy 探查示例见 [app-test-runner](skills/app-test-runner/SKILL.md)。

每份报告不限用例条数（同一需求下唯一用例 ID），单张 PNG 超 2 MiB 自动派生缩图，清单安全上限 512 MiB。不要把同名的录制文件和导出的 YAML 放在同一套件目录。禁止清除应用数据；同账号写入场景禁止用 `--serials` 并发。
