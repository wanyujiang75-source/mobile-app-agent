# Mobile App Agent v1.3.2（Codex 本地独立版）

面向 OpenAI Codex（桌面端 & CLI）的本地移动端测试插件与技能套件，**无需部署线上平台**即可在本地完成：
1. **两阶段分层用例设计与评审导出**（`app-test-design`）：先做功能点/测试点规划（`test-plan.json` + 待确认歧义）再展开严格 6 字段 `cases.json`（默认 `regular` 档位覆盖完整 **P0 / P1 / P2** 金字塔；支持 `smoke` 冒烟档），用 `validate_cases.py` 校验，并用 `export_review_docs.py` 确定性导出给人评审的 **`cases.md`** 与 XMind 可直接导入的 **`cases-xmind.md`**；
2. **极速 AI 预审 + 人工按优先级勾跑**（`app-test-review`）：先运行 `< 0.1s` 静态质检脚本 `lint_cases.py --profile regular --emit-review-manifest review-manifest.json`（抓缺失/非法 `mode`/`priority`、模糊断言、执行阻塞、前置依赖、画板噪声、重复用例、破坏性顺序与 P1/P2 覆盖诊断），再做**最多 1 轮**高信噪比补漏与去重，将最新修订版（含 P0/P1/P2 分布与推荐勾跑策略）交给人工确认；
3. **Android / iOS 真机与模拟器高速批量执行**（`app-test-runner`）：
   - **极速探索 + 统一 YAML**：仅对人工勾选的 `auto` 用例用 [callstack/agent-device](https://github.com/callstack/agent-device) 的 `@ref` 精简快照校准真实控件，统一输出标准 **Maestro `.yaml`**（同时兼容 `.ad`），再绑定最终流程摘要生成 `approval.json`；
   - **平台智能双引擎（`--engine auto`）**：Android `.yaml` 优先走更快的 Maestro 2.12.1（含 `--no-reinstall-driver` 与全语法支持，缺 Maestro 时自动走 `agent-device`）；iOS `.yaml` 优先走 `agent-device --maestro`（worker 自有 `--state-dir` 共享常驻单 daemon，彻底消除 `agent-device 0.22.8` 默认隔离 daemon 自锁，无需在每个 YAML 中强写 `launchApp`），遇超子集语法自动单条回退 WDA；
   - 两条路径均遵守 `launch-v1`，每次尝试前重启 App 且不清登录态，绝不误杀其他并发任务；iOS 模拟器支持精确 UDID 的 `simctl` 截图兜底。断言失败默认复现一次，根据失败现场 PNG 区分 `confirmed_defect` 与 `pending_confirmation`；
4. **确定性离线验收报告**（`app-test-report`）：从 `manifest.json` / `scenario-manifest.json` 渲染单文件 `report.html` 与结构化 `report.json`。

---

## 安装方式（任选其一）

### 方式一：一键脚本安装（推荐，同时安装 `@Mobile App Agent` 插件、自定义 Agent 与 5 个 Skills）

```bash
# 从 Git 仓库安装
git clone https://github.com/wanyujiang75-source/mobile-app-agent.git
cd mobile-app-agent
bash install.sh
```

若收到离线压缩包 `mobile-app-agent-v1.3.2.tar.gz`：

```bash
tar -xzf mobile-app-agent-v1.3.2.tar.gz
cd mobile-app-agent
bash install.sh
```

> `install.sh` 会自动备份原有的 `~/.codex/config.toml`（为 `config.toml.bak_mobile_app_agent`），写入 Skills、自定义 Agent 与本地插件注册，并自动做 TOML/脚本自检。

### 方式二：通过 Codex 插件市场直接安装

本仓库已内置 `.codex-plugin/plugin.json` 与 `.agents/plugins/marketplace.json`：
1. 在 Codex App 打开 **Plugins → Add Marketplace**（或在 CLI 中执行 `/plugins`），填入仓库地址：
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
| 基础（用例校验 + 评审导出 + 报告生成） | Python 3.11+（零第三方依赖）；YAML 静态审批校验需 PyYAML |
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
# 0. 用例契约校验 + 静态预审 + 导出同源评审文档与 XMind 大纲
python3 ~/.codex/skills/app-test-design/scripts/validate_cases.py cases.json --requirement-id REQ-001 \
  && python3 ~/.codex/skills/app-test-review/scripts/lint_cases.py cases.json --requirement-id REQ-001 \
     --profile regular --emit-review-manifest review-manifest.json --strict \
  && python3 ~/.codex/skills/app-test-design/scripts/export_review_docs.py cases.json \
     --review review-manifest.json --out-md cases.md --out-xmind-md cases-xmind.md

# 1. 查看在线设备和可用引擎
RUNNER="$HOME/.codex/skills/app-test-runner/scripts/local_device.py"
python3 "$RUNNER" devices --fast

# 2. 对人工确认勾选的 auto 用例用 agent-device 探索真实页面 @ref，写出标准 ./flows/TC-001.yaml 与 suite.json
mkdir -p ./flows
agent-device open "$APP_ID" --platform android --serial "$SERIAL" --session explore-001
agent-device press @e3 --settle --session explore-001
agent-device close --session explore-001

# 3. 绑定最终流程摘要生成人工确认凭证 approval.json
python3 ~/.codex/skills/app-test-runner/scripts/approval_contract.py create \
  --cases ./cases.json --review ./review-manifest.json \
  --select TC-001 --approved-by tester --routes flow,suite \
  --suite ./suite.json --out ./approval.json

# 4. 可选：只调试单条 YAML（强制 --approval）
python3 "$RUNNER" run-flow --engine auto --approval ./approval.json --cases ./cases.json \
  --platform android --serial "$SERIAL" --app-id "$APP_ID" --flow ./flows/TC-001.yaml --case-id TC-001

# 5. 按 suite.json（或 --flows-dir）批量执行已审批的 .yaml / .yml（兼容 .ad），增量生成 manifest.json
python3 "$RUNNER" run-suite --engine auto --approval ./approval.json --cases ./cases.json \
  --platform android --serial "$SERIAL" --app-id "$APP_ID" --suite ./suite.json --out ./artifacts/suite-01

# 6. 生成离线 HTML / JSON 报告
python3 ~/.codex/skills/app-test-report/scripts/build_report.py ./artifacts/suite-01/manifest.json --output-dir ./qa-report
```

直接调用 agent-device 时，iOS 用 `--platform ios --udid "$UDID"`；Python 执行器则用 `--platform ios --serial "$UDID"`。仅 legacy iOS 需要 WDA。录制、导出 YAML 和 legacy 探查示例见 [app-test-runner](skills/app-test-runner/SKILL.md)。

每份报告限同一需求下 1–100 个唯一用例 ID，单张 PNG 不超过 2 MiB，含截图的清单不超过 64 MiB。截图较大时请分批执行；不要把同名的录制文件和导出的 YAML 放在同一套件目录。禁止清除应用数据；同账号写入场景禁止用 `--serials` 并发。所有正式执行入口（`run-flow` / `run-suite` / `run-scenario`）均强制校验 `--approval` 人工确认凭证（配合 `lint_cases.py --emit-review-manifest` 三类阻塞分流，未勾选用例与未确认前置/阻塞项直接拒跑；本地同权沙箱下属于插件入口级防误跑门禁）。跨端多手机多账号交易请使用 `local_device.py run-scenario`（已通过 4 形态 16 方向契约/模拟与多进程锁验证，真实业务交易与四形态跨阶段保活需结合目标测试 App 实机联调）。
