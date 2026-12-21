---
name: mobile-e2e-local
description: High-speed local Android and iOS real-device E2E testing skill for Codex. Supports concurrent device discovery, persistent iOS WDA daemon with test-without-building cache, compact UI tree inspection, per-build page map cache, smart --no-reinstall-driver, native iOS predicate selectors with XPath fallback, batch run-suite execution, and automatic 2nd-attempt defect reproduction.
---

# 本地移动真机 E2E 执行（高速护栏版 · Android + iOS）

通过本技能目录下的 `scripts/local_device.py` 直接控制本机 Android（USB/AVD）与 iOS 真机，内置全套提速与隔离护栏。

## 常用高速命令

### 1. 并发设备探测（支持 `--platform` / `--serial` / `--fast`）
```bash
# 极速查在线设备（< 2s，跳过全量 App 列表）
python3 <本技能目录>/scripts/local_device.py devices --fast

# 查指定平台/设备的完整已装 App 与构建号
python3 <本技能目录>/scripts/local_device.py devices --platform ios --serial <UDID>
```

### 2. iOS 常驻 WDA 守护（单轮只启动 1 次，优先 `test-without-building`）
```bash
# 启动并常驻（自动复用匹配 Xcode+Team+Bundle 的 .xctestrun，缓存失效自动回退完整编译）
python3 <本技能目录>/scripts/local_device.py wda start --serial <UDID>

# 查看运行状态
python3 <本技能目录>/scripts/local_device.py wda status

# 测试结束务必停止，释放设备锁与电量（也支持 30 分钟空闲自动回收）
python3 <本技能目录>/scripts/local_device.py wda stop --serial <UDID>
```

### 3. 精简 UI 树抓取（`--compact`）与页面地图缓存（`page-map`）
```bash
# 抓取完整 tree.xml + screenshot.png + 精简 compact_tree.json（保留所有可见文本/ID 及无文本可点击控件的 parent_text）
python3 <本技能目录>/scripts/local_device.py inspect \
  --platform <android|ios> --serial <ID> [--app-id <APP_ID>] --compact --out ./artifacts/inspect

# 读写按 (app_id, app_build) 隔离的本地选择器缓存（发新包自动失效）
python3 <本技能目录>/scripts/local_device.py page-map get --app-id <APP_ID> --app-build <BUILD>
python3 <本技能目录>/scripts/local_device.py page-map put --app-id <APP_ID> --app-build <BUILD> --page-key home --entry '{"anchor":"Home"}'
```

### 4. 批量套件执行（推荐 `run-suite`，1 次调用跑完并增量产出 `manifest.json`）
```bash
python3 <本技能目录>/scripts/local_device.py run-suite \
  --platform <android|ios> --serial <ID> --app-id <APP_ID> \
  --flows-dir ./flows --out ./artifacts/suite-01
```
- 单条调试仍可用 `run-flow`（向后兼容）。
- **并发分片护栏**：仅对**只读/无状态用例**或**不同账号的多台设备**可传 `--serials id1,id2`；同账号写数据场景严禁并发分片。

## 必须遵守的测试质量红线
1. **保留登录态（`launch-v1`）**：严禁在 YAML 中使用 `clearState: true`；每条用例与 Attempt 2 均强制重启 App 保持用例隔离，并在 Android 结束后自动恢复网络与竖屏。
2. **禁止写死坐标/bounds**：优先使用真实 `id`、`text` 或 `childOf: { text: '^精确字面父锚点$' }`；iOS 引擎自动对可见简单定位走带 `visible == 1` 的原生 `predicate string`，遇复杂条件或报错自动回退 XPath。
3. **失败自动二次复现定性**：默认开启 `--repro`，两次失败且有截图 → `confirmed_defect`（`reproduced`）；二次未复现 → `pending_confirmation`（`not_reproduced`）。
