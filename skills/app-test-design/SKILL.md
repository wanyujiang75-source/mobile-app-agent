---
name: app-test-design
description: Local mobile test case design, two-stage test-point planning, contract validation, and deterministic Markdown/XMind-outline export for Codex. Use when turning a PRD or feature requirement into structured, observable P0/P1/P2 mobile test cases (cases.json) with auto/manual classification before running device tests.
---

# 移动测试用例设计（v1.3.2 · 两阶段分层与同源评审导出）

将输入需求（PRD、飞书/Figma 或明确代码变更）转化为**覆盖立体（P0/P1/P2 均衡）、可追溯、可直接转化自动化执行**的结构化测试用例。

## 一、先确定生成档位

| 档位（`profile`） | 适用场景 | 覆盖策略 |
| --- | --- | --- |
| **`regular`（默认）** | 常规测试验收、发给同事体验/评审、完整需求回归 | 覆盖 **P0 + P1 + P2** 完整金字塔（参考比例 **P0 ≈ 25%–35% / P1 ≈ 40%–50% / P2 ≈ 20%–30%**）；按真实风险自然展开，不设硬性条数凑数，拒绝无意义笛卡尔积 |
| **`smoke`** | 用户明确要求「只要冒烟 / 提测准入 / 快速验证」 | 聚焦核心 **P0 + 关键 P1** 主干闭环与高危拦截项，不展开低频兼容/长尾 P2 |

> **生成与执行解耦**：常规场景下请产出完整专业的 P0/P1/P2 用例供人工评审沉淀，**不要为了省真机时间而在设计阶段砍掉 P1/P2**；执行阶段可通过人工勾选按优先级分批跑测（默认推荐先跑 P0+P1 `ready`，P2 按需）。

## 二、轻量两阶段设计法（防遗漏、防只写正向 P0）

### 阶段 A · 功能点与测试点规划（可落盘 `test-plan.json`）
写 `cases.json` 之前，先梳理全部受影响功能点（`F001..Fn`）与测试点（`TP001..TPn`），并对照以下两个检查表逐项扫描（检查维度不是必须凑齐的配额，无相关风险则跳过）：

1. **五大测试设计方法**：等价类划分、边界值分析（0/1/上限/首尾页越界）、决策表（多开关/筛选/配置组合）、状态转换（冷启/切页/多选进出/已读去重）、错误推测（历史遗留键/废弃路由/空引用/并发连点）。
2. **移动端 6 维压力清单**：
   - **P0 核心主干**：需求核心闭环、关键入口新增/移除/留存主断言；
   - **P1 高危异常与边界**：空态、临界容量（少于/等于/多于）、非法输入、不同入口（新增/编辑/重入/中途取消）、状态互斥与关联页回归、权限拒绝；
   - **P1 持久化与恢复**：`launch-v1` 杀进程冷启持久化、多账号切换隔离；
   - **P2 环境与中断**：弱网/断网报错与恢复（失败不假报成功）、连续快速点击防重、长列表滚动/吸顶/安全区与字号缩放、辅助入口隔离；
   - **P2 / `manual` 专项兜底**：旧版覆盖升级迁移、本地历史缓存/路由验证、网络抓包/接口契约、GA 埋点、远程配置切换、多语言排版。
3. **防臆造与待确认歧义（`open_questions`）**：
   - 严禁编造 PRD 未定义的错误文案、超时秒数、默认阈值、保存交互或落地页；
   - 将文档未写死的歧义明确写入 `test-plan.json` 的 `open_questions`（待确认事项），对应步骤只验证已知不变量（不崩溃、不丢数据、不串状态、不假成功），具体控件名/手势留待 `$app-test-runner` 的 `agent-device @ref` 实机探索校准。

### 阶段 B · 展开为严格 6 字段 `cases.json`

`cases.json` 为 JSON 数组（1–100 条），每条**严格保持 6 字段契约**（不允许额外字段，确保与执行器和报告器 100% 兼容）：

| 字段 | 约束 |
| --- | --- |
| `id` | 唯一稳定标识（字母/数字/`_`/`-`，1–64 字符，如 `TC-001`） |
| `title` | 一句话测试目的（≤ 120 字符） |
| `priority` | `P0`、`P1`、`P2` 或 `P3` |
| `mode` | `auto` 或 `manual` |
| `requirement_ids` | 覆盖的输入需求 ID 非空数组（如 `["REQ-001"]`） |
| `steps` | 按执行顺序排列的对象数组（1–30 步），每步含 `action` 和 `expected`（各 ≤ 500 字符） |

### 自动化转化与防污染硬约定
1. **`auto` 与 `manual` 精准划分**：
   - **`auto`**：单设备 App 内可直接操作并可观测断言的场景（常规交互、慢网等待、长页滚动、`launch-v1` 杀进程冷启持久化、断网/飞行模式、横竖屏）。
   - **`manual`**：真实支付扣费、验证码/生物识别、真实相机实物拍摄、系统通知栏 Push/桌面小组件、第三方外部授权、旧版覆盖安装、Charles/Proxyman 抓包、埋点后台/数据库核验、多语言/主观视觉走查，以及未关联 `scenario.json` 的多端切号/双机协同。
2. **前置条件显式化**：若用例依赖账号状态、特定列表或测试数据，在 `steps[0].action` 开头简明写出前置条件（如 `[前置: 已登录测试账号且库存含测试卡]`）。
3. **改态 `auto` 用例强制单条自恢复**：凡修改账号数据/偏好的 `auto` 用例，**必须在本条用例末尾包含恢复原值操作与断言**（禁止指望“套件最后一条集中清理”，因选跑/分片/中断会跳过清理）；无法安全自恢复或不可逆的改态（如全部清空、退出登录）归入 `needs_confirmation`（独立测试账号）或 `manual`。

## 三、契约校验与评审视图导出

写出 `cases.json`（及可选 `test-plan.json`）后，运行契约校验，并交由 `$app-test-review` 预审，再导出给人评审的同源 `cases.md` 与 `cases-xmind.md`（XMind 通过「文件 → 导入 → Markdown」直接导入）：

```bash
# 1. 严格 6 字段契约校验
python3 <本技能目录>/scripts/validate_cases.py cases.json --requirement-id REQ-001

# 2. 经 $app-test-review 产出 review-manifest.json 后，导出同源评审文档与 XMind 大纲
python3 <本技能目录>/scripts/export_review_docs.py cases.json \
  --review review-manifest.json \
  --plan test-plan.json \
  --out-md cases.md \
  --out-xmind-md cases-xmind.md
```
