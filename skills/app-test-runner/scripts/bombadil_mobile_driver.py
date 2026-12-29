#!/usr/bin/env python3
"""Bombadil External Driver (Protocol v0) for Android & iOS mobile apps.

Implements the newline-delimited JSON + raw binary blob protocol defined in
Antithesis Bombadil `lib/bombadil-rpc/PROTOCOL.md` (protocol version 0),
bridging Bombadil's LTL property-based exploration and shrinking engine to a
persistent `agent-device` session on physical devices or simulators/emulators.

Critical protocol invariants:
- `stdout` carries ONLY UTF-8 NDJSON messages and exact raw binary blob bytes.
- All diagnostic logs go strictly to `stderr`.
- Actions use stable semantic selectors (`label`, `resource_id`, `role`,
  `occurrence`) rather than transient `@ref` IDs so `bombadil external shrink`
  remains reproducible when intermediate steps are removed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

PROTOCOL_VERSION = 0
DEFAULT_STALL_TIMEOUT_MS = 45_000
MAX_NODES = 100
MAX_VISIBLE_TEXTS = 120
MAX_BLOB_BYTES = 2 * 1024 * 1024  # 2 MiB comfortable cap for trace screenshots

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPEG_MAGIC = b"\xff\xd8\xff"

# Irreversible or real-money actions hidden from Bombadil's action generator by default.
DEFAULT_DENY_RE = re.compile(
    r"注销账号|永久注销|销户|删除账号|删除账户|delete\s+account|close\s+account|"
    r"切换(?:生产|正式)环境|正式服|生产环境|"
    r"真实(?:支付|扣费|扣款|付款)|微信支付|支付宝支付|Apple\s*Pay|Google\s*Play\s*(?:支付|扣费)|"
    r"确认付款|立即付款|指纹支付|刷脸支付",
    re.IGNORECASE,
)
LOGOUT_DENY_RE = re.compile(
    r"退出登录|退出账号|登出|\blog\s*out\b|\bsign\s*out\b",
    re.IGNORECASE,
)

# Fatal/crash UI indicators reported in state.error_hints.
FATAL_UI_HINT_RE = re.compile(
    r"has stopped|keeps stopping|isn't responding|application not responding|"
    r"已停止运行|屡次停止运行|无响应|发生致命错误|renderflex overflowed|"
    r"unhandled exception|fatal error",
    re.IGNORECASE,
)

ALLOWED_SYSTEM_DIALOG_PKGS = {
    "com.android.permissioncontroller",
    "com.google.android.permissioncontroller",
    "com.android.packageinstaller",
    "com.google.android.packageinstaller",
    "com.oplus.securitypermission",
    "com.coloros.securitypermission",
    "com.miui.securitycenter",
    "com.lbe.security.miui",
}

FOREGROUND_RE = re.compile(
    r"(?:topResumedActivity|mResumedActivity|mCurrentFocus)[^\n]*?\b"
    r"([A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+)/"
)

# Logcat parser adapted for Android Java fatal crashes, Native SIG, and ANR.
_LOGCAT_RE = re.compile(
    r"^(\d\d-\d\d \d\d:\d\d:\d\d\.\d+)\s+"
    r"(?:\d+\s+\d+\s+[VDIWEF]\s+([^:]*?)\s*:|[VDIWEF]/([^(]*?)\s*\(\s*\d+\):)\s?(.*)$"
)
_TA_ENQUEUE_RE = re.compile(r"(?:Enqueue\s+data|track\s+data|save\s+data)[^\{]*(\{.*\})", re.IGNORECASE)

# Snapshot text-line fallback parser for `agent-device snapshot -i`.
_SNAPSHOT_LINE_RE = re.compile(
    r"""^\s*(?:[-*]\s*)?(@[A-Za-z0-9_-]+)\s+\[([^\]]+)\]\s*(.*)$"""
)
_QUOTED_TEXT_RE = re.compile(r'"([^"]*)"')
_KV_ATTR_RE = re.compile(r'\b(id|resource-id|name|label|text|value)=("([^"]*)"|(\S+))')


@dataclass
class CmdResult:
    code: int
    stdout: str
    stderr: str


def default_run_cmd(args: list[str], timeout: float = 25.0) -> CmdResult:
    try:
        proc = subprocess.run(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
            text=True,
            errors="replace",
        )
        return CmdResult(proc.returncode, proc.stdout, proc.stderr)
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return CmdResult(124, out, f"{err}\ncommand timed out after {timeout}s".strip())
    except OSError as exc:
        return CmdResult(127, "", str(exc))


def _log(msg: str) -> None:
    sys.stderr.write(f"[bombadil-mobile-driver] {msg}\n")
    sys.stderr.flush()


# ---------------------------------------------------------------------------
# Protocol v0 wire framing (NDJSON + raw binary blobs)
# ---------------------------------------------------------------------------

def detect_image_media_type(data: bytes) -> str:
    if data.startswith(PNG_MAGIC):
        return "image/png"
    if data.startswith(JPEG_MAGIC):
        return "image/jpeg"
    return ""


def write_protocol_message(
    out_stream,
    message: dict[str, Any],
    *,
    blob_name: str = "",
    blob_media_type: str = "",
    blob_bytes: bytes | None = None,
) -> None:
    """Write one Protocol v0 JSON line plus optional raw binary blob and flush once."""
    payload = dict(message)
    raw_blob = b""
    if blob_bytes is not None and len(blob_bytes) > 0:
        media = blob_media_type or detect_image_media_type(blob_bytes)
        if media not in {"image/png", "image/jpeg"}:
            raise ValueError(f"unsupported blob media type: {media!r}")
        if not blob_name:
            blob_name = "screenshot"
        payload["blobs"] = [{
            "name": blob_name,
            "media_type": media,
            "bytes": len(blob_bytes),
        }]
        raw_blob = blob_bytes
    line = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    out_stream.write(line)
    if raw_blob:
        out_stream.write(raw_blob)
    out_stream.flush()


def read_protocol_message(in_stream) -> dict[str, Any] | None:
    """Read one NDJSON message from Bombadil stdin; returns None on EOF."""
    raw = in_stream.readline()
    if not raw:
        return None
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return None
    obj = json.loads(text)
    if not isinstance(obj, dict) or not isinstance(obj.get("type"), str):
        raise ValueError(f"invalid protocol message: {text[:200]}")
    return obj


# ---------------------------------------------------------------------------
# Android crash & optional ThinkingData logcat monitors
# ---------------------------------------------------------------------------

def parse_android_crashes(logcat_text: str) -> list[dict[str, Any]]:
    """Parse Java fatal crashes, Native SIG crashes, and ANR events from threadtime logcat."""
    events: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    for line in str(logcat_text or "").splitlines():
        m = _LOGCAT_RE.match(line)
        if not m:
            continue
        when = m.group(1)
        tag = (m.group(2) or m.group(3) or "").strip()
        msg = m.group(4)
        if tag == "AndroidRuntime":
            if msg.startswith("FATAL EXCEPTION"):
                cur = {"type": "crash", "process": "", "summary": "", "time": when, "stack": [msg]}
                events.append(cur)
            elif cur and cur["type"] == "crash":
                if len(cur["stack"]) < 30:
                    cur["stack"].append(msg)
                pm = re.match(r"Process:\s*([\w.:]+)", msg)
                if pm:
                    cur["process"] = pm.group(1)
                elif not cur["summary"] and msg.strip() and not msg.lstrip().startswith("at ") and not msg.startswith("PID:"):
                    cur["summary"] = msg.strip()[:260]
        elif tag == "ActivityManager":
            am = re.match(r"ANR in ([\w.:]+)", msg)
            if am:
                cur = {"type": "anr", "process": am.group(1), "summary": "", "time": when, "stack": [msg]}
                events.append(cur)
            elif cur and cur["type"] == "anr" and re.match(r"(PID|Reason|Parent|ErrorId|Frozen|Load):", msg):
                if len(cur["stack"]) < 12:
                    cur["stack"].append(msg)
                rm = re.match(r"Reason:\s*(.+)", msg)
                if rm and not cur["summary"]:
                    cur["summary"] = rm.group(1).strip()[:260]
        elif tag == "DEBUG":
            nm = re.search(r">>>\s*([\w.:]+)\s*<<<", msg)
            if nm:
                cur = {"type": "native", "process": nm.group(1), "summary": "", "time": when, "stack": [msg]}
                events.append(cur)
            elif cur and cur["type"] == "native" and len(cur["stack"]) < 30:
                cur["stack"].append(msg)
                if not cur["summary"] and re.match(r"signal \d+ \(SIG\w+\)", msg):
                    cur["summary"] = msg.strip()[:260]
    return events


def parse_thinkingdata_logcat(logcat_text: str) -> list[dict[str, Any]]:
    """Extract ThinkingData (TA) enqueued event JSON objects from Android logcat."""
    events: list[dict[str, Any]] = []
    for line in str(logcat_text or "").splitlines():
        if "ThinkingAnalytics" not in line and "TDAnalytics" not in line:
            continue
        m = _TA_ENQUEUE_RE.search(line)
        if not m:
            continue
        raw_json = m.group(1).strip()
        try:
            obj = json.loads(raw_json)
        except ValueError:
            continue
        if isinstance(obj, dict) and (obj.get("#event_name") or obj.get("#type")):
            events.append({
                "event_name": str(obj.get("#event_name") or ""),
                "type": str(obj.get("#type") or ""),
                "time": str(obj.get("#time") or ""),
                "uuid": str(obj.get("#uuid") or ""),
                "distinct_id": str(obj.get("#distinct_id") or ""),
                "account_id": str(obj.get("#account_id") or ""),
                "properties": obj.get("properties") if isinstance(obj.get("properties"), dict) else {},
            })
    return events


class AndroidLogMonitor:
    """Tracks incremental Android crashes/ANRs and optional ThinkingData events."""

    def __init__(
        self,
        adb: str,
        serial: str,
        app_id: str,
        run_cmd: Callable[..., CmdResult],
        *,
        enable_tracking: bool = False,
    ) -> None:
        self.adb = adb
        self.serial = serial
        self.app_id = app_id
        self.run_cmd = run_cmd
        self.enable_tracking = enable_tracking
        self._seen_crashes: set[tuple[str, str, str, str]] = set()
        self._seen_events: set[tuple[str, str, str]] = set()

    def baseline(self) -> None:
        if not self.adb:
            return
        self.poll_crashes(record_only=True)
        if self.enable_tracking:
            self.poll_tracking_events(record_only=True)

    def poll_crashes(self, *, record_only: bool = False) -> list[dict[str, Any]]:
        if not self.adb:
            return []
        res = self.run_cmd(
            [
                self.adb, "-s", self.serial, "logcat", "-d", "-v", "threadtime",
                "-s", "AndroidRuntime:E", "ActivityManager:E", "DEBUG:F",
            ],
            timeout=10.0,
        )
        if res.code != 0:
            return []
        fresh: list[dict[str, Any]] = []
        for ev in parse_android_crashes(res.stdout):
            key = (ev["type"], ev["time"], ev["process"], ev["summary"])
            if key in self._seen_crashes:
                continue
            self._seen_crashes.add(key)
            if record_only:
                continue
            proc = ev["process"]
            if not self.app_id or proc == self.app_id or proc.startswith(self.app_id + ":"):
                fresh.append({
                    "type": ev["type"],
                    "process": proc,
                    "summary": ev["summary"] or (ev["stack"][0] if ev["stack"] else ""),
                    "time": ev["time"],
                    "stack": ev["stack"][:15],
                })
        return fresh

    def poll_tracking_events(self, *, record_only: bool = False) -> list[dict[str, Any]]:
        if not self.adb or not self.enable_tracking:
            return []
        res = self.run_cmd(
            [self.adb, "-s", self.serial, "logcat", "-d", "-t", "500", "-s", "ThinkingAnalytics:V", "TDAnalytics:V"],
            timeout=8.0,
        )
        if res.code != 0:
            return []
        fresh: list[dict[str, Any]] = []
        for ev in parse_thinkingdata_logcat(res.stdout):
            key = (ev["uuid"] or ev["time"], ev["event_name"], json.dumps(ev["properties"], sort_keys=True, ensure_ascii=False)[:160])
            if key in self._seen_events:
                continue
            self._seen_events.add(key)
            if not record_only:
                fresh.append(ev)
        return fresh


# ---------------------------------------------------------------------------
# Snapshot parsing, semantic key normalization, and safety filtering
# ---------------------------------------------------------------------------

@dataclass
class LiveNode:
    ref: str
    key: str
    role: str
    label: str
    text: str
    resource_id: str
    clickable: bool
    editable: bool
    enabled: bool
    occurrence: int
    focused_scope: bool = False

    def public_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "role": self.role,
            "label": self.label,
            "text": self.text,
            "resource_id": self.resource_id,
            "clickable": self.clickable,
            "editable": self.editable,
            "enabled": self.enabled,
            "occurrence": self.occurrence,
            "focused_scope": self.focused_scope,
        }


def _clean_text(val: Any) -> str:
    if val is None:
        return ""
    return re.sub(r"\s+", " ", str(val)).strip()[:160]


def _is_denied_text(text: str, *, allow_logout: bool, extra_deny_re: re.Pattern | None = None) -> bool:
    if not text:
        return False
    if DEFAULT_DENY_RE.search(text):
        return True
    if not allow_logout and LOGOUT_DENY_RE.search(text):
        return True
    if extra_deny_re is not None and extra_deny_re.search(text):
        return True
    return False


def _role_is_editable(role: str) -> bool:
    rl = role.lower()
    return any(tok in rl for tok in ("textfield", "edittext", "searchfield", "input", "textbox", "securetext"))


def _role_is_clickable(role: str) -> bool:
    rl = role.lower()
    return any(tok in rl for tok in (
        "button", "tab", "link", "cell", "switch", "checkbox", "radio",
        "menuitem", "listitem", "imagebutton", "clickable", "textfield", "edittext", "searchfield", "textbox",
    ))


def _extract_raw_nodes_from_payload(payload: Any) -> list[dict[str, Any]]:
    """Extract normalized raw node dicts from `agent-device snapshot -i --json` output."""
    raw_items: list[dict[str, Any]] = []
    text_lines: list[str] = []

    def walk(obj: Any) -> None:
        if isinstance(obj, dict):
            if any(k in obj for k in ("ref", "@ref")) and any(
                k in obj for k in ("label", "text", "role", "type", "name", "id", "resourceId")
            ):
                raw_items.append(obj)
                return
            for k in ("nodes", "elements", "items", "children"):
                if isinstance(obj.get(k), list):
                    for child in obj[k]:
                        walk(child)
            for k in ("snapshot", "tree", "raw", "text", "output"):
                val = obj.get(k)
                if isinstance(val, str):
                    text_lines.extend(val.splitlines())
                elif isinstance(val, (dict, list)):
                    walk(val)
            if isinstance(obj.get("data"), (dict, list, str)):
                walk(obj["data"])
        elif isinstance(obj, list):
            for child in obj:
                walk(child)
        elif isinstance(obj, str):
            text_lines.extend(obj.splitlines())

    walk(payload)

    if raw_items:
        out: list[dict[str, Any]] = []
        for item in raw_items:
            ref = _clean_text(item.get("ref") or item.get("@ref"))
            if ref and not ref.startswith("@"):
                ref = "@" + ref
            role = _clean_text(item.get("role") or item.get("type") or item.get("class") or "element")
            label = _clean_text(item.get("label") or item.get("name") or item.get("contentDesc") or item.get("text"))
            text = _clean_text(item.get("text") or item.get("value") or label)
            res_id = _clean_text(item.get("resourceId") or item.get("resource_id") or item.get("id") or item.get("identifier"))
            editable = bool(item.get("editable")) or _role_is_editable(role)
            clickable = bool(item.get("clickable") or item.get("hittable") or editable or _role_is_clickable(role))
            enabled = item.get("enabled", True) is not False
            out.append({
                "ref": ref,
                "role": role,
                "label": label,
                "text": text,
                "resource_id": res_id,
                "clickable": clickable,
                "editable": editable,
                "enabled": enabled,
            })
        return out

    # Fallback: parse `agent-device` compact text snapshot lines like `@e3 [button] "Submit" id="btn_ok"`
    parsed: list[dict[str, Any]] = []
    for line in text_lines:
        m = _SNAPSHOT_LINE_RE.match(line)
        if not m:
            continue
        ref, role, rest = m.group(1), _clean_text(m.group(2)), m.group(3)
        attrs: dict[str, str] = {}
        for km in _KV_ATTR_RE.finditer(rest):
            attrs[km.group(1)] = _clean_text(km.group(3) if km.group(3) is not None else km.group(4))
        quoted = _QUOTED_TEXT_RE.findall(rest)
        primary_quote = _clean_text(quoted[0]) if quoted else ""
        label = attrs.get("label") or attrs.get("name") or primary_quote or attrs.get("text") or ""
        text = attrs.get("text") or attrs.get("value") or primary_quote or label
        res_id = attrs.get("resource-id") or attrs.get("id") or ""
        editable = "editable" in rest.lower() or _role_is_editable(role)
        clickable = "clickable" in rest.lower() or "hittable" in rest.lower() or editable or _role_is_clickable(role)
        enabled = "disabled" not in rest.lower() and "enabled=false" not in rest.lower()
        parsed.append({
            "ref": ref,
            "role": role,
            "label": label,
            "text": text,
            "resource_id": res_id,
            "clickable": clickable,
            "editable": editable,
            "enabled": enabled,
        })
    return parsed


def normalize_snapshot(
    payload: Any,
    *,
    allow_logout: bool = False,
    extra_deny_re: re.Pattern | None = None,
    focus_texts: tuple[str, ...] = (),
) -> tuple[list[LiveNode], list[str], list[str], str]:
    """Convert raw snapshot payload into deterministic semantic LiveNodes, visible_texts, error_hints, fingerprint."""
    raw = _extract_raw_nodes_from_payload(payload)
    visible_texts: list[str] = []
    seen_texts: set[str] = set()
    error_hints: list[str] = []
    seen_errors: set[str] = set()
    nodes: list[LiveNode] = []
    occ_counter: dict[tuple[str, str, str], int] = {}
    fp_parts: list[str] = []
    focus_lower = tuple(t.lower() for t in focus_texts if t.strip())

    for item in raw:
        label = item["label"]
        text = item["text"]
        res_id = item["resource_id"]
        role = item["role"] or "element"
        for t in (label, text):
            if t and t not in seen_texts and len(visible_texts) < MAX_VISIBLE_TEXTS:
                seen_texts.add(t)
                visible_texts.append(t)
            if t and FATAL_UI_HINT_RE.search(t) and t not in seen_errors:
                seen_errors.add(t)
                error_hints.append(t)

        # Fingerprint uses role + label/resource_id (no transient @ref!)
        if label or res_id:
            fp_parts.append(f"{role}:{res_id or label}")

        # Skip nodes without an executable ref or semantic anchor, or disabled/denied actions.
        ref = item["ref"]
        combined_text = f"{label} {text} {res_id}".strip()
        if not ref or not combined_text:
            continue
        if not item["enabled"]:
            continue
        if _is_denied_text(combined_text, allow_logout=allow_logout, extra_deny_re=extra_deny_re):
            continue
        if len(nodes) >= MAX_NODES:
            continue

        anchor = res_id or label or text
        sig = (role.lower(), anchor.lower(), "edit" if item["editable"] else "act")
        occ = occ_counter.get(sig, 0)
        occ_counter[sig] = occ + 1
        key = f"{role.lower()}:{anchor}#{occ}"
        focused = bool(focus_lower and any(ft in combined_text.lower() for ft in focus_lower))
        nodes.append(LiveNode(
            ref=ref,
            key=key,
            role=role,
            label=label,
            text=text,
            resource_id=res_id,
            clickable=bool(item["clickable"]),
            editable=bool(item["editable"]),
            enabled=True,
            occurrence=occ,
            focused_scope=focused,
        ))

    fp_parts.sort()
    fingerprint = hashlib.sha1("\n".join(fp_parts).encode("utf-8")).hexdigest()[:12] if fp_parts else "empty"
    return nodes, visible_texts, error_hints, fingerprint


def resolve_semantic_target(nodes: list[LiveNode], selector: dict[str, Any]) -> LiveNode | None:
    """Resolve a stable semantic selector from Bombadil Action to a live `@ref` node."""
    if not isinstance(selector, dict):
        return None
    key = _clean_text(selector.get("key"))
    if key:
        exact = next((n for n in nodes if n.key == key), None)
        if exact:
            return exact
    res_id = _clean_text(selector.get("resource_id") or selector.get("id"))
    label = _clean_text(selector.get("label") or selector.get("text"))
    role = _clean_text(selector.get("role")).lower()
    occ = int(selector.get("occurrence") or 0)

    candidates: list[LiveNode] = []
    for n in nodes:
        if res_id and n.resource_id != res_id:
            continue
        if label and n.label != label and n.text != label:
            continue
        if role and n.role.lower() != role:
            continue
        if not res_id and not label:
            continue
        candidates.append(n)

    if not candidates:
        return None
    if 0 <= occ < len(candidates):
        return candidates[occ]
    return candidates[0]


# ---------------------------------------------------------------------------
# Mobile Driver Runtime
# ---------------------------------------------------------------------------

def _scale_screenshot_if_needed(path: Path, run_cmd: Callable[..., CmdResult]) -> bytes:
    """Read screenshot bytes; if > MAX_BLOB_BYTES on macOS, convert to compressed JPEG via sips."""
    if not path.is_file():
        return b""
    raw = path.read_bytes()
    if not raw or not detect_image_media_type(raw):
        return b""
    if len(raw) <= MAX_BLOB_BYTES:
        return raw
    jpg_path = path.with_suffix(".jpg")
    for dim in (1280, 960, 720):
        jpg_path.unlink(missing_ok=True)
        res = run_cmd(
            ["sips", "-s", "format", "jpeg", "-s", "formatOptions", "70", "-Z", str(dim), str(path), "--out", str(jpg_path)],
            timeout=15.0,
        )
        if res.code == 0 and jpg_path.is_file():
            jpg_raw = jpg_path.read_bytes()
            if jpg_raw.startswith(JPEG_MAGIC) and len(jpg_raw) <= MAX_BLOB_BYTES:
                return jpg_raw
    return b""


class MobileExternalDriver:
    """Bridges Bombadil Protocol v0 to an `agent-device` mobile session."""

    def __init__(
        self,
        *,
        platform: str,
        serial: str,
        app_id: str,
        agent_device_bin: str,
        adb_bin: str = "",
        allow_logout: bool = False,
        deny_pattern: str = "",
        focus_texts: tuple[str, ...] = (),
        enable_tracking_log: bool = False,
        capture_screenshots: bool = True,
        stall_timeout_ms: int = DEFAULT_STALL_TIMEOUT_MS,
        run_cmd: Callable[..., CmdResult] = default_run_cmd,
    ) -> None:
        self.platform = platform
        self.serial = serial
        self.app_id = app_id
        self.agent_device = agent_device_bin
        self.adb = adb_bin
        self.allow_logout = allow_logout
        self.extra_deny_re = re.compile(deny_pattern, re.IGNORECASE) if deny_pattern else None
        self.focus_texts = focus_texts
        self.capture_screenshots = capture_screenshots
        self.stall_timeout_ms = max(10_000, int(stall_timeout_ms))
        self.run_cmd = run_cmd

        run_id = re.sub(r"[^A-Za-z0-9_-]", "", os.environ.get("BOMBADIL_RUN_ID", "local"))[:12] or "local"
        self.session = f"bombadil-{run_id}-{os.getpid()}"
        self.session_open = False
        self._last_ts_us = 0
        self._live_nodes: list[LiveNode] = []
        self._last_state: dict[str, Any] = {}
        self._tmp_dir = Path(tempfile.mkdtemp(prefix="bombadil-mobile-"))
        self._log_monitor = (
            AndroidLogMonitor(adb_bin, serial, app_id, run_cmd, enable_tracking=enable_tracking_log)
            if platform == "android" and adb_bin
            else None
        )

    def _device_flags(self) -> list[str]:
        if self.platform == "ios":
            return ["--platform", "ios", "--udid", self.serial]
        return ["--platform", "android", "--serial", self.serial]

    def _session_flags(self) -> list[str]:
        return [*self._device_flags(), "--session", self.session]

    def _monotonic_timestamp_us(self) -> int:
        now = int(time.time() * 1_000_000)
        if now <= self._last_ts_us:
            now = self._last_ts_us + 1
        self._last_ts_us = now
        return now

    def _query_foreground_app(self) -> str:
        if self.platform == "android" and self.adb:
            res = self.run_cmd([self.adb, "-s", self.serial, "shell", "dumpsys", "window", "windows"], timeout=4.0)
            if res.code == 0:
                for m in FOREGROUND_RE.finditer(res.stdout):
                    pkg = m.group(1)
                    if pkg not in {"com.android.systemui", "StatusBar"}:
                        return pkg
            return self.app_id
        # On iOS, query appstate if available via agent-device
        res = self.run_cmd([self.agent_device, "appstate", *self._session_flags(), "--json"], timeout=5.0)
        if res.code == 0 and res.stdout.strip():
            try:
                doc = json.loads(res.stdout)
                data = doc.get("data", doc) if isinstance(doc, dict) else {}
                if isinstance(data, dict):
                    fg = data.get("bundleId") or data.get("appId") or data.get("package") or data.get("foregroundApp")
                    if isinstance(fg, str) and fg.strip():
                        return fg.strip()
            except ValueError:
                pass
        return self.app_id

    def _parse_agent_json(self, res: CmdResult) -> tuple[bool, Any, str]:
        raw = (res.stdout or "").strip()
        err_text = (res.stderr or "").strip()
        if raw:
            try:
                doc = json.loads(raw)
                if isinstance(doc, dict):
                    if res.code == 0 and doc.get("success") is not False:
                        return True, doc, ""
                    err = doc.get("error")
                    if isinstance(err, dict):
                        msg = str(err.get("message") or err.get("code") or raw[:200])
                    else:
                        msg = str(err or err_text or f"exit {res.code}")
                    return False, doc, msg
            except ValueError:
                pass
        if res.code == 0:
            return True, raw, ""
        return False, None, (err_text or raw or f"agent-device exit {res.code}")[:300]

    def open_session(self) -> None:
        if self._log_monitor is not None:
            self._log_monitor.baseline()
        # launch-v1: relaunch target app without clearing login/user data
        if self.platform == "android" and self.adb:
            self.run_cmd([self.adb, "-s", self.serial, "shell", "am", "force-stop", self.app_id], timeout=5.0)
        res = self.run_cmd(
            [self.agent_device, "open", self.app_id, *self._session_flags(), "--json"],
            timeout=35.0,
        )
        ok, _, err = self._parse_agent_json(res)
        if not ok:
            raise RuntimeError(f"failed to open {self.app_id} on {self.platform}:{self.serial}: {err}")
        self.session_open = True

    def close_session(self) -> None:
        try:
            if self.session_open:
                self.run_cmd([self.agent_device, "close", *self._session_flags(), "--json"], timeout=15.0)
                self.session_open = False
        finally:
            shutil.rmtree(self._tmp_dir, ignore_errors=True)

    def _capture_screenshot_bytes(self) -> bytes:
        if not self.capture_screenshots:
            return b""
        shot_path = self._tmp_dir / "frame.png"
        shot_path.unlink(missing_ok=True)
        res = self.run_cmd(
            [self.agent_device, "screenshot", str(shot_path), *self._session_flags(), "--json"],
            timeout=12.0,
        )
        if res.code == 0 and shot_path.is_file():
            data = _scale_screenshot_if_needed(shot_path, self.run_cmd)
            if data:
                return data
        # Fallback for Android via adb screencap
        if self.platform == "android" and self.adb:
            try:
                proc = subprocess.run(
                    [self.adb, "-s", self.serial, "exec-out", "screencap", "-p"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    stdin=subprocess.DEVNULL,
                    timeout=8.0,
                    check=False,
                )
                if proc.returncode == 0 and proc.stdout.startswith(PNG_MAGIC):
                    shot_path.write_bytes(proc.stdout)
                    return _scale_screenshot_if_needed(shot_path, self.run_cmd)
            except (OSError, subprocess.TimeoutExpired):
                pass
        return b""

    def capture_state(self, *, settled: bool = True, not_applied: str = "") -> tuple[dict[str, Any], bytes]:
        if not_applied and self._last_state:
            msg: dict[str, Any] = {
                "type": "state",
                "state": self._last_state,
                "settled": settled,
                "not_applied": not_applied,
                "timestamp_us": self._monotonic_timestamp_us(),
            }
            return msg, b""

        snap_res = self.run_cmd(
            [self.agent_device, "snapshot", "-i", *self._session_flags(), "--json"],
            timeout=20.0,
        )
        ok, payload, err = self._parse_agent_json(snap_res)
        if not ok:
            _log(f"snapshot warning: {err}")
            payload = {}

        nodes, visible_texts, error_hints, fingerprint = normalize_snapshot(
            payload,
            allow_logout=self.allow_logout,
            extra_deny_re=self.extra_deny_re,
            focus_texts=self.focus_texts,
        )
        self._live_nodes = nodes
        fg = self._query_foreground_app()
        is_in_target = (fg == self.app_id) or (fg in ALLOWED_SYSTEM_DIALOG_PKGS)
        crashes = self._log_monitor.poll_crashes() if self._log_monitor else []
        if self.platform == "ios" and fg == "com.apple.springboard":
            crashes.append({
                "type": "ios_crash_or_exit",
                "process": self.app_id,
                "summary": "App unexpectedly exited to SpringBoard",
                "time": "",
                "stack": [],
            })
        tracking = self._log_monitor.poll_tracking_events() if self._log_monitor else []

        state_obj: dict[str, Any] = {
            "platform": self.platform,
            "target_app": self.app_id,
            "foreground_app": fg,
            "is_in_target_app": is_in_target,
            "screen_fingerprint": fingerprint,
            "node_count": len(nodes),
            "visible_texts": visible_texts,
            "nodes": [n.public_dict() for n in nodes],
            "crashes": crashes,
            "error_hints": error_hints,
            "tracking_events": tracking,
        }
        self._last_state = state_obj
        blob = self._capture_screenshot_bytes()
        msg = {
            "type": "state",
            "state": state_obj,
            "settled": settled,
            "timestamp_us": self._monotonic_timestamp_us(),
        }
        return msg, blob

    def apply_action(self, action: Any) -> tuple[dict[str, Any], bytes]:
        """Execute one concrete Bombadil action and return the resulting state message + optional blob."""
        if action is None:
            return self.capture_state(settled=True)

        # Normalize string shorthand actions ("Back", "Relaunch", "Wait")
        if isinstance(action, str):
            kind = action
            params: dict[str, Any] = {}
        elif isinstance(action, dict) and len(action) == 1:
            kind, raw_params = next(iter(action.items()))
            params = raw_params if isinstance(raw_params, dict) else {}
        else:
            return self.capture_state(settled=True, not_applied=f"unsupported_action_shape:{type(action).__name__}")

        if kind == "Wait":
            ms = max(100, min(5000, int(params.get("ms") or 800)))
            time.sleep(ms / 1000.0)
            return self.capture_state(settled=True)

        if kind == "Back":
            res = self.run_cmd([self.agent_device, "back", "--settle", *self._session_flags(), "--json"], timeout=15.0)
            ok, _, err = self._parse_agent_json(res)
            if not ok and self.platform == "android" and self.adb:
                self.run_cmd([self.adb, "-s", self.serial, "shell", "input", "keyevent", "4"], timeout=5.0)
                time.sleep(0.6)
            return self.capture_state(settled=ok or self.platform == "android")

        if kind == "Relaunch":
            if self.platform == "android" and self.adb:
                self.run_cmd([self.adb, "-s", self.serial, "shell", "am", "force-stop", self.app_id], timeout=5.0)
                self.run_cmd([self.agent_device, "open", self.app_id, *self._session_flags(), "--json"], timeout=25.0)
            else:
                self.run_cmd([self.agent_device, "open", self.app_id, "--relaunch", *self._session_flags(), "--json"], timeout=25.0)
            time.sleep(0.8)
            return self.capture_state(settled=True)

        if kind == "Scroll":
            direction = str(params.get("direction") or "down").lower()
            if direction not in {"up", "down", "left", "right"}:
                direction = "down"
            res = self.run_cmd(
                [self.agent_device, "scroll", direction, "--settle", *self._session_flags(), "--json"],
                timeout=15.0,
            )
            ok, _, _ = self._parse_agent_json(res)
            return self.capture_state(settled=ok)

        if kind == "Tap":
            target = resolve_semantic_target(self._live_nodes, params)
            if target is None:
                return self.capture_state(settled=True, not_applied=f"tap_target_not_found:{params.get('key') or params.get('label') or ''}")
            res = self.run_cmd(
                [self.agent_device, "press", target.ref, "--settle", *self._session_flags(), "--json"],
                timeout=18.0,
            )
            ok, _, err = self._parse_agent_json(res)
            if not ok and "not found" in err.lower():
                return self.capture_state(settled=True, not_applied=f"tap_ref_stale:{target.key}")
            return self.capture_state(settled=ok)

        if kind == "TypeText":
            target = resolve_semantic_target(self._live_nodes, params)
            if target is None:
                return self.capture_state(settled=True, not_applied=f"input_target_not_found:{params.get('key') or params.get('label') or ''}")
            text = str(params.get("text") or "")[:120]
            res = self.run_cmd(
                [self.agent_device, "fill", target.ref, text, "--settle", *self._session_flags(), "--json"],
                timeout=18.0,
            )
            ok, _, err = self._parse_agent_json(res)
            if not ok and "not found" in err.lower():
                return self.capture_state(settled=True, not_applied=f"input_ref_stale:{target.key}")
            return self.capture_state(settled=ok)

        return self.capture_state(settled=True, not_applied=f"unknown_action:{kind}")

    def serve(self, in_stream, out_stream) -> int:
        try:
            self.open_session()
            write_protocol_message(
                out_stream,
                {
                    "type": "initialized",
                    "protocol": PROTOCOL_VERSION,
                    "name": f"mobile-app-agent-{self.platform}",
                    "stall_timeout_ms": self.stall_timeout_ms,
                },
            )
            init_state, init_blob = self.capture_state(settled=True)
            write_protocol_message(out_stream, init_state, blob_bytes=init_blob or None)

            while True:
                msg = read_protocol_message(in_stream)
                if msg is None:
                    break
                mtype = msg.get("type")
                if mtype == "terminate":
                    break
                if mtype == "apply_action":
                    state_msg, blob = self.apply_action(msg.get("action"))
                    write_protocol_message(out_stream, state_msg, blob_bytes=blob or None)
                else:
                    write_protocol_message(
                        out_stream,
                        {"type": "error", "message": f"unexpected message type from Bombadil: {mtype}"},
                    )
                    return 1
            return 0
        except Exception as exc:
            _log(f"fatal driver error: {exc}")
            try:
                write_protocol_message(out_stream, {"type": "error", "message": str(exc)[:1000]})
            except OSError:
                pass
            return 1
        finally:
            self.close_session()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", choices=["android", "ios"], required=True)
    parser.add_argument("--serial", required=True, help="Android serial or iOS UDID")
    parser.add_argument("--app-id", required=True, help="Target Android package or iOS bundle ID")
    parser.add_argument("--agent-device", default="", help="Path to agent-device binary")
    parser.add_argument("--adb", default="", help="Path to adb binary (Android)")
    parser.add_argument("--allow-logout", action="store_true", help="Allow exploring logout buttons")
    parser.add_argument("--deny-pattern", default="", help="Additional regex of button labels to hide from exploration")
    parser.add_argument("--focus-text", action="append", default=[], help="High-priority feature keyword(s) to mark focused_scope")
    parser.add_argument("--enable-tracking-log", action="store_true", help="Capture Android ThinkingData logcat events per step")
    parser.add_argument("--no-screenshots", action="store_true", help="Skip screenshot blobs to maximize step throughput")
    parser.add_argument("--stall-timeout-ms", type=int, default=DEFAULT_STALL_TIMEOUT_MS)
    args = parser.parse_args(argv)

    agent_bin = args.agent_device or shutil.which("agent-device") or ""
    if not agent_bin:
        write_protocol_message(sys.stdout.buffer, {"type": "error", "message": "agent-device binary not found"})
        return 1
    adb_bin = args.adb or (shutil.which("adb") or "")

    driver = MobileExternalDriver(
        platform=args.platform,
        serial=args.serial,
        app_id=args.app_id,
        agent_device_bin=agent_bin,
        adb_bin=adb_bin,
        allow_logout=bool(args.allow_logout),
        deny_pattern=args.deny_pattern,
        focus_texts=tuple(args.focus_text or ()),
        enable_tracking_log=bool(args.enable_tracking_log),
        capture_screenshots=not args.no_screenshots,
        stall_timeout_ms=args.stall_timeout_ms,
    )
    return driver.serve(sys.stdin.buffer, sys.stdout.buffer)


if __name__ == "__main__":
    raise SystemExit(main())
