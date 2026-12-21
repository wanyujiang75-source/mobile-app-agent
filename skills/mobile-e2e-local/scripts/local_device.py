#!/usr/bin/env python3
"""Standalone high-speed Android & iOS real-device CLI for Codex mobile-e2e-local.

Subcommands:
  devices   - Concurrently discover Android (USB/AVD) & physical iOS devices (--platform, --serial, --fast).
  wda       - Manage persistent WebDriverAgent daemon (start / status / stop) with test-without-building cache.
  inspect   - Capture live UI tree XML, optional --compact filtered nodes (preserving unlabeled clickables), & PNG.
  page-map  - Manage local (app_id, app_build)-scoped selector cache (get / put / clear).
  run-flow  - Run a single launch-v1 Maestro YAML flow with smart --no-reinstall-driver & 2nd-attempt repro.
  run-suite - Batch-run a suite/directory reusing persistent WDA/driver state, writing manifest.json incrementally.
"""

from __future__ import annotations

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
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener
import xml.etree.ElementTree as ET

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from ios_probe import (
    check_wda_url,
    discover_signing_identities,
    discover_wda_project,
    list_ios_apps,
    list_ios_devices,
    validate_wda_url,
)

SKILL_ROOT = SCRIPT_DIR.parent
WDA_STATE_DIR = SKILL_ROOT / ".wda_state"
WDA_DERIVED_ROOT = SKILL_ROOT / ".wda-derived-data"
PAGE_MAP_PATH = SKILL_ROOT / ".page_map.json"
DEFAULT_WDA_IDLE_SECONDS = 1800

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
ELEMENT_KEY = "element-6066-11e4-a52e-4f735466cecf"
SERVER_URL_RE = re.compile(r"ServerURLHere->(http://[^<\s]+)<-ServerURLEnd")
CLEAR_STATE_RE = re.compile(r"clearState\s*:\s*true", re.I)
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


