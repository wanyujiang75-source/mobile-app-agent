#!/usr/bin/env python3
"""Standalone high-speed Android & iOS real-device/simulator CLI for Codex app-test-runner.

Subcommands:
  devices      - Concurrently discover Android (USB/AVD) & iOS (physical/simulator) devices (--platform, --serial, --fast).
  wda          - Manage persistent WebDriverAgent daemon (start / status / stop) with test-without-building cache.
  inspect      - Capture live UI tree XML, optional --compact filtered nodes (preserving unlabeled clickables), & PNG.
  page-map     - Manage local (app_id, app_build)-scoped selector cache (get / put / clear).
  run-flow     - Run one launch-v1 native .ad or Maestro YAML flow with 2nd-attempt reproduction.
  run-suite    - Reuse one agent-device session per device, with automatic legacy YAML fallback.
  run-scenario - Run a cross-device multi-account stateful trade scenario (scenario-launch-v1).
  explore-fuzz - Run Bombadil LTL property-based autonomous exploration & shrinking on Android/iOS.
"""

import argparse
import base64
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4
import xml.etree.ElementTree as ET

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from device_lease import (
    DeviceLeaseError,
    acquire_leases,
    device_resource_key,
    is_resource_locked,
    wda_build_resource_key,
)
from ios_probe import (
    check_ios_app_installed,
    check_wda_url,
    discover_signing_identities,
    discover_wda_project,
    list_all_ios_devices,
    list_ios_apps,
    list_ios_devices,
    list_ios_simulator_apps,
    validate_wda_url,
)
from explore_fuzz import find_bombadil_bin, run_explore_fuzz
from scenario_contract import ScenarioContractError, is_scenario_stage_flow, load_and_validate_scenario
from scenario_runner import RoleRuntime, run_scenario
from tracking_verifier import (
    TrackingSessionCollector,
    load_thinkingdata_credentials,
    reconcile_with_thinkingdata_openapi,
    validate_tracking_spec,
    verify_tracking_events,
)

SKILL_ROOT = SCRIPT_DIR.parent
# Use the same evidence checks as the offline renderer bundled with this plugin.
sys.path.insert(0, str(SKILL_ROOT.parent / "app-test-report" / "scripts"))
from build_report import (
    MAX_MANIFEST_BYTES,
    MAX_REPORT_CASES,
    MAX_SCREENSHOT_BYTES,
    atomic_write,
    identifier,
    png_details,
)

WDA_STATE_DIR = SKILL_ROOT / ".wda_state"
WDA_DERIVED_ROOT = SKILL_ROOT / ".wda-derived-data"
PAGE_MAP_PATH = SKILL_ROOT / ".page_map.json"
DEFAULT_WDA_IDLE_SECONDS = 1800

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
ELEMENT_KEY = "element-6066-11e4-a52e-4f735466cecf"
SERVER_URL_RE = re.compile(r"ServerURLHere->(http://[^<\s]+)<-ServerURLEnd")
CLEAR_STATE_RE = re.compile(
    r"""(?:^|[{,])[ \t]*['"]?clearState['"]?\s*:\s*['"]?true\b|"""
    r"""^[ \t]*-[ \t]+(?:\{[ \t]*)?['"]?clearState['"]?(?=[:\s]|$)|"""
    r"""^[ \t]*(?:agent-device[ \t]+)?clearstate\b(?![ \t]*:)""",
    re.I | re.M,
)
LEGACY_COMMAND_RE = re.compile(
    r"""^[ \t]*-[ \t]+(?:\{[ \t]*)?['"]?(?:setAirplaneMode|toggleAirplaneMode|setOrientation|setDarkMode|"""
    r"""toggleDarkMode|assertDarkMode|assertLightMode|setLocation|travel|addMedia|clearKeychain)['"]?"""
    r"(?=[ \t]*(?:$|:|#))", re.M,
)
UNSUPPORTED_RE = re.compile(
    r"unsupported[ _-](?:maestro[ _-])?(?:operation|command|field)|unknown[ _-]command|plugin[ _-]not[ _-]installed", re.I
)
ASSERTION_RE = re.compile(
    r"assertion|assert(?:Not)?Visible|assertTrue|assert[ _-]failed|not[ _-]visible|element[ _-]not[ _-]found"
    r"|wait[ _-]deadline[ _-]exceeded|wait timed out|maestro[ _-]test[ _-]failure|(?:not )?visible condition did not match",
    re.I,
)
ANDROID_WARNING_RE = re.compile(
    r"^\s*Warning:\s*Element not found|Tap on \(Optional\).*\bWARNED\b|^\s*WARNED\b", re.I
)
DIAGNOSIS_NOISE_RE = re.compile(
    r"^\s*(?:Possible causes:|- Element selector|- Element may be|- This could be a real regression"
    r"|==== Debug output|Assertion '.*' failed\. Check the UI hierarchy)",
    re.I,
)
DIAGNOSIS_PATTERNS = {
    "script_syntax": r"Parsing Failed|unsupported WDA (?:syntax|command|inline fields|flow hooks)"
                     r"|no executable WDA steps|launch-v1 requires clearState: false|missing WDA argument",
    "evidence_missing": r"No attributable .* screenshot",
    "transient_infra": r"io\.grpc\.StatusRuntimeException|(?-i:\bUNAVAILABLE\b)"
                       r"|Command failed \((?:tcp:|host:transport:)|device '.*' not found|adb server"
                       r"|unable to connect|WDA request .* failed|WDA error:|DEVICE_IN_USE|SESSION_NOT_FOUND"
                       r"|session.*lost|No space left",
    "timeout_unknown": r"command timed out|TimeoutExpired",
    "business_assertion": r"Assertion is false|Assertion '.*' failed|Assert that .* FAILED\b"
                          r"|FAIL assertVisible|FAIL assertNotVisible|wait[ _-]deadline[ _-]exceeded"
                          r"|wait timed out|maestro[ _-]test[ _-]failure|(?:not )?visible condition did not match"
                          r"|is not visible|is visible\.\.\. FAILED",
    "locator_or_interaction": r"Tap on (?!\s*\(Optional\)).* FAILED\b|FAIL tapOn target missing"
                              r"|FAIL inputText|(?:Scroll|Input text).* FAILED\b|Element not found|element_not_found",
}
DIAGNOSIS_KINDS = frozenset((*DIAGNOSIS_PATTERNS, "unknown"))


def _diagnose_failure(status: str, log: str) -> str:
    if status == "passed":
        return ""
    lines = [
        line for line in log.splitlines()
        if not ANDROID_WARNING_RE.search(line) and not DIAGNOSIS_NOISE_RE.search(line)
    ]
    for kind, pattern in DIAGNOSIS_PATTERNS.items():
        if any(re.search(pattern, line, re.I) for line in lines):
            return kind
    return "unknown"


FLOW_SUFFIXES = {".ad", ".yaml", ".yml"}
MAESTRO_DRIVERS = ("dev.mobile.maestro.test", "dev.mobile.maestro")
DRIVER_INSTALL_DENIED = re.compile(
    r"INSTALL_FAILED_USER_RESTRICTED|INSTALL_CANCEL(?:ED|LED)_BY_USER"
    r"|dev\.mobile\.maestro(?:\.test)?\s+was not installed|failed to install[^\n]*maestro",
    re.I,
)
ENGINES = ("auto", "agent-device", "legacy")
FOREGROUND_RE = re.compile(
    r"(?:topResumedActivity|mResumedActivity|mCurrentFocus)[^\n]*?\b([A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+)/"
)
PKG_VER_RE = re.compile(r"^package:([A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+)\s+versionCode:([0-9]+)\r?$", re.M)
IGNORED_ANDROID_PKGS = {
    "com.android.systemui", "com.android.launcher", "com.android.launcher3",
    "com.google.android.apps.nexuslauncher", "com.android.settings",
    "com.android.permissioncontroller", "com.google.android.permissioncontroller",
}
STEP_RE = re.compile(r"- ([A-Za-z]+)(?::(?: (.+))?)?")
FIELD_RE = re.compile(r" {2,8}([A-Za-z]+): (.+)")
WDA_SELECTOR_FIELDS = {"id", "text", "index", "enabled", "selected", "focused", "checked"}
WDA_STEP_FIELDS = {
    "tapOn": WDA_SELECTOR_FIELDS | {"optional"},
    "assertVisible": WDA_SELECTOR_FIELDS,
    "assertNotVisible": WDA_SELECTOR_FIELDS,
    "inputText": {"text"},
    "launchApp": {"clearState"},
    "hideKeyboard": set(),
    "waitForAnimationToEnd": set(),
}
IOS_INTERACTIVE_TYPES = {
    "XCUIElementTypeButton", "XCUIElementTypeCell", "XCUIElementTypeTextField",
    "XCUIElementTypeSecureTextField", "XCUIElementTypeSearchField", "XCUIElementTypeSwitch",
    "XCUIElementTypeTab", "XCUIElementTypeLink", "XCUIElementTypeSegmentedControl",
}


@dataclass
class CmdOut:
    code: int
    stdout: str
    stderr: str


def run_text(args: list[str], timeout: float = 15.0) -> CmdOut:
    try:
        proc = subprocess.run(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
            text=True,
            errors="replace",
        )
        return CmdOut(proc.returncode, proc.stdout, proc.stderr)
    except subprocess.TimeoutExpired as exc:
        def tail(value):
            if isinstance(value, bytes):
                value = value.decode("utf-8", errors="replace")
            return (value or "")[-4000:]

        stderr = tail(exc.stderr)
        message = f"command timed out after {timeout}s"
        return CmdOut(124, tail(exc.stdout), f"{stderr}\n{message}" if stderr else message)
    except OSError as exc:
        return CmdOut(127, "", str(exc))


def find_bin(name: str, extra: list[Path] | None = None) -> str | None:
    candidates = []
    found = shutil.which(name)
    if found:
        candidates.append(Path(found))
    if extra:
        candidates.extend(extra)
    for item in candidates:
        p = item.expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return str(p.resolve())
    return None


