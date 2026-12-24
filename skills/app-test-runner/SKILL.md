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
python3 "$RUNNER" run-suite --engine auto --approval ./approval.json --cases ./cases.json \
  --platform ios --serial "$UDID" \
  --app-id "$APP_ID" --flows-dir ./flows --out ./artifacts/suite-01
# 仅调试单条时使用 run-flow（同样强制 --approval）
python3 "$RUNNER" run-flow --engine auto --approval ./approval.json --cases ./cases.json \
  --platform android --serial "$SERIAL" \
  --app-id "$APP_ID" --flow ./flows/TC-001.yaml --case-id TC-001
```

- 两条命令均支持 `--engine auto|agent-device|legacy`。本地 Python 命令在两个平台均用 `--serial`。套件按文件名排序发现 `.yaml`、`.yml`（及兼容的 `.ad`），也可改用 `--suite suite.json` 指定顺序；同一需求每批 1–100 条唯一用例 ID，增量写入 `manifest.json`。
- **`auto` 平台智能路由（默认）**：
  - **Android `.yaml`**：本机已装 Maestro 2.12.1 时默认直走 **`legacy`（Maestro + `--no-reinstall-driver`）**（实测批量回放更快，且原生支持 `setAirplaneMode` / `setOrientation` 等完整语法）；若未装 Maestro 则自动改走 `agent-device --maestro`（采用 worker 自有 `--state-dir` 共享单 daemon）。
  - **iOS `.yaml`**：默认优先走 **`agent-device --maestro`**（每个设备 worker 创建并持有独立 `--state-dir`，在 `open --relaunch`、`replay --maestro`、`screenshot`、`close` 中全程复用同一常驻 daemon，避免 `agent-device 0.22.8` 默认隔离 daemon 导致的 `DEVICE_CLAIM_LIVE_OWNER` / `SESSION_NOT_FOUND`，无需在每个 YAML 中强写 `launchApp`，也无需预启动 WDA）；缺少插件、包含设备状态命令或回放遇不支持的语法时，自动单条回退 `legacy` WDA 并记 `[engine-fallback: agent-device -> legacy]`。真实断言失败不换引擎。
  - **`.ad`（可选兼容）**：必须有 `agent-device` + `@agent-device/replay`，不自动回退。
  - **租约安全与模拟器截图兜底**：仅回收本 worker 自有会话，遇到 `DEVICE_CLAIM_LIVE_OWNER` 或外部会话占用时直接报错停止，严禁误杀其他任务；iOS 上 `agent-device screenshot` 失败时，仅对精确匹配 `ios_probe.list_ios_simulators()` 的本地 Booted Simulator UDID 启用 `xcrun simctl io <udid> screenshot` 兜底（超 2 MiB 时以 `sips` 输出独立派生图并保留原图），物理真机不触发 `simctl`。
  - **Flutter iOS 26.2 探索提示**：若部分局部容器首元素同时暴露 `0,0,全屏` `Other` 包装节点与真实子控件，Maestro `.yaml` 可通过空间相对约束（`leftOf`/`rightOf`/`above`/`below`）精准锁定真实控件，避免误点屏幕中央。
- **强制引擎**：显式传 `--engine agent-device` 可在 Android/iOS 均强制走 `agent-device`（不自动回退）；传 `--engine legacy` 强制走 Maestro / WDA。查看 `run-suite` 的 `engines_used` 或 `run-flow` 的 `result.engine` 确认实际路径。
- **并发护栏**：仅对只读/无状态用例或不同账号的多台设备可传 `--serials id1,id2`；同账号写数据场景严禁并发分片。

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
3. **断言失败默认复现一次**：两次失败 → `confirmed_defect`（`reproduced`）；第二次未复现 → `pending_confirmation`（`not_reproduced`）。必须有能归属到失败尝试的 PNG，不能拿第二次成功的截图证明第一次失败。

## 5. 跨端多手机多账号交易联动（v1.3.0 `run-scenario`）

支持 `android-physical` / `android-emulator` / `ios-physical` / `ios-simulator` 4 种设备形态任意 16 种有序方向的双机协同交易（当前已完成 16 组合契约/模拟与多进程锁验收；真实业务交易与四形态跨 Stage 保活需结合目标测试 App 实机联调确认）：

```bash
# 1. 先静态校验（不触碰设备）
python3 "$RUNNER" run-scenario --scenario ./scenarios/SC-001/scenario.json \
  --bindings ~/.config/mobile-app-agent/bindings.local.json --validate-only

# 2. 人工确认选例与前置条件后生成审批凭证（绑定 scenario、全部 Stage YAML 与 bindings 摘要）
python3 "$PWD/scripts/approval_contract.py" create \
  --cases ./cases.json --review ./review-manifest.json \
  --select TC-TRADE-001 --routes scenario \
  --scenario ./scenarios/SC-001/scenario.json \
  --bindings ~/.config/mobile-app-agent/bindings.local.json \
  --approved-by "<reviewer>" --out ./approval.json

# 3. 正式执行（强制 --approval + 全局 SQLite 防重 Journal + scenario-launch-v1 + 双端并行取证）
python3 "$RUNNER" run-scenario --approval ./approval.json --cases ./cases.json \
  --scenario ./scenarios/SC-001/scenario.json \
  --bindings ~/.config/mobile-app-agent/bindings.local.json --out ./artifacts/SC-001
```

- **设备与账号绑定**：`~/.config/mobile-app-agent/bindings.local.json` 须存放在仓库与插件安装目录之外且权限为 `chmod 600`，**严禁写入明文密码/Token**，MVP 仅支持预登录测试账号的四态精确核验（`MATCH` / `LOGGED_OUT` / `MISMATCH` / `UNKNOWN`，写前复核，场景不得覆盖绑定账号 ID）。
- **Stage YAML 隔离**：每个场景 Stage YAML 必须以 `# mobile-app-agent: scenario-stage-v1` 为首行标记（普通 `run-flow`/`run-suite` 会自动拒绝执行）；Header 仅允许 `appId`/`name`（禁止 `onFlowStart`/`onFlowComplete` hooks）；`observe` 仅允许只读命令，`write_once` 禁止 `repeat`、`retryTapIfNoChange`、`doubleTapOn`、`openLink`、`launchApp`、`stopApp`、`clearState`、`clearKeychain`。
- **支付平台守门**：16 种组合放行站内非商店支付交易（`payment_policy.mode: "none"`）；`ios_iap_sandbox` 静态仅限 `ios-physical` 且 v1.3.0 运行时默认关闭（待可信测试构建与 StoreKit 环境证明联调完成后开放）。
- **全局 SQLite 写防重与双端取证**：`write_once` 一旦进入 `SUBMITTING` 即写入全局 `~/.config/mobile-app-agent/scenario_journal.sqlite3`（换 `--out` 目录无法绕过）；写后任何无法确认明确业务拒绝的失败均记 `UNKNOWN`（禁止重跑），立即并行抓取双端截图输出 `scenario-manifest.json`（`schema: scenario-report-v1`）。
