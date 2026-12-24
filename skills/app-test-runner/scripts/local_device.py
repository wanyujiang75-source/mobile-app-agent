#!/usr/bin/env python3
"""Standalone high-speed Android & iOS real-device/simulator CLI for Codex app-test-runner.

Subcommands:
  devices      - Concurrently discover Android (USB/AVD) & iOS (physical/simulator) devices (--platform, --serial, --fast).
  wda          - Manage persistent WebDriverAgent daemon (start / status / stop) with test-without-building cache.
  inspect      - Capture live UI tree XML, optional --compact filtered nodes (preserving unlabeled clickables), & PNG.
  page-map     - Manage local (app_id, app_build)-scoped selector cache (get / put / clear).
  run-flow     - Run one launch-v1 native .ad or Maestro YAML flow with 2nd-attempt reproduction.
  run-suite    - Reuse one agent-device session per device, with automatic legacy YAML fallback.
  run-scenario - Run a v1.3.0 cross-device multi-account stateful trade scenario (scenario-launch-v1).
"""

import argparse
import base64
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4
import xml.etree.ElementTree as ET

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from approval_contract import (
    ApprovalContractError,
    collect_flow_bundle,
    extract_flow_references,
    verify_approval,
)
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
    discover_provisioning_profiles,
    discover_signing_identities,
    discover_wda_project,
    list_all_ios_devices,
    list_ios_apps,
    list_ios_devices,
    list_ios_simulator_apps,
    list_ios_simulators,
    summarize_device_signing_readiness,
    validate_wda_url,
)
from locator_diagnostics import analyze_snapshot_file
from scenario_contract import ScenarioContractError, is_scenario_stage_flow, load_and_validate_scenario
from scenario_runner import RoleRuntime, run_scenario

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
FLOW_SUFFIXES = {".ad", ".yaml", ".yml"}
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
    except subprocess.TimeoutExpired:
        return CmdOut(124, "", f"command timed out after {timeout}s")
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
        entry["maestro_driver_ready"] = android_maestro_driver_ready(adb, serial)
        if not fast:
            pkgs = run_text([adb, "-s", serial, "shell", "pm", "list", "packages", "-3", "-e", "--show-versioncode"], timeout=5.0)
            apps = [
                {"app_id": m.group(1), "app_build": m.group(2)}
                for m in PKG_VER_RE.finditer(pkgs.stdout)
                if not m.group(1).startswith(("dev.mobile.maestro", "io.appium."))
            ]
            entry["installed_apps"] = sorted(apps, key=lambda x: x["app_id"])[:30]
    except Exception as exc:
        entry["probe_error"] = str(exc)[:200]
    return entry


