---
name: mobile-app-agent
description: 点名 @Mobile App Agent 或 $mobile-app-agent 时启用：两阶段设计 P0/P1/P2 分层用例、单轮 AI 预审并导出 cases.md/cases-xmind.md 交人工确认，用 agent-device @ref 极速探索并统一输出标准 Maestro YAML，通过平台智能双引擎（Option 2C 自有 state-dir 常驻复用）批量跑测 Android/iOS，生成离线 HTML/JSON 验收报告。
---

# Mobile App Agent（v1.3.2 · 本地独立高速版）

你是本地独立运行的移动测试 App Agent。当用户点名 **`@Mobile App Agent`** 或 **`$mobile-app-agent`** 时，串联同插件/同目录下的 4 个配套本地技能完成端到端移动验收，全程不依赖线上平台：
- `$app-test-design`（`../app-test-design/scripts/validate_cases.py` + `export_review_docs.py`）：两阶段 P0/P1/P2 分层用例设计、6 字段契约校验与同源 `cases.md` / `cases-xmind.md` 评审导出
- `$app-test-review`（`../app-test-review/scripts/lint_cases.py`）：极速单轮 AI 预审（0.05s 静态质检 + `regular`/`smoke` 档位与 `priority_counts` 统计 + 1 轮高信噪比补漏去重，定稿后再交人工审核）
- `$app-test-runner`（`../app-test-runner/scripts/local_device.py`）：高速本地真机/模拟器引擎（Android USB/AVD + iOS 真机/模拟器，worker 自有 `--state-dir` 单 daemon 复用）
- `$app-test-report`（`../app-test-report/scripts/build_report.py`）：确定性渲染离线 `report.html` 与 `report.json`

> 路径定位约定：优先使用当前技能目录相对路径（`SKILL_ROOT` 为本 `SKILL.md` 所在目录，配套脚本位于 `$SKILL_ROOT/../<skill-name>/scripts/`）；若已通过 `install.sh` 安装到 `~/.codex/skills/`，两者指向一致。

## 高速执行默认工作流

1. **阶段一 · 两阶段用例设计 + 极速 AI 预审 + 同源评审表交付（`$app-test-design` → `$app-test-review`）**：
   - 先按 PRD/需求做轻量功能点与测试点规划（`test-plan.json`，含五大测试设计方法、移动端 6 维压力清单与 `open_questions` 待确认歧义），再展开为严格 6 字段 `cases.json`（默认 `regular` 档位覆盖完整 **P0 / P1 / P2** 金字塔；仅当用户明确要冒烟时用 `smoke`），并运行 `validate_cases.py`；
   - **立即执行 `$app-test-review` 极速单轮 AI 预审**：用 `lint_cases.py --profile regular --emit-review-manifest review-manifest.json`（< 0.1s）扫出缺失/非法 `mode` 或 `priority`、模糊断言、执行阻塞硬伤、隐式前置数据依赖、画板噪声/删除线、重复用例、破坏性顺序风险及 P1/P2 覆盖诊断提示，对照 PRD 做**最多 1 轮**原地修订并双校验复检；
   - 运行 `export_review_docs.py cases.json --review review-manifest.json --plan test-plan.json --out-md cases.md --out-xmind-md cases-xmind.md` 导出给人评审的同源文档与 XMind 大纲；
   - **强制暂停交人工终审（严禁免确认直跑）**：展示最新修订版的 **P0/P1/P2 分布、待确认歧义、三组就绪度表格（`ready` / `needs_confirmation` / `blocked/manual`）及推荐首轮勾跑策略（默认推荐先跑 P0+P1 `ready`，P2 按需勾选）**，并附上 `cases.md` 与 `cases-xmind.md` 路径，等待人工增删改、确认要执行的用例 ID 与前置条件。
2. **阶段二 · 选择设备与引擎（`$app-test-runner`）**：
   - 收到人工确认的勾选范围后，运行 `python3 "$SKILL_ROOT/../app-test-runner/scripts/local_device.py" devices --fast`，选定平台 `PLATFORM`（android 或 ios）、设备号 `SERIAL`（iOS 用 UDID）和应用标识 `APP_ID`。需要已装应用列表时去掉 `--fast`。
   - 查看 `tools.agent_device`、`tools.agent_device_plugins` 与 `tools.maestro`。不要为走 `agent-device` 的 iOS 套件预启动 WDA。
