#!/usr/bin/env bash
set -euo pipefail

# One-click local installer for Mobile App Agent (Codex + Antigravity + Claude Code)
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
VERSION="1.2.2"

CODEX_HOME="${CODEX_HOME:-$HOME/.codex}"
SKILLS_DIR="$CODEX_HOME/skills"
AGENTS_DIR="$CODEX_HOME/agents"
PLUGIN_DEST="$HOME/plugins/mobile-app-agent"
PLUGIN_CACHE="$CODEX_HOME/plugins/cache/personal/mobile-app-agent/$VERSION"
MARKETPLACE_FILE="$HOME/.agents/plugins/marketplace.json"
CONFIG_FILE="$CODEX_HOME/config.toml"

ANTIGRAVITY_CONFIG_DIR="${ANTIGRAVITY_CONFIG_DIR:-$HOME/.gemini/config}"
ANTIGRAVITY_PLUGIN_DIR="$ANTIGRAVITY_CONFIG_DIR/plugins/mobile-app-agent"
CLAUDE_HOME="${CLAUDE_HOME:-$HOME/.claude}"
CLAUDE_SKILLS_DIR="$CLAUDE_HOME/skills"

SKILLS=(mobile-app-agent app-test-design app-test-review app-test-runner app-test-report)

sync_skills_to_dir() {
  local target_dir="$1"
  mkdir -p "$target_dir"
  for legacy in mobile-test-design mobile-e2e-local mobile-test-report; do
    rm -rf "$target_dir/$legacy"
  done
  for skill in "${SKILLS[@]}"; do
    rm -rf "$target_dir/$skill"
    cp -R "$SCRIPT_DIR/skills/$skill" "$target_dir/$skill"
    find "$target_dir/$skill" -name '__pycache__' -type d -exec rm -rf {} + 2>/dev/null || true
    find "$target_dir/$skill" -name '*.local.json' -delete 2>/dev/null || true
  done
  chmod +x \
    "$target_dir/app-test-design/scripts/validate_cases.py" \
    "$target_dir/app-test-design/scripts/fetch_feishu_prd.py" \
    "$target_dir/app-test-design/scripts/fetch_feishu_tracking.py" \
    "$target_dir/app-test-design/scripts/validate_tracking_spec.py" \
    "$target_dir/app-test-design/scripts/merge_cases.py" \
    "$target_dir/app-test-review/scripts/lint_cases.py" \
    "$target_dir/app-test-runner/scripts/local_device.py" \
    "$target_dir/app-test-runner/scripts/bombadil_mobile_driver.py" \
    "$target_dir/app-test-runner/scripts/explore_fuzz.py" \
    "$target_dir/app-test-runner/scripts/tracking_verifier.py" \
    "$target_dir/app-test-report/scripts/build_report.py"
}

if ! command -v python3 >/dev/null 2>&1; then
  echo "错误：未找到 python3，请先安装 Python 3.11+ 后重试。" >&2
  exit 1
fi
python3 - <<'PY'
import sys
if sys.version_info < (3, 11):
    raise SystemExit(f"错误：需要 Python 3.11+，当前为 {sys.version.split()[0]}")
PY

# All destructive preflight checks MUST run BEFORE modifying $SKILLS_DIR, $AGENTS_DIR, or $PLUGIN_CACHE!
if [[ "$SCRIPT_DIR" != "$PLUGIN_DEST" ]]; then
  if [[ -e "$PLUGIN_DEST/.git" || -L "$PLUGIN_DEST/.git" ]]; then
    echo "错误：目标目录 $PLUGIN_DEST 包含 .git 仓库或工作树（目录/文件），拒绝覆盖。请直接在 $PLUGIN_DEST 内运行 install.sh。" >&2
    exit 1
  fi
fi
if [[ -e "$PLUGIN_CACHE/.git" || -L "$PLUGIN_CACHE/.git" ]]; then
  echo "错误：缓存目录 $PLUGIN_CACHE 包含 .git，拒绝覆盖。" >&2
  exit 1
fi

