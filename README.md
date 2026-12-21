# Mobile App Agent（Codex 本地独立高速版）

面向 OpenAI Codex（桌面端 & CLI）的本地移动端测试插件与技能套件，**无需部署线上平台**即可在本地完成：
1. **需求拆解与契约校验**（`app-test-design`）：输出结构化 `cases.json` 并用 `validate_cases.py` 校验；
2. **极速 AI 预审 + 人工终审**（`app-test-review`）：先运行 `< 0.1s` 静态质检脚本 `lint_cases.py`（抓模糊断言、假 `auto`/假 `manual`、画板噪声/删除线、重复用例、破坏性顺序），再做**最多 1 轮**高信噪比补漏与去重（防拖慢、防膨胀），只将**最新修订版 + 精简预审摘要**交给人工审核确认；
3. **Android / iOS 真机高速批量执行**（`app-test-runner`）：
   - 并发设备探测（`devices --fast` 亚秒级响应）；
   - iOS 常驻 WDA 守护（`wda start/status/stop` + `xcodebuild test-without-building` 缓存）；
   - 精简 UI 树抓取（`inspect --compact`，保留无文本可点击图标及最近父/同级锚点）与按 `(app_id, app_build)` 分桶的 `page-map` 缓存；
   - 批量 `run-suite` 执行（`launch-v1` 不清登录态、智能 `--no-reinstall-driver`、iOS 原生 `predicate string` 查找与自动 XPath 回退、失败自动二次复现定性 `confirmed_defect` / `pending_confirmation`）；
4. **确定性离线验收报告**（`app-test-report`）：从 `manifest.json` 渲染单文件 `report.html` 与结构化 `report.json`。

---

## 安装方式（任选其一）

### 方式一：一键脚本安装（推荐，同时安装 `@Mobile App Agent` 插件、自定义 Agent 与 5 个 Skills）

```bash
# 从 Git 仓库安装
git clone https://github.com/wanyujiang75-source/mobile-app-agent.git
cd mobile-app-agent
bash install.sh
```

若收到离线压缩包 `mobile-app-agent-v1.1.0.tar.gz`：

```bash
tar -xzf mobile-app-agent-v1.1.0.tar.gz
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
| 基础（用例校验 + 报告生成） | Python 3.11+（零第三方依赖） |
| Android 真机 / 本地模拟器 | `adb`（Android Platform Tools）+ `maestro` 2.12.1 + Java |
| iOS 真机（macOS） | Xcode（`xcrun devicectl` + `xcodebuild` + 登录有效 Apple ID）+ `appium-webdriveragent`（`WebDriverAgent.xcodeproj`）+ 可选 `iproxy`（`brew install libimobiledevice`） |

## 常用本地命令速查

```bash
# 0. 用例契约校验 + 0.05s 质量静态预审
python3 ~/.codex/skills/app-test-design/scripts/validate_cases.py cases.json --requirement-id REQ-001 \
  && python3 ~/.codex/skills/app-test-review/scripts/lint_cases.py cases.json --requirement-id REQ-001 --strict

# 1. 极速查看本机在线设备
python3 ~/.codex/skills/app-test-runner/scripts/local_device.py devices --fast

# 2. iOS 真机整轮测试前启动常驻 WDA（测完务必 stop 释放设备锁）
python3 ~/.codex/skills/app-test-runner/scripts/local_device.py wda start --serial <UDID>
python3 ~/.codex/skills/app-test-runner/scripts/local_device.py wda stop --serial <UDID>

# 3. 抓取精简 UI 树与现场截图
python3 ~/.codex/skills/app-test-runner/scripts/local_device.py inspect --platform ios --serial <UDID> --app-id <BUNDLE_ID> --compact --out ./artifacts/inspect

# 4. 批量执行套件并自动产出 manifest.json
python3 ~/.codex/skills/app-test-runner/scripts/local_device.py run-suite --platform android --serial <SERIAL> --app-id <PACKAGE> --flows-dir ./flows --out ./artifacts/suite-01

# 5. 生成离线 HTML / JSON 报告
python3 ~/.codex/skills/app-test-report/scripts/build_report.py ./artifacts/suite-01/manifest.json --output-dir ./qa-report
```
