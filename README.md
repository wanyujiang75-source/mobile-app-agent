# Mobile App Agent v1.2.2

面向 **Codex / Antigravity / Claude Code** 的本地移动端自动化测试插件，无需部署测试平台即可完成从需求拆解到真机验收的完整闭环。

## 核心能力

- **飞书需求与埋点提取**（`app-test-design`）：一键拉取清洗飞书 PRD / 多维表格 / 埋点表，生成 P0/P1/P2 用例（`cases.json`）与埋点规格（`tracking_spec.json`）。
- **AI 快速预审**（`app-test-review`）：静态门禁（`lint_cases.py`）+ 单轮语义预审，人工确认后再触碰设备。
- **Android / iOS 双引擎跑测**（`app-test-runner`）：`agent-device` `@ref` 极速探索 + 统一 Maestro `.yaml` 批量执行（`--engine auto` 智能路由），不清登录态，失败自动二次复现并留存截图。
- **数数（ThinkingData）三层埋点验收**：跑测同步完成 **端侧日志 7 维核验 → `/sync` 上报回执 → `/querySql` 查数数库对账**，自动识别漏报与属性丢弃。
- **多账号交易 & 探索测试**：`run-scenario` 支持 **跨端双机（`multi_device`）** 与 **单机切号（`single_device_switch`）** 防重发编排；`explore-fuzz` 支持 Bombadil 属性探索。
- **离线验收报告**（`app-test-report`）：生成单文件 `report.html` 与 `report.json`（含数数埋点总表与双角色截图对比）。

---

## 安装

### 方式一：一键脚本（推荐，自动同步 Codex / Antigravity / Claude Code）

```bash
git clone https://github.com/wanyujiang75-source/mobile-app-agent.git
cd mobile-app-agent
bash install.sh
```

### 方式二：插件市场安装

在 Codex / Antigravity / Claude Code 插件市场中添加仓库地址并启用 **`Mobile App Agent`**：
`https://github.com/wanyujiang75-source/mobile-app-agent.git`

---

## 快速使用

安装后新开会话，输入 **`@Mobile App Agent`** 或 **`$mobile-app-agent`** 即可：

- **常规功能验收**：`@Mobile App Agent 按这份飞书 PRD 生成用例并预审，我确认后在本地设备跑测并出离线 HTML 报告。`
- **数数埋点验收**：`@Mobile App Agent 提取这份飞书埋点表，在本地 Android 设备跑三层埋点验收（含数数库对账）并出报告。`

---

## 环境依赖

| 能力 | 依赖 |
| --- | --- |
| 基础（校验与报告） | Python 3.11+（零第三方依赖） |
| 飞书文档 / 埋点表 | `@larksuite/cli`（首选）或飞书 MCP（自动兜底） |
| Android 设备 / 模拟器 | `adb`；推荐 Maestro 2.12.1 |
| iOS 真机 / 模拟器（macOS） | Xcode；回退链路需 WebDriverAgent |
| 高速探索与回放（可选） | Node.js 22.12+、`agent-device` 及 `@agent-device/maestro` |
| 数数 Layer 3 查库（可选） | 本机 `~/.config/mobile-app-agent/thinkingdata.local.json`（`chmod 600`） |

---

## 常用命令速查

```bash
RUNNER="$HOME/.codex/skills/app-test-runner/scripts/local_device.py"

# 1. 提取飞书 PRD / 埋点表
python3 ~/.codex/skills/app-test-design/scripts/fetch_feishu_prd.py "<FEISHU_URL>" --out-dir ./prd
python3 ~/.codex/skills/app-test-design/scripts/fetch_feishu_tracking.py "<FEISHU_URL>" --out-dir ./prd
python3 ~/.codex/skills/app-test-design/scripts/validate_tracking_spec.py ./prd/tracking_spec.json

# 2. 合并校验用例并预审
python3 ~/.codex/skills/app-test-design/scripts/merge_cases.py ./shards/cases_*.json -o cases.json \
  && python3 ~/.codex/skills/app-test-review/scripts/lint_cases.py cases.json --requirement-id REQ-001 --profile regular --strict

# 3. 检查设备并批量跑测（--tracking-spec 与 --ta-table 开启数数三层埋点验收）
python3 "$RUNNER" devices --fast
python3 "$RUNNER" run-suite --engine auto --platform android --serial "$SERIAL" \
  --app-id "$APP_ID" --flows-dir ./flows --out ./artifacts/suite-01
python3 "$RUNNER" run-suite --engine auto --platform android --serial "$SERIAL" \
  --app-id "$APP_ID" --flows-dir ./flows --tracking-spec ./prd/tracking_spec.json \
  --ta-table ta.v_event_1 --out ./artifacts/tracking-01

# 4. 多账号交易（支持 multi_device / single_device_switch）或 Bombadil 探索
python3 "$RUNNER" run-scenario --scenario ./scenario/scenario.json \
  --bindings ~/.config/mobile-app-agent/bindings.local.json --out ./artifacts/scenario-01
python3 "$RUNNER" explore-fuzz --platform android --serial "$SERIAL" \
  --app-id "$APP_ID" --out ./artifacts/fuzz-01

# 5. 生成离线 HTML / JSON 报告
python3 ~/.codex/skills/app-test-report/scripts/build_report.py ./artifacts/suite-01/manifest.json --cases cases.json --output-dir ./qa-report
```

**数数查库私有配置模板**（保存为 `~/.config/mobile-app-agent/thinkingdata.local.json` 并 `chmod 600`，勿提交仓库）：

```json
{
  "query_url": "https://ta.example.invalid",
  "token": "<YOUR_THINKINGDATA_ROOT_KEY>"
}
```

> 更多引擎路由细节、录制导出与护栏说明见 [app-test-runner/SKILL.md](skills/app-test-runner/SKILL.md)。