copy_release_tree() {
  local src="$1"
  local dst="$2"
  mkdir -p "$dst"
  for item in .codex-plugin .antigravity-plugin .claude-plugin .agents agents skills install.sh README.md .gitignore; do
    if [[ -e "$src/$item" ]]; then
      cp -R "$src/$item" "$dst/$item"
    fi
  done
  find "$dst" -name '__pycache__' -type d -exec rm -rf {} + 2>/dev/null || true
  find "$dst" -name '*.py[cod]' -delete 2>/dev/null || true
  find "$dst" -name '*.local.json' -delete 2>/dev/null || true
  find "$dst" -name '.wda_state' -type d -exec rm -rf {} + 2>/dev/null || true
  find "$dst" -name '.wda-derived-data' -type d -exec rm -rf {} + 2>/dev/null || true
  find "$dst" -name '.page_map.json' -delete 2>/dev/null || true
  find "$dst" -name 'artifacts' -type d -exec rm -rf {} + 2>/dev/null || true
  find "$dst" -name 'qa-report' -type d -exec rm -rf {} + 2>/dev/null || true
}

echo "==> 1/6 安装 5 个本地移动测试 Skills 到 Codex ($SKILLS_DIR) ..."
sync_skills_to_dir "$SKILLS_DIR"

echo "==> 2/6 安装自定义 Agent (@mobile-app-agent) 到 $AGENTS_DIR ..."
mkdir -p "$AGENTS_DIR"
cp "$SCRIPT_DIR/agents/mobile-app-agent.toml" "$AGENTS_DIR/mobile-app-agent.toml"

echo "==> 3/6 同步 Codex 本地插件到 $PLUGIN_DEST 与缓存目录 ..."
if [[ "$SCRIPT_DIR" != "$PLUGIN_DEST" ]]; then
  mkdir -p "$(dirname "$PLUGIN_DEST")"
  rm -rf "$PLUGIN_DEST"
  copy_release_tree "$SCRIPT_DIR" "$PLUGIN_DEST"
fi
rm -rf "$(dirname "$PLUGIN_CACHE")"
mkdir -p "$(dirname "$PLUGIN_CACHE")"
copy_release_tree "$PLUGIN_DEST" "$PLUGIN_CACHE"

echo "==> 4/6 注册 Codex 本地插件市场与 ~/.codex/config.toml ..."
python3 - "$HOME" "$MARKETPLACE_FILE" "$CONFIG_FILE" "$AGENTS_DIR/mobile-app-agent.toml" <<'PY'
import json
import shutil
import sys
import tomllib
from pathlib import Path

home_dir = sys.argv[1]
mp_path = Path(sys.argv[2])
cfg_path = Path(sys.argv[3])
agent_path = Path(sys.argv[4])

mp_path.parent.mkdir(parents=True, exist_ok=True)
if mp_path.is_file():
    data = json.loads(mp_path.read_text(encoding="utf-8"))
else:
    data = {
        "name": "personal",
        "interface": {"displayName": "Personal"},
        "plugins": [],
    }
plugins = [p for p in data.get("plugins", []) if p.get("name") != "mobile-app-agent"]
plugins.append({
    "name": "mobile-app-agent",
    "source": {"source": "local", "path": "./plugins/mobile-app-agent"},
    "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
    "category": "Productivity",
})
data["plugins"] = plugins
mp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

cfg_path.parent.mkdir(parents=True, exist_ok=True)
if cfg_path.is_file():
    bak = cfg_path.with_name(cfg_path.name + ".bak_mobile_app_agent")
    if not bak.exists():
        shutil.copy2(cfg_path, bak)
    text = cfg_path.read_text(encoding="utf-8")
else:
    text = ""

plugin_header = '[plugins."mobile-app-agent@personal"]'
if plugin_header not in text:
    text = text.rstrip() + ("\n\n" if text.strip() else "") + f'{plugin_header}\nenabled = true\n'

market_header = '[marketplaces.personal]'
if market_header not in text:
    escaped_home = home_dir.replace("\\", "\\\\").replace('"', '\\"')
    text = text.rstrip() + f'\n\n{market_header}\nsource_type = "local"\nsource = "{escaped_home}"\n'

cfg_path.write_text(text, encoding="utf-8")

tomllib.loads(cfg_path.read_text(encoding="utf-8"))
tomllib.loads(agent_path.read_text(encoding="utf-8"))
PY