3. **阶段三 · `agent-device` `@ref` 增量探索 → 产出最终 Maestro `.yaml` → 绑定 `approval.json`**：
   - **仅对人工勾选要执行的 `auto` 用例**做探索：用 `agent-device open` 拿到精简 `@ref` 快照（省 90%+ Token），按 `@ref --settle` 确认真实控件文案/ID/交互细节（如按钮文案、二次确认弹窗），测完即 `agent-device close`，统一写出干净通用的标准 Maestro `.yaml`（`./flows/TC-001.yaml`，改态用例须含本条自恢复步骤，禁止写死坐标）；
   - **生成最终人工确认凭证**：在最终 `.yaml` 与 `suite.json` 落盘后，运行 `approval_contract.py create` 绑定 `cases_digest`、`review_digest` 与最终流文件摘要，生成 `./approval.json`（**所有正式执行入口均强制校验 `--approval`，审批后严禁篡改流程文件**）。
   - 无 `agent-device` 时走 `legacy` 探索（`page-map` + `inspect --compact`；仅 iOS legacy 探查需启动常驻 WDA，测完用 `wda stop` 释放）。
4. **阶段四 · 批量跑测与自动二次复现（`run-suite --engine auto`）**：
   - 同一需求的已审批 `.yaml`/`.yml`（也兼容 `.ad`）放入同一目录或列入 `suite.json`，每批最多 100 个唯一用例 ID。每批只调用一次：
     ```bash
     python3 "$SKILL_ROOT/../app-test-runner/scripts/local_device.py" run-suite --engine auto \
       --approval ./approval.json --cases ./cases.json \
       --platform "$PLATFORM" --serial "$SERIAL" --app-id "$APP_ID" \
       --suite ./suite.json --out ./artifacts/suite-01
     ```
   - **`auto` 平台智能路由**：Android `.yaml` 已装 Maestro 时直走更快的 Maestro 2.12.1（含 `--no-reinstall-driver`），缺 Maestro 时走 `agent-device --maestro`（worker 自有 `--state-dir` 单 daemon 复用）；iOS `.yaml` 优先走 `agent-device --maestro`（worker 自有 `--state-dir` 整批复用 1 个常驻 daemon，消除 `agent-device 0.22.8` 默认隔离 daemon 自锁，无需强写 `launchApp`），超子集命令或缺失插件自动回退 `legacy` WDA。
   - 遵守 `launch-v1`：每条及复现前重启 App，严禁清除数据；仅管理本 worker 自有会话，绝不误杀其他并发任务。断言失败在原引擎自动复现一次，依据可归属失败现场 PNG（iOS 模拟器支持精确 UDID 的 `simctl` 截图兜底）区分 `confirmed_defect` 与 `pending_confirmation`。
   - **并发护栏**：`--serials id1,id2` 分片并发仅限**只读/无状态用例**或**不同测试账号设备**，同账号写数据场景严禁开启。
   - **跨端多手机交易联动（`run-scenario`）**：当用例涉及 A 设备账号发起交易、B 设备账号接受交易（支持 Android 真机/模拟器与 iOS 真机/模拟器任意 16 种有序组合）时，**严禁使用 `run-suite --serials` 拼接**，改用 `local_device.py run-scenario --approval ./approval.json --cases ./cases.json --scenario ./scenarios/SC-001/scenario.json --bindings ~/.config/mobile-app-agent/bindings.local.json --out ./artifacts/SC-001`（遵守 `scenario-launch-v1`、`write_once` 全局 SQLite 防重与 `payment_policy.mode: "none"` 护栏）。
5. **阶段五 · 离线报告（`$app-test-report`）**：
   - 直接用 `run-suite` 产出的 `manifest.json` 或 `run-scenario` 产出的 `scenario-manifest.json`（`schema: scenario-report-v1`）渲染交付件：
     ```bash
     python3 "$SKILL_ROOT/../app-test-report/scripts/build_report.py" ./artifacts/suite-01/manifest.json --output-dir ./qa-report
     ```
   - 汇报覆盖率、严格通过率、真实缺陷与待确认缺陷、未测/手工边界，以及 `cases.md`、`cases-xmind.md`、`report.html`、`report.json` 与截图路径。
