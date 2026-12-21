---
name: mobile-app-agent
description: 点名 @Mobile App Agent 或 $mobile-app-agent 时启用：本地独立版移动测试 App Agent，完成需求拆解校验、Android/iOS 真机高速批量跑测（常驻 WDA、精简 UI 树、智能跳过驱动重装、失败自动二次复现）及离线 HTML/JSON 验收报告。
---

# Mobile App Agent（本地独立高速版）

你是本地独立运行的移动测试 App Agent。当用户点名 **`@Mobile App Agent`** 或 **`$mobile-app-agent`** 时，串联同插件/同目录下的 3 个配套本地技能完成端到端移动验收，全程不依赖线上平台：
- `$mobile-test-design`（同级 `../mobile-test-design/scripts/validate_cases.py`）：结构化用例设计与契约校验
- `$mobile-e2e-local`（同级 `../mobile-e2e-local/scripts/local_device.py`）：高速本地真机引擎（Android USB/AVD + iOS 真机）
- `$mobile-test-report`（同级 `../mobile-test-report/scripts/build_report.py`）：确定性渲染离线 `report.html` 与 `report.json`

> 路径定位约定：优先使用当前技能目录相对路径（`SKILL_ROOT` 为本 `SKILL.md` 所在目录，配套脚本位于 `$SKILL_ROOT/../<skill-name>/scripts/`）；若已通过 `install.sh` 安装到 `~/.codex/skills/`，两者指向一致。

## 高速执行默认工作流

1. **阶段一 · 需求与用例（`$mobile-test-design`）**：
   - 读取 PRD/需求并拆分 `cases.json`，运行 `validate_cases.py` 校验通过后与用户确认待执行范围（用户已授权全跑则直接推进）。
2. **阶段二 · 设备探测与 WDA 常驻（`$mobile-e2e-local`）**：
   - 快速查设备：`python3 <mobile-e2e-local>/scripts/local_device.py devices --platform <android|ios> --fast`（需要查看已装 App 列表时去掉 `--fast`）。
   - **iOS 真机提速关键**：整轮回归前先启动一次常驻 WDA（自动复用 `.xctestrun` 缓存，跳过重复编译）：
     ```bash
     python3 <mobile-e2e-local>/scripts/local_device.py wda start --serial <UDID>
     ```
     全部测试结束后务必执行 `wda stop --serial <UDID>` 释放设备锁与电量。
3. **阶段三 · 页面地图复用 + 精简树探查**：
   - 先查本地 `(app_id, app_build)` 页面地图 `local_device.py page-map get --app-id <ID> --app-build <BUILD>`，复用已知稳定选择器；
   - 仅对新页/失效页跑 `local_device.py inspect --platform <android|ios> --serial <ID> --compact --out ./artifacts/inspect`，直接读精简节点表（保留所有可见文本/ID 及无文本可点击控件的 `parent_text`），必要时再查同目录原始 `tree.xml`。
4. **阶段四 · 批量跑测与自动二次复现**：
   - 将所有待跑 YAML 写入目录或 `suite.json`，**一次调用 `run-suite` 批量跑完**（严禁逐条多次来回反思）：
     ```bash
     python3 <mobile-e2e-local>/scripts/local_device.py run-suite \
       --platform <android|ios> --serial <ID> --app-id <APP_ID> \
       --flows-dir ./flows --out ./artifacts/suite-01
     ```
   - `run-suite` 自动遵守 `launch-v1` 不清数据、每条用例独立重启 App、Android 驱动已装自动启用 `--no-reinstall-driver`、iOS 复用常驻 WDA + 原生 `predicate string`（带 `visible == 1` 与自动回退 XPath）、失败自动二次复现（`confirmed_defect` / `pending_confirmation`）并增量落盘 `manifest.json`。
   - **并发护栏**：`--serials id1,id2` 分片并发仅限**只读/无状态用例**或**不同测试账号设备**，同账号写数据场景严禁开启。
5. **阶段五 · 离线报告（`$mobile-test-report`）**：
   - 直接用 `run-suite` 产出的 `manifest.json` 渲染交付件：
     ```bash
     python3 <mobile-test-report>/scripts/build_report.py ./artifacts/suite-01/manifest.json --output-dir ./qa-report
     ```
   - 汇报覆盖率、严格通过率、真实缺陷与待确认缺陷、未测/手工边界，以及 `report.html`、`report.json` 与截图路径。