def discover_agent_device_plugins() -> list[str]:
    """Read the local plugin registry without starting Node during device discovery."""
    state_dir = Path(
        os.environ.get("AGENT_DEVICE_STATE_DIR")
        or os.environ.get("AGENT_DEVICE_HOME")
        or "~/.agent-device"
    ).expanduser()
    try:
        data = json.loads((state_dir / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    plugins = data.get("plugins") if isinstance(data, dict) else None
    return sorted(plugins) if isinstance(plugins, dict) else []


def _find_agent_device() -> str | None:
    binary = find_bin("agent-device", [
        Path("/opt/homebrew/bin/agent-device"), Path("/usr/local/bin/agent-device"),
        Path.home() / ".npm-global/bin/agent-device",
    ])
    if not binary:
        return None
    # find_bin resolves npm symlinks. Ignore known-old npm installs without
    # invoking Node; standalone binaries and shims may not expose metadata.
    for parent in Path(binary).parents:
        if parent.name != "agent-device":
            continue
        try:
            package = json.loads((parent / "package.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(package, dict) and package.get("name") == "agent-device":
            version = re.match(r"^(\d+)\.(\d+)\.(\d+)", str(package.get("version", "")))
            if version and tuple(map(int, version.groups())) < (0, 22, 8):
                return None
            break
    return binary


def discover_tools() -> dict[str, str | list[str] | None]:
    home = Path.home()
    sdk_roots = [
        Path(os.environ[k]).expanduser()
        for k in ("ANDROID_HOME", "ANDROID_SDK_ROOT")
        if os.environ.get(k)
    ] + [home / "Library/Android/sdk", home / "Android/Sdk"]
    return {
        "agent_device": _find_agent_device(),
        "agent_device_plugins": discover_agent_device_plugins(),
        "adb": find_bin("adb", [r / "platform-tools/adb" for r in sdk_roots] + [Path("/opt/homebrew/bin/adb")]),
        "maestro": find_bin("maestro", [home / ".maestro/bin/maestro", Path("/opt/homebrew/bin/maestro")]),
        "bombadil": find_bombadil_bin(),
        "xcrun": find_bin("xcrun", [Path("/usr/bin/xcrun")]),
        "xcodebuild": find_bin("xcodebuild", [Path("/usr/bin/xcodebuild")]),
        "iproxy": find_bin("iproxy", [Path("/opt/homebrew/bin/iproxy"), Path("/usr/local/bin/iproxy")]),
        "wda_project": discover_wda_project(),
    }


def _xcode_version_tag(xcodebuild: str | None) -> str:
    if not xcodebuild:
        return "unknown"
    res = run_text([xcodebuild, "-version"], timeout=4.0)
    if res.code != 0:
        return "unknown"
    tokens = re.findall(r"[A-Za-z0-9.]+", res.stdout)
    return "-".join(tokens[:4])[:48] or "unknown"


def _pid_alive(pid: int | None) -> bool:
    if not isinstance(pid, int) or pid <= 1:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _kill_pid(pid: int | None) -> None:
    if not _pid_alive(pid):
        return
    assert pid is not None
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(os.getpgid(pid), sig)
        except OSError:
            try:
                os.kill(pid, sig)
            except OSError:
                return
        for _ in range(10):
            if not _pid_alive(pid):
                return
            time.sleep(0.15)


# ---------------------------------------------------------------------------
# Concurrent Device Discovery
# ---------------------------------------------------------------------------

def _probe_one_android(adb: str, serial: str, state: str, meta: dict[str, str], *, fast: bool) -> dict:
    kind = "emulator" if serial.startswith("emulator-") else "physical"
    entry: dict = {
        "platform": "android",
        "serial": serial,
        "state": state,
        "kind": kind,
        "device_kind": f"android-{kind}",
        "model": meta.get("model", "").replace("_", " ") or serial,
        "foreground_app": "",
        "maestro_driver_ready": False,
        "installed_apps": [],
    }
    if state != "device":
        return entry
    try:
        win = run_text([adb, "-s", serial, "shell", "dumpsys", "window", "displays"], timeout=4.0)
        for m in FOREGROUND_RE.finditer(win.stdout):
            if m.group(1) not in IGNORED_ANDROID_PKGS:
                entry["foreground_app"] = m.group(1)
                break
        drivers = inspect_android_maestro_drivers(adb, serial)
        entry["maestro_driver_ready"] = drivers["ok"] and drivers["enabled"] == set(MAESTRO_DRIVERS)
        if not drivers["ok"]:
            entry["probe_error"] = drivers["error"][:200]
        if not fast:
            pkgs = run_text([adb, "-s", serial, "shell", "pm", "list", "packages", "-3", "-e", "--show-versioncode"], timeout=5.0)
            apps = [
                {"app_id": m.group(1), "app_build": m.group(2)}
                for m in PKG_VER_RE.finditer(pkgs.stdout)
                if not m.group(1).startswith(("dev.mobile.maestro", "io.appium."))
            ]
            entry["installed_apps"] = sorted(apps, key=lambda x: x["app_id"])[:30]
    except Exception as exc:
        entry["probe_error"] = (entry.get("probe_error", "") + " " + str(exc)).strip()[:200]
    return entry


def _android_driver_packages(adb: str, serial: str, *, enabled_only: bool) -> set[str]:
    cmd = [adb, "-s", serial, "shell", "pm", "list", "packages"]
    if enabled_only:
        cmd.append("-e")
    res = run_text([*cmd, "--user", "0", "dev.mobile.maestro"], timeout=3.0)
    lines = {line.strip() for line in res.stdout.splitlines() if line.strip()}
    if res.code or (not lines and res.stderr.strip()) or any(not line.startswith("package:") for line in lines):
        detail = (res.stderr or res.stdout).strip() or f"exit {res.code}"
        raise RuntimeError(f"Cannot list {'enabled ' if enabled_only else ''}dev.mobile.maestro "
                           f"and dev.mobile.maestro.test for user 0 on {serial}: {detail[:500]}")
    return {pkg for pkg in MAESTRO_DRIVERS if f"package:{pkg}" in lines}


def inspect_android_maestro_drivers(adb: str, serial: str) -> dict:
    try:
        installed = _android_driver_packages(adb, serial, enabled_only=False)
        enabled = _android_driver_packages(adb, serial, enabled_only=True)
    except RuntimeError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "installed": installed, "enabled": enabled}


def android_maestro_driver_ready(adb: str, serial: str) -> bool:
    try:
        return _android_driver_packages(adb, serial, enabled_only=True) == set(MAESTRO_DRIVERS)
    except RuntimeError:
        return False


def list_android_devices(adb: str | None, *, serial_filter: str = "", fast: bool = False) -> list[dict]:
    if not adb:
        return []
    res = run_text([adb, "devices", "-l"], timeout=5.0)
    if res.code != 0:
        return []
    raw = []
    for line in res.stdout.splitlines():
        line = line.strip()
        if not line or line.startswith(("List of devices", "*")):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        if serial_filter and serial != serial_filter:
            continue
        meta = dict(tok.split(":", 1) for tok in parts[2:] if ":" in tok)
        raw.append((serial, state, meta))
    if not raw:
        return []
    with ThreadPoolExecutor(max_workers=min(4, len(raw))) as pool:
        return list(pool.map(lambda item: _probe_one_android(adb, *item, fast=fast), raw))


def _probe_one_ios(xcrun: str, dev: dict, *, fast: bool) -> dict:
    kind = str(dev.get("kind") or "physical")
    device_kind = str(dev.get("device_kind") or f"ios-{kind}")
    entry: dict = {
        "platform": "ios",
        "serial": dev["serial"],
        "kind": kind,
        "device_kind": device_kind,
        "label": dev["label"],
        "os_version": dev["os_version"],
        "transport": dev["transport"],
        "developer_mode": dev["developer_mode"],
        "ddi_available": dev["ddi_available"],
        "wda_daemon_url": "" if kind == "simulator" else active_wda_url_for(dev["serial"]),
        "wda_runners": [],
        "installed_apps": [],
    }
    if fast:
        return entry
    try:
        if kind == "simulator":
            apps = list_ios_simulator_apps(
                lambda args, timeout=6.0: run_text(args, timeout=min(timeout, 6.0)),
                xcrun,
                dev["serial"],
            )
            entry["installed_apps"] = apps[:30]
        else:
            apps, wda_runners = list_ios_apps(
                lambda args, timeout=6.0: run_text(args, timeout=min(timeout, 6.0)),
                xcrun,
                dev["serial"],
            )
            entry["wda_runners"] = wda_runners
            entry["installed_apps"] = apps[:30]
    except Exception as exc:
        entry["probe_error"] = str(exc)[:200]
    return entry


def cmd_devices(args) -> int:
    tools = discover_tools()
    platform = args.platform
    serial_filter = args.serial or ""
    fast = bool(args.fast)

    android: list[dict] = []
    ios: list[dict] = []
    signing: list[dict] = []

    if platform in ("all", "android"):
        android = list_android_devices(tools["adb"], serial_filter=serial_filter, fast=fast)

    if platform in ("all", "ios") and tools["xcrun"]:
        ios_raw = [
            d for d in list_all_ios_devices(run_text, tools["xcrun"])
            if d["state"] == "connected" and (not serial_filter or d["serial"] == serial_filter)
        ]
        if ios_raw:
            with ThreadPoolExecutor(max_workers=min(4, len(ios_raw))) as pool:
                ios = list(pool.map(lambda d: _probe_one_ios(tools["xcrun"], d, fast=fast), ios_raw))
        if not fast:
            signing = discover_signing_identities(run_text)

    print(json.dumps({
        "ok": True,
        "fast": fast,
        "tools": tools,
        "android_devices": android,
        "ios_devices": ios,
        "ios_signing_teams": signing,
    }, ensure_ascii=False, indent=2))
    return 0


# ---------------------------------------------------------------------------
# Persistent WDA Daemon Management (with test-without-building cache)
# ---------------------------------------------------------------------------

def _wda_state_file(udid: str) -> Path:
    WDA_STATE_DIR.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", udid)
    return WDA_STATE_DIR / f"{safe}.json"


def _load_wda_state(udid: str) -> dict | None:
    path = _wda_state_file(udid)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _save_wda_state(udid: str, data: dict) -> None:
    path = _wda_state_file(udid)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _cleanup_stale_wda(udid: str) -> None:
    state = _load_wda_state(udid)
    if not state:
        return
    _kill_pid(state.get("iproxy_pid"))
    _kill_pid(state.get("xcodebuild_pid"))
    _wda_state_file(udid).unlink(missing_ok=True)


def active_wda_url_for(udid: str) -> str:
    state = _load_wda_state(udid)
    if not state:
        return ""
    now = time.time()
    idle_limit = float(state.get("idle_timeout_s", DEFAULT_WDA_IDLE_SECONDS))
    last_used = float(state.get("last_used_at", state.get("started_at", 0)))
    if idle_limit > 0 and last_used and (now - last_used) > idle_limit:
        _cleanup_stale_wda(udid)
        return ""
    url = str(state.get("wda_url") or "")
    if url and _pid_alive(state.get("xcodebuild_pid")) and check_wda_url(url, timeout=1.0):
        state["last_used_at"] = now
        _save_wda_state(udid, state)
        return url
    return ""


def _find_cached_xctestrun(derived_dir: Path) -> Path | None:
    products = derived_dir / "Build" / "Products"
    if not products.is_dir():
        return None
    matches = sorted(products.glob("WebDriverAgentRunner_*.xctestrun"), key=lambda p: p.stat().st_mtime, reverse=True)
    return matches[0] if matches else None


def _spawn_wda_process(tools: dict, udid: str, team_id: str, wda_bundle_id: str, *, allow_cached: bool = True) -> dict:
    xb = tools.get("xcodebuild")
    proj = tools.get("wda_project")
    if not team_id:
        ids = discover_signing_identities(run_text)
        team_id = ids[0]["team_id"] if ids else ""
    if not xb or not proj or not team_id:
        raise RuntimeError("WDA not running and xcodebuild / WebDriverAgent.xcodeproj / Apple Team ID missing")

    xcode_ver = _xcode_version_tag(xb)
    cache_key = hashlib.sha256(f"{xcode_ver}|{team_id}|{wda_bundle_id}".encode()).hexdigest()[:16]
    derived_dir = WDA_DERIVED_ROOT / cache_key
    derived_dir.mkdir(parents=True, exist_ok=True)

    def launch_once(use_xctestrun: Path | None) -> tuple[subprocess.Popen, subprocess.Popen | None, str]:
        if use_xctestrun is not None:
            cmd = [
                xb, "test-without-building",
                "-xctestrun", str(use_xctestrun),
                "-destination", f"id={udid}",
                "-allowProvisioningUpdates",
            ]
        else:
            cmd = [
                xb, "test", "-project", proj, "-scheme", "WebDriverAgentRunner",
                "-destination", f"id={udid}", "-derivedDataPath", str(derived_dir),
                "IPHONEOS_DEPLOYMENT_TARGET=15.0", f"DEVELOPMENT_TEAM={team_id}",
                "CODE_SIGN_STYLE=Automatic", "CODE_SIGN_IDENTITY=Apple Development",
                f"PRODUCT_BUNDLE_IDENTIFIER={wda_bundle_id}", "-allowProvisioningUpdates",
            ]
        log_path = derived_dir / f"wda-{udid}.log"
        xb_proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True,
        )
        assert xb_proc.stdout is not None
        found = {"url": ""}
        errors: deque[str] = deque(maxlen=5)
        tail: deque[str] = deque(maxlen=25)
        ev = threading.Event()

        def watch():
            with open(log_path, "wb") as lf:
                for raw in xb_proc.stdout:
                    lf.write(raw)
                    lf.flush()
                    line = raw.decode("utf-8", errors="replace").strip()
                    tail.append(line[:300])
                    idx = line.lower().find("error:")
                    if idx >= 0:
                        errors.append(line[idx:idx + 300])
                    m = SERVER_URL_RE.search(line)
                    if m:
                        found["url"] = m.group(1).rstrip("/")
                        ev.set()

        reader = threading.Thread(target=watch, daemon=True)
        reader.start()

        iproxy_proc = None
        iproxy_url = ""
        if tools.get("iproxy"):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]
            iproxy_proc = subprocess.Popen(
                [tools["iproxy"], f"{port}:8100", "-u", udid],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, start_new_session=True,
            )
            iproxy_url = f"http://127.0.0.1:{port}"

        deadline = time.monotonic() + (45.0 if use_xctestrun else 95.0)
        while time.monotonic() < deadline:
            rc = xb_proc.poll()
            if rc is not None:
                reader.join(timeout=1.0)
                if iproxy_proc:
                    _kill_pid(iproxy_proc.pid)
                diag = " | ".join(dict.fromkeys(list(errors) or [l for l in tail if "FAILED" in l]))[:400]
                raise RuntimeError(f"xcodebuild exited {rc}" + (f": {diag}" if diag else ""))
            if iproxy_url and check_wda_url(iproxy_url, timeout=1.0):
                return xb_proc, iproxy_proc, iproxy_url
            if ev.is_set() and found["url"] and check_wda_url(found["url"], timeout=1.5):
                return xb_proc, iproxy_proc, found["url"]
            time.sleep(0.4)
        _kill_pid(xb_proc.pid)
        if iproxy_proc:
            _kill_pid(iproxy_proc.pid)
        raise RuntimeError("timed out waiting for WebDriverAgent startup")

    cached_run = _find_cached_xctestrun(derived_dir) if allow_cached else None
    used_cache = False
    if cached_run is not None:
        try:
            xb_proc, iproxy_proc, url = launch_once(cached_run)
            used_cache = True
        except RuntimeError:
            # Guard: stale cache fallback to clean rebuild once
            xb_proc, iproxy_proc, url = launch_once(None)
    else:
        xb_proc, iproxy_proc, url = launch_once(None)

    now = time.time()
    state = {
        "udid": udid,
        "wda_url": url,
        "xcodebuild_pid": xb_proc.pid,
        "iproxy_pid": iproxy_proc.pid if iproxy_proc else None,
        "team_id": team_id,
        "wda_bundle_id": wda_bundle_id,
        "xcode_version": xcode_ver,
        "used_cached_xctestrun": used_cache,
        "started_at": now,
        "last_used_at": now,
        "idle_timeout_s": DEFAULT_WDA_IDLE_SECONDS,
    }
    _save_wda_state(udid, state)
    return state


def cmd_wda(args) -> int:
    tools = discover_tools()
    action = args.wda_action
    if action == "status":
        WDA_STATE_DIR.mkdir(parents=True, exist_ok=True)
        items = []
        files = [_wda_state_file(args.serial)] if args.serial else sorted(WDA_STATE_DIR.glob("*.json"))
        for f in files:
            if not f.is_file():
                continue
            try:
                st = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            url = str(st.get("wda_url") or "")
            alive = _pid_alive(st.get("xcodebuild_pid")) and bool(url) and check_wda_url(url, timeout=1.0)
            items.append({**st, "alive": alive})
        print(json.dumps({"ok": True, "daemons": items}, ensure_ascii=False, indent=2))
        return 0

    if action == "stop":
        WDA_STATE_DIR.mkdir(parents=True, exist_ok=True)
        stopped = []
        skipped_leased = []
        targets = [args.serial] if args.serial else [f.stem for f in sorted(WDA_STATE_DIR.glob("*.json"))]
        for udid in targets:
            try:
                with acquire_leases([device_resource_key("ios", udid)], command="wda-stop", timeout_s=0.0):
                    if _load_wda_state(udid) or not args.serial:
                        _cleanup_stale_wda(udid)
                        stopped.append(udid)
            except DeviceLeaseError:
                _, owner = is_resource_locked(device_resource_key("ios", udid))
                skipped_leased.append({"serial": udid, "owner": owner})
        print(json.dumps({"ok": True, "stopped": stopped, "skipped_leased": skipped_leased}, ensure_ascii=False, indent=2))
        return 0

    # action == "start"
    if not args.serial:
        print(json.dumps({"ok": False, "error": "--serial is required for wda start"}), file=sys.stderr)
        return 2
    try:
        with acquire_leases(
            [device_resource_key("ios", args.serial), wda_build_resource_key(f"wda-{args.team_id or 'default'}")],
            command="wda-start",
            timeout_s=5.0,
        ):
            existing = active_wda_url_for(args.serial)
            if existing:
                st = _load_wda_state(args.serial) or {"udid": args.serial, "wda_url": existing}
                print(json.dumps({"ok": True, "reused": True, **st}, ensure_ascii=False, indent=2))
                return 0
            _cleanup_stale_wda(args.serial)
            st = _spawn_wda_process(
                tools, args.serial, args.team_id or "", args.wda_bundle_id or "com.mobileqa.WebDriverAgentRunner",
                allow_cached=not args.rebuild,
            )
            print(json.dumps({"ok": True, "reused": False, **st}, ensure_ascii=False, indent=2))
            return 0
    except (RuntimeError, DeviceLeaseError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


# ---------------------------------------------------------------------------
# Compact UI Tree Filtering (Preserves Unlabeled Clickable Controls)
# ---------------------------------------------------------------------------

def compact_ui_tree(xml_text: str, platform: str, *, max_nodes: int = 180) -> list[dict]:
    if not xml_text.strip():
        return []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    out: list[dict] = []

    def _direct_label(node: ET.Element) -> str:
        if platform == "android":
            return (node.get("text") or node.get("content-desc") or "").strip()
        return (node.get("label") or node.get("name") or "").strip()

    def walk(elem: ET.Element, nearest_label: str):
        if len(out) >= max_nodes:
            return
        sibling_label = next((lbl for child in elem if (lbl := _direct_label(child))), "")
        if platform == "android":
            text = (elem.get("text") or "").strip()
            desc = (elem.get("content-desc") or "").strip()
            rid = (elem.get("resource-id") or "").strip()
            clickable = elem.get("clickable") == "true"
            enabled = elem.get("enabled") != "false"
            visible = elem.get("displayed") != "false"
            label_here = text or desc or sibling_label or nearest_label
            if visible and (text or desc or rid or clickable):
                item: dict = {"class": (elem.get("class") or "").split(".")[-1]}
                if text:
                    item["text"] = text[:120]
                if desc:
                    item["desc"] = desc[:120]
                if rid:
                    item["id"] = rid
                if clickable:
                    item["clickable"] = True
                if not enabled:
                    item["enabled"] = False
                if clickable and not text and not desc and not rid and nearest_label:
                    item["parent_text"] = nearest_label[:120]
                out.append(item)
        else:
            visible = elem.get("visible") == "true"
            label = (elem.get("label") or "").strip()
            name = (elem.get("name") or "").strip()
            val = (elem.get("value") or "").strip()
            enabled = elem.get("enabled") != "false"
            interactive = elem.tag in IOS_INTERACTIVE_TYPES
            label_here = label or name or sibling_label or nearest_label
            if visible and (label or name or val or interactive):
                item = {"type": elem.tag.removeprefix("XCUIElementType")}
                if label:
                    item["label"] = label[:120]
                if name and name != label:
                    item["name"] = name[:120]
                if val and val != label:
                    item["value"] = val[:120]
                if interactive:
                    item["clickable"] = True
                if not enabled:
                    item["enabled"] = False
                if interactive and not label and not name and nearest_label:
                    item["parent_text"] = nearest_label[:120]
                out.append(item)
        for child in elem:
            walk(child, label_here)

    walk(root, "")
    return out


# ---------------------------------------------------------------------------
# Local Page Map Cache (bucketed strictly by app_id + app_build)
# ---------------------------------------------------------------------------

def _load_page_map() -> dict:
    if not PAGE_MAP_PATH.is_file():
        return {}
    try:
        return json.loads(PAGE_MAP_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_page_map(data: dict) -> None:
    PAGE_MAP_PATH.parent.mkdir(parents=True, exist_ok=True)
    PAGE_MAP_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def cmd_page_map(args) -> int:
    bucket_key = f"{args.app_id}::{args.app_build}"
    data = _load_page_map()
    if args.pm_action == "get":
        pages = data.get(bucket_key, {})
        print(json.dumps({"ok": True, "bucket": bucket_key, "pages": pages}, ensure_ascii=False, indent=2))
        return 0
    if args.pm_action == "clear":
        if args.page_key:
            data.get(bucket_key, {}).pop(args.page_key, None)
        else:
            data.pop(bucket_key, None)
        _save_page_map(data)
        print(json.dumps({"ok": True, "cleared": bucket_key, "page_key": args.page_key or "*"}))
        return 0
    # put
    if not args.page_key or not args.entry:
        print(json.dumps({"ok": False, "error": "--page-key and --entry (JSON) are required"}), file=sys.stderr)
        return 2
    try:
        entry = json.loads(args.entry)
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": f"invalid JSON --entry: {exc}"}), file=sys.stderr)
        return 2
    data.setdefault(bucket_key, {})[args.page_key] = {**entry, "updated_at": int(time.time())}
    _save_page_map(data)
    print(json.dumps({"ok": True, "bucket": bucket_key, "page_key": args.page_key}))
    return 0


# ---------------------------------------------------------------------------
# WDA HTTP Client (reuses persistent daemon when available + Predicate fast path)
# ---------------------------------------------------------------------------

def escape_ios_predicate(text: str) -> str:
    return text.replace("\\", "\\\\").replace("'", "\\'")


def build_ios_predicate(fields: dict[str, str]) -> str | None:
    # Guard: only use predicate fast-path for clean visibility + id/text selectors;
    # fall back to XPath for complex boolean attributes (checked/focused/selected/enabled).
    if set(fields) - {"id", "text", "index", "optional"}:
        return None
    parts = ["visible == 1"]
    if "id" in fields:
        esc = escape_ios_predicate(fields["id"])
        parts.append(f"name == '{esc}'")
    if "text" in fields:
        esc = escape_ios_predicate(fields["text"])
        parts.append(f"(label == '{esc}' OR name == '{esc}' OR value == '{esc}')")
    return " AND ".join(parts) if len(parts) > 1 else None


def _xpath_lit(text: str) -> str:
    if "'" not in text:
        return f"'{text}'"
    if '"' not in text:
        return f'"{text}"'
    return "concat(" + ",\"'\",".join(f"'{p}'" for p in text.split("'")) + ")"


def build_ios_xpath(fields: dict[str, str]) -> str:
    preds = ["@visible='true'"]
    if "id" in fields:
        preds.append(f"@name={_xpath_lit(fields['id'])}")
    if "text" in fields:
        lit = _xpath_lit(fields["text"])
        preds.append(f"(@label={lit} or @name={lit} or @value={lit})")
    for key in ("enabled", "selected", "focused"):
        if key in fields:
            preds.append(f"@{key}={_xpath_lit(fields[key])}")
    if "checked" in fields:
        preds.append("@value='1'" if fields["checked"] == "true" else "@value='0'")
    return "//*[" + " and ".join(preds) + "]"


class _LocalWdaClient:
    def __init__(self, tools: dict, udid: str, bundle_id: str, *, wda_url: str = "", team_id: str = "", wda_bundle_id: str = "", keep_daemon: bool = True):
        self.tools = tools
        self.udid = udid
        self.bundle_id = bundle_id
        self.requested_url = validate_wda_url(wda_url) if wda_url else ""
        self.team_id = team_id
        self.wda_bundle_id = wda_bundle_id or "com.mobileqa.WebDriverAgentRunner"
        self.keep_daemon = keep_daemon
        self.base_url = ""
        self.session_id = ""
        self._owns_transient_daemon = False
        self._http = build_opener(ProxyHandler({}))

    def _req(self, method: str, path: str, payload=None, timeout: float = 12.0) -> dict:
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        req = Request(f"{self.base_url}{path}", data=body, method=method, headers={"Content-Type": "application/json"})
        try:
            with self._http.open(req, timeout=timeout) as resp:
                doc = json.loads(resp.read(4 * 1024 * 1024).decode("utf-8", errors="replace"))
        except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
            raise RuntimeError(f"WDA request {method} {path} failed: {exc}") from None
        val = doc.get("value")
        if isinstance(val, dict) and val.get("error"):
            raise RuntimeError(f"WDA error: {val.get('error')} ({val.get('message', '')})")
        return doc

    def connect(self):
        candidates = []
        if self.requested_url:
            candidates.append(self.requested_url)
        daemon_url = active_wda_url_for(self.udid)
        if daemon_url:
            candidates.append(daemon_url)
        candidates.append("http://127.0.0.1:8100")

        for url in candidates:
            if url and check_wda_url(url, timeout=1.2):
                self.base_url = url.rstrip("/")
                break
        if not self.base_url:
            st = _spawn_wda_process(self.tools, self.udid, self.team_id, self.wda_bundle_id, allow_cached=True)
            self.base_url = st["wda_url"].rstrip("/")
            self._owns_transient_daemon = not self.keep_daemon

        caps = {"alwaysMatch": {"shouldUseCompactResponses": False}}
        if self.bundle_id:
            caps["alwaysMatch"]["bundleId"] = self.bundle_id
        doc = self._req("POST", "/session", {"capabilities": caps}, timeout=20.0)
        val = doc.get("value")
        self.session_id = (val.get("sessionId") if isinstance(val, dict) else None) or doc.get("sessionId") or ""

    def find_elements(self, fields: dict[str, str]) -> list[str]:
        pred = build_ios_predicate(fields)
        if pred:
            try:
                res = self._req(
                    "POST", f"/session/{self.session_id}/elements",
                    {"using": "predicate string", "value": pred}, timeout=6.0,
                )["value"]
                return [item[ELEMENT_KEY] for item in (res or []) if isinstance(item, dict) and ELEMENT_KEY in item]
            except RuntimeError:
                # Guard: automatic seamless fallback to XPath on any predicate issue
                pass
        xpath = build_ios_xpath(fields)
        res = self._req("POST", f"/session/{self.session_id}/elements", {"using": "xpath", "value": xpath}, timeout=10.0)["value"]
        return [item[ELEMENT_KEY] for item in (res or []) if isinstance(item, dict) and ELEMENT_KEY in item]

    def relaunch(self):
        if not self.bundle_id:
            return
        try:
            self._req("POST", f"/session/{self.session_id}/wda/apps/terminate", {"bundleId": self.bundle_id}, timeout=8.0)
        except RuntimeError:
            pass
        self._req("POST", f"/session/{self.session_id}/wda/apps/launch", {"bundleId": self.bundle_id}, timeout=15.0)
        time.sleep(0.8)

    def source(self, *, timeout: float = 12.0) -> str:
        return str(self._req("GET", f"/session/{self.session_id}/source", timeout=timeout)["value"])

    def screenshot(self) -> bytes:
        raw = base64.b64decode(self._req("GET", f"/session/{self.session_id}/screenshot")["value"])
        if not raw.startswith(PNG_MAGIC):
            raise RuntimeError("WDA returned invalid PNG")
        return raw

    def close(self):
        if self.session_id and self.base_url:
            try:
                self._req("DELETE", f"/session/{self.session_id}", timeout=3.0)
            except RuntimeError:
                pass
            self.session_id = ""
        if self._owns_transient_daemon:
            _cleanup_stale_wda(self.udid)


# ---------------------------------------------------------------------------
# Inspect & Execution Helpers
# ---------------------------------------------------------------------------

def capture_android_png(adb: str, serial: str, out_path: Path) -> bytes:
    proc = subprocess.run([adb, "-s", serial, "exec-out", "screencap", "-p"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
    if proc.returncode != 0 or not proc.stdout.startswith(PNG_MAGIC):
        raise RuntimeError(f"failed to capture Android screenshot: {proc.stderr.decode(errors='replace')[:200]}")
    out_path.write_bytes(proc.stdout)
    return proc.stdout


def cmd_inspect(args) -> int:
    tools = discover_tools()
    out_dir = Path(args.out).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    tree_path = out_dir / "tree.xml"
    shot_path = out_dir / "screenshot.png"

    try:
        lease = acquire_leases([device_resource_key(args.platform, args.serial)], command="inspect").acquire()
    except DeviceLeaseError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1

    try:
        if args.platform == "android":
            if not tools["adb"]:
                print(json.dumps({"ok": False, "error": "adb not found"}), file=sys.stderr)
                return 1
            adb = tools["adb"]
            dump = run_text([adb, "-s", args.serial, "shell", "uiautomator", "dump", "/sdcard/mqa_tree.xml"], timeout=10.0)
            tree_xml = ""
            if dump.code == 0:
                cat = run_text([adb, "-s", args.serial, "shell", "cat", "/sdcard/mqa_tree.xml"], timeout=8.0)
                tree_xml = cat.stdout
                run_text([adb, "-s", args.serial, "shell", "rm", "-f", "/sdcard/mqa_tree.xml"], timeout=4.0)
            tree_path.write_text(tree_xml, encoding="utf-8")
            capture_android_png(adb, args.serial, shot_path)
            payload: dict = {
                "ok": True,
                "platform": "android",
                "serial": args.serial,
                "tree_path": str(tree_path),
                "screenshot_path": str(shot_path),
            }
        else:
            wda = _LocalWdaClient(
                tools, args.serial, args.app_id or "",
                wda_url=args.wda_url or "", team_id=args.team_id or "", keep_daemon=True,
            )
            try:
                wda.connect()
                tree_xml = wda.source()
                png = wda.screenshot()
                tree_path.write_text(tree_xml, encoding="utf-8")
                shot_path.write_bytes(png)
                payload = {
                    "ok": True,
                    "platform": "ios",
                    "serial": args.serial,
                    "wda_url": wda.base_url,
                    "tree_path": str(tree_path),
                    "screenshot_path": str(shot_path),
                }
            finally:
                wda.close()
    finally:
        lease.release()

    if args.compact:
        nodes = compact_ui_tree(tree_xml, args.platform)
        compact_path = out_dir / "compact_tree.json"
        compact_path.write_text(json.dumps(nodes, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        payload["compact_tree_path"] = str(compact_path)
        payload["compact_node_count"] = len(nodes)
        payload["nodes"] = nodes

    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _restore_android_device_state(adb: str, serial: str) -> None:
    # Guard: ensure airplane mode & orientation changes never bleed into the next case or Attempt 2
    run_text([adb, "-s", serial, "shell", "cmd", "connectivity", "airplane-mode", "disable"], timeout=4.0)
    run_text([adb, "-s", serial, "shell", "settings", "put", "system", "accelerometer_rotation", "0"], timeout=3.0)
    run_text([adb, "-s", serial, "shell", "settings", "put", "system", "user_rotation", "0"], timeout=3.0)


def _flow_references(path: Path, text: str):
    """Find static child scripts without treating runScript or arbitrary 'file' fields as flows."""
    run_flow_indent = None
    field_indent = None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if path.suffix.lower() == ".ad":
            match = re.fullmatch(r"include\s+(.+)", stripped)
        else:
            indent = len(line) - len(line.lstrip())
            if run_flow_indent is not None and indent <= run_flow_indent:
                run_flow_indent = None
            match = re.fullmatch(r"""-\s+['"]?runFlow['"]?\s*:\s*(.*)""", stripped)
            if match and (not match[1] or match[1].startswith("#")):
                run_flow_indent = indent
                field_indent = None
                continue
            if not match and run_flow_indent is not None:
                if field_indent is None:
                    field_indent = indent
                if indent == field_indent:
                    match = re.fullmatch(r"""['"]?file['"]?\s*:\s*(.+)""", stripped)
        if match:
            target = re.split(r"\s+#", match[1], maxsplit=1)[0].strip().strip("'\"")
            if "$" in target or target.startswith(("{", "[", "*")):
                raise ValueError(f"{path.name}: launch-v1 requires a static flow path or block commands")
            yield (path.parent / target).resolve()


def _resolve_engine(requested: str, flow_path: Path, flow_text: str, tools: dict, platform: str = "") -> str:
    suffix = flow_path.suffix.lower()
    if suffix not in FLOW_SUFFIXES:
        raise ValueError(f"{flow_path.name}: expected an .ad, .yaml or .yml flow")
    # Check static local includes as well as the selected file.
    sources = {flow_path: flow_text}
    pending = [flow_path]
    while pending:
        path = pending.pop()
        if is_scenario_stage_flow(sources[path]):
            raise ValueError(
                f"{path.name}: scenario-stage-v1 flow must be executed via 'run-scenario', not 'run-flow' or 'run-suite'"
            )
        if CLEAR_STATE_RE.search(sources[path]):
            raise ValueError(f"{path.name}: launch-v1 forbids clearState; keep existing user login/data")
        for child in _flow_references(path, sources[path]):
            if child not in sources:
                if child.suffix.lower() not in FLOW_SUFFIXES or not child.is_file():
                    raise ValueError(f"{path.name}: launch-v1 cannot verify referenced flow {child.name}")
                sources[child] = child.read_text(encoding="utf-8-sig")
                pending.append(child)

    native = suffix == ".ad"
    if requested == "legacy":
        if native:
            raise ValueError(".ad requires agent-device + @agent-device/replay; use --engine auto or export YAML")
        return "legacy"
    if not native and requested == "auto":
        # Empirical routing: on Android, Maestro (--no-reinstall-driver) is faster and supports full syntax
        # including setAirplaneMode/setOrientation; use it when installed, else fall back to agent-device.
        if platform == "android" and tools.get("maestro"):
            return "legacy"
        if any(LEGACY_COMMAND_RE.search(text) for text in sources.values()):
            return "legacy"
    plugin = "@agent-device/replay" if native else "@agent-device/maestro"
    if tools.get("agent_device") and plugin in (tools.get("agent_device_plugins") or []):
        return "agent-device"
    if native or requested == "agent-device":
        raise ValueError(
            f"{suffix} requires agent-device >= 0.22.8 and {plugin}; "
            f"run npm install -g agent-device and agent-device plugins add {plugin}"
        )
    return "legacy"


def _agent_error(result: CmdOut) -> str:
    """Both the process and the JSON envelope must indicate success."""
    if result.code == 124:
        return (result.stdout + "\n" + result.stderr).strip()
    try:
        response = json.loads(result.stdout.strip() or result.stderr)
    except ValueError:
        response = None
    if isinstance(response, dict):
        if result.code == 0 and response.get("success") is True:
            return ""
        error = response.get("error")
        if isinstance(error, dict):
            details = error.get("details")
            fields = [error.get("code"), error.get("message")]
            if isinstance(details, dict):
                fields.append(details.get("reason"))
                divergence = details.get("divergence")
                if isinstance(divergence, dict):
                    cause = divergence.get("cause")
                    if isinstance(cause, dict):
                        fields.extend([cause.get("code"), cause.get("message")])
                    fields.append(divergence.get("kind"))
                fields.append(details.get("hint"))
            message = " ".join(str(value) for value in fields if value)
            if message:
                return message
    return (result.stdout + "\n" + result.stderr).strip() or f"invalid agent-device response (exit {result.code})"


def _encode_png(data: bytes) -> str:
    if not data or len(data) > MAX_SCREENSHOT_BYTES:
        raise ValueError("empty or oversized screenshot")
    encoded = base64.b64encode(data).decode("ascii")
    png_details(encoded, "screenshot")
    return encoded


def _encode_png_file(path: Path) -> tuple[str, Path]:
    """Encode a fresh capture, keeping any resized evidence separate from the original."""
    with path.open("rb") as shot:
        data = shot.read(MAX_SCREENSHOT_BYTES + 1)
    if len(data) <= MAX_SCREENSHOT_BYTES:
        return _encode_png(data), path

    scaled_path = path.with_name(f"{path.stem}.scaled.png")
    for dim in (1280, 800, 640):
        scaled_path.unlink(missing_ok=True)
        result = run_text(["sips", "-Z", str(dim), str(path), "--out", str(scaled_path)], timeout=20.0)
        if result.code != 0:
            continue
        try:
            with scaled_path.open("rb") as shot:
                return _encode_png(shot.read(MAX_SCREENSHOT_BYTES + 1)), scaled_path
        except (OSError, ValueError):
            continue
    scaled_path.unlink(missing_ok=True)
    raise ValueError("empty or oversized screenshot")


def _encode_png_with_scale(data: bytes, path: Path) -> tuple[str, Path]:
    if len(data) <= MAX_SCREENSHOT_BYTES:
        return _encode_png(data), path
    if not path.is_file():
        path.write_bytes(data)
    return _encode_png_file(path)


def _extract_replay_state_dir(result: CmdOut) -> str:
    """Extract temporary --state-dir reported by agent-device replay --keep-session."""
    raw = (result.stdout or "") + "\n" + (result.stderr or "")
    match = re.search(r"--state-dir\s+(\S+)", raw)
    return match.group(1).strip("'\",.;)") if match else ""


class _DeviceWorker:
    """Own the lazy device resources for one shard (or one run-flow invocation)."""

    def __init__(self, tools: dict, args: argparse.Namespace, serial: str):
        self.tools = tools
        self.args = args
        self.serial = serial
        self.session = ""
        self.shared_wda: _LocalWdaClient | None = None
        self.driver_prepared = False
        self.maestro_started = False
        self.driver_reinstalled = False
        self.driver_abort = ""
        self.engines_used: set[str] = set()

    def _close_agent_session(self, session: str = "", state_dir: str = "") -> None:
        target_session = session or self.session
        if not target_session or not self.tools.get("agent_device"):
            return
        cmd = [self.tools["agent_device"], "close"]
        if state_dir:
            cmd.extend(["--state-dir", state_dir])
        cmd.extend(["--session", target_session, "--json"])
        result = run_text(cmd, timeout=20.0)
        if error := _agent_error(result):
            if "SESSION_NOT_FOUND" not in error:
                print(f"agent-device close: {error[:500]}", file=sys.stderr)
        if not session or session == self.session:
            self.session = ""

    def close(self) -> None:
        self._close_agent_session()
        if self.shared_wda is not None:
            self.shared_wda.close()

    def recover_for_retry(self, engine: str, diagnosis: str) -> str:
        if diagnosis != "transient_infra":
            raise ValueError("recovery requires a transient infrastructure failure")
        if engine == "agent-device":
            self._close_agent_session()
            self.session = ""
            return "agent-session-reset"
        if self.args.platform == "android":
            adb = self.tools["adb"]
            for package in (*MAESTRO_DRIVERS, self.args.app_id):
                run_text([adb, "-s", self.serial, "shell", "am", "force-stop", package], timeout=3.0)
            return "android-driver-reset"
        if self.shared_wda is not None:
            self.shared_wda.close()
            self.shared_wda = None
        return "ios-wda-reconnect"

    def _screenshot(self, path: Path, *, session: str = "", state_dir: str = "") -> str:
        # Never attribute a previous run's file to this attempt.
        path.unlink(missing_ok=True)
        cmd = [self.tools["agent_device"], "screenshot", str(path)]
        if state_dir:
            cmd.extend(["--state-dir", state_dir])
        cmd.extend(["--session", session or self.session, "--json"])
        result = run_text(cmd, timeout=20.0)
        try:
            if error := _agent_error(result):
                raise RuntimeError(error)
            return _encode_png_file(path)[0]
        except (OSError, ValueError, RuntimeError):
            if self.args.platform != "android":
                raise
            png = capture_android_png(self.tools["adb"], self.serial, path)
            return _encode_png_with_scale(png, path)[0]

    def _retry_if_orphan_claim(self, binary: str, cmd: list[str], own_session: str, timeout: float) -> tuple[CmdOut, str]:
        res = run_text(cmd, timeout=timeout)
        error = _agent_error(res)
        if error and "DEVICE_IN_USE" in error and _diagnose_failure("error", error) == "transient_infra":
            orphan = re.search(r'"(mobile-[0-9a-f]{32})"', error)
            if orphan and orphan.group(1) != own_session:
                run_text([binary, "close", "--session", orphan.group(1), "--json"], timeout=15.0)
                res = run_text(cmd, timeout=timeout)
                error = _agent_error(res)
        return res, error

    def agent_attempt(self, flow_path: Path, case_dir: Path, attempt: int) -> dict:
        platform = self.args.platform
        android = platform == "android"
        if android and not self.tools.get("adb"):
            raise RuntimeError("adb is required to restore Android device state")
        self.engines_used.add("agent-device")
        binary = self.tools["agent_device"]
        device_flags = ["--platform", platform, "--serial" if android else "--udid", self.serial]
        native_ad = flow_path.suffix.lower() == ".ad"
        path = case_dir / f"attempt-{attempt}" / "agent-device.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        replay_state_dir = ""
        active_session = ""
        try:
            if native_ad:
                # Native .ad replay manages its own isolated replay daemon & open step;
                # release any outer shared session first to avoid DEVICE_CLAIM_LIVE_OWNER self-conflict.
                self._close_agent_session()
                if android:
                    run_text([self.tools["adb"], "-s", self.serial, "shell", "am", "force-stop", self.args.app_id], timeout=5.0)
                active_session = f"mobile-{uuid4().hex}"
                replay = [
                    binary, "replay", str(flow_path), *device_flags,
                    "--session", active_session, "--keep-session", "--timeout", "180000", "--json",
                ]
                replay_res, error = self._retry_if_orphan_claim(binary, replay, active_session, timeout=190.0)
                replay_state_dir = _extract_replay_state_dir(replay_res)
            else:
                if not self.session:
                    self.session = f"mobile-{uuid4().hex}"
                active_session = self.session
                target = [*device_flags, "--session", active_session]
                launch = [binary, "open", self.args.app_id, *target, "--relaunch", "--no-snapshot", "--json"]
                _, error = self._retry_if_orphan_claim(binary, launch, active_session, timeout=120.0)
                if error:
                    if re.search(r"SESSION_(?:LOST|NOT_FOUND)", error, re.I):
                        self.session = ""
                    return {"status": "error", "log": f"agent-device open: {error[-8100:]}", "screenshot": ""}
                replay = [binary, "replay", str(flow_path), "--maestro", *target, "--timeout", "180000", "--json"]
                replay_res = run_text(replay, timeout=190.0)
                error = _agent_error(replay_res)
                replay_state_dir = _extract_replay_state_dir(replay_res)

            log = f"agent-device replay: {error[-8100:] or 'passed'}"
            png = ""
            try:
                png = self._screenshot(path, session=active_session, state_dir=replay_state_dir)
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
                log += f"\nscreenshot error: {str(exc)[:500]}"
            status = "passed"
            diagnosis = ""
            unsupported = False
            if error:
                status = "error"
                unsupported = bool(UNSUPPORTED_RE.search(error)) and not error.upper().startswith("ASSERTION")
                diagnosis = _diagnose_failure("error", error)
                if diagnosis in {"business_assertion", "locator_or_interaction"} or (
                    diagnosis == "unknown" and ASSERTION_RE.search(error)
                ):
                    status = "failed"
                if diagnosis == "transient_infra" and re.search(r"SESSION_(?:LOST|NOT_FOUND)", error, re.I):
                    self.session = ""
            return {
                "status": status, "log": log, "screenshot": png,
                "screenshot_path": str(path) if png else "", "unsupported": unsupported,
                "diagnosis": diagnosis,
            }
        finally:
            if native_ad and active_session:
                self._close_agent_session(active_session, state_dir=replay_state_dir)
            if android:
                _restore_android_device_state(self.tools["adb"], self.serial)

    def _prepare_android_driver(self) -> None:
        adb, maestro = self.tools.get("adb"), self.tools.get("maestro")
        if not adb or not maestro:
            raise RuntimeError("adb and maestro are required for Android execution")
        help_result = run_text([maestro, "test", "--help"], timeout=30.0)
        help_text = help_result.stdout + "\n" + help_result.stderr
        if help_result.code:
            raise RuntimeError(f"Cannot verify --no-reinstall-driver support with {maestro} test --help: "
                               f"{help_text.strip()[-500:] or help_result.code}")
        if not re.search(r"(?<![\w-])--(?:\[no-\]|no-)reinstall-driver(?![\w-])", help_text):
            raise RuntimeError(f"Incompatible Maestro CLI ({maestro}): maestro test --help lacks "
                               "--no-reinstall-driver. Upgrade Maestro before running Android flows.")

        if not getattr(self.args, "reinstall_driver", False):
            drivers = inspect_android_maestro_drivers(adb, self.serial)
            if not drivers["ok"]:
                raise RuntimeError(drivers["error"])
            disabled = drivers["installed"] - drivers["enabled"]
            if disabled:
                raise RuntimeError(f"Disabled Maestro driver packages for user 0: {', '.join(sorted(disabled))}. "
                                   "Re-enable them or pass --reinstall-driver.")
            return

        installed = _android_driver_packages(adb, self.serial, enabled_only=False)
        for package in MAESTRO_DRIVERS:
            if package not in installed:
                continue
            result = run_text([adb, "-s", self.serial, "uninstall", package], timeout=30.0)
            if result.code or result.stdout.strip() != "Success":
                detail = (result.stderr or result.stdout).strip() or f"exit {result.code}"
                raise RuntimeError(f"Failed to uninstall {package} on {self.serial}: {detail[:500]}")
        remaining = _android_driver_packages(adb, self.serial, enabled_only=False)
        if remaining:
            raise RuntimeError(f"Driver refresh failed: still installed for user 0: {', '.join(sorted(remaining))}")
        self.driver_reinstalled = True

    def legacy_attempt(self, path: Path, text: str, case_dir: Path, attempt: int) -> dict:
        self._close_agent_session()
        self.engines_used.add("legacy")
        if self.args.platform == "android":
            if not self.driver_prepared and not self.driver_abort:
                try:
                    self._prepare_android_driver()
                    self.driver_prepared = True
                except (RuntimeError, OSError) as exc:
                    self.driver_abort = str(exc)
            if self.driver_abort:
                return {"status": "error", "diagnosis": "unknown", "log": self.driver_abort, "screenshot": ""}
            return _run_android_attempt(self, path, case_dir, attempt)
        if self.shared_wda is None:
            client = _LocalWdaClient(self.tools, self.serial, self.args.app_id, wda_url=self.args.wda_url,
                                     team_id=self.args.team_id, keep_daemon=True)
            try:
                client.connect()
            except Exception:
                client.close()
                raise
            self.shared_wda = client
        return _run_ios_attempt(self.shared_wda, text, case_dir, attempt)


def _classify_android_failure(combined: str) -> str:
    """Only reproduce concrete Maestro failures, never a broken script or connection."""
    lines = [line for line in combined.splitlines()
             if not line.lstrip().lower().startswith("warning:") and not line.rstrip().upper().endswith("COMPLETED")]
    diagnosis = _diagnose_failure("error", "\n".join(lines))
    return "failed" if diagnosis in {"business_assertion", "locator_or_interaction"} else "error"


def _capture_failure_ui_snapshot(art_dir: Path, *, serial: str, adb: str = "", wda=None) -> str:
    """Bound the entire device read, including slow HTTP responses and XML parsing."""
    deadline = time.monotonic() + 5.0
    platform = "ios" if wda is not None else "android"
    path = art_dir / "failure_ui.json"
    snapshot = {
        "captured_at": datetime.now(timezone.utc).isoformat(), "platform": platform,
        "serial": serial, "engine": "legacy", "capture_status": "unavailable",
        "node_count": 0, "truncated": False, "nodes": [],
    }

    def read_android():
        remote = f"/sdcard/mqa_fail_{os.getpid()}_{uuid4().hex[:8]}.xml"
        shell = [adb, "-s", serial, "shell"]
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        dump = run_text([*shell, "uiautomator", "dump", remote], timeout=remaining)
        if dump.code == 124:
            raise TimeoutError
        if dump.code or "ERROR:" in (dump.stdout + dump.stderr).upper():
            return None
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            result = run_text([*shell, "cat", remote], timeout=remaining)
            if result.code == 124:
                raise TimeoutError
            return result.stdout if not result.code else None
        finally:
            remaining = deadline - time.monotonic()
            if remaining > 0:
                run_text([*shell, "rm", "-f", remote], timeout=remaining)

    captured = {}

    def capture():
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            xml = wda.source(timeout=min(4.0, remaining)) if wda is not None else read_android()
            if xml is None:
                return
            nodes = compact_ui_tree(xml, platform, max_nodes=181)
            if time.monotonic() >= deadline:
                raise TimeoutError
            captured.update(capture_status="ok" if nodes else "empty", node_count=min(len(nodes), 180),
                            truncated=len(nodes) > 180, nodes=nodes[:180])
        except (TimeoutError, subprocess.TimeoutExpired):
            captured["capture_status"] = "timeout"
        except Exception as exc:
            if "timed out" in str(exc).lower():
                captured["capture_status"] = "timeout"

    try:
        worker = threading.Thread(target=capture, daemon=True)
        worker.start()
        worker.join(max(0.0, deadline - time.monotonic()))
        if worker.is_alive():
            snapshot["capture_status"] = "timeout"
        else:
            snapshot.update(captured)
        path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return str(path)
    except Exception:
        return ""


def _run_android_attempt(device: _DeviceWorker, flow_path: Path, out_dir: Path, attempt: int) -> dict:
    adb, maestro = device.tools["adb"], device.tools["maestro"]
    serial, app_id = device.serial, device.args.app_id
    art_dir = out_dir / f"attempt-{attempt}"
    art_dir.mkdir(parents=True, exist_ok=True)
    cmd = [maestro, "--udid", serial, "test", "--no-ansi", "--debug-output", str(art_dir),
           "--no-reinstall-driver", str(flow_path)]
    status = ""
    diagnosis = ""
    ui_path = ""
    try:
        run_text([adb, "-s", serial, "shell", "am", "force-stop", app_id], timeout=5.0)
        run_text([adb, "-s", serial, "shell", "monkey", "-p", app_id, "-c", "android.intent.category.LAUNCHER", "1"], timeout=8.0)
        time.sleep(1.2)
        device.maestro_started = True
        res = run_text(cmd, timeout=180.0)
        combined = (res.stdout + "\n" + res.stderr).strip()
        # Classify before truncation and before adding unrelated screenshot diagnostics.
        if res.code != 0 and (denial := DRIVER_INSTALL_DENIED.search(combined)):
            reason = combined[denial.start():denial.start() + 200].splitlines()[0]
            device.driver_abort = (
                f"Maestro driver installation blocked on {serial} ({reason}). "
                "Enable USB installation and approve the driver prompt once before rerunning."
            )
            status, diagnosis = "error", "unknown"
        else:
            status = "passed" if res.code == 0 else _classify_android_failure(combined)
            diagnosis = _diagnose_failure(status, combined)
        combined = combined[-7000:]
        if device.driver_abort:
            combined += "\n" + device.driver_abort
        shot_path = art_dir / "screenshot.png"
        png_b64 = ""
        try:
            png = capture_android_png(adb, serial, shot_path)
            png_b64, shot_path = _encode_png_with_scale(png, shot_path)
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
            combined += f"\nscreenshot error: {str(exc)[:500]}"
    finally:
        # Release Maestro's Android UiAutomation slot so subsequent agent-device cases do not contend
        for package in MAESTRO_DRIVERS:
            run_text([adb, "-s", serial, "shell", "am", "force-stop", package], timeout=3.0)
        try:
            if (not device.driver_abort and status in {"failed", "error"}
                    and diagnosis not in {"script_syntax", "transient_infra"}):
                ui_path = _capture_failure_ui_snapshot(art_dir, serial=serial, adb=adb)
        finally:
            _restore_android_device_state(adb, serial)
    return {"status": status, "log": combined, "screenshot": png_b64, "screenshot_path": str(shot_path),
            "diagnosis": diagnosis, "failure_ui_path": ui_path}


def _run_ios_attempt(wda: _LocalWdaClient, flow_text: str, out_dir: Path, attempt: int) -> dict:
    art_dir = out_dir / f"attempt-{attempt}"
    art_dir.mkdir(parents=True, exist_ok=True)
    logs = []
    status = "passed"
    png_b64 = ""
    shot_path = art_dir / "screenshot.png"
    try:
        # Guard: always enforce launch-v1 retained-state restart between cases & attempts
        wda.relaunch()
        parts = re.split(r"(?m)^---[ \t]*(?:#.*)?$", flow_text, maxsplit=1)
        if len(parts) == 2 and re.search(r"(?m)^\s*onFlow(?:Start|Complete):", parts[0]):
            raise ValueError("unsupported WDA flow hooks")
        body_lines = [line.rstrip() for line in parts[-1].splitlines() if line.strip() and not line.lstrip().startswith("#")]
        if not body_lines:
            raise ValueError("no executable WDA steps")
        i = 0
        while i < len(body_lines):
            line = body_lines[i]
            i += 1
            m = STEP_RE.fullmatch(line)
            if not m:
                raise ValueError(f"unsupported WDA syntax: {line[:100]}")
            cmd, raw = m.groups()
            fields: dict[str, str] = {}
            if raw is None and line.endswith(":"):
                while i < len(body_lines) and (fm := FIELD_RE.fullmatch(body_lines[i])):
                    fields[fm.group(1)] = fm.group(2).strip().strip("'\"")
                    i += 1
            elif raw is not None:
                if raw.lstrip().startswith(("{", "[")):
                    raise ValueError(f"unsupported WDA inline fields for {cmd}")
                fields["text"] = raw.strip().strip("'\"")
            if cmd not in WDA_STEP_FIELDS or set(fields) - WDA_STEP_FIELDS[cmd]:
                raise ValueError(f"unsupported WDA command or field: {cmd} {sorted(fields)}")
            if "clearState" in fields and fields["clearState"].lower() != "false":
                raise ValueError("launch-v1 requires clearState: false")
            if cmd in {"tapOn", "assertVisible", "assertNotVisible"}:
                index = int(fields.get("index", "0"))
                expected = cmd != "assertNotVisible"
                ids: list[str] = []
                for _ in range(5):
                    ids = wda.find_elements(fields)
                    if (len(ids) > index) == expected:
                        break
                    time.sleep(0.35)
                exists = len(ids) > index
                if cmd == "tapOn":
                    if not exists:
                        if fields.get("optional") == "true":
                            logs.append(f"SKIP optional tapOn {fields}")
                            continue
                        status = "failed"
                        logs.append(f"FAIL tapOn target missing: {fields}")
                        break
                    wda._req("POST", f"/session/{wda.session_id}/element/{ids[index]}/click", {})
                    logs.append(f"OK tapOn {fields}")
                else:
                    if exists != expected:
                        status = "failed"
                        logs.append(f"FAIL {cmd} {fields}")
                        break
                    logs.append(f"OK {cmd} {fields}")
            elif cmd == "inputText" and "text" in fields:
                xpath = "//*[(self::XCUIElementTypeTextField or self::XCUIElementTypeSecureTextField or self::XCUIElementTypeTextView or self::XCUIElementTypeSearchField) and @visible='true']"
                res = wda._req("POST", f"/session/{wda.session_id}/elements", {"using": "xpath", "value": xpath})["value"]
                ids = [item[ELEMENT_KEY] for item in (res or []) if isinstance(item, dict) and ELEMENT_KEY in item]
                if not ids:
                    status = "failed"
                    logs.append("FAIL inputText: no visible iOS text field")
                    break
                wda._req("POST", f"/session/{wda.session_id}/element/{ids[0]}/value", {"value": list(fields["text"])})
                logs.append("OK inputText")
            elif cmd == "launchApp":
                wda.relaunch()
                logs.append("OK launchApp")
            elif cmd == "hideKeyboard":
                try:
                    wda._req("POST", f"/session/{wda.session_id}/wda/keyboard/dismiss", {})
                except RuntimeError:
                    pass
                logs.append("OK hideKeyboard")
            elif cmd == "waitForAnimationToEnd":
                time.sleep(0.4)
                logs.append("OK waitForAnimationToEnd")
            else:
                raise ValueError(f"missing WDA argument for {cmd}")
        try:
            shot_path.write_bytes(wda.screenshot())
            png_b64, shot_path = _encode_png_file(shot_path)
        except Exception as exc:
            logs.append(f"screenshot error: {exc}")
    except Exception as exc:
        status = "error"
        logs.append(f"iOS execution error: {exc}")
    log = "\n".join(logs)
    diagnosis = _diagnose_failure(status, log)
    ui_path = ""
    if diagnosis and diagnosis not in {"script_syntax", "transient_infra"} and wda.session_id:
        ui_path = _capture_failure_ui_snapshot(art_dir, serial=wda.udid, wda=wda)
    return {"status": status, "log": log, "screenshot": png_b64, "screenshot_path": str(shot_path),
            "diagnosis": diagnosis, "failure_ui_path": ui_path}


@dataclass(frozen=True)
class _Flow:
    path: Path
    text: str
    engine: str

    @classmethod
    def load(cls, path: Path, requested: str, tools: dict, platform: str = ""):
        path = path.expanduser().resolve()
        text = path.read_text(encoding="utf-8-sig")
        return cls(path, text, _resolve_engine(requested, path, text, tools, platform=platform))


def _execute_single_case(
    device: _DeviceWorker, *, case_id: str, title: str, requirement_id: str, flow: _Flow, out_dir: Path,
) -> tuple[dict, str, str, str]:
    if not identifier(case_id):
        raise ValueError(f"invalid case ID: {case_id}")
    case_dir = out_dir / case_id
    case_dir.mkdir(parents=True, exist_ok=True)
    engine = flow.engine

    def run_once(attempt: int) -> dict:
        nonlocal engine
        prefix = ""
        try:
            if engine == "agent-device":
                result = device.agent_attempt(flow.path, case_dir, attempt)
                if (attempt != 1 or device.args.engine != "auto" or flow.path.suffix.lower() == ".ad"
                        or not result.get("unsupported") or result.get("diagnosis") != "unknown"
                        or result["status"] != "error"):
                    return result
                # One capability fallback, not a reproduction. Any retry stays on legacy.
                prefix = result["log"] + "\n[engine-fallback: agent-device -> legacy]\n"
                engine = "legacy"
            result = device.legacy_attempt(flow.path, flow.text, case_dir, attempt)
            result["log"] = prefix + result["log"]
            return result
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
            return {"status": "error", "log": f"{prefix}{engine} execution error: {exc}", "screenshot": ""}

    def checked_attempt(attempt: int) -> tuple[dict, str]:
        outcome = run_once(attempt)
        # Prefer the engine's full-log diagnosis over truncated logs and fallback framing.
        diagnosis = outcome.get("diagnosis")
        if diagnosis is None:
            diagnosis = _diagnose_failure(outcome["status"], outcome["log"])
        if outcome["status"] in ("passed", "failed") and not outcome["screenshot"]:
            outcome["log"] += f"\nNo attributable {outcome['status']} screenshot"
            outcome["status"] = "error"
            diagnosis = "evidence_missing"
        return outcome, diagnosis

    max_error_retries = max(0, int(getattr(device.args, "error_retries", 1)))
    attempt_no = 1
    result, diagnosis = checked_attempt(attempt_no)
    latest_log = result["log"]
    while (result["status"] == "error" and diagnosis == "transient_infra"
           and attempt_no - 1 < max_error_retries):
        action = device.recover_for_retry(engine, diagnosis)
        previous = result["log"]
        attempt_no += 1
        result, diagnosis = checked_attempt(attempt_no)
        latest_log = result["log"]
        result["log"] = (
            f"{previous}\n[Attempt {attempt_no - 1}: error (transient_infra)] [Recovery: {action}] "
            f"[Attempt {attempt_no} (error-retry): {result['status']}]\n{result['log']}"
        )

    if (attempt_no > 1 and engine == "legacy" and device.args.platform == "android"
            and result["status"] == "error" and not device.driver_abort
            and re.search(r"driver|grpc|instrumentation|\bUNAVAILABLE\b", latest_log, re.I)):
        result["log"] += "\nIf Maestro was recently upgraded, try --reinstall-driver."

    if result["status"] == "failed" and diagnosis != "locator_or_interaction" and device.args.repro:
        attempt_no += 1
        retry, _ = checked_attempt(attempt_no)
        reproduction = {"failed": "reproduced", "passed": "not_reproduced", "error": "inconclusive"}
        label = "confirmed_defect" if retry["status"] == "failed" else "pending_confirmation"
        result.update(defect_label=label, reproduction_status=reproduction[retry["status"]], reproduction_attempts=2)
        result["log"] += (
            f"\n[Attempt {attempt_no - 1}: failed] [Attempt {attempt_no}: {retry['status']}] "
            f"classification={label}\n{retry['log']}"
        )

    needs_diagnosis = result["status"] != "passed" and (
        diagnosis in {"locator_or_interaction", "script_syntax", "timeout_unknown", "unknown"}
        or result.get("reproduction_status") == "inconclusive"
    )
    case_record: dict = {
        "id": case_id,
        "title": title or case_id,
        "mode": "auto",
        "requirement_ids": [requirement_id],
        "status": result["status"],
        "log": f"[engine: {engine}] [device: {device.serial}]\n" + result["log"][-16000:],
        "screenshot": result["screenshot"],
    }
    if diagnosis:
        case_record["diagnosis"] = diagnosis
    if needs_diagnosis:
        case_record["needs_diagnosis"] = True
    for key in ("defect_label", "reproduction_status", "reproduction_attempts"):
        if key in result:
            case_record[key] = result[key]

    record_path = case_dir / f"{case_id}_result.json"
    record_path.write_text(json.dumps(case_record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    shot_path = result.get("screenshot_path", "") if result["screenshot"] else ""
    return case_record, shot_path, engine, result.get("failure_ui_path", "")


def _validate_driver_refresh(args, paths) -> None:
    if not getattr(args, "reinstall_driver", False):
        return
    if args.platform != "android" or args.engine == "agent-device":
        raise ValueError("--reinstall-driver requires --platform android and a Maestro-capable engine (auto or legacy)")
    if all(path.expanduser().resolve().suffix.lower() == ".ad" for path in paths):
        raise ValueError("--reinstall-driver requires a Maestro YAML flow; .ad flows use agent-device")


def _load_tracking_spec(spec_path: str) -> dict | None:
    if not spec_path:
        return None
    resolved = Path(spec_path).expanduser().resolve()
    spec = json.loads(resolved.read_text(encoding="utf-8"))
    ok, errors = validate_tracking_spec(spec)
    if not ok:
        raise ValueError(f"invalid --tracking-spec ({resolved.name}): {'; '.join(errors)}")
    return spec


def _write_tracking_events_jsonl(out_dir: Path, captured_by_case: dict[str, list[dict]]) -> Path:
    path = out_dir / "tracking_events.jsonl"
    lines: list[str] = []
    for cid, events in captured_by_case.items():
        for ev in events:
            lines.append(json.dumps({"case_id": cid, "event": ev}, ensure_ascii=False))
    atomic_write(path, ("\n".join(lines) + "\n") if lines else "")
    return path


def _merge_upload_receipts(receipts_list: list[dict]) -> dict | None:
    if not receipts_list:
        return None
    merged = {
        "app_id_suffixes": [],
        "post_urls": [],
        "http_codes": [],
        "response_codes": [],
        "flush_count": 0,
        "last_queue_left": None,
        "errors": [],
    }
    for r in receipts_list:
        if not isinstance(r, dict):
            continue
        for k in ("app_id_suffixes", "post_urls", "errors"):
            for item in (r.get(k) or []):
                if item not in merged[k]:
                    merged[k].append(item)
        merged["http_codes"].extend(r.get("http_codes") or [])
        merged["response_codes"].extend(r.get("response_codes") or [])
        merged["flush_count"] += int(r.get("flush_count") or 0)
        if r.get("last_queue_left") is not None:
            merged["last_queue_left"] = max(
                int(merged["last_queue_left"] or 0), int(r["last_queue_left"])
            )
    return merged


def _run_layer3_reconciliation(args, captured_by_case: dict[str, list[dict]], tracking_spec: dict | None = None) -> dict | None:
    ta_table = str(getattr(args, "ta_table", "") or os.environ.get("TA_TABLE", "")).strip()
    explicit_url = str(getattr(args, "ta_query_url", "") or "").strip()
    explicit_tok = str(getattr(args, "ta_project_token", "") or "").strip()
    if not (ta_table or explicit_url or explicit_tok or os.environ.get("TA_QUERY_URL")):
        return None
    ta_url, ta_token = load_thinkingdata_credentials(
        query_url=explicit_url,
        project_token=explicit_tok,
    )
    if not (ta_url and ta_token):
        return None
    flat_events = [ev for evs in captured_by_case.values() for ev in evs]
    table_name = ta_table or "v_event"
    user_table = str(getattr(args, "ta_user_table", "") or os.environ.get("TA_USER_TABLE", "")).strip()
    return reconcile_with_thinkingdata_openapi(
        query_url=ta_url,
        project_token=ta_token,
        captured_events=flat_events,
        table_name=table_name,
        user_table_name=user_table,
        spec=tracking_spec,
        wait_s=float(getattr(args, "ta_wait_s", 0.0) or 0.0),
    )


def _tracking_collector_run_cmd():
    # Use live real-time streaming logcat on real runs; honor monkeypatched run_text in unit tests.
    return None if getattr(run_text, "__module__", "") == __name__ else run_text


def cmd_run_flow(args) -> int:
    _validate_driver_refresh(args, [Path(args.flow)])
    tracking_spec = _load_tracking_spec(getattr(args, "tracking_spec", ""))
    tools = discover_tools()
    flow = _Flow.load(Path(args.flow), args.engine, tools, platform=args.platform)
    out_dir = Path(args.out).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    tracking_summary = None
    tracking_events_path = ""
    with acquire_leases([device_resource_key(args.platform, args.serial)], command="run-flow"):
        device = _DeviceWorker(tools, args, args.serial)
        collector = (
            TrackingSessionCollector(
                platform=args.platform,
                serial=args.serial,
                adb_bin=tools.get("adb") or "",
                run_cmd=_tracking_collector_run_cmd(),
            )
            if tracking_spec is not None
            else None
        )
        try:
            if collector is not None:
                collector.begin_case()
            case_record, shot_path, engine, ui_path = _execute_single_case(
                device, case_id=args.case_id, title=args.title or args.case_id, requirement_id=args.requirement_id,
                flow=flow, out_dir=out_dir,
            )
            if collector is not None and tracking_spec is not None:
                captured = collector.end_case()
                flush_timeout = float((tracking_spec.get("upload_rules") or {}).get("flush_timeout_s", 18.0))
                upload_receipts = collector.flush_and_collect_receipts(timeout_s=flush_timeout)
                by_case = {args.case_id: captured}
                tracking_events_path = str(_write_tracking_events_jsonl(out_dir, by_case))
                platform_rec = _run_layer3_reconciliation(args, by_case, tracking_spec)
                tracking_summary = verify_tracking_events(
                    tracking_spec,
                    by_case,
                    capture_status=collector.capture_status,
                    capture_note=collector.capture_note,
                    upload_receipts=upload_receipts,
                    platform_reconciliation=platform_rec,
                )
                atomic_write(
                    out_dir / "tracking_summary.json",
                    json.dumps(tracking_summary, ensure_ascii=False, indent=2) + "\n",
                )
        finally:
            if collector is not None:
                collector.close()
            device.close()

    summary = {k: v for k, v in case_record.items() if k != "screenshot"}
    summary["has_screenshot"] = bool(case_record["screenshot"])
    summary["screenshot_path"] = shot_path
    summary["failure_ui_path"] = ui_path
    summary["skip_driver_reinstall"] = device.maestro_started
    summary["driver_reinstalled"] = device.driver_reinstalled
    summary["engine"] = engine
    if tracking_summary is not None:
        summary["tracking_summary"] = tracking_summary
        summary["tracking_events_path"] = tracking_events_path
    print(json.dumps({"ok": True, "result": summary}, ensure_ascii=False, indent=2))
    tracking_failed = tracking_summary is not None and (
        tracking_summary["metrics"]["failed"] > 0
        or tracking_summary["metrics"].get("upload_failed", 0) > 0
        or tracking_summary["metrics"].get("platform_failed", 0) > 0
    )
    return 0 if case_record["status"] == "passed" and not tracking_failed else 1


def _write_manifest(
    out_dir: Path,
    *,
    project_id: str,
    requirement_id: str,
    app_id: str,
    serial: str,
    cases: list[dict],
    tracking_summary: dict | None = None,
) -> Path:
    statuses = {c["status"] for c in cases}
    if not cases:
        run_status = "error"
    elif "failed" in statuses:
        run_status = "failed"
    elif "error" in statuses:
        run_status = "error"
    elif statuses <= {"passed"}:
        run_status = "passed"
    else:
        run_status = "blocked"
    digest = hashlib.sha256(json.dumps([c["id"] for c in cases]).encode()).hexdigest()
    manifest = {
        "project_id": project_id,
        "task_id": f"local-suite-{int(time.time())}",
        "requirement_id": requirement_id,
        "case_revision": "local-v1",
        "run_id": f"run-{int(time.time())}",
        "version_id": "v1",
        "digest": digest,
        "selection_digest": digest,
        "app_id": app_id,
        "environment_revision": "launch-v1",
        "serial": serial,
        "run_status": run_status,
        "cases": cases,
    }
    if tracking_summary is not None:
        manifest["tracking_summary"] = tracking_summary
    manifest_path = out_dir / "manifest.json"
    payload = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    if len(payload.encode("utf-8")) > MAX_MANIFEST_BYTES:
        raise ValueError(
            f"manifest exceeds the {MAX_MANIFEST_BYTES // (1024 * 1024)} MiB report limit; split this suite into smaller batches"
        )
    atomic_write(manifest_path, payload)
    return manifest_path


def cmd_run_suite(args) -> int:
    tracking_spec = _load_tracking_spec(getattr(args, "tracking_spec", ""))
    tools = discover_tools()
    out_dir = Path(args.out).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    items: list[dict] = []
    if args.suite:
        raw = json.loads(Path(args.suite).expanduser().read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            raise ValueError("--suite expects a JSON array")
        for idx, entry in enumerate(raw):
            if not isinstance(entry, dict) or not isinstance(entry.get("flow"), str):
                raise ValueError(f"missing flow path at suite index {idx}")
            items.append({
                "id": entry.get("id") or f"TC-{idx+1:03d}",
                "title": entry.get("title") or entry.get("id") or f"TC-{idx+1:03d}",
                "flow": Path(entry["flow"]),
                "requirement_id": entry.get("requirement_id") or args.requirement_id,
            })
    elif args.flows_dir:
        paths = Path(args.flows_dir).expanduser().iterdir()
        flows = sorted(p for p in paths if p.suffix.lower() in FLOW_SUFFIXES and p.is_file())
        for idx, fpath in enumerate(flows):
            cid = re.sub(r"[^A-Za-z0-9_-]", "-", fpath.stem).lstrip("-_")[:64] or f"TC-{idx+1:03d}"
            items.append({"id": cid, "title": cid, "flow": fpath, "requirement_id": args.requirement_id})
    else:
        print(json.dumps({"ok": False, "error": "provide --suite <suite.json> or --flows-dir <dir>"}), file=sys.stderr)
        return 2

    serials = [s.strip() for s in (args.serials or args.serial or "").split(",") if s.strip()]
    if not serials:
        print(json.dumps({"ok": False, "error": "provide --serial or --serials"}), file=sys.stderr)
        return 2
    if len(set(serials)) != len(serials):
        raise ValueError("each device may appear only once in --serials")
    if not items or (MAX_REPORT_CASES is not None and len(items) > MAX_REPORT_CASES):
        limit_msg = f"1 to {MAX_REPORT_CASES}" if MAX_REPORT_CASES is not None else "at least 1"
        raise ValueError(f"a report requires {limit_msg} flows")
    if not all(identifier(v) for v in (args.project_id, args.requirement_id, args.app_id, *serials)):
        raise ValueError("invalid project, requirement, app or device ID for the report")

    _validate_driver_refresh(args, (item["flow"] for item in items))
    # Preflight the entire shard set before starting a device or writing any evidence.
    seen = set()
    for item in items:
        if not identifier(item["id"]) or item["id"] in seen:
            raise ValueError(f"invalid or duplicate case ID: {item['id']}")
        seen.add(item["id"])
        title = item["title"]
        if not isinstance(title, str) or not title.strip() or len(title) > 240 or not title.isprintable():
            raise ValueError(f"invalid title for case {item['id']}")
        if item["requirement_id"] != args.requirement_id:
            raise ValueError("all cases must match the suite --requirement-id")
        item["flow"] = _Flow.load(item["flow"], args.engine, tools, platform=args.platform)

    lock = threading.Lock()
    results_by_id: dict[str, dict] = {}
    review_by_id: dict[str, dict] = {}
    engines_used = set()
    tracking_by_case: dict[str, list[dict]] = {}
    tracking_receipts_list: list[dict] = []
    tracking_capture_status = "ok"
    tracking_capture_notes: list[str] = []

    def worker(worker_serial: str, shard: list[dict]):
        nonlocal tracking_capture_status
        device = _DeviceWorker(tools, args, worker_serial)
        collector = (
            TrackingSessionCollector(
                platform=args.platform,
                serial=worker_serial,
                adb_bin=tools.get("adb") or "",
                run_cmd=_tracking_collector_run_cmd(),
            )
            if tracking_spec is not None
            else None
        )
        try:
            if collector is not None and collector.capture_status != "ok":
                with lock:
                    tracking_capture_status = collector.capture_status
                    if collector.capture_note:
                        tracking_capture_notes.append(collector.capture_note)
            for item in shard:
                captured_events: list[dict] = []
                if collector is not None:
                    collector.begin_case()
                try:
                    rec, shot_path, _, ui_path = _execute_single_case(
                        device, case_id=item["id"], title=item["title"], requirement_id=item["requirement_id"],
                        flow=item["flow"], out_dir=out_dir,
                    )
                except Exception as exc:
                    rec = {
                        "id": item["id"],
                        "title": item["title"],
                        "mode": "auto",
                        "requirement_ids": [item["requirement_id"]],
                        "status": "error",
                        "diagnosis": "unknown",
                        "needs_diagnosis": True,
                        "log": f"suite case execution error: {exc}",
                        "screenshot": "",
                    }
                    shot_path = ui_path = ""
                finally:
                    if collector is not None:
                        captured_events = collector.end_case()
                with lock:
                    if collector is not None:
                        tracking_by_case[item["id"]] = captured_events
                    if rec.get("needs_diagnosis"):
                        review_by_id[rec["id"]] = {
                            "id": rec["id"], "status": rec["status"], "diagnosis": rec["diagnosis"],
                            "screenshot_path": shot_path, "failure_ui_path": ui_path,
                        }
                    engines_used.update(device.engines_used)
                    results_by_id[item["id"]] = rec
                    ordered = [results_by_id[it["id"]] for it in items if it["id"] in results_by_id]
                    _write_manifest(
                        out_dir,
                        project_id=args.project_id,
                        requirement_id=args.requirement_id,
                        app_id=args.app_id,
                        serial=serials[0],
                        cases=ordered,
                    )
            if collector is not None and tracking_spec is not None:
                flush_timeout = float((tracking_spec.get("upload_rules") or {}).get("flush_timeout_s", 18.0))
                rec_out = collector.flush_and_collect_receipts(timeout_s=flush_timeout)
                with lock:
                    tracking_receipts_list.append(rec_out)
        finally:
            if collector is not None:
                collector.close()
            device.close()

    shards = [items[i::len(serials)] for i in range(len(serials))]
    lease_keys = [device_resource_key(args.platform, s) for s in serials]
    with acquire_leases(lease_keys, command="run-suite"):
        if len(serials) == 1:
            worker(serials[0], shards[0])
        else:
            with ThreadPoolExecutor(max_workers=len(serials)) as pool:
                futs = [pool.submit(worker, s, sh) for s, sh in zip(serials, shards) if sh]
                for fut in futs:
                    fut.result()

    ordered_cases = [results_by_id[it["id"]] for it in items if it["id"] in results_by_id]
    tracking_summary = None
    tracking_events_path = ""
    if tracking_spec is not None:
        ordered_tracking = {it["id"]: tracking_by_case.get(it["id"], []) for it in items}
        tracking_events_path = str(_write_tracking_events_jsonl(out_dir, ordered_tracking))
        merged_receipts = _merge_upload_receipts(tracking_receipts_list)
        platform_rec = _run_layer3_reconciliation(args, ordered_tracking, tracking_spec)
        tracking_summary = verify_tracking_events(
            tracking_spec,
            ordered_tracking,
            capture_status=tracking_capture_status,
            capture_note="; ".join(dict.fromkeys(tracking_capture_notes)),
            upload_receipts=merged_receipts,
            platform_reconciliation=platform_rec,
        )
        atomic_write(
            out_dir / "tracking_summary.json",
            json.dumps(tracking_summary, ensure_ascii=False, indent=2) + "\n",
        )

    manifest_path = _write_manifest(
        out_dir,
        project_id=args.project_id,
        requirement_id=args.requirement_id,
        app_id=args.app_id,
        serial=serials[0],
        cases=ordered_cases,
        tracking_summary=tracking_summary,
    )
    counts = {
        "total": len(ordered_cases),
        "passed": sum(c["status"] == "passed" for c in ordered_cases),
        "failed": sum(c["status"] == "failed" for c in ordered_cases),
        "error": sum(c["status"] == "error" for c in ordered_cases),
        "confirmed_defects": sum(c.get("defect_label") == "confirmed_defect" for c in ordered_cases),
        "pending_defects": sum(c.get("defect_label") == "pending_confirmation" for c in ordered_cases),
    }
    output_payload = {
        "ok": True,
        "manifest_path": str(manifest_path),
        "serials": serials,
        "engines_used": sorted(engines_used),
        "summary": counts,
        "needs_diagnosis": [review_by_id[c["id"]] for c in ordered_cases if c["id"] in review_by_id],
    }
    if tracking_summary is not None:
        output_payload["tracking_summary"] = tracking_summary
        output_payload["tracking_events_path"] = tracking_events_path
    print(json.dumps(output_payload, ensure_ascii=False, indent=2))
    tracking_failed = tracking_summary is not None and (
        tracking_summary["metrics"]["failed"] > 0
        or tracking_summary["metrics"].get("upload_failed", 0) > 0
        or tracking_summary["metrics"].get("platform_failed", 0) > 0
    )
    return 0 if counts["failed"] == 0 and counts["error"] == 0 and not tracking_failed else 1


def _verify_scenario_role_device(tools: dict, rt: RoleRuntime) -> tuple[bool, str]:
    """Verify the bound device is online with matching device_kind and target app installed (exact lookup)."""
    if rt.platform == "android":
        adb = tools.get("adb")
        if not adb:
            return False, "adb not found"
        devices = list_android_devices(adb, serial_filter=rt.serial, fast=True)
        matched = next((d for d in devices if d["serial"] == rt.serial), None)
        if not matched or matched.get("state") != "device":
            return False, f"Android device '{rt.serial}' is not online"
        if matched.get("device_kind") != rt.device_kind:
            return False, f"device kind mismatch: observed '{matched.get('device_kind')}' != expected '{rt.device_kind}'"
        pkg = run_text([adb, "-s", rt.serial, "shell", "pm", "path", rt.app_id], timeout=6.0)
        if pkg.code != 0 or "package:" not in pkg.stdout:
            return False, f"target app '{rt.app_id}' is not installed on {rt.serial}"
        return True, "ready"

    xcrun = tools.get("xcrun")
    if not xcrun:
        return False, "xcrun not found"
    ios_devices = list_all_ios_devices(run_text, xcrun)
    matched = next((d for d in ios_devices if d["serial"] == rt.serial), None)
    if not matched or matched.get("state") != "connected":
        return False, f"iOS device '{rt.serial}' is not connected/booted"
    if matched.get("device_kind") != rt.device_kind:
        return False, f"device kind mismatch: observed '{matched.get('device_kind')}' != expected '{rt.device_kind}'"
    kind = "simulator" if rt.device_kind == "ios-simulator" else "physical"
    if kind == "physical" and matched.get("developer_mode") != "enabled":
        return False, "iOS physical device developer mode is not enabled"
    app = check_ios_app_installed(run_text, xcrun, rt.serial, rt.app_id, kind=kind)
    if app is None:
        return False, f"target app '{rt.app_id}' is not installed on {rt.device_kind} '{rt.serial}'"
    return True, "ready"


def cmd_run_scenario(args) -> int:
    tools = discover_tools()
    bindings_path = Path(args.bindings).expanduser()
    scenario_path = Path(args.scenario).expanduser()
    out_dir = Path(args.out).expanduser()
    compiled_snapshot = None
    if not args.validate_only:
        compiled_snapshot = load_and_validate_scenario(
            scenario_path,
            bindings_path=bindings_path,
            forbidden_binding_roots=(SKILL_ROOT.parents[1],),
        )
    code, payload = run_scenario(
        scenario_path,
        bindings_path,
        out_dir,
        tools=tools,
        run_cmd=run_text,
        verify_device_ready=lambda rt: _verify_scenario_role_device(tools, rt),
        validate_only=bool(args.validate_only),
        forbidden_binding_roots=(SKILL_ROOT.parents[1],),
        compiled_scenario=compiled_snapshot,
    )
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def cmd_explore_fuzz(args) -> int:
    tools = discover_tools()
    code, payload = run_explore_fuzz(
        platform=args.platform,
        serial=args.serial,
        app_id=args.app_id,
        out_dir=Path(args.out),
        tools=tools,
        spec_path=Path(args.spec) if args.spec else None,
        mode=args.mode,
        duration=args.duration,
        run_duration=args.run_duration,
        exit_on_violation=not args.continue_on_violation,
        shrink=bool(args.shrink),
        shrink_timeout=args.shrink_timeout,
        swarm=bool(args.swarm),
        weights_path=Path(args.weights) if args.weights else None,
        allow_logout=bool(args.allow_logout),
        deny_pattern=args.deny_pattern or "",
        focus_texts=list(args.focus_text or []),
        enable_tracking_log=bool(args.enable_tracking_log),
        no_screenshots=bool(args.no_screenshots),
        stall_timeout_ms=args.stall_timeout_ms,
    )
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_dev = sub.add_parser("devices", help="Concurrently discover local Android and iOS devices")
    p_dev.add_argument("--platform", choices=["all", "android", "ios"], default="all")
    p_dev.add_argument("--serial", default="")
    p_dev.add_argument("--fast", action="store_true", help="Skip installed apps scan for sub-2s discovery")

    p_wda = sub.add_parser("wda", help="Manage persistent iOS WebDriverAgent daemon")
    p_wda.add_argument("wda_action", choices=["start", "status", "stop"])
    p_wda.add_argument("--serial", default="")
    p_wda.add_argument("--team-id", default="")
    p_wda.add_argument("--wda-bundle-id", default="")
    p_wda.add_argument("--rebuild", action="store_true", help="Ignore cached .xctestrun and rebuild WDA")

    p_ins = sub.add_parser("inspect", help="Capture UI tree XML, optional --compact nodes, and PNG screenshot")
    p_ins.add_argument("--platform", choices=["android", "ios"], required=True)
    p_ins.add_argument("--serial", required=True)
    p_ins.add_argument("--app-id", default="")
    p_ins.add_argument("--wda-url", default="")
    p_ins.add_argument("--team-id", default="")
    p_ins.add_argument("--compact", action="store_true", help="Also emit compact filtered UI nodes JSON")
    p_ins.add_argument("--out", default="./artifacts/inspect")

    p_pm = sub.add_parser("page-map", help="Manage local (app_id, app_build) selector cache")
    p_pm.add_argument("pm_action", choices=["get", "put", "clear"])
    p_pm.add_argument("--app-id", required=True)
    p_pm.add_argument("--app-build", required=True)
    p_pm.add_argument("--page-key", default="")
    p_pm.add_argument("--entry", default="")

    p_run = sub.add_parser("run-flow", help="Execute one launch-v1 .ad or Maestro YAML flow with reproduction")
    p_run.add_argument("--platform", choices=["android", "ios"], required=True)
    p_run.add_argument("--serial", required=True)
    p_run.add_argument("--app-id", required=True)
    p_run.add_argument("--flow", required=True, help="Path to a .ad, .yaml or .yml flow")
    p_run.add_argument("--case-id", default="TC-001")
    p_run.add_argument("--title", default="")
    p_run.add_argument("--requirement-id", default="REQ-001")
    p_run.add_argument("--wda-url", default="")
    p_run.add_argument("--team-id", default="")
    p_run.add_argument("--out", default="./artifacts/run")
    p_run.add_argument("--no-repro", dest="repro", action="store_false", default=True)

    p_suite = sub.add_parser("run-suite", help="Batch-execute flows sharing one session per device and writing manifest.json")
    p_suite.add_argument("--platform", choices=["android", "ios"], required=True)
    p_suite.add_argument("--serial", default="")
    p_suite.add_argument("--serials", default="", help="Optional comma-separated serials (stateless or separate accounts ONLY)")
    p_suite.add_argument("--app-id", required=True)
    p_suite.add_argument("--suite", default="", help="Path to suite JSON array [{id, title, flow, requirement_id}]")
    p_suite.add_argument("--flows-dir", default="", help="Directory of *.ad, *.yaml and *.yml flows (sorted by name)")
    p_suite.add_argument("--project-id", default="local-project")
    p_suite.add_argument("--requirement-id", default="REQ-001")
    p_suite.add_argument("--wda-url", default="")
    p_suite.add_argument("--team-id", default="")
    p_suite.add_argument("--out", default="./artifacts/suite")
    p_suite.add_argument("--no-repro", dest="repro", action="store_false", default=True)
    for command in (p_run, p_suite):
        command.add_argument("--reinstall-driver", action="store_true",
                             help="Android only: run adb uninstall for installed dev.mobile.maestro.test and "
                                  "dev.mobile.maestro once per device before its first Maestro execution. "
                                  "Device-wide across Android users, clears driver data. "
                                  "Every Maestro test uses --no-reinstall-driver.")
        command.add_argument("--error-retries", type=int, choices=[0, 1, 2], default=1,
                             help="Same-engine recovery retries for transient_infra errors only (default: 1)")
        command.add_argument("--engine", choices=ENGINES, default="auto",
                             help="auto (default): Android YAML prefers Maestro when installed (else agent-device); iOS YAML prefers agent-device with WDA fallback")
        command.add_argument("--tracking-spec", default="",
                             help="Optional validated tracking_spec.json (tracking-spec-v1) to collect and verify ThinkingData SDK events during execution")
        command.add_argument("--ta-query-url", default="",
                             help="Optional Layer 3 ThinkingData OpenAPI base or /querySql URL (or env TA_QUERY_URL / thinkingdata.local.json)")
        command.add_argument("--ta-project-token", default="",
                             help="Optional Layer 3 ThinkingData Root/Project Token (or env TA_PROJECT_TOKEN / thinkingdata.local.json)")
        command.add_argument("--ta-table", default="",
                             help="Optional Layer 3 ThinkingData SQL event table (e.g. ta.v_event_15); enables Layer 3 with local credentials")
        command.add_argument("--ta-user-table", default="",
                             help="Optional Layer 3 ThinkingData SQL user table (auto-derived e.g. ta.v_user_15 if omitted)")
        command.add_argument("--ta-wait-s", type=float, default=3.0,
                             help="Optional seconds to wait after flush before Layer 3 ThinkingData SQL query (default: 3.0)")

    p_scen = sub.add_parser("run-scenario", help="Execute a cross-device multi-account stateful trade scenario")
    p_scen.add_argument("--scenario", required=True, help="Path to scenario.json (schema: scenario-v1)")
    p_scen.add_argument(
        "--bindings",
        default=str(Path.home() / ".config" / "mobile-app-agent" / "bindings.local.json"),
        help="Path to private local bindings JSON (outside repo, chmod 600, no plaintext passwords)",
    )
    p_scen.add_argument("--out", default="./artifacts/scenario", help="Output directory for evidence and scenario-manifest.json")
    p_scen.add_argument("--validate-only", action="store_true", help="Statically validate scenario, bindings, and stage YAMLs without touching devices")

    p_exp = sub.add_parser("explore-fuzz", help="Run Bombadil LTL property-based autonomous exploration on Android/iOS")
    p_exp.add_argument("--platform", choices=["android", "ios"], required=True)
    p_exp.add_argument("--serial", required=True, help="Android serial or iOS UDID")
    p_exp.add_argument("--app-id", required=True, help="Target Android package or iOS bundle ID")
    p_exp.add_argument("--spec", default="", help="Optional Bombadil TypeScript spec (.spec.ts); defaults to built-in baseline invariants")
    p_exp.add_argument("--mode", choices=["test", "fuzz"], default="test", help="test: single continuous session (default for mobile); fuzz: multi-run campaign")
    p_exp.add_argument("--duration", default="3m", help="Total exploration time limit, e.g. 60s, 3m, 10m (default: 3m)")
    p_exp.add_argument("--run-duration", default="90s", help="Per-run time limit in --mode fuzz (default: 90s)")
    p_exp.add_argument("--continue-on-violation", action="store_true", help="Keep exploring after first property violation")
    p_exp.add_argument("--shrink", action="store_true", help="Automatically run bombadil external shrink on first violated property")
    p_exp.add_argument("--shrink-timeout", default="2m", help="Time limit for automatic shrinking (default: 2m)")
    p_exp.add_argument("--swarm", action="store_true", help="Enable Bombadil swarm action subsetting in --mode fuzz")
    p_exp.add_argument("--weights", default="", help="Optional Bombadil learned action weights JSON path (--mode fuzz)")
    p_exp.add_argument("--allow-logout", action="store_true", help="Allow explorer to tap logout controls")
    p_exp.add_argument("--deny-pattern", default="", help="Extra regex of button labels to hide from exploration")
    p_exp.add_argument("--focus-text", action="append", default=[], help="Feature keyword(s) to prioritize during exploration (repeatable)")
    p_exp.add_argument("--enable-tracking-log", action="store_true", help="Capture Android ThinkingData logcat events into MobileState.tracking_events")
    p_exp.add_argument("--no-screenshots", action="store_true", help="Disable per-step screenshot blobs to maximize throughput")
    p_exp.add_argument("--stall-timeout-ms", type=int, default=45000, help="Bombadil per-step stall timeout in ms (default: 45000)")
    p_exp.add_argument("--out", default="./artifacts/explore", help="Output directory for traces, repro YAMLs, and explore-manifest.json")

    args = parser.parse_args()
    if args.command == "devices":
        return cmd_devices(args)
    if args.command == "wda":
        return cmd_wda(args)
    if args.command == "inspect":
        return cmd_inspect(args)
    if args.command == "page-map":
        return cmd_page_map(args)
    try:
        if args.command == "run-flow":
            return cmd_run_flow(args)
        if args.command == "run-scenario":
            return cmd_run_scenario(args)
        if args.command == "explore-fuzz":
            return cmd_explore_fuzz(args)
        return cmd_run_suite(args)
    except (OSError, ValueError, DeviceLeaseError, ScenarioContractError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
