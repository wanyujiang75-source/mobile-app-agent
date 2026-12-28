---
name: app-test-runner
description: Android and iOS real-device E2E testing with agent-device @ref incremental exploration, unified Maestro YAML flows, platform-smart --engine auto routing (Android Maestro / iOS agent-device shared session + WDA fallback), and second-attempt defect reproduction.
---

# 本地移动真机 E2E 执行（高速护栏版 · Android + iOS）

在用户确认测试范围后，使用本技能的 `scripts/local_device.py` 驱动 Android（USB/AVD）与 iOS 真机。推荐使用 **「[agent-device](https://github.com/callstack/agent-device)（≥ 0.22.8）做极速 `@ref` 探索 + 统一输出标准 Maestro `.yaml` 脚本」** 的组合，兼顾低 Token 探索效率与全平台脚本通用性（同时向后兼容原生 `.ad` 脚本）。

## 1. 选择设备和引擎

从本技能目录执行。下文的 `$SERIAL`、`$UDID`、`$APP_ID`、`$BUILD` 分别替换为实际设备号、iOS UDID、应用标识和构建号。
```bash
RUNNER="$PWD/scripts/local_device.py"
python3 "$RUNNER" devices --fast
# 需要已装 App 与构建号时去掉 --fast
python3 "$RUNNER" devices --platform ios --serial "$UDID"
```

查看 `tools.agent_device` 和 `tools.agent_device_plugins`。探测只读本地插件配置，不启动 Node。按需安装：`npm install -g agent-device`，再执行 `agent-device plugins add @agent-device/replay @agent-device/maestro`。

## 2. 首选：用 `agent-device` `@ref` 极速探索，统一落盘标准 Maestro `.yaml`

回到测试项目目录。直接调用 `agent-device` 时，Android 用 `--platform android --serial "$SERIAL"`，iOS 换成 `--platform ios --udid "$UDID"`：

```bash
mkdir -p ./flows
# 1. 打开目标 App 并直接拿到精简 @ref 交互快照（通常仅数十节点，省 90%+ Token）
agent-device open "$APP_ID" --platform android --serial "$SERIAL" --session explore-001
# 2. 按快照中实际返回的 @ref 交互，用 --settle 读取增量 diff，必要时补 snapshot -i
agent-device press @e3 --settle --session explore-001
agent-device snapshot -i --session explore-001
# 3. 探明真实文案/ID 后关闭会话，直接写出干净通用的标准 Maestro YAML（./flows/TC-001.yaml）
agent-device close --session explore-001
```

> 也可在探索时加 `--save-script` 并在 `close --save-script ./tmp/TC-001.ad` 后执行 `agent-device replay export ./tmp/TC-001.ad --out ./flows/TC-001.yaml` 导出为标准 `.yaml`（导出后精简断言，避免同目录同时放同名 `.ad` 与 `.yaml`）。无需维护 `page-map` 或预启动 WDA。

## 3. 批量执行和平台智能路由（`--engine auto`）

```bash
python3 "$RUNNER" run-suite --engine auto --platform ios --serial "$UDID" \
  --app-id "$APP_ID" --flows-dir ./flows --out ./artifacts/suite-01
# 仅调试单条时使用 run-flow
python3 "$RUNNER" run-flow --engine auto --platform android --serial "$SERIAL" \
  --app-id "$APP_ID" --flow ./flows/TC-001.yaml --case-id TC-001
```

- 两条命令均支持 `--engine auto|agent-device|legacy`。本地 Python 命令在两个平台均用 `--serial`。套件按文件名排序发现 `.yaml`、`.yml`（及兼容的 `.ad`），也可改用 `--suite suite.json` 指定顺序；同一需求不限用例条数（唯一用例 ID），增量写入 `manifest.json`。
- **`auto` 平台智能路由（默认）**：
  - **Android `.yaml`**：本机已装 Maestro 2.12.1 时默认直走 **`legacy`（Maestro + `--no-reinstall-driver`）**（实测批量回放更快，且原生支持 `setAirplaneMode` / `setOrientation` 等完整语法）；若未装 Maestro 则自动改走 `agent-device --maestro`。
  - **iOS `.yaml`**：默认优先走 **`agent-device --maestro`**（单设备整轮共享 1 个常驻会话，无需预启动 WDA）；缺少插件、包含设备状态命令或回放遇不支持的语法时，自动单条回退 `legacy` WDA 并记 `[engine-fallback: agent-device -> legacy]`。真实断言失败不换引擎。
  - **`.ad`（可选兼容）**：必须有 `agent-device` + `@agent-device/replay`，不自动回退。
- **强制引擎**：显式传 `--engine agent-device` 可在 Android/iOS 均强制走 `agent-device`（不自动回退）；传 `--engine legacy` 强制走 Maestro / WDA。查看 `run-suite` 的 `engines_used` 或 `run-flow` 的 `result.engine` 确认实际路径。
- **并发护栏**：仅对只读/无状态用例或不同账号的多台设备可传 `--serials id1,id2`；同账号写数据场景严禁并发分片。

## 3.5 跨端双机多账号有状态交易协同（`run-scenario`）

当测试场景需要**两台设备、两个不同账号共同完成一笔有状态联动**（如 A 手机发起交易/换卡提案 → 提取动态变量 `${order_id}` → B 手机条件轮询/刷新并接受 → A 手机校验终态）时，**严禁复用 `run-suite --serials`**，必须使用独立编排命令 `run-scenario`：

```bash
# 1. 静态预检（零设备调用）：校验 scenario-v1 契约、bindings.local.json 权限/防串号与全部阶段 YAML
python3 "$RUNNER" run-scenario --scenario ./scenario/scenario.json \
  --bindings ~/.config/mobile-app-agent/bindings.local.json --validate-only

# 2. 正式跨端编排执行（支持 Android 真机/模拟器、iOS 真机/模拟器任意 16 种有序组合）
python3 "$RUNNER" run-scenario --scenario ./scenario/scenario.json \
  --bindings ~/.config/mobile-app-agent/bindings.local.json --out ./artifacts/scenario-01
```

**跨端交易强制护栏（`scenario-launch-v1`）**：
1. **设备与账号硬隔离**：通过 `device_lease.py` 在全部命令入口（`run-scenario`/`run-suite`/`run-flow`/`inspect`/`wda`）按固定顺序加跨进程设备与账号排他锁；`devices` 自动同时探测 Android 真机/模拟器与 iOS 真机/已启动模拟器（`device_kind`）。
2. **预登录与防串号核验**：`bindings.local.json` 必须保存在仓库与插件目录外且权限为 `0600`，**严禁存储明文密码**；首笔写操作前强制执行四态身份核对（`MATCH / LOGGED_OUT / MISMATCH / UNKNOWN`），并确保两端设备与账号互不相同。
3. **阶段保活与 `submit_once` 写状态机**：每个角色仅在场景开始前冷启一次 App（严禁 `clearState` / `clearKeychain`），Stage 间保持前台不重杀；阶段 YAML 须带 `# scenario-stage-v1` 防误跑标记（普通 `run-flow`/`run-suite` 直接拒跑）；`write_once` 阶段写入全局 SQLite 持久日志，**一经发起严禁自动重试或切引擎回退**，结果不明记 `unknown` 并阻断重复重跑直至人工对账。
4. **双端并行取证与交易级报告**：失败或终态时并行抓取双端截图与脱敏 UI 摘录，输出 `scenario-manifest.json`（`schema: scenario-report-v1`），整笔交易计为 1 条逻辑用例，直接交由 `build_report.py` 渲染离线报告。
5. **支付边界**：默认仅允许站内虚拟/预置资产交易（`payment_policy: none`）；`ios_iap_sandbox` 仅限 iOS 真机静态配置，运行期默认 fail-closed 拦截。

## 4. 仅 legacy：常驻 WDA、精简 UI 树和页面地图

已确定用 legacy 探索 iOS 时，可先启动一次 WDA（优先用 `test-without-building` 复用缓存）。纯 agent-device 套件无需这一步。用 `page-map` 复用同一构建的选择器，仅在新页面或缓存失效时用 `inspect --compact`，必要时再读原始 `tree.xml`。
```bash
python3 "$RUNNER" wda start --serial "$UDID"
python3 "$RUNNER" wda status
python3 "$RUNNER" page-map get --app-id "$APP_ID" --app-build "$BUILD"
python3 "$RUNNER" inspect --platform ios --serial "$UDID" --app-id "$APP_ID" \
  --compact --out ./artifacts/inspect
python3 "$RUNNER" page-map put --app-id "$APP_ID" --app-build "$BUILD" \
  --page-key home --entry '{"anchor":"Home"}'
# 整轮测试完成后停止本轮启动的 WDA；Android 跳过所有 wda 命令
python3 "$RUNNER" wda stop --serial "$UDID"
```

## 必须遵守的测试质量红线
1. **保留登录态（`launch-v1`）**：禁止 YAML 的 `clearState: true`、`- clearState` 或 `.ad` 的 `clearstate`。子流程用静态文件路径或块式 `commands:`，不要动态拼接路径。每条用例与第二次尝试前均重启 App，不清数据；Android 每次尝试后关闭飞行模式并恢复竖屏。
2. **禁止写死坐标/bounds**：优先用真实控件的引用或稳定的 `id`、`text`。legacy iOS 对简单可见定位优先用原生 predicate，必要时回退 XPath。
3. **断言失败默认复现一次**：两次失败 → `confirmed_defect`（`reproduced`）；第二次通过 → `pending_confirmation`（`not_reproduced`），执行出错 → `pending_confirmation`（`inconclusive`）。交互或定位失败保留现场，跳过自动复现。必须有能归属到失败尝试的 PNG，不能拿第二次成功的截图证明第一次失败。
4. **先诊断再恢复**：`run-flow` 和 `run-suite` 的 `--error-retries` 默认 1，可设 0、1、2。仅 `transient_infra` 在原引擎重置 Android 驱动、重连 WDA 或重建 agent-device 会话后重试。脚本语法错误 `script_syntax` 和原因未明的超时 `timeout_unknown` 不自动重试，恢复期间不切换引擎。
5. **现场证据**：Maestro / WDA 在设备可用时用最多 5 秒尽力采集本次尝试的 `failure_ui.json`。单条查看 `result.needs_diagnosis`、`result.screenshot_path` 和 `result.failure_ui_path`，批量查看顶层 `needs_diagnosis` 数组。路径为空表示证据不可用。
6. **Agent 必须闭环**：有待诊断项时，先核对失败截图和可用的 `failure_ui.json`，结合日志区分产品缺陷与执行方法问题。真实缺陷保留原流程，禁止改写绕过。仅针对执行方法问题优先采用稳定语义选择器、等待、滚动、替代输入或重置前置条件。禁止硬编码坐标、削弱或删除 PRD 断言。保留原始失败证据，另存结果，最多定向重试一轮。