def discover_tools() -> dict[str, str | None]:
    home = Path.home()
    sdk_roots = [
        Path(os.environ[k]).expanduser()
        for k in ("ANDROID_HOME", "ANDROID_SDK_ROOT")
        if os.environ.get(k)
    ] + [home / "Library/Android/sdk", home / "Android/Sdk"]
    return {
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
    entry: dict = {
        "platform": "android",
        "serial": serial,
        "state": state,
        "kind": "emulator" if serial.startswith("emulator-") else "physical",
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
    entry: dict = {
        "platform": "ios",
        "serial": dev["serial"],
        "label": dev["label"],
        "os_version": dev["os_version"],
        "transport": dev["transport"],
        "developer_mode": dev["developer_mode"],
        "ddi_available": dev["ddi_available"],
        "wda_daemon_url": active_wda_url_for(dev["serial"]),
        "wda_runners": [],
        "installed_apps": [],
    }
    if fast:
        return entry
    try:
        apps, wda_runners = list_ios_apps(lambda args, timeout=6.0: run_text(args, timeout=min(timeout, 6.0)), xcrun, dev["serial"])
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
            d for d in list_ios_devices(run_text, tools["xcrun"])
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
        if args.serial:
            if _load_wda_state(args.serial):
                _cleanup_stale_wda(args.serial)
                stopped.append(args.serial)
        else:
            for f in sorted(WDA_STATE_DIR.glob("*.json")):
                udid = f.stem
                _cleanup_stale_wda(udid)
                stopped.append(udid)
        print(json.dumps({"ok": True, "stopped": stopped}, ensure_ascii=False, indent=2))
        return 0

    # action == "start"
    if not args.serial:
        print(json.dumps({"ok": False, "error": "--serial is required for wda start"}), file=sys.stderr)
        return 2
    existing = active_wda_url_for(args.serial)
    if existing:
        st = _load_wda_state(args.serial) or {"udid": args.serial, "wda_url": existing}
        print(json.dumps({"ok": True, "reused": True, **st}, ensure_ascii=False, indent=2))
        return 0
    _cleanup_stale_wda(args.serial)
    try:
        st = _spawn_wda_process(
            tools, args.serial, args.team_id or "", args.wda_bundle_id or "com.mobileqa.WebDriverAgentRunner",
            allow_cached=not args.rebuild,
        )
        print(json.dumps({"ok": True, "reused": False, **st}, ensure_ascii=False, indent=2))
        return 0
    except RuntimeError as exc:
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


def _run_android_attempt(tools: dict, serial: str, app_id: str, flow_path: Path, out_dir: Path, attempt: int, *, skip_driver_reinstall: bool) -> dict:
    adb = tools["adb"]
    maestro = tools["maestro"]
    if not adb or not maestro:
        raise RuntimeError("adb and maestro are required for Android execution")
    run_text([adb, "-s", serial, "shell", "am", "force-stop", app_id], timeout=5.0)
    run_text([adb, "-s", serial, "shell", "monkey", "-p", app_id, "-c", "android.intent.category.LAUNCHER", "1"], timeout=8.0)
    time.sleep(1.2)
    art_dir = out_dir / f"attempt-{attempt}"
    art_dir.mkdir(parents=True, exist_ok=True)
    cmd = [maestro, "--udid", serial, "test", "--no-ansi", "--debug-output", str(art_dir)]
    if skip_driver_reinstall:
        cmd.append("--no-reinstall-driver")
    cmd.append(str(flow_path))
    try:
        res = run_text(cmd, timeout=180.0)
        shot_path = art_dir / "screenshot.png"
        png_b64 = ""
        try:
            png_bytes = capture_android_png(adb, serial, shot_path)
            png_b64 = base64.b64encode(png_bytes).decode("ascii")
        except Exception:
            pass
    finally:
        _restore_android_device_state(adb, serial)
    combined = (res.stdout + "\n" + res.stderr).strip()[-8000:]
    if res.code == 0:
        return {"status": "passed", "log": combined, "screenshot": png_b64, "screenshot_path": str(shot_path)}
    is_assert = any(k in combined.lower() for k in ("assertion", "not visible", "element not found", "failed"))
    return {"status": "failed" if is_assert else "error", "log": combined, "screenshot": png_b64, "screenshot_path": str(shot_path)}


def _run_ios_attempt(tools: dict, serial: str, app_id: str, flow_text: str, out_dir: Path, attempt: int, wda_url: str, team_id: str, *, shared_wda: _LocalWdaClient | None = None) -> dict:
    art_dir = out_dir / f"attempt-{attempt}"
    art_dir.mkdir(parents=True, exist_ok=True)
    wda = shared_wda or _LocalWdaClient(tools, serial, app_id, wda_url=wda_url, team_id=team_id, keep_daemon=True)
    logs = []
    status = "passed"
    png_b64 = ""
    shot_path = art_dir / "screenshot.png"
    try:
        if shared_wda is None:
            wda.connect()
        # Guard: always enforce launch-v1 retained-state restart between cases & attempts
        wda.relaunch()
        body_lines = flow_text.split("---", 1)[1].splitlines() if "---" in flow_text else flow_text.splitlines()
        i = 0
        while i < len(body_lines):
            line = body_lines[i].rstrip()
            i += 1
            if not line.strip() or line.strip().startswith("#"):
                continue
            m = STEP_RE.fullmatch(line)
            if not m:
                continue
            cmd, raw = m.groups()
            fields: dict[str, str] = {}
            if raw is None and line.endswith(":"):
                while i < len(body_lines) and (fm := FIELD_RE.fullmatch(body_lines[i])):
                    fields[fm.group(1)] = fm.group(2).strip().strip("'\"")
                    i += 1
            elif raw is not None:
                fields["text"] = raw.strip().strip("'\"")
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
            elif cmd == "waitForAnimationToEnd":
                time.sleep(0.4)
        try:
            raw_png = wda.screenshot()
            shot_path.write_bytes(raw_png)
            png_b64 = base64.b64encode(raw_png).decode("ascii")
        except Exception as exc:
            logs.append(f"screenshot error: {exc}")
    except Exception as exc:
        status = "error"
        logs.append(f"iOS execution error: {exc}")
    finally:
        if shared_wda is None:
            wda.close()
    return {"status": status, "log": "\n".join(logs), "screenshot": png_b64, "screenshot_path": str(shot_path)}


def _execute_single_case(
    tools: dict,
    *,
    platform: str,
    serial: str,
    app_id: str,
    case_id: str,
    title: str,
    requirement_id: str,
    flow_path: Path,
    out_dir: Path,
    repro: bool,
    wda_url: str,
    team_id: str,
    skip_driver_reinstall: bool,
    shared_wda: _LocalWdaClient | None = None,
) -> tuple[dict, str]:
    flow_text = flow_path.read_text(encoding="utf-8")
    if CLEAR_STATE_RE.search(flow_text):
        raise ValueError("launch-v1 forbids clearState: true; keep existing user login/data")

    case_dir = out_dir / case_id
    case_dir.mkdir(parents=True, exist_ok=True)

    def run_once(attempt: int) -> dict:
        if platform == "android":
            return _run_android_attempt(tools, serial, app_id, flow_path, case_dir, attempt, skip_driver_reinstall=skip_driver_reinstall)
        return _run_ios_attempt(tools, serial, app_id, flow_text, case_dir, attempt, wda_url, team_id, shared_wda=shared_wda)

    result = run_once(1)
    if result["status"] == "failed" and repro:
        retry = run_once(2)
        reproduced = retry["status"] == "failed"
        label = "confirmed_defect" if reproduced else "pending_confirmation"
        repro_status = "reproduced" if reproduced else "not_reproduced"
        if reproduced and not result["screenshot"]:
            result["screenshot"] = retry["screenshot"]
            result["screenshot_path"] = retry["screenshot_path"]
        summary = f"[Attempt 1: failed] [Attempt 2: {retry['status']}] classification={label}"
        if result["screenshot"]:
            result.update(defect_label=label, reproduction_status=repro_status, reproduction_attempts=2)
        else:
            result["status"] = "error"
            summary += " (no attributable failure screenshot)"
        result["log"] = (result["log"].rstrip() + "\n" + summary).strip()

    case_record: dict = {
        "id": case_id,
        "title": title or case_id,
        "mode": "auto",
        "requirement_ids": [requirement_id],
        "status": result["status"],
        "log": result["log"],
        "screenshot": result["screenshot"],
    }
    for key in ("defect_label", "reproduction_status", "reproduction_attempts"):
        if key in result:
            case_record[key] = result[key]

    record_path = case_dir / f"{case_id}_result.json"
    record_path.write_text(json.dumps(case_record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return case_record, result.get("screenshot_path", "")


def cmd_run_flow(args) -> int:
    tools = discover_tools()
    flow_path = Path(args.flow).expanduser().resolve()
    out_dir = Path(args.out).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    skip_reinstall = bool(args.platform == "android" and tools["adb"] and android_maestro_driver_ready(tools["adb"], args.serial))
    try:
        case_record, shot_path = _execute_single_case(
            tools,
            platform=args.platform,
            serial=args.serial,
            app_id=args.app_id,
            case_id=args.case_id,
            title=args.title or args.case_id,
            requirement_id=args.requirement_id,
            flow_path=flow_path,
            out_dir=out_dir,
            repro=args.repro,
            wda_url=args.wda_url or "",
            team_id=args.team_id or "",
            skip_driver_reinstall=skip_reinstall,
        )
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 2

    summary = {k: v for k, v in case_record.items() if k != "screenshot"}
    summary["has_screenshot"] = bool(case_record["screenshot"])
    summary["screenshot_path"] = shot_path
    summary["skip_driver_reinstall"] = skip_reinstall
    print(json.dumps({"ok": True, "result": summary}, ensure_ascii=False, indent=2))
    return 0 if case_record["status"] == "passed" else 1


def _write_manifest(out_dir: Path, *, project_id: str, requirement_id: str, app_id: str, serial: str, cases: list[dict]) -> Path:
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
    manifest_path = out_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest_path


def cmd_run_suite(args) -> int:
    tools = discover_tools()
    out_dir = Path(args.out).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    items: list[dict] = []
    if args.suite:
        raw = json.loads(Path(args.suite).expanduser().read_text(encoding="utf-8"))
        for idx, entry in enumerate(raw):
            items.append({
                "id": entry.get("id") or f"TC-{idx+1:03d}",
                "title": entry.get("title") or entry.get("id") or f"TC-{idx+1:03d}",
                "flow": Path(entry["flow"]).expanduser().resolve(),
                "requirement_id": entry.get("requirement_id") or args.requirement_id,
            })
    elif args.flows_dir:
        for idx, fpath in enumerate(sorted(Path(args.flows_dir).expanduser().glob("*.yaml"))):
            cid = re.sub(r"[^A-Za-z0-9_-]", "-", fpath.stem)[:64] or f"TC-{idx+1:03d}"
            items.append({"id": cid, "title": cid, "flow": fpath.resolve(), "requirement_id": args.requirement_id})
    else:
        print(json.dumps({"ok": False, "error": "provide --suite <suite.json> or --flows-dir <dir>"}), file=sys.stderr)
        return 2

    serials = [s.strip() for s in (args.serials or args.serial or "").split(",") if s.strip()]
    if not serials:
        print(json.dumps({"ok": False, "error": "provide --serial or --serials"}), file=sys.stderr)
        return 2

    lock = threading.Lock()
    results_by_id: dict[str, dict] = {}

    def worker(worker_serial: str, shard: list[dict]):
        skip_reinstall = bool(args.platform == "android" and tools["adb"] and android_maestro_driver_ready(tools["adb"], worker_serial))
        shared_wda = None
        if args.platform == "ios":
            shared_wda = _LocalWdaClient(tools, worker_serial, args.app_id, wda_url=args.wda_url or "", team_id=args.team_id or "", keep_daemon=True)
            shared_wda.connect()
        try:
            for item in shard:
                try:
                    rec, _ = _execute_single_case(
                        tools,
                        platform=args.platform,
                        serial=worker_serial,
                        app_id=args.app_id,
                        case_id=item["id"],
                        title=item["title"],
                        requirement_id=item["requirement_id"],
                        flow_path=item["flow"],
                        out_dir=out_dir,
                        repro=args.repro,
                        wda_url=args.wda_url or "",
                        team_id=args.team_id or "",
                        skip_driver_reinstall=skip_reinstall,
                        shared_wda=shared_wda,
                    )
                except Exception as exc:
                    rec = {
                        "id": item["id"],
                        "title": item["title"],
                        "mode": "auto",
                        "requirement_ids": [item["requirement_id"]],
                        "status": "error",
                        "log": f"suite case execution error: {exc}",
                        "screenshot": "",
                    }
                with lock:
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
        finally:
            if shared_wda is not None:
                shared_wda.close()

    shards = [items[i::len(serials)] for i in range(len(serials))]
    if len(serials) == 1:
        worker(serials[0], shards[0])
    else:
        with ThreadPoolExecutor(max_workers=len(serials)) as pool:
            futs = [pool.submit(worker, s, sh) for s, sh in zip(serials, shards) if sh]
            for fut in futs:
                fut.result()

    ordered_cases = [results_by_id[it["id"]] for it in items if it["id"] in results_by_id]
    manifest_path = _write_manifest(
        out_dir,
        project_id=args.project_id,
        requirement_id=args.requirement_id,
        app_id=args.app_id,
        serial=serials[0],
        cases=ordered_cases,
    )
    counts = {
        "total": len(ordered_cases),
        "passed": sum(c["status"] == "passed" for c in ordered_cases),
        "failed": sum(c["status"] == "failed" for c in ordered_cases),
        "error": sum(c["status"] == "error" for c in ordered_cases),
        "confirmed_defects": sum(c.get("defect_label") == "confirmed_defect" for c in ordered_cases),
        "pending_defects": sum(c.get("defect_label") == "pending_confirmation" for c in ordered_cases),
    }
    print(json.dumps({
        "ok": True,
        "manifest_path": str(manifest_path),
        "serials": serials,
        "summary": counts,
    }, ensure_ascii=False, indent=2))
    return 0 if counts["failed"] == 0 and counts["error"] == 0 else 1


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

    p_run = sub.add_parser("run-flow", help="Execute a single launch-v1 Maestro YAML flow with 2nd-attempt repro")
    p_run.add_argument("--platform", choices=["android", "ios"], required=True)
    p_run.add_argument("--serial", required=True)
    p_run.add_argument("--app-id", required=True)
    p_run.add_argument("--flow", required=True)
    p_run.add_argument("--case-id", default="TC-001")
    p_run.add_argument("--title", default="")
    p_run.add_argument("--requirement-id", default="REQ-001")
    p_run.add_argument("--wda-url", default="")
    p_run.add_argument("--team-id", default="")
    p_run.add_argument("--out", default="./artifacts/run")
    p_run.add_argument("--no-repro", dest="repro", action="store_false", default=True)

    p_suite = sub.add_parser("run-suite", help="Batch-execute flows reusing persistent driver/WDA and writing manifest.json")
    p_suite.add_argument("--platform", choices=["android", "ios"], required=True)
    p_suite.add_argument("--serial", default="")
    p_suite.add_argument("--serials", default="", help="Optional comma-separated serials (stateless or separate accounts ONLY)")
    p_suite.add_argument("--app-id", required=True)
    p_suite.add_argument("--suite", default="", help="Path to suite JSON array [{id, title, flow, requirement_id}]")
    p_suite.add_argument("--flows-dir", default="", help="Directory of *.yaml flows")
    p_suite.add_argument("--project-id", default="local-project")
    p_suite.add_argument("--requirement-id", default="REQ-001")
    p_suite.add_argument("--wda-url", default="")
    p_suite.add_argument("--team-id", default="")
    p_suite.add_argument("--out", default="./artifacts/suite")
    p_suite.add_argument("--no-repro", dest="repro", action="store_false", default=True)

    args = parser.parse_args()
    if args.command == "devices":
        return cmd_devices(args)
    if args.command == "wda":
        return cmd_wda(args)
    if args.command == "inspect":
        return cmd_inspect(args)
    if args.command == "page-map":
        return cmd_page_map(args)
    if args.command == "run-flow":
        return cmd_run_flow(args)
    return cmd_run_suite(args)


if __name__ == "__main__":
    raise SystemExit(main())