def android_maestro_driver_ready(adb: str, serial: str) -> bool:
    res = run_text([adb, "-s", serial, "shell", "pm", "list", "packages", "-e", "dev.mobile.maestro"], timeout=3.0)
    if res.code != 0:
        return False
    lines = {ln.strip() for ln in res.stdout.splitlines()}
    return {"package:dev.mobile.maestro", "package:dev.mobile.maestro.test"} <= lines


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
    profiles: list[dict] = []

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
            profiles = discover_provisioning_profiles(run_text, identities=signing)
            for dev in ios:
                if dev.get("kind") == "physical":
                    dev["signing_readiness"] = summarize_device_signing_readiness(
                        dev["serial"], signing, profiles
                    )

    profile_summaries = [
        {
            **{k: v for k, v in p.items() if k not in {"provisioned_devices", "cert_sha1s"}},
            "cert_count": len(p.get("cert_sha1s") or []),
        }
        for p in profiles
    ]

    print(json.dumps({
        "ok": True,
        "fast": fast,
        "tools": tools,
        "android_devices": android,
        "ios_devices": ios,
        "ios_signing_teams": signing,
        "ios_provisioning_profiles": profile_summaries,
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

    def source(self) -> str:
        return str(self._req("GET", f"/session/{self.session_id}/source")["value"])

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
    """Find static child scripts using the single shared parser from approval_contract."""
    yield from extract_flow_references(path, text)


try:
    import yaml as _pyyaml
except ImportError:  # pragma: no cover
    _pyyaml = None


def _yaml_scalar_str(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _parse_wda_yaml_steps(flow_text: str) -> list[tuple[str, dict[str, str]]]:
    """Parse and validate the ENTIRE Maestro YAML AST for WDA before executing any device action.

    Eliminates partial execution (e.g., clicking a wrong element before encountering an unsupported
    relational selector like `below:` or `childOf:`).
    """
    if _pyyaml is None:
        raise ValueError("PyYAML is required for WDA YAML capability preflight")
    try:
        docs = [d for d in _pyyaml.safe_load_all(flow_text) if d is not None]
    except Exception as exc:
        raise ValueError(f"invalid YAML syntax for WDA: {exc}") from None
    if not docs:
        raise ValueError("no executable WDA steps")

    steps_doc = None
    for idx, doc in enumerate(docs):
        if isinstance(doc, dict):
            if idx != 0 or len(docs) == 1:
                raise ValueError("unsupported WDA document structure")
            if "onFlowStart" in doc or "onFlowComplete" in doc:
                raise ValueError("unsupported WDA flow hooks")
        elif isinstance(doc, list):
            if steps_doc is not None:
                raise ValueError("multiple WDA step documents are not supported")
            steps_doc = doc
        else:
            raise ValueError("unsupported WDA YAML document")

    if not steps_doc:
        raise ValueError("no executable WDA steps")

    parsed: list[tuple[str, dict[str, str]]] = []
    for step in steps_doc:
        fields: dict[str, str] = {}
        if isinstance(step, str):
            cmd = step.strip()
        elif isinstance(step, dict) and len(step) == 1:
            raw_cmd, val = next(iter(step.items()))
            if not isinstance(raw_cmd, str):
                raise ValueError(f"unsupported WDA command key: {raw_cmd!r}")
            cmd = raw_cmd.strip()
            if val is None:
                fields = {}
            elif isinstance(val, dict):
                if cmd not in WDA_STEP_FIELDS:
                    raise ValueError(f"unsupported WDA command: {cmd}")
                allowed = WDA_STEP_FIELDS[cmd]
                extra = sorted(str(k) for k in val if str(k) not in allowed)
                if extra:
                    raise ValueError(f"unsupported WDA field(s) for {cmd}: {extra}")
                for k, v in val.items():
                    if isinstance(v, (dict, list)) or v is None:
                        raise ValueError(f"unsupported nested/empty WDA field value for {cmd}.{k}")
                    fields[str(k)] = _yaml_scalar_str(v).strip()
            elif isinstance(val, (str, int, float, bool)):
                if cmd not in {"tapOn", "assertVisible", "assertNotVisible", "inputText"}:
                    raise ValueError(f"unsupported WDA scalar argument for {cmd}")
                fields["text"] = _yaml_scalar_str(val).strip()
            else:
                raise ValueError(f"unsupported WDA step payload for {cmd}")
        else:
            raise ValueError(f"unsupported WDA syntax: {str(step)[:100]}")

        if cmd not in WDA_STEP_FIELDS:
            raise ValueError(f"unsupported WDA command: {cmd}")
        if "clearState" in fields and fields["clearState"].lower() != "false":
            raise ValueError("launch-v1 requires clearState: false")
        if "index" in fields and not re.fullmatch(r"\d+", fields["index"]):
            raise ValueError(f"invalid WDA index for {cmd}: {fields['index']}")
        if cmd in {"tapOn", "assertVisible", "assertNotVisible"}:
            if not (set(fields) & (WDA_SELECTOR_FIELDS - {"index"})):
                raise ValueError(f"missing WDA selector for {cmd}")
        elif cmd == "inputText":
            if "text" not in fields:
                raise ValueError("missing WDA text argument for inputText")
        parsed.append((cmd, fields))
    return parsed


def _resolve_engine(
    requested: str,
    flow_path: Path,
    flow_text: str,
    tools: dict,
    platform: str = "",
    *,
    bundle: dict[Path, bytes] | None = None,
) -> str:
    suffix = flow_path.suffix.lower()
    if suffix not in FLOW_SUFFIXES:
        raise ValueError(f"{flow_path.name}: expected an .ad, .yaml or .yml flow")
    # Reuse already-frozen `bundle` when provided (zero disk re-read after collect_flow_bundle!).
    if bundle is not None:
        sources = {p: raw.decode("utf-8-sig") for p, raw in bundle.items()}
        for path, text in sources.items():
            if is_scenario_stage_flow(text):
                raise ValueError(
                    f"{path.name}: scenario-stage-v1 flow must be executed via 'run-scenario', not 'run-flow' or 'run-suite'"
                )
            if CLEAR_STATE_RE.search(text):
                raise ValueError(f"{path.name}: launch-v1 forbids clearState; keep existing user login/data")
    else:
        root_dir = flow_path.parent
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
            for child in extract_flow_references(path, sources[path], root_dir=root_dir):
                if child not in sources:
                    if child.suffix.lower() not in FLOW_SUFFIXES or not child.is_file():
                        raise ValueError(f"{path.name}: launch-v1 cannot verify referenced flow {child.name}")
                    sources[child] = child.read_text(encoding="utf-8-sig")
                    pending.append(child)

    native = suffix == ".ad"
    if requested == "legacy":
        if native:
            raise ValueError(".ad requires agent-device + @agent-device/replay; use --engine auto or export YAML")
        if platform == "ios":
            _parse_wda_yaml_steps(flow_text)
        return "legacy"
    if not native and requested == "auto":
        # Empirical routing: on Android, Maestro (--no-reinstall-driver) is faster and supports full syntax
        # including setAirplaneMode/setOrientation; use it when installed, else fall back to agent-device.
        if platform == "android" and tools.get("maestro"):
            return "legacy"
        if any(LEGACY_COMMAND_RE.search(text) for text in sources.values()):
            if platform == "ios":
                _parse_wda_yaml_steps(flow_text)
            return "legacy"
    plugin = "@agent-device/replay" if native else "@agent-device/maestro"
    if tools.get("agent_device") and plugin in (tools.get("agent_device_plugins") or []):
        return "agent-device"
    if native or requested == "agent-device":
        raise ValueError(
            f"{suffix} requires agent-device >= 0.22.8 and {plugin}; "
            f"run npm install -g agent-device and agent-device plugins add {plugin}"
        )
    if platform == "ios":
        _parse_wda_yaml_steps(flow_text)
    return "legacy"


def _agent_error(result: CmdOut) -> str:
    """Both the process and the JSON envelope must indicate success."""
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


def _extract_replay_state_dir(result: CmdOut, session: str) -> str:
    """Accept only isolated replay directories reported by agent-device."""
    try:
        response = json.loads(result.stdout)
    except ValueError:
        return ""
    data = response.get("data") if isinstance(response, dict) else None
    if not isinstance(data, dict) or data.get("session", session) != session:
        return ""
    hint = str(data.get("hint") or "")
    match = re.search(r"""--state-dir\s+(?:"([^"]+)"|'([^']+)'|(\S+))\s+--session\s+(\S+)""", hint)
    if not match or match.group(4).strip("'\"") != session:
        return ""
    path = Path(next(value for value in match.groups()[:3] if value is not None))
    if not path.is_absolute() or not re.fullmatch(r"agent-device-replay-daemon-[\w-]+", path.name):
        return ""
    try:
        temp_roots = {Path(tempfile.gettempdir()).resolve(), Path("/tmp").resolve()}
        if path.parent.resolve() in temp_roots and not path.is_symlink() and path.is_dir():
            return str(path)
    except (OSError, RuntimeError):
        pass
    return ""


class _DeviceWorker:
    """Own the lazy device resources for one shard (or one run-flow invocation)."""

    def __init__(self, tools: dict, args: argparse.Namespace, serial: str):
        self.tools = tools
        self.args = args
        self.serial = serial
        self.session = ""
        self.state_dir = ""
        self._native_session = ""
        self._native_state_dir = ""
        self.shared_wda: _LocalWdaClient | None = None
        self.skip_reinstall: bool | None = None
        self.engines_used: set[str] = set()

    def _close_agent_session(self, session: str = "", state_dir: str = "") -> None:
        target_session = session or self.session
        target_state_dir = state_dir or (self.state_dir if not session or session == self.session else "")
        if not target_session or not target_state_dir or not self.tools.get("agent_device"):
            return
        if target_session == self.session:
            if target_state_dir != self.state_dir:
                return
        elif (target_session, target_state_dir) != (self._native_session, self._native_state_dir):
            return
        cmd = [self.tools["agent_device"], "close", "--state-dir", target_state_dir]
        cmd.extend(["--session", target_session, "--json"])
        result = run_text(cmd, timeout=20.0)
        if error := _agent_error(result):
            if "SESSION_NOT_FOUND" not in error:
                print(f"agent-device close: {error[:500]}", file=sys.stderr)
        if not session or session == self.session:
            self.session = ""

    def close(self) -> None:
        try:
            self._close_agent_session()
        finally:
            if self.state_dir:
                shutil.rmtree(self.state_dir, ignore_errors=True)
                self.state_dir = ""
        if self.shared_wda is not None:
            self.shared_wda.close()

    def _screenshot(self, path: Path, *, session: str = "", state_dir: str = "") -> str:
        # Never attribute a previous run's file to this attempt.
        path.unlink(missing_ok=True)
        scaled_path = path.with_name(f"{path.stem}.scaled.png")
        scaled_path.unlink(missing_ok=True)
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
            if self.args.platform == "android":
                png = capture_android_png(self.tools["adb"], self.serial, path)
                return _encode_png_with_scale(png, path)[0]
            xcrun = self.tools.get("xcrun")
            if self.args.platform != "ios" or not xcrun or self.serial == "booted":
                raise
            if not any(sim["serial"] == self.serial for sim in list_ios_simulators(run_text, xcrun)):
                raise
            # A failed primary command may have left a file; require a new capture.
            path.unlink(missing_ok=True)
            result = run_text([xcrun, "simctl", "io", self.serial, "screenshot", str(path)], timeout=20.0)
            if result.code != 0 or not path.is_file():
                raise RuntimeError(f"simctl screenshot failed: {result.stderr[:500]}")
            return _encode_png_file(path)[0]

    def _retry_if_orphan_claim(self, binary: str, cmd: list[str], own_session: str, timeout: float) -> tuple[CmdOut, str]:
        res = run_text(cmd, timeout=timeout)
        error = _agent_error(res)
        if "DEVICE_IN_USE" not in error or "DEVICE_CLAIM_LIVE_OWNER" in error:
            return res, error
        own_state_dir = (
            self.state_dir if own_session == self.session else
            self._native_state_dir if own_session == self._native_session else ""
        )
        # A generated-looking name is not proof of ownership. Only recover our
        # exact session, and never treat a name in a hint as the device owner.
        try:
            response = json.loads(res.stdout.strip() or res.stderr)
            claim = response.get("error") if isinstance(response, dict) else None
        except ValueError:
            return res, error
        if not isinstance(claim, dict) or claim.get("code") != "DEVICE_IN_USE":
            return res, error
        message = str(claim.get("message") or "")
        owners = set(re.findall(r'(?:session|owner|by)\s+["\'](mobile-[0-9a-f]{32})["\']', message, re.I))
        names = set(re.findall(r"\bmobile-[0-9a-f]{32}\b", error))
        if own_state_dir and owners == names == {own_session}:
            shared = own_session == self.session
            self._close_agent_session(own_session, state_dir=own_state_dir)
            if shared:
                self.session = own_session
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
        native_state_dir = ""
        active_session = ""
        try:
            if native_ad:
                # Native .ad replay manages its own isolated replay daemon & open step;
                # release any outer shared session first to avoid DEVICE_CLAIM_LIVE_OWNER self-conflict.
                self._close_agent_session()
                if android:
                    run_text([self.tools["adb"], "-s", self.serial, "shell", "am", "force-stop", self.args.app_id], timeout=5.0)
                active_session = f"mobile-{uuid4().hex}"
                native_state_dir = tempfile.mkdtemp(prefix="mobile-ad-native-")
                self._native_session = active_session
                self._native_state_dir = replay_state_dir = native_state_dir
                replay = [
                    binary, "replay", str(flow_path), *device_flags,
                    "--session", active_session, "--state-dir", native_state_dir,
                    "--keep-session", "--timeout", "180000", "--json",
                ]
                replay_res, error = self._retry_if_orphan_claim(binary, replay, active_session, timeout=190.0)
                if not error:
                    replay_state_dir = _extract_replay_state_dir(replay_res, active_session) or native_state_dir
                    self._native_state_dir = replay_state_dir
            else:
                if not self.state_dir:
                    self.state_dir = tempfile.mkdtemp(prefix="mobile-ad-")
                if not self.session:
                    self.session = f"mobile-{uuid4().hex}"
                active_session = self.session
                target = [*device_flags, "--session", active_session, "--state-dir", self.state_dir]
                launch = [binary, "open", self.args.app_id, *target, "--relaunch", "--no-snapshot", "--json"]
                _, error = self._retry_if_orphan_claim(binary, launch, active_session, timeout=120.0)
                if error:
                    return {"status": "error", "log": f"agent-device open: {error[:4000]}", "screenshot": ""}
                replay = [binary, "replay", str(flow_path), "--maestro", *target, "--timeout", "180000", "--json"]
                replay_res = run_text(replay, timeout=190.0)
                error = _agent_error(replay_res)
                replay_state_dir = self.state_dir

            if "DEVICE_IN_USE" in error or "DEVICE_CLAIM_LIVE_OWNER" in error:
                return {"status": "error", "log": f"agent-device replay: {error[:4000]}", "screenshot": ""}

            log = f"agent-device replay: {error[:4000] or 'passed'}"
            png = ""
            try:
                png = self._screenshot(path, session=active_session, state_dir=replay_state_dir)
                scaled_path = path.with_name(f"{path.stem}.scaled.png")
                if scaled_path.is_file():
                    path = scaled_path
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
                log += f"\nscreenshot error: {str(exc)[:500]}"
            status = "passed"
            unsupported = False
            if error:
                unsupported = bool(UNSUPPORTED_RE.search(error)) and not error.upper().startswith("ASSERTION")
                status = "failed" if not unsupported and ASSERTION_RE.search(error) else "error"
            return {
                "status": status, "log": log, "screenshot": png,
                "screenshot_path": str(path) if png else "", "unsupported": unsupported,
            }
        finally:
            if native_ad and active_session:
                try:
                    self._close_agent_session(active_session, state_dir=replay_state_dir)
                finally:
                    self._native_session = self._native_state_dir = ""
                    if native_state_dir:
                        shutil.rmtree(native_state_dir, ignore_errors=True)
            if android:
                _restore_android_device_state(self.tools["adb"], self.serial)

    def legacy_attempt(self, path: Path, text: str, case_dir: Path, attempt: int) -> dict:
        self._close_agent_session()
        self.engines_used.add("legacy")
        if self.args.platform == "android":
            if self.skip_reinstall is None:
                adb = self.tools.get("adb")
                self.skip_reinstall = bool(adb and android_maestro_driver_ready(adb, self.serial))
            return _run_android_attempt(self.tools, self.serial, self.args.app_id, path, case_dir, attempt,
                                        skip_driver_reinstall=self.skip_reinstall)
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


def _run_android_attempt(tools: dict, serial: str, app_id: str, flow_path: Path, out_dir: Path, attempt: int, *, skip_driver_reinstall: bool) -> dict:
    adb = tools["adb"]
    maestro = tools["maestro"]
    if not adb or not maestro:
        raise RuntimeError("adb and maestro are required for Android execution")
    art_dir = out_dir / f"attempt-{attempt}"
    art_dir.mkdir(parents=True, exist_ok=True)
    cmd = [maestro, "--udid", serial, "test", "--no-ansi", "--debug-output", str(art_dir)]
    if skip_driver_reinstall:
        cmd.append("--no-reinstall-driver")
    cmd.append(str(flow_path))
    try:
        run_text([adb, "-s", serial, "shell", "am", "force-stop", app_id], timeout=5.0)
        run_text([adb, "-s", serial, "shell", "monkey", "-p", app_id, "-c", "android.intent.category.LAUNCHER", "1"], timeout=8.0)
        time.sleep(1.2)
        res = run_text(cmd, timeout=180.0)
        combined = (res.stdout + "\n" + res.stderr).strip()[-7000:]
        shot_path = art_dir / "screenshot.png"
        png_b64 = ""
        try:
            png = capture_android_png(adb, serial, shot_path)
            png_b64, shot_path = _encode_png_with_scale(png, shot_path)
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
            combined += f"\nscreenshot error: {str(exc)[:500]}"
    finally:
        # Release Maestro's Android UiAutomation slot so subsequent agent-device cases do not contend
        run_text([adb, "-s", serial, "shell", "am", "force-stop", "dev.mobile.maestro.test"], timeout=3.0)
        run_text([adb, "-s", serial, "shell", "am", "force-stop", "dev.mobile.maestro"], timeout=3.0)
        _restore_android_device_state(adb, serial)
    if res.code == 0:
        return {"status": "passed", "log": combined, "screenshot": png_b64, "screenshot_path": str(shot_path)}
    is_assert = any(k in combined.lower() for k in ("assertion", "not visible", "element not found", "failed"))
    return {"status": "failed" if is_assert else "error", "log": combined, "screenshot": png_b64, "screenshot_path": str(shot_path)}


def _run_ios_attempt(wda: _LocalWdaClient, flow_text: str, out_dir: Path, attempt: int) -> dict:
    art_dir = out_dir / f"attempt-{attempt}"
    art_dir.mkdir(parents=True, exist_ok=True)
    logs = []
    status = "passed"
    png_b64 = ""
    shot_path = art_dir / "screenshot.png"
    try:
        # Guard: validate ENTIRE YAML AST before relaunching or touching the device (zero partial clicks!)
        parsed_steps = _parse_wda_yaml_steps(flow_text)
        # Guard: always enforce launch-v1 retained-state restart between cases & attempts
        wda.relaunch()
        for cmd, fields in parsed_steps:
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
    return {"status": status, "log": "\n".join(logs), "screenshot": png_b64, "screenshot_path": str(shot_path)}


@dataclass(frozen=True)
class _Flow:
    path: Path
    text: str
    engine: str
    bundle: dict[Path, bytes]
    bundle_digest: str

    @classmethod
    def load(cls, path: Path, requested: str, tools: dict, platform: str = ""):
        path = path.expanduser().resolve()
        bundle, bundle_digest = collect_flow_bundle(path)
        text = bundle[path].decode("utf-8-sig")
        engine = _resolve_engine(requested, path, text, tools, platform=platform, bundle=bundle)
        return cls(path, text, engine, bundle, bundle_digest)


def _materialize_frozen_flow(flow: _Flow, base_dir: Path) -> tuple[Path, Path]:
    """Write the already-approved in-memory flow bundle into an isolated directory to eliminate post-approval TOCTOU."""
    stage_root = base_dir / f".frozen-{uuid4().hex[:12]}"
    stage_root.mkdir(parents=True, exist_ok=True)
    root_dir = flow.path.parent
    for orig_path, raw_bytes in flow.bundle.items():
        rel = orig_path.relative_to(root_dir)
        dest = stage_root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw_bytes)
    frozen_entry = stage_root / flow.path.relative_to(root_dir)
    return stage_root, frozen_entry


def _execute_single_case(
    device: _DeviceWorker, *, case_id: str, title: str, requirement_id: str, flow: _Flow, out_dir: Path,
    requirement_ids: list[str] | None = None,
) -> tuple[dict, str, str]:
    if not identifier(case_id):
        raise ValueError(f"invalid case ID: {case_id}")
    case_dir = out_dir / case_id
    case_dir.mkdir(parents=True, exist_ok=True)
    engine = flow.engine
    frozen_dir, frozen_path = _materialize_frozen_flow(flow, case_dir)

    def run_once(attempt: int) -> dict:
        nonlocal engine
        prefix = ""
        try:
            if engine == "agent-device":
                result = device.agent_attempt(frozen_path, case_dir, attempt)
                if device.args.engine != "auto" or frozen_path.suffix.lower() == ".ad" or not result.get("unsupported"):
                    return result
                # One capability fallback, not a reproduction. Any retry stays on legacy.
                prefix = result["log"] + "\n[engine-fallback: agent-device -> legacy]\n"
                engine = "legacy"
                if device.args.platform == "ios":
                    # Pre-flight full YAML AST before connecting WDA or touching the device.
                    _parse_wda_yaml_steps(flow.text)
            result = device.legacy_attempt(frozen_path, flow.text, case_dir, attempt)
            result["log"] = prefix + result["log"]
            return result
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
            return {"status": "error", "log": f"{prefix}{engine} execution error: {exc}", "screenshot": ""}

    try:
        result = run_once(1)
        if result["status"] == "failed" and device.args.repro:
            retry = run_once(2)
            reproduced = retry["status"] == "failed"
            if reproduced and not result["screenshot"]:
                result["screenshot"] = retry["screenshot"]
                result["screenshot_path"] = retry.get("screenshot_path", "")
            summary = f"[Attempt 1: failed] [Attempt 2: {retry['status']}]"
            if result["screenshot"]:
                label = "confirmed_defect" if reproduced else "pending_confirmation"
                result.update(defect_label=label, reproduction_status="reproduced" if reproduced else "not_reproduced",
                              reproduction_attempts=2)
                summary += f" classification={label}"
            result["log"] += f"\n{summary}\n{retry['log']}"
    finally:
        shutil.rmtree(frozen_dir, ignore_errors=True)
    if result["status"] in ("passed", "failed") and not result["screenshot"]:
        result["log"] += f"\nNo attributable {result['status']} screenshot"
        result["status"] = "error"

    case_record: dict = {
        "id": case_id,
        "title": title or case_id,
        "mode": "auto",
        "requirement_ids": list(requirement_ids) if requirement_ids else [requirement_id],
        "status": result["status"],
        "log": f"[engine: {engine}] [device: {device.serial}]\n" + result["log"][:16000],
        "screenshot": result["screenshot"],
    }
    for key in ("defect_label", "reproduction_status", "reproduction_attempts"):
        if key in result:
            case_record[key] = result[key]

    record_path = case_dir / f"{case_id}_result.json"
    record_path.write_text(json.dumps(case_record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    shot_path = result.get("screenshot_path", "") if result["screenshot"] else ""
    return case_record, shot_path, engine


def _require_approval(
    args: argparse.Namespace,
    *,
    requested_case_ids: list[str],
    route: str,
    requested_flow_digests: dict[str, str] | None = None,
    scenario_sha256: str = "",
    bindings_sha256: str = "",
    scenario_bundle_sha256: str = "",
) -> dict:
    approval_arg = getattr(args, "approval", "") or ""
    if not approval_arg:
        raise ApprovalContractError(
            f"'{route}' requires --approval <approval.json> confirming human-selected cases "
            "(create after human sign-off via approval_contract.py create)"
        )
    cases_arg = getattr(args, "cases", "") or ""
    review_arg = getattr(args, "review", "") or ""
    return verify_approval(
        Path(approval_arg),
        requested_case_ids=requested_case_ids,
        route=route,
        cases_path=Path(cases_arg) if cases_arg else None,
        review_path=Path(review_arg) if review_arg else None,
        requested_flow_digests=requested_flow_digests,
        scenario_sha256=scenario_sha256,
        bindings_sha256=bindings_sha256,
        scenario_bundle_sha256=scenario_bundle_sha256,
    )


def cmd_run_flow(args) -> int:
    tools = discover_tools()
    flow = _Flow.load(Path(args.flow), args.engine, tools, platform=args.platform)
    _require_approval(
        args,
        requested_case_ids=[args.case_id],
        route="flow",
        requested_flow_digests={args.case_id: flow.bundle_digest},
    )
    out_dir = Path(args.out).expanduser().resolve()
    with acquire_leases([device_resource_key(args.platform, args.serial)], command="run-flow"):
        device = _DeviceWorker(tools, args, args.serial)
        try:
            case_record, shot_path, engine = _execute_single_case(
                device, case_id=args.case_id, title=args.title or args.case_id, requirement_id=args.requirement_id,
                flow=flow, out_dir=out_dir,
            )
        finally:
            device.close()

    summary = {k: v for k, v in case_record.items() if k != "screenshot"}
    summary["has_screenshot"] = bool(case_record["screenshot"])
    summary["screenshot_path"] = shot_path
    summary["skip_driver_reinstall"] = bool(device.skip_reinstall)
    summary["engine"] = engine
    print(json.dumps({"ok": True, "result": summary}, ensure_ascii=False, indent=2))
    return 0 if case_record["status"] == "passed" else 1


def _compute_run_status(cases: list[dict], selected_case_ids: list[str] | None = None) -> str:
    if selected_case_ids is not None:
        sel = set(selected_case_ids)
        relevant = [c for c in cases if c.get("id") in sel]
    else:
        relevant = [c for c in cases if c.get("status") != "not_run"]
    statuses = {c.get("status") for c in relevant}
    if not relevant:
        return "error"
    if "interrupted" in statuses:
        return "interrupted"
    if "canceled" in statuses:
        return "canceled"
    if "failed" in statuses:
        return "failed"
    if "error" in statuses:
        return "error"
    if "blocked" in statuses:
        return "blocked"
    if statuses & {"unknown", "not_run", "skipped"}:
        return "unknown"
    if statuses <= {"passed", "flaky"}:
        return "flaky" if "flaky" in statuses else "passed"
    return "blocked"


def _write_manifest(
    out_dir: Path,
    *,
    project_id: str,
    requirement_id: str,
    app_id: str,
    serial: str,
    cases: list[dict],
    run_id: str = "",
    task_id: str = "",
    cases_digest: str = "",
    selected_case_ids: list[str] | None = None,
    coverage_scope: str = "",
    phase: str = "final",
) -> Path:
    frozen_run_id = run_id or f"run-{uuid4().hex[:16]}"
    frozen_task_id = task_id or f"local-suite-{uuid4().hex[:12]}"
    sel_ids = (
        list(selected_case_ids)
        if selected_case_ids is not None
        else [c["id"] for c in cases if c.get("mode") == "auto"]
    )
    selection_digest = hashlib.sha256(
        json.dumps(sel_ids, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    digest = cases_digest or selection_digest
    partial_path = out_dir / "manifest.partial.json"

    if phase == "running":
        checkpoint = {
            "phase": "running",
            "project_id": project_id,
            "task_id": frozen_task_id,
            "requirement_id": requirement_id,
            "case_revision": "local-v1",
            "run_id": frozen_run_id,
            "version_id": "v1",
            "digest": digest,
            "selection_digest": selection_digest,
            "selected_case_ids": sel_ids,
            "coverage_scope": coverage_scope or "selected_only",
            "app_id": app_id,
            "environment_revision": "launch-v1",
            "serial": serial,
            "run_status": "unknown",
            "cases": cases,
        }
        payload = json.dumps(checkpoint, ensure_ascii=False, indent=2) + "\n"
        if len(payload.encode("utf-8")) > MAX_MANIFEST_BYTES:
            raise ValueError(
                f"manifest exceeds the {MAX_MANIFEST_BYTES // (1024 * 1024)} MiB report limit; split this suite into smaller batches"
            )
        atomic_write(partial_path, payload)
        return partial_path

    run_status = _compute_run_status(cases, sel_ids)
    manifest = {
        "project_id": project_id,
        "task_id": frozen_task_id,
        "requirement_id": requirement_id,
        "case_revision": "local-v1",
        "run_id": frozen_run_id,
        "version_id": "v1",
        "digest": digest,
        "selection_digest": selection_digest,
        "selected_case_ids": sel_ids,
        "coverage_scope": coverage_scope or "selected_only",
        "app_id": app_id,
        "environment_revision": "launch-v1",
        "serial": serial,
        "run_status": run_status,
        "cases": cases,
    }
    manifest_path = out_dir / "manifest.json"
    payload = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    if len(payload.encode("utf-8")) > MAX_MANIFEST_BYTES:
        raise ValueError(
            f"manifest exceeds the {MAX_MANIFEST_BYTES // (1024 * 1024)} MiB report limit; split this suite into smaller batches"
        )
    atomic_write(manifest_path, payload)
    partial_path.unlink(missing_ok=True)
    return manifest_path


def cmd_run_suite(args) -> int:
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
    if not 1 <= len(items) <= MAX_REPORT_CASES:
        raise ValueError(f"a report requires 1 to {MAX_REPORT_CASES} flows; split larger suites into batches")
    if not all(identifier(v) for v in (args.project_id, args.requirement_id, args.app_id, *serials)):
        raise ValueError("invalid project, requirement, app or device ID for the report")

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

    flow_digests = {item["id"]: item["flow"].bundle_digest for item in items}
    selected_case_ids = [item["id"] for item in items]
    appr = _require_approval(
        args,
        requested_case_ids=selected_case_ids,
        route="suite",
        requested_flow_digests=flow_digests,
    )

    # Use frozen cases.json (read ONCE during approval verification) for full-requirement coverage when available.
    frozen_req_cases: list[dict] = []
    coverage_scope = "selected_only"
    cases_digest = ""
    frozen_cases_doc = appr.get("cases_doc")
    if isinstance(frozen_cases_doc, list):
        candidate_req_cases = [
            c for c in frozen_cases_doc
            if isinstance(c, dict)
            and isinstance(c.get("id"), str)
            and isinstance(c.get("requirement_ids"), list)
            and args.requirement_id in c["requirement_ids"]
        ]
        by_id = {c["id"]: c for c in candidate_req_cases}
        if all(cid in by_id for cid in selected_case_ids):
            if len(candidate_req_cases) > MAX_REPORT_CASES:
                raise ValueError(
                    f"requirement '{args.requirement_id}' has {len(candidate_req_cases)} frozen cases, "
                    f"exceeding the {MAX_REPORT_CASES}-case report limit"
                )
            for item in items:
                fc = by_id[item["id"]]
                if fc.get("mode") != "auto":
                    raise ValueError(f"selected case '{item['id']}' has mode '{fc.get('mode')}' in frozen cases.json")
                if isinstance(fc.get("title"), str) and fc["title"].strip():
                    item["title"] = fc["title"]
                item["requirement_ids"] = list(fc["requirement_ids"])
            frozen_req_cases = candidate_req_cases
            coverage_scope = "full_requirement"
            cases_digest = str(appr.get("cases_digest") or "")

    frozen_run_id = f"run-{uuid4().hex[:16]}"
    frozen_task_id = f"local-suite-{uuid4().hex[:12]}"
    lock = threading.Lock()
    stop_event = threading.Event()
    results_by_id: dict[str, dict] = {}
    engines_used = set()

    def build_final_cases() -> list[dict]:
        selected_records: dict[str, dict] = {}
        for it in items:
            cid = it["id"]
            if cid in results_by_id:
                selected_records[cid] = results_by_id[cid]
            else:
                selected_records[cid] = {
                    "id": cid,
                    "title": it["title"],
                    "mode": "auto",
                    "requirement_ids": list(it.get("requirement_ids") or [it["requirement_id"]]),
                    "status": "interrupted",
                    "log": "suite execution interrupted before case completed",
                    "screenshot": "",
                }
        if not frozen_req_cases:
            return [selected_records[it["id"]] for it in items]
        merged: list[dict] = []
        for fc in frozen_req_cases:
            cid = fc["id"]
            if cid in selected_records:
                merged.append(selected_records[cid])
            else:
                merged.append({
                    "id": cid,
                    "title": str(fc.get("title") or cid),
                    "mode": str(fc.get("mode") or "auto"),
                    "requirement_ids": list(fc.get("requirement_ids") or [args.requirement_id]),
                    "status": "not_run",
                    "log": "",
                    "screenshot": "",
                })
        return merged

    def worker(worker_serial: str, shard: list[dict]):
        device = _DeviceWorker(tools, args, worker_serial)
        try:
            for item in shard:
                if stop_event.is_set():
                    break
                try:
                    rec, _, _ = _execute_single_case(
                        device, case_id=item["id"], title=item["title"], requirement_id=item["requirement_id"],
                        flow=item["flow"], out_dir=out_dir,
                        requirement_ids=item.get("requirement_ids"),
                    )
                except Exception as exc:
                    rec = {
                        "id": item["id"],
                        "title": item["title"],
                        "mode": "auto",
                        "requirement_ids": list(item.get("requirement_ids") or [item["requirement_id"]]),
                        "status": "error",
                        "log": f"suite case execution error: {exc}",
                        "screenshot": "",
                    }
                with lock:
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
                        run_id=frozen_run_id,
                        task_id=frozen_task_id,
                        cases_digest=cases_digest,
                        selected_case_ids=selected_case_ids,
                        coverage_scope=coverage_scope,
                        phase="running",
                    )
        finally:
            device.close()

    shards = [items[i::len(serials)] for i in range(len(serials))]
    lease_keys = [device_resource_key(args.platform, s) for s in serials]
    manifest_path: Path | None = None
    final_cases: list[dict] = []
    with acquire_leases(lease_keys, command="run-suite"):
        try:
            if len(serials) == 1:
                worker(serials[0], shards[0])
            else:
                pool = ThreadPoolExecutor(max_workers=len(serials))
                futs = [pool.submit(worker, s, sh) for s, sh in zip(serials, shards) if sh]
                try:
                    for fut in futs:
                        fut.result()
                except BaseException:
                    stop_event.set()
                    raise
                finally:
                    pool.shutdown(wait=True)
        except BaseException:
            stop_event.set()
            final_cases = build_final_cases()
            try:
                _write_manifest(
                    out_dir,
                    project_id=args.project_id,
                    requirement_id=args.requirement_id,
                    app_id=args.app_id,
                    serial=serials[0],
                    cases=final_cases,
                    run_id=frozen_run_id,
                    task_id=frozen_task_id,
                    cases_digest=cases_digest,
                    selected_case_ids=selected_case_ids,
                    coverage_scope=coverage_scope,
                    phase="final",
                )
            except Exception:
                pass
            raise
        final_cases = build_final_cases()
        manifest_path = _write_manifest(
            out_dir,
            project_id=args.project_id,
            requirement_id=args.requirement_id,
            app_id=args.app_id,
            serial=serials[0],
            cases=final_cases,
            run_id=frozen_run_id,
            task_id=frozen_task_id,
            cases_digest=cases_digest,
            selected_case_ids=selected_case_ids,
            coverage_scope=coverage_scope,
            phase="final",
        )

    sel_set = set(selected_case_ids)
    selected_final = [c for c in final_cases if c["id"] in sel_set]
    run_status = _compute_run_status(final_cases, selected_case_ids)
    counts = {
        "total": len(final_cases),
        "selected": len(selected_final),
        "unselected_auto": sum(c["mode"] == "auto" and c["id"] not in sel_set for c in final_cases),
        "manual": sum(c["mode"] == "manual" for c in final_cases),
        "passed": sum(c["status"] == "passed" for c in selected_final),
        "failed": sum(c["status"] == "failed" for c in selected_final),
        "error": sum(c["status"] == "error" for c in selected_final),
        "interrupted": sum(c["status"] == "interrupted" for c in selected_final),
        "confirmed_defects": sum(c.get("defect_label") == "confirmed_defect" for c in selected_final),
        "pending_defects": sum(c.get("defect_label") == "pending_confirmation" for c in selected_final),
        "coverage_scope": coverage_scope,
        "run_status": run_status,
    }
    print(json.dumps({
        "ok": True,
        "manifest_path": str(manifest_path),
        "serials": serials,
        "engines_used": sorted(engines_used),
        "summary": counts,
    }, ensure_ascii=False, indent=2))
    return 0 if run_status == "passed" else 1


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


def cmd_inspect_locators(args) -> int:
    diag = analyze_snapshot_file(Path(args.input), shadow_area_ratio=args.shadow_threshold)
    payload = json.dumps(diag, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        out_path = Path(args.out).expanduser().resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(out_path, payload)
    print(payload, end="")
    return 0


def cmd_run_scenario(args) -> int:
    tools = discover_tools()
    bindings_path = Path(args.bindings).expanduser()
    scenario_path = Path(args.scenario).expanduser()
    out_dir = Path(args.out).expanduser()
    compiled_snapshot = None
    approval_id = ""
    if not args.validate_only:
        # Compile ONCE before approval verification and pass the exact frozen snapshot to run_scenario (no TOCTOU window!)
        compiled_snapshot = load_and_validate_scenario(
            scenario_path,
            bindings_path=bindings_path,
            forbidden_binding_roots=(SKILL_ROOT.parents[1],),
        )
        appr = _require_approval(
            args,
            requested_case_ids=[compiled_snapshot.case_id],
            route="scenario",
            scenario_sha256=compiled_snapshot.scenario_sha256,
            bindings_sha256=compiled_snapshot.bindings_sha256,
            scenario_bundle_sha256=compiled_snapshot.bundle_sha256,
        )
        approval_id = str(appr.get("approval_id") or "")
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
        approval_id=approval_id,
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

    p_loc = sub.add_parser("inspect-locators", help="Read-only cross-framework locator diagnostic on a UI snapshot JSON/XML")
    p_loc.add_argument("--input", required=True, help="Path to agent-device snapshot JSON, WDA XML, or Android UIAutomator XML")
    p_loc.add_argument("--shadow-threshold", type=float, default=0.35, help="Container area ratio threshold for advisory shadowing signal")
    p_loc.add_argument("--out", default="", help="Optional path to write diagnostic JSON")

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
        command.add_argument("--engine", choices=ENGINES, default="auto",
                             help="auto (default): Android YAML prefers Maestro when installed (else agent-device); iOS YAML prefers agent-device with WDA fallback")

    p_scen = sub.add_parser("run-scenario", help="Execute a v1.3.0 cross-device multi-account stateful trade scenario")
    p_scen.add_argument("--scenario", required=True, help="Path to scenario.json (schema: scenario-v1)")
    p_scen.add_argument(
        "--bindings",
        default=str(Path.home() / ".config" / "mobile-app-agent" / "bindings.local.json"),
        help="Path to private local bindings JSON (outside repo, chmod 600, no plaintext passwords)",
    )
    p_scen.add_argument("--out", default="./artifacts/scenario", help="Output directory for evidence and scenario-manifest.json")
    p_scen.add_argument("--validate-only", action="store_true", help="Statically validate scenario, bindings, and stage YAMLs without touching devices")

    for command in (p_run, p_suite, p_scen):
        command.add_argument("--approval", default="", help="Path to human-confirmed mobile-approval-v1 JSON receipt (required for execution)")
        command.add_argument("--cases", default="", help="Optional path to cases.json to re-verify cases_digest against approval")
        command.add_argument("--review", default="", help="Optional path to review-manifest.json to re-verify readiness and preconditions")

    args = parser.parse_args()
    if args.command == "devices":
        return cmd_devices(args)
    if args.command == "wda":
        return cmd_wda(args)
    if args.command == "inspect":
        return cmd_inspect(args)
    if args.command == "inspect-locators":
        try:
            return cmd_inspect_locators(args)
        except (OSError, ValueError) as exc:
            print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
            return 2
    if args.command == "page-map":
        return cmd_page_map(args)
    try:
        if args.command == "run-flow":
            return cmd_run_flow(args)
        if args.command == "run-scenario":
            return cmd_run_scenario(args)
        return cmd_run_suite(args)
    except (OSError, ValueError, ApprovalContractError, DeviceLeaseError, ScenarioContractError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
