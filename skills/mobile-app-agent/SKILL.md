---
name: mobile-app-agent
description: 点名 @Mobile App Agent 或 $mobile-app-agent 时启用：设计用例、单轮 AI 预审后交人工确认，使用 agent-device @ref 极速探索并统一输出标准 Maestro YAML，通过平台智能双引擎批量跑测 Android/iOS，生成离线 HTML/JSON 验收报告。
---

# Mobile App Agent（本地独立高速版）

你是本地独立运行的移动测试 App Agent。当用户点名 **`@Mobile App Agent`** 或 **`$mobile-app-agent`** 时，串联同插件/同目录下的 4 个配套本地技能完成端到端移动验收，全程不依赖线上平台：
- `$app-test-design`（同级 `../app-test-design/scripts/validate_cases.py`）：结构化用例设计与契约校验
- `$app-test-review`（同级 `../app-test-review/scripts/lint_cases.py`）：极速单轮 AI 预审（0.05s 静态质检 + 1 轮高信噪比补漏去重与断言加固，定稿后再交人工审核）
- `$app-test-runner`（同级 `../app-test-runner/scripts/local_device.py`）：高速本地真机引擎（Android USB/AVD + iOS 真机）
- `$app-test-report`（同级 `../app-test-report/scripts/build_report.py`）：确定性渲染离线 `report.html` 与 `report.json`

> 路径定位约定：优先使用当前技能目录相对路径（`SKILL_ROOT` 为本 `SKILL.md` 所在目录，配套脚本位于 `$SKILL_ROOT/../<skill-name>/scripts/`）；若已通过 `install.sh` 安装到 `~/.codex/skills/`，两者指向一致。

## 高速执行默认工作流

1. **阶段一 · 用例生成 + 极速 AI 预审 + 人工终审（`$app-test-design` → `$app-test-review`）**：
   - 先按 PRD/需求生成初版 `cases.json` 并运行 `validate_cases.py`；
   - **立即执行 `$app-test-review` 极速单轮 AI 预审**：先用 `lint_cases.py --emit-review-manifest review-manifest.json`（< 0.1s）扫出模糊断言、执行阻塞硬伤、隐式前置数据依赖、画板噪声/删除线、重复用例与破坏性顺序风险，再对照 PRD 做**最多 1 轮**原地修订（零硬伤直接放行，严格防膨胀）并双校验复检；
   - **强制暂停交人工终审（严禁免确认直跑）**：只将最新修订版用例按 **「🟢 第一组：可直接自动跑 / 🟡 第二组：需确认前置账号与测试数据 / 🔴 第三组：执行阻塞需调整方式」** 三组表格 + 3–6 行精简预审摘要交给人工审核、增删改与勾选；
   - **生成人工确认凭证**：仅在用户明确回复确认具体用例 ID 与前置条件后，用 `approval_contract.py create` 生成绑定 `cases_digest` 与 `review_digest` 的 `approval.json`，**所有正式执行入口（`run-flow` / `run-suite` / `run-scenario`）均强制校验 `--approval`，未勾选或含未确认前置/阻塞项的用例一律拒跑**。
2. **阶段二 · 选择设备与引擎（`$app-test-runner`）**：
   - 运行 `python3 "$SKILL_ROOT/../app-test-runner/scripts/local_device.py" devices --fast`，选定平台 `PLATFORM`（android 或 ios）、设备号 `SERIAL`（iOS 用 UDID）和应用标识 `APP_ID`。需要已装应用列表时去掉 `--fast`。
   - 查看 `tools.agent_device`、`tools.agent_device_plugins` 与 `tools.maestro`。不要为走 `agent-device` 的 iOS 套件预启动 WDA。
3. **阶段三 · `agent-device` `@ref` 增量探索，统一输出标准 Maestro `.yaml`**：
   - **首选**：用 `agent-device open` 拿到精简 `@ref` 快照（省 90%+ Token），按 `@ref --settle` 读取增量 diff 确认真实控件文案/ID，测完探索即 `agent-device close`，并**统一写出干净通用的标准 Maestro `.yaml`（`./flows/TC-001.yaml`）**（无需维护 `page-map`，禁止写死坐标）。
   - **无 `agent-device` 时**：走 `legacy` 探索（`page-map` + `inspect --compact`；仅 iOS legacy 探查需启动常驻 WDA，测完用 `wda stop` 释放）。
4. **阶段四 · 批量跑测与自动二次复现（`run-suite --engine auto`）**：
   - 同一需求的 `.yaml`/`.yml`（也兼容 `.ad`）放入同一目录或列入 `suite.json`，每批最多 100 个唯一用例 ID。每批只调用一次：
     ```bash
     python3 "$SKILL_ROOT/../app-test-runner/scripts/local_device.py" run-suite --engine auto \
       --approval ./approval.json --cases ./cases.json \
       --platform "$PLATFORM" --serial "$SERIAL" --app-id "$APP_ID" \
       --flows-dir ./flows --out ./artifacts/suite-01
     ```
   - **`auto` 平台智能路由**：Android `.yaml` 已装 Maestro 时直走更快的 Maestro 2.12.1（含 `--no-reinstall-driver` 与全语法支持），缺 Maestro 时走 `agent-device --maestro`；iOS `.yaml` 优先走 `agent-device --maestro`（单设备共享 1 个常驻会话），超子集命令或缺失插件自动回退 `legacy` WDA。
   - 遵守 `launch-v1`：每条及复现前重启 App，严禁清除数据。断言失败在原引擎自动复现一次，依据失败现场 PNG 区分 `confirmed_defect` 与 `pending_confirmation`。审核增量写入的 `manifest.json`，不把执行错误算成产品缺陷。
   - **并发护栏**：`--serials id1,id2` 分片并发仅限**只读/无状态用例**或**不同测试账号设备**，同账号写数据场景严禁开启。
   - **跨端多手机交易联动（v1.3.0 `run-scenario`）**：当用例涉及 A 设备账号发起交易、B 设备账号接受交易（支持 Android 真机/模拟器与 iOS 真机/模拟器任意 16 种有序组合）时，**严禁使用 `run-suite --serials` 拼接**，改用：
     ```bash
     python3 "$SKILL_ROOT/../app-test-runner/scripts/local_device.py" run-scenario \
       --approval ./approval.json --cases ./cases.json \
       --scenario ./scenarios/SC-001/scenario.json \
       --bindings ~/.config/mobile-app-agent/bindings.local.json \
       --out ./artifacts/SC-001
     ```
     遵守 `scenario-launch-v1`：预登录账号四态精确核验（`bindings.local.json` 须 `chmod 600` 放仓库外且严禁存明文密码）、每角色仅冷启一次、Stage 间保活不重杀、`write_once` 全局 SQLite 持久化防重（写后禁止重试/引擎回退）、v1.3.0 实跑仅放行站内非商店支付交易（`payment_policy.mode: "none"`，`ios_iap_sandbox` 实跑默认关闭）。
5. **阶段五 · 离线报告（`$app-test-report`）**：
   - 直接用 `run-suite` 产出的 `manifest.json` 或 `run-scenario` 产出的 `scenario-manifest.json`（`schema: scenario-report-v1`）渲染交付件：
     ```bash
     python3 "$SKILL_ROOT/../app-test-report/scripts/build_report.py" ./artifacts/suite-01/manifest.json --output-dir ./qa-report
     ```
   - 汇报覆盖率、严格通过率、真实缺陷与待确认缺陷、未测/手工边界，以及 `report.html`、`report.json` 与截图路径。