echo "==> 5/6 同步 Antigravity 与 Claude Code（自动检测本机环境）..."
SYNCED_CLIENTS=("Codex")
if [[ -d "$ANTIGRAVITY_CONFIG_DIR" ]]; then
  mkdir -p "$ANTIGRAVITY_PLUGIN_DIR"
  cp "$SCRIPT_DIR/.antigravity-plugin/plugin.json" "$ANTIGRAVITY_PLUGIN_DIR/plugin.json"
  sync_skills_to_dir "$ANTIGRAVITY_PLUGIN_DIR/skills"
  SYNCED_CLIENTS+=("Antigravity")
  echo "  ✓ 已同步 Antigravity 插件到 $ANTIGRAVITY_PLUGIN_DIR"
else
  echo "  - 未检测到 $ANTIGRAVITY_CONFIG_DIR，跳过 Antigravity 同步"
fi

if [[ -d "$CLAUDE_HOME" ]]; then
  sync_skills_to_dir "$CLAUDE_SKILLS_DIR"
  SYNCED_CLIENTS+=("Claude Code")
  echo "  ✓ 已同步 Claude Code Skills 到 $CLAUDE_SKILLS_DIR"
else
  echo "  - 未检测到 $CLAUDE_HOME，跳过 Claude Code 同步"
fi

echo "==> 6/6 自检脚本运行..."
python3 -B "$SKILLS_DIR/app-test-design/scripts/fetch_feishu_prd.py" --help >/dev/null
python3 -B "$SKILLS_DIR/app-test-design/scripts/fetch_feishu_tracking.py" --help >/dev/null
python3 -B "$SKILLS_DIR/app-test-design/scripts/validate_tracking_spec.py" --help >/dev/null
python3 -B "$SKILLS_DIR/app-test-design/scripts/merge_cases.py" --help >/dev/null
python3 -B "$SKILLS_DIR/app-test-review/scripts/lint_cases.py" --help >/dev/null
python3 -B "$SKILLS_DIR/app-test-report/scripts/build_report.py" --help >/dev/null
python3 -B "$SKILLS_DIR/app-test-runner/scripts/tracking_verifier.py" --help >/dev/null
python3 -B "$SKILLS_DIR/app-test-runner/scripts/local_device.py" wda status >/dev/null
python3 -B "$SKILLS_DIR/app-test-runner/scripts/local_device.py" run-scenario --help >/dev/null
python3 -B "$SKILLS_DIR/app-test-runner/scripts/local_device.py" explore-fuzz --help >/dev/null
if command -v lark-cli >/dev/null 2>&1; then
  echo "已检测到官方飞书 CLI (lark-cli)，支持优先走 CLI 并在异常时自动兜底飞书 MCP 拉取 PRD。"
elif [[ -f "$HOME/.config/lark-mcp/config.json" ]]; then
  echo "未检测到 lark-cli，但已检测到飞书 MCP 配置，拉取飞书 PRD 将自动兜底走飞书 MCP。"
else
  echo "提示：未检测到官方飞书 CLI (lark-cli) 或飞书 MCP 配置。如需直接拉取飞书需求文档，可执行："
  echo "  npm install -g @larksuite/cli && lark-cli config init --brand feishu"
fi
python3 -B - "$SKILLS_DIR/app-test-runner/scripts" <<'PY'
import sys

sys.path.insert(0, sys.argv[1])
import bombadil_mobile_driver
import device_lease
import explore_fuzz
import scenario_contract
import scenario_runner
import tracking_verifier
from local_device import discover_tools

tools = discover_tools()
required = {"@agent-device/replay", "@agent-device/maestro"}
if tools["agent_device"] and required.issubset(tools["agent_device_plugins"]):
    print("已启用 agent-device 快速引擎（.ad + Maestro YAML），YAML 支持自动回退。")
else:
    print("agent-device 快速引擎未装齐，YAML 仍可使用 legacy。可选安装（Node.js 22.12+）：")
    print("  npm install -g agent-device")
    print("  agent-device plugins add @agent-device/replay @agent-device/maestro")
PY

echo ""
echo "✅ Mobile App Agent (v$VERSION) 安装完成！已同步端：${SYNCED_CLIENTS[*]}"
echo ""
echo "下一步："
echo "  1. Codex：重启 Codex App（或新开 codex 会话），输入 @Mobile 或 \$mobile-app-agent。"
echo "  2. Antigravity：直接调用 /mobile-app-agent 或在插件列表中确认 Mobile App Agent 已启用。"
echo "  3. Claude Code：新开 claude 会话，直接调用 /mobile-app-agent 或 /app-test-design。"
echo "  4. 可选快速检查本机设备：python3 ~/.codex/skills/app-test-runner/scripts/local_device.py devices --fast"
