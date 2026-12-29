#!/usr/bin/env python3
"""ThinkingData (数数) analytics log collector and 7-dimension deterministic verifier.

Supports:
- Android Debug/test builds via `adb logcat` (`ThinkingAnalytics` / `TDAnalytics` SDK logs)
- iOS Debug/test builds via `idevicesyslog` / `pymobiledevice3` syslog stream when installed
  (honestly reports `capture_status: "unavailable"` when unavailable, never faking pass)
- Strict 7-dimension verification against `tracking_spec.json` (`schema: tracking-spec-v1`):
  1. missing_event      (actual_count < min_count)
  2. over_fired         (actual_count > max_count, including forbidden max_count == 0)
  3. order_violation    (event appeared before declared `order_after` prerequisite)
  4. missing_property / empty_property
  5. type_mismatch      (strictly distinguishes bool vs int, int vs float, int vs string, etc.)
  6. value_mismatch     (enum / regex / numeric min-max)
  7. identity_mismatch  (#distinct_id / #account_id / common_properties)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

SCRIPT_DIR = Path(__file__).resolve().parent
DESIGN_SCRIPTS = SCRIPT_DIR.parents[1] / "app-test-design" / "scripts"
if str(DESIGN_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(DESIGN_SCRIPTS))

from validate_tracking_spec import validate_tracking_spec

TRACKING_REPORT_SCHEMA = "tracking-report-v1"
_TA_LINE_JSON_RE = re.compile(r"(?:Enqueue\s+data|track\s+data|save\s+data|Flush\s+data)[^\{]*(\{.*\})", re.IGNORECASE)
_TA_TAG_HINT_RE = re.compile(r"ThinkingAnalytics|TDAnalytics|thinkingdata", re.IGNORECASE)
_LOGCAT_PREFIX_RE = re.compile(
    r"^(?:\d{4}-)?\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+\s+\d+\s+\d+\s+[VDIWEFA]\s+([^:]+):\s?(.*)$"
)
_SYSLOG_PREFIX_RE = re.compile(
    r"^[A-Z][a-z]{2}\s+\d+\s+\d{2}:\d{2}:\d{2}\s+\S+\s+[^:\[]+(?:\[\d+\])?:\s?(.*)$"
)


def _strip_log_prefix(line: str) -> tuple[str, str]:
    """Return (tag, payload) from an Android logcat or iOS syslog line."""
    m = _LOGCAT_PREFIX_RE.match(line)
    if m:
        return m.group(1).strip(), m.group(2)
    m2 = _SYSLOG_PREFIX_RE.match(line)
    if m2:
        return "", m2.group(1)
    return "", line


def _normalize_ta_objects(parsed: Any) -> list[dict[str, Any]]:
    if isinstance(parsed, dict):
        if isinstance(parsed.get("data"), list):
            return [x for x in parsed["data"] if isinstance(x, dict)]
        return [parsed]
    if isinstance(parsed, list):
        return [x for x in parsed if isinstance(x, dict)]
    return []


def _extract_json_objects(line: str) -> list[dict[str, Any]]:
    """Extract single-line ThinkingData JSON object(s) from a log line."""
    m = _TA_LINE_JSON_RE.search(line)
    candidate = m.group(1).strip() if m else ""
    if not candidate and "{" in line and ("#event_name" in line or "#type" in line):
        candidate = line[line.find("{"):].strip()
    if not candidate:
        return []
    end = candidate.rfind("}")
    if end == -1:
        return []
    candidate = candidate[:end + 1]
    try:
        parsed = json.loads(candidate)
    except ValueError:
        return []
    return _normalize_ta_objects(parsed)


def _brace_delta(text: str, in_string: bool, escaped: bool) -> tuple[int, bool, bool]:
    """Track JSON brace nesting depth while respecting quoted strings and escapes."""
    delta = 0
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch == "{":
                delta += 1
            elif ch == "}":
                delta -= 1
    return delta, in_string, escaped


def _to_normalized_event(obj: dict[str, Any]) -> dict[str, Any] | None:
    ev_type = str(obj.get("#type") or "").strip()
    ev_name = str(obj.get("#event_name") or "").strip()
    if not ev_type and not ev_name:
        return None
    props = obj.get("properties")
    return {
        "event_name": ev_name,
        "type": ev_type or "track",
        "time": str(obj.get("#time") or ""),
        "uuid": str(obj.get("#uuid") or ""),
        "distinct_id": str(obj.get("#distinct_id") or ""),
        "account_id": str(obj.get("#account_id") or ""),
        "properties": props if isinstance(props, dict) else {},
    }


def parse_thinkingdata_log_text(log_text: str) -> list[dict[str, Any]]:
    """Parse Android logcat or iOS syslog text (single-line or multi-line pretty JSON) into ThinkingData events."""
    events: list[dict[str, Any]] = []
    buf_lines: list[str] = []
    depth = 0
    in_string = False
    escaped = False

    def flush_multiline_reset() -> None:
        nonlocal buf_lines, depth, in_string, escaped
        buf_lines = []
        depth = 0
        in_string = False
        escaped = False

    for raw_line in str(log_text or "").splitlines():
        tag, payload = _strip_log_prefix(raw_line)
        is_ta_line = bool(_TA_TAG_HINT_RE.search(tag) or _TA_TAG_HINT_RE.search(raw_line))
        has_inline_markers = "#event_name" in raw_line or '"#type"' in raw_line

        # If currently accumulating a multi-line JSON block from ThinkingData logs
        if depth > 0:
            if tag and not _TA_TAG_HINT_RE.search(tag):
                # Unrelated interleaved logcat tag; skip without breaking the TA JSON block
                continue
            buf_lines.append(payload)
            d_delta, in_string, escaped = _brace_delta(payload, in_string, escaped)
            depth += d_delta
            if depth <= 0:
                blob = "\n".join(buf_lines).strip()
                flush_multiline_reset()
                try:
                    parsed = json.loads(blob)
                except ValueError:
                    parsed = None
                if parsed is not None:
                    for obj in _normalize_ta_objects(parsed):
                        ev = _to_normalized_event(obj)
                        if ev is not None:
                            events.append(ev)
            elif len(buf_lines) > 250:
                # Guard against truncated logcat fragments
                flush_multiline_reset()
            continue

        if not (is_ta_line or has_inline_markers):
            continue

        # 1. Try single-line JSON first
        single_objs = _extract_json_objects(raw_line)
        if single_objs:
            for obj in single_objs:
                ev = _to_normalized_event(obj)
                if ev is not None:
                    events.append(ev)
            continue

        # 2. Check start of multi-line pretty-printed JSON block (e.g. `I ThinkingAnalytics.DataHandle: {`)
        stripped = payload.strip()
        if stripped.startswith("{") and not stripped.endswith("}"):
            buf_lines = [payload[payload.find("{"):]]
            d_delta, in_string, escaped = _brace_delta(buf_lines[0], False, False)
            depth = d_delta
            if depth <= 0:
                flush_multiline_reset()

    return events


_TA_ENQUEUE_SUFFIX_RE = re.compile(r"Enqueue\s+data\(([A-Za-z0-9_-]{2,32})\)", re.IGNORECASE)
_TA_POST_URL_RE = re.compile(r"post\s+url\s*:\s*(\S+)", re.IGNORECASE)
_TA_RET_CODE_RE = re.compile(r"ret_code\s*:\s*(\d{3})", re.IGNORECASE)
_TA_FLUSH_LEFT_RE = re.compile(r"Events\s+flushed\.\s*\[left\s*=\s*(\d+)\]", re.IGNORECASE)
_TA_SEND_RESP_RE = re.compile(r"Send\s+event,\s*Response\s*=\s*(.*)$", re.IGNORECASE)
_TA_UPLOAD_ERR_RE = re.compile(
    r"(?:Send\s+event\s+failed|UnknownHostException|SSLException|ConnectException|SocketTimeoutException|invalid\s+app\s*id)",
    re.IGNORECASE,
)


def parse_thinkingdata_upload_receipts(log_text: str) -> dict[str, Any]:
    """Parse Layer 2 ThinkingData SDK upload/flush receipts from Android logcat / iOS syslog."""
    app_id_suffixes: list[str] = []
    post_urls: list[str] = []
    http_codes: list[int] = []
    response_codes: list[int] = []
    flush_left_history: list[int] = []
    errors: list[str] = []

    in_resp_json = False
    resp_buf: list[str] = []
    resp_depth = 0
    in_str = False
    esc = False

    def _consume_resp_json(blob: str) -> None:
        try:
            parsed = json.loads(blob)
        except ValueError:
            return
        if isinstance(parsed, dict) and "code" in parsed and not isinstance(parsed["code"], bool):
            try:
                code_val = int(parsed["code"])
            except (TypeError, ValueError):
                return
            response_codes.append(code_val)
            if code_val != 0:
                msg = str(parsed.get("msg") or parsed.get("message") or "")
                errors.append(f"server response code={code_val}" + (f" ({msg[:120]})" if msg else ""))

    for raw_line in str(log_text or "").splitlines():
        tag, payload = _strip_log_prefix(raw_line)
        is_ta = bool(_TA_TAG_HINT_RE.search(tag) or _TA_TAG_HINT_RE.search(raw_line))

        if in_resp_json:
            if tag and not _TA_TAG_HINT_RE.search(tag):
                continue
            resp_buf.append(payload)
            d_delta, in_str, esc = _brace_delta(payload, in_str, esc)
            resp_depth += d_delta
            if resp_depth <= 0:
                blob = "\n".join(resp_buf).strip()
                in_resp_json = False
                resp_buf = []
                resp_depth = 0
                in_str = False
                esc = False
                _consume_resp_json(blob)
            elif len(resp_buf) > 40:
                in_resp_json = False
                resp_buf = []
                resp_depth = 0
            continue

        if not is_ta:
            continue

        if m := _TA_ENQUEUE_SUFFIX_RE.search(payload):
            suf = m.group(1)
            if suf not in app_id_suffixes:
                app_id_suffixes.append(suf)

        if m := _TA_POST_URL_RE.search(payload):
            url = m.group(1).strip().rstrip(",;")
            if url and url not in post_urls:
                post_urls.append(url)

        if m := _TA_RET_CODE_RE.search(payload):
            code = int(m.group(1))
            http_codes.append(code)
            if code != 200:
                errors.append(f"HTTP ret_code={code}")

        if m := _TA_FLUSH_LEFT_RE.search(payload):
            flush_left_history.append(int(m.group(1)))

        if m := _TA_SEND_RESP_RE.search(payload):
            tail = m.group(1).strip()
            if tail.startswith("{"):
                d_delta, in_str, esc = _brace_delta(tail, False, False)
                if d_delta <= 0:
                    _consume_resp_json(tail)
                else:
                    in_resp_json = True
                    resp_buf = [tail]
                    resp_depth = d_delta

        if _TA_UPLOAD_ERR_RE.search(payload):
            errors.append(payload.strip()[:160])

    return {
        "app_id_suffixes": app_id_suffixes,
        "post_urls": post_urls,
        "http_codes": http_codes,
        "response_codes": response_codes,
        "flush_count": len(flush_left_history),
        "last_queue_left": flush_left_history[-1] if flush_left_history else None,
        "errors": list(dict.fromkeys(errors)),
    }


def _event_dedup_key(ev: dict[str, Any]) -> tuple[str, str, str, str]:
    if ev.get("uuid"):
        return ("uuid", str(ev["uuid"]), str(ev.get("event_name") or ""), str(ev.get("type") or ""))
    return (
        "sig",
        str(ev.get("time") or ""),
        str(ev.get("event_name") or ""),
        json.dumps(ev.get("properties") or {}, sort_keys=True, ensure_ascii=False)[:200],
    )


class TrackingSessionCollector:
    """Captures ThinkingData SDK log events & Layer 2 upload receipts on Android (live stream) or iOS."""

    ANDROID_LOGCAT_TAGS = (
        "ThinkingAnalytics.DataHandle:V",
        "ThinkingAnalytics.HttpService:V",
        "ThinkingAnalytics.TDAnalytics:V",
        "ThinkingAnalytics:V",
        "TDAnalytics:V",
    )

    def __init__(
        self,
        *,
        platform: str,
        serial: str,
        adb_bin: str = "",
        run_cmd: Callable[..., Any] | None = None,
        settle_wait_s: float = 0.5,
    ) -> None:
        self.platform = platform
        self.serial = serial
        self.adb = adb_bin or (shutil.which("adb") or "")
        self.run_cmd = run_cmd
        self.settle_wait_s = max(0.0, float(settle_wait_s))
        self._seen: set[tuple[str, str, str, str]] = set()
        self.capture_status = "ok"
        self.capture_note = ""

        # Background stream state (Android live logcat & iOS syslog)
        self._stream_proc: subprocess.Popen | None = None
        self._stream_thread: threading.Thread | None = None
        self._stream_lock = threading.Lock()
        self._case_lines: list[str] = []
        self._all_raw_lines: list[str] = []
        self._in_case = False
        self._last_event_line_idx = 0

        if self.platform == "android":
            if not self.adb:
                self.capture_status = "unavailable"
                self.capture_note = "adb not found; Android ThinkingData logcat capture unavailable"
        elif self.platform == "ios":
            self._ios_tool = shutil.which("idevicesyslog") or shutil.which("pymobiledevice3") or ""
            if not self._ios_tool:
                self.capture_status = "unavailable"
                self.capture_note = "neither idevicesyslog nor pymobiledevice3 installed; iOS syslog tracking capture unavailable"

    def _poll_android_logcat(self, *, record_raw: bool = True) -> list[dict[str, Any]]:
        if not self.adb:
            return []
        cmd = [
            self.adb, "-s", self.serial, "logcat", "-d", "-t", "3000", "-s",
            *self.ANDROID_LOGCAT_TAGS,
        ]
        if self.run_cmd is not None:
            res = self.run_cmd(cmd, timeout=8.0)
            code = getattr(res, "code", getattr(res, "returncode", 1))
            stdout = getattr(res, "stdout", "") or ""
        else:
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                                  text=True, errors="replace", timeout=8.0, check=False)
            code, stdout = proc.returncode, proc.stdout
        if code != 0:
            return []
        if record_raw and stdout:
            with self._stream_lock:
                self._all_raw_lines.extend(stdout.splitlines())
        fresh: list[dict[str, Any]] = []
        for ev in parse_thinkingdata_log_text(stdout):
            k = _event_dedup_key(ev)
            if k in self._seen:
                continue
            self._seen.add(k)
            fresh.append(ev)
        return fresh

    def _start_android_stream(self) -> bool:
        """Start persistent real-time Android logcat stream so cold-start events are never rotated out."""
        if not self.adb or self.run_cmd is not None:
            return False
        if self._stream_proc is not None and self._stream_proc.poll() is None:
            return True
        cmd = [
            self.adb, "-s", self.serial, "logcat", "-v", "threadtime", "-T", "1", "-s",
            *self.ANDROID_LOGCAT_TAGS,
        ]
        try:
            self._stream_proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                text=True, errors="replace", bufsize=1,
            )
        except OSError:
            self._stream_proc = None
            return False

        def reader():
            assert self._stream_proc is not None and self._stream_proc.stdout is not None
            for line in self._stream_proc.stdout:
                with self._stream_lock:
                    self._all_raw_lines.append(line)
                    if self._in_case:
                        self._case_lines.append(line)

        self._stream_thread = threading.Thread(target=reader, daemon=True)
        self._stream_thread.start()
        # Brief pause so `-T 1` initial marker line arrives before begin_case clears _case_lines
        time.sleep(0.15)
        return True

    def _start_ios_stream(self) -> None:
        if not self._ios_tool or self._stream_proc is not None:
            return
        if Path(self._ios_tool).name == "idevicesyslog":
            cmd = [self._ios_tool, "-u", self.serial]
        else:
            cmd = [self._ios_tool, "syslog", "live", "--udid", self.serial]
        try:
            self._stream_proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                text=True, errors="replace",
            )
        except OSError as exc:
            self.capture_status = "unavailable"
            self.capture_note = f"failed to start iOS syslog stream: {exc}"
            self._stream_proc = None
            return

        def reader():
            assert self._stream_proc is not None and self._stream_proc.stdout is not None
            for line in self._stream_proc.stdout:
                if _TA_TAG_HINT_RE.search(line) or "#event_name" in line:
                    with self._stream_lock:
                        self._all_raw_lines.append(line)
                        if self._in_case:
                            self._case_lines.append(line)

        self._stream_thread = threading.Thread(target=reader, daemon=True)
        self._stream_thread.start()

    def _stop_stream(self) -> None:
        if self._stream_proc is not None:
            try:
                self._stream_proc.terminate()
                self._stream_proc.wait(timeout=3.0)
            except Exception:
                try:
                    self._stream_proc.kill()
                except Exception:
                    pass
            self._stream_proc = None
        if self._stream_thread is not None:
            self._stream_thread.join(timeout=2.0)
            self._stream_thread = None

    def begin_case(self) -> None:
        if self.capture_status != "ok":
            return
        if self.platform == "android":
            if self.run_cmd is not None:
                # Test/injected command mode: baseline existing logcat entries
                self._poll_android_logcat(record_raw=False)
                return
            if self._start_android_stream():
                with self._stream_lock:
                    self._case_lines.clear()
                    self._in_case = True
            else:
                self._poll_android_logcat(record_raw=False)
        elif self.platform == "ios":
            self._start_ios_stream()
            with self._stream_lock:
                self._case_lines.clear()
                self._in_case = True

    def end_case(self) -> list[dict[str, Any]]:
        if self.capture_status != "ok":
            return []
        if self.settle_wait_s > 0:
            time.sleep(self.settle_wait_s)
        if self.platform == "android":
            if self._stream_proc is not None and self.run_cmd is None:
                with self._stream_lock:
                    self._in_case = False
                    lines = list(self._case_lines)
                    self._case_lines.clear()
                    self._last_event_line_idx = len(self._all_raw_lines)
                fresh: list[dict[str, Any]] = []
                for ev in parse_thinkingdata_log_text("\n".join(lines)):
                    k = _event_dedup_key(ev)
                    if k in self._seen:
                        continue
                    self._seen.add(k)
                    fresh.append(ev)
                return fresh
            return self._poll_android_logcat(record_raw=True)
        if self.platform == "ios":
            with self._stream_lock:
                self._in_case = False
                lines = list(self._case_lines)
                self._case_lines.clear()
            fresh = []
            for ev in parse_thinkingdata_log_text("\n".join(lines)):
                k = _event_dedup_key(ev)
                if k in self._seen:
                    continue
                self._seen.add(k)
                fresh.append(ev)
            return fresh
        return []

    def flush_and_collect_receipts(self, *, timeout_s: float = 18.0, trigger_background: bool = True) -> dict[str, Any]:
        """Trigger SDK flush (background app on Android) and collect Layer 2 upload receipts."""
        if self.capture_status != "ok":
            return parse_thinkingdata_upload_receipts("")
        # If running under injected test run_cmd, just parse collected raw lines without touching devices
        if self.run_cmd is not None:
            with self._stream_lock:
                blob = "\n".join(self._all_raw_lines)
            return parse_thinkingdata_upload_receipts(blob)

        if self.platform == "android" and self.adb and self._stream_proc is not None:
            # Check whether a flush already completed after the final case's events
            def _tail_receipts() -> dict[str, Any]:
                with self._stream_lock:
                    tail_blob = "\n".join(self._all_raw_lines[self._last_event_line_idx:])
                return parse_thinkingdata_upload_receipts(tail_blob)

            tail = _tail_receipts()
            already_flushed = (
                tail["flush_count"] > 0
                and tail["last_queue_left"] == 0
                and 200 in tail["http_codes"]
                and 0 in tail["response_codes"]
            )
            if not already_flushed and timeout_s > 0:
                if trigger_background:
                    # Pressing HOME sends the foreground app to background, triggering ThinkingData flush
                    subprocess.run(
                        [self.adb, "-s", self.serial, "shell", "input", "keyevent", "3"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                        timeout=5.0, check=False,
                    )
                deadline = time.monotonic() + float(timeout_s)
                while time.monotonic() < deadline:
                    tail = _tail_receipts()
                    if tail["errors"]:
                        break
                    if (
                        tail["flush_count"] > 0
                        and tail["last_queue_left"] == 0
                        and 200 in tail["http_codes"]
                        and 0 in tail["response_codes"]
                    ):
                        break
                    time.sleep(0.4)

        with self._stream_lock:
            full_blob = "\n".join(self._all_raw_lines)
        return parse_thinkingdata_upload_receipts(full_blob)

    def close(self) -> None:
        self._stop_stream()


# ---------------------------------------------------------------------------
# Strict 7-dimension deterministic verification engine
# ---------------------------------------------------------------------------

def _value_matches_type(val: Any, expected_type: str) -> bool:
    if expected_type == "any":
        return True
    if expected_type == "bool":
        return isinstance(val, bool)
    if expected_type == "int":
        return isinstance(val, int) and not isinstance(val, bool)
    if expected_type == "float":
        return isinstance(val, float) and not isinstance(val, bool)
    if expected_type == "number":
        return isinstance(val, (int, float)) and not isinstance(val, bool)
    if expected_type == "string":
        return isinstance(val, str)
    if expected_type == "list":
        return isinstance(val, list)
    if expected_type == "object":
        return isinstance(val, dict)
    return False


def _type_label(val: Any) -> str:
    if isinstance(val, bool):
        return "bool"
    if isinstance(val, int):
        return "int"
    if isinstance(val, float):
        return "float"
    if isinstance(val, str):
        return "string"
    if isinstance(val, list):
        return "list"
    if isinstance(val, dict):
        return "object"
    if val is None:
        return "null"
    return type(val).__name__


def _check_properties(
    actual_props: dict[str, Any],
    prop_rules: dict[str, Any],
    *,
    prefix: str = "",
) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    for pname, rule in prop_rules.items():
        if not isinstance(rule, dict):
            continue
        required = bool(rule.get("required", False))
        non_empty = bool(rule.get("non_empty", False))
        expected_type = str(rule.get("type") or "any")
        present = pname in actual_props
        val = actual_props.get(pname)

        if not present or val is None:
            if required:
                issues.append({
                    "code": "missing_property",
                    "property": f"{prefix}{pname}",
                    "message": f"缺少必填属性 `{pname}`（期望类型 {expected_type}）",
                })
            continue

        if not _value_matches_type(val, expected_type):
            issues.append({
                "code": "type_mismatch",
                "property": f"{prefix}{pname}",
                "message": f"属性 `{pname}` 类型不匹配：期望 `{expected_type}`，实际 `{_type_label(val)}`（值={val!r}）",
            })
            continue

        if non_empty and isinstance(val, str) and not val.strip():
            issues.append({
                "code": "empty_property",
                "property": f"{prefix}{pname}",
                "message": f"属性 `{pname}` 为空字符串（要求非空）",
            })
            continue

        if "enum" in rule and val not in rule["enum"]:
            issues.append({
                "code": "value_mismatch",
                "property": f"{prefix}{pname}",
                "message": f"属性 `{pname}` 值 `{val!r}` 不在允许枚举 {rule['enum']} 内",
            })
        if "regex" in rule and isinstance(val, str):
            if re.search(rule["regex"], val) is None:
                issues.append({
                    "code": "value_mismatch",
                    "property": f"{prefix}{pname}",
                    "message": f"属性 `{pname}` 值 `{val!r}` 不匹配正则 `{rule['regex']}`",
                })
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            if "min" in rule and val < rule["min"]:
                issues.append({
                    "code": "value_mismatch",
                    "property": f"{prefix}{pname}",
                    "message": f"属性 `{pname}` 值 {val} 小于下限 {rule['min']}",
                })
            if "max" in rule and val > rule["max"]:
                issues.append({
                    "code": "value_mismatch",
                    "property": f"{prefix}{pname}",
                    "message": f"属性 `{pname}` 值 {val} 超过上限 {rule['max']}",
                })
    return issues


def _evaluate_upload_receipts(
    upload_rules: dict[str, Any],
    receipts: dict[str, Any] | None,
    *,
    capture_status: str,
) -> dict[str, Any]:
    """Evaluate Layer 2 SDK HTTP upload & queue flush receipts against upload_rules."""
    r = receipts or {
        "app_id_suffixes": [],
        "post_urls": [],
        "http_codes": [],
        "response_codes": [],
        "flush_count": 0,
        "last_queue_left": None,
        "errors": [],
    }
    if capture_status != "ok":
        return {
            **r,
            "status": "unavailable",
            "issues": [{"code": "capture_unavailable", "message": "日志采集不可用，无法确认 SDK 上报回执"}],
        }

    issues: list[dict[str, str]] = []
    require_ack = bool(upload_rules.get("require_upload_ack", False))
    require_empty = bool(upload_rules.get("require_queue_empty", False))
    expected_url = str(upload_rules.get("expected_server_url_contains") or "").strip()
    expected_suffix = str(upload_rules.get("expected_app_id_suffix") or "").strip()

    for err in r.get("errors") or []:
        issues.append({"code": "upload_error", "message": f"SDK 上报异常：{err}"})

    post_urls = list(r.get("post_urls") or [])
    http_codes = list(r.get("http_codes") or [])
    resp_codes = list(r.get("response_codes") or [])
    suffixes = list(r.get("app_id_suffixes") or [])
    last_left = r.get("last_queue_left")

    has_ok_ack = (200 in http_codes) and (0 in resp_codes)

    if expected_url:
        if post_urls:
            if not any(expected_url.lower() in u.lower() for u in post_urls):
                issues.append({
                    "code": "upload_url_mismatch",
                    "message": f"上报地址不匹配：期望包含 `{expected_url}`，实际捕获 {post_urls}",
                })
        elif require_ack:
            issues.append({
                "code": "upload_url_mismatch",
                "message": f"未捕获到目标地址 `{expected_url}` 的上报请求",
            })

    if expected_suffix:
        if suffixes:
            bad = [s for s in suffixes if s != expected_suffix]
            if bad:
                issues.append({
                    "code": "upload_app_id_mismatch",
                    "message": f"数数 AppID 尾号不匹配：期望 `{expected_suffix}`，实际捕获 {suffixes}",
                })
        elif require_ack:
            issues.append({
                "code": "upload_app_id_mismatch",
                "message": f"未捕获到目标 AppID 尾号 `{expected_suffix}` 的入队记录",
            })

    if require_ack and not has_ok_ack:
        issues.append({
            "code": "upload_ack_missing",
            "message": "未捕获到数数服务端成功回执（HTTP 200 且 Response.code == 0）",
        })

    if require_empty and (last_left is None or int(last_left) > 0):
        issues.append({
            "code": "upload_queue_not_empty",
            "message": f"本地待发埋点队列未清零（last_queue_left={last_left!r}）",
        })

    if issues:
        status = "failed"
    elif has_ok_ack:
        status = "verified"
    else:
        status = "not_observed"

    return {
        "status": status,
        "app_id_suffixes": suffixes,
        "post_urls": post_urls,
        "http_codes": http_codes,
        "response_codes": resp_codes,
        "flush_count": int(r.get("flush_count") or 0),
        "last_queue_left": last_left,
        "errors": list(r.get("errors") or []),
        "issues": issues,
    }


_TA_TABLE_NAME_RE = re.compile(r"^[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)?$")
_TA_COL_NAME_RE = re.compile(r"^[A-Za-z_#][A-Za-z0-9_#-]{0,127}$")
_TA_LOCAL_CONFIG_PATH = Path.home() / ".config" / "mobile-app-agent" / "thinkingdata.local.json"


def load_thinkingdata_credentials(
    *,
    query_url: str = "",
    project_token: str = "",
    config_path: Path | None = None,
) -> tuple[str, str]:
    """Resolve ThinkingData OpenAPI URL & token from args -> env -> chmod-600 local config."""
    url = str(query_url or os.environ.get("TA_QUERY_URL", "")).strip()
    token = str(project_token or os.environ.get("TA_PROJECT_TOKEN", "")).strip()
    if url and token:
        return url, token
    cfg = config_path or _TA_LOCAL_CONFIG_PATH
    if cfg.is_file():
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                url = url or str(data.get("query_url") or data.get("base_url") or "").strip()
                token = token or str(data.get("token") or data.get("root_key") or data.get("project_token") or "").strip()
        except Exception:
            pass
    return url, token


def _normalize_query_sql_url(query_url: str, token: str) -> str:
    """Normalize base URL (e.g. http://host:8992) or /querySql URL with ?token=..."""
    parsed = urllib.parse.urlsplit(query_url.strip())
    path = parsed.path.rstrip("/")
    if not path or path == "/open/metric-data":
        path = "/querySql"
    q_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    q_pairs = [(k, v) for k, v in q_pairs if k != "token"]
    q_pairs.append(("token", token))
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, urllib.parse.urlencode(q_pairs), ""))


def _exec_thinkingdata_sql(
    *,
    query_url: str,
    project_token: str,
    sql: str,
    timeout_s: float = 20.0,
) -> tuple[bool, list[dict[str, Any]], str]:
    """Execute one read-only ThinkingData /querySql POST and parse json_object / json rows."""
    endpoint = _normalize_query_sql_url(query_url, project_token)
    form_body = urllib.parse.urlencode({
        "sql": sql,
        "format": "json_object",
        "timeoutSeconds": str(max(5, int(timeout_s))),
    }).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=form_body,
        headers={"Content-Type": "application/x-www-form-urlencoded; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s + 5.0) as resp:
            raw_text = resp.read().decode("utf-8", errors="replace")
    except Exception as exc:
        return False, [], f"数数 OpenAPI 请求失败：{type(exc).__name__}"

    rows: list[dict[str, Any]] = []
    headers: list[str] | None = None
    for line in raw_text.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            item = json.loads(s)
        except ValueError:
            continue
        if isinstance(item, dict):
            if "return_code" in item:
                rc = item.get("return_code")
                if rc != 0:
                    msg = str(item.get("return_message") or f"return_code={rc}")
                    return False, [], msg.replace(project_token, "[REDACTED]")[:240]
                hdr = (item.get("data") or {}).get("headers") if isinstance(item.get("data"), dict) else None
                if isinstance(hdr, list):
                    headers = [str(h) for h in hdr]
                continue
            if isinstance(item.get("data"), list) and "#uuid" not in item:
                for sub in item["data"]:
                    if isinstance(sub, dict):
                        rows.append(sub)
                    elif isinstance(sub, list) and headers:
                        rows.append({headers[i]: sub[i] for i in range(min(len(headers), len(sub)))})
                continue
            rows.append(item)
        elif isinstance(item, list):
            if headers is None and item and all(isinstance(x, str) for x in item) and ("#uuid" in item or "#account_id" in item):
                headers = list(item)
            elif headers:
                rows.append({headers[i]: item[i] for i in range(min(len(headers), len(item)))})
            elif item and isinstance(item[0], str):
                rows.append({"#uuid": item[0]})
    return True, rows, ""


def _derive_user_table(event_table: str) -> str:
    m = re.match(r"^((?:[A-Za-z0-9_]+\.)?)v_event(_[A-Za-z0-9_]+)?$", event_table)
    if m:
        return f"{m.group(1)}v_user{m.group(2) or ''}"
    return ""


def _values_equal_strict(expected: Any, actual: Any) -> bool:
    if isinstance(expected, bool) or isinstance(actual, bool):
        return isinstance(expected, bool) and isinstance(actual, bool) and expected is actual
    return expected == actual


def reconcile_with_thinkingdata_openapi(
    *,
    query_url: str,
    project_token: str,
    captured_events: list[dict[str, Any]],
    table_name: str = "v_event",
    user_table_name: str = "",
    spec: dict[str, Any] | None = None,
    wait_s: float = 0.0,
    retry_delays_s: tuple[float, ...] = (5.0, 10.0),
    timeout_s: float = 20.0,
) -> dict[str, Any]:
    """Layer 3 reconciliation: query ThinkingData /querySql by captured #uuid & verify ingested properties + user_set."""
    track_events = [
        ev for ev in captured_events
        if str(ev.get("type") or "track") == "track" and str(ev.get("uuid") or "").strip()
    ]
    user_set_events = [
        ev for ev in captured_events
        if str(ev.get("type") or "") in {"user_set", "user_setOnce"}
    ]
    uuids = list(dict.fromkeys(str(ev["uuid"]).strip() for ev in track_events))
    if not query_url or not project_token:
        return {
            "status": "skipped",
            "table": table_name,
            "checked_uuids": len(uuids),
            "ingested_uuids": [],
            "missing_uuids": [],
            "property_mismatches": [],
            "user_property_checks": [],
            "note": "未配置数数 OpenAPI 查询地址或 Token（TA_QUERY_URL / TA_PROJECT_TOKEN），跳过 Layer 3 平台入库对账",
        }
    if not uuids and not user_set_events:
        return {
            "status": "skipped",
            "table": table_name,
            "checked_uuids": 0,
            "ingested_uuids": [],
            "missing_uuids": [],
            "property_mismatches": [],
            "user_property_checks": [],
            "note": "本次未捕获到含 #uuid 的事件或用户属性，无需平台对账",
        }
    if not _TA_TABLE_NAME_RE.fullmatch(table_name):
        raise ValueError(f"invalid ThinkingData SQL table name: {table_name!r}")

    resolved_user_table = user_table_name.strip() or _derive_user_table(table_name)
    if resolved_user_table and not _TA_TABLE_NAME_RE.fullmatch(resolved_user_table):
        raise ValueError(f"invalid ThinkingData SQL user table name: {resolved_user_table!r}")

    if wait_s > 0:
        time.sleep(float(wait_s))

    safe_uuids = [u for u in uuids if re.fullmatch(r"[A-Za-z0-9_-]{4,128}", u)][:200]
    local_by_uuid = {str(ev["uuid"]).strip(): ev for ev in track_events if str(ev["uuid"]).strip() in set(safe_uuids)}

    # Collect spec-declared track property columns to cross-check actual ingested values (catches silent null drops!)
    spec_props_by_event: dict[str, list[str]] = {}
    all_spec_track_cols: list[str] = []
    spec_user_props: list[str] = []
    if isinstance(spec, dict):
        for rule in (spec.get("events") or []):
            if not isinstance(rule, dict):
                continue
            props = rule.get("properties") if isinstance(rule.get("properties"), dict) else {}
            valid_cols = [c for c in props.keys() if isinstance(c, str) and _TA_COL_NAME_RE.fullmatch(c)]
            if str(rule.get("event_type") or "track") == "track":
                ename = str(rule.get("event_name") or "")
                if ename:
                    spec_props_by_event.setdefault(ename, [])
                    for c in valid_cols:
                        if c not in spec_props_by_event[ename]:
                            spec_props_by_event[ename].append(c)
                        if c not in all_spec_track_cols:
                            all_spec_track_cols.append(c)
            elif str(rule.get("event_type") or "") in {"user_set", "user_setOnce"}:
                for c in valid_cols:
                    if c not in spec_user_props:
                        spec_user_props.append(c)

    ingested: list[str] = []
    missing: list[str] = []
    property_mismatches: list[dict[str, Any]] = []
    query_notes: list[str] = []
    query_attempts = 0
    t_start = time.monotonic()

    if safe_uuids:
        select_cols = ['"#uuid"', '"#event_name"'] + [f'"{c}"' for c in all_spec_track_cols[:40]]
        use_fallback_cols = False
        platform_by_uuid: dict[str, dict[str, Any]] = {}
        pending_uuids = list(safe_uuids)
        delays = [0.0, *[max(0.0, float(d)) for d in retry_delays_s]]

        for attempt_idx, delay in enumerate(delays, start=1):
            if delay > 0:
                time.sleep(delay)
            query_attempts = attempt_idx
            in_clause = ", ".join(f"'{u}'" for u in pending_uuids)
            active_cols = ['"#uuid"', '"#event_name"'] if use_fallback_cols else select_cols
            sql = (
                f'SELECT {", ".join(active_cols)} FROM {table_name} '
                f'WHERE "$part_date" >= CAST(CURRENT_DATE - INTERVAL \'1\' DAY AS VARCHAR) '
                f'AND "#uuid" IN ({in_clause}) LIMIT {len(pending_uuids)}'
            )
            ok_sql, rows, err_msg = _exec_thinkingdata_sql(
                query_url=query_url, project_token=project_token, sql=sql, timeout_s=timeout_s
            )
            if (
                not ok_sql
                and not use_fallback_cols
                and all_spec_track_cols
                and ("cannot be resolved" in err_msg.lower() or "column" in err_msg.lower())
            ):
                use_fallback_cols = True
                query_notes.append(f"属性列查询回退（部分字段可能未在数数建列：{err_msg[:120]}）")
                fallback_sql = (
                    f'SELECT "#uuid", "#event_name" FROM {table_name} '
                    f'WHERE "$part_date" >= CAST(CURRENT_DATE - INTERVAL \'1\' DAY AS VARCHAR) '
                    f'AND "#uuid" IN ({in_clause}) LIMIT {len(pending_uuids)}'
                )
                ok_sql, rows, err_msg = _exec_thinkingdata_sql(
                    query_url=query_url, project_token=project_token, sql=fallback_sql, timeout_s=timeout_s
                )
            if not ok_sql:
                return {
                    "status": "unavailable",
                    "table": table_name,
                    "attempts": query_attempts,
                    "checked_uuids": len(safe_uuids),
                    "ingested_uuids": list(platform_by_uuid.keys()),
                    "missing_uuids": [u for u in safe_uuids if u not in platform_by_uuid],
                    "property_mismatches": [],
                    "user_property_checks": [],
                    "note": f"数数 OpenAPI SQL 查询失败：{err_msg}",
                }

            for row in rows:
                u = str(row.get("#uuid") or "").strip()
                if u:
                    platform_by_uuid[u] = row

            pending_uuids = [u for u in safe_uuids if u not in platform_by_uuid]
            if not pending_uuids:
                break

        ingested = [u for u in safe_uuids if u in platform_by_uuid]
        missing = [u for u in safe_uuids if u not in platform_by_uuid]

        # Cross-check ingested property values against locally captured values for spec events
        for u in ingested:
            loc_ev = local_by_uuid.get(u) or {}
            plat_row = platform_by_uuid[u]
            ename = str(loc_ev.get("event_name") or "")
            expected_cols = spec_props_by_event.get(ename) or []
            loc_props = loc_ev.get("properties") if isinstance(loc_ev.get("properties"), dict) else {}
            for col in expected_cols:
                if col not in loc_props or loc_props[col] is None:
                    continue
                if col not in plat_row:
                    continue
                plat_val = plat_row.get(col)
                loc_val = loc_props[col]
                if not _values_equal_strict(loc_val, plat_val):
                    property_mismatches.append({
                        "uuid": u,
                        "event_name": ename,
                        "property": col,
                        "local_value": loc_val,
                        "platform_value": plat_val,
                        "message": f"事件 `{ename}` 属性 `{col}` 落库不一致：本地={loc_val!r}，平台={plat_val!r}",
                    })

    # Optional user table reconciliation for spec-declared user_set properties (e.g. ta.v_user_15.has_widget)
    user_checks: list[dict[str, Any]] = []
    if resolved_user_table and spec_user_props and user_set_events:
        # Pick latest local value per user property + account_id/distinct_id
        latest_acc = next((str(e.get("account_id") or "").strip() for e in reversed(user_set_events) if str(e.get("account_id") or "").strip()), "")
        latest_did = next((str(e.get("distinct_id") or "").strip() for e in reversed(user_set_events) if str(e.get("distinct_id") or "").strip()), "")
        id_col, id_val = ("#account_id", latest_acc) if latest_acc else ("#distinct_id", latest_did)
        if id_val and re.fullmatch(r"[A-Za-z0-9_.:-]{2,128}", id_val):
            u_cols = [f'"{id_col}"'] + [f'"{c}"' for c in spec_user_props[:20]]
            u_sql = f'SELECT {", ".join(u_cols)} FROM {resolved_user_table} WHERE "{id_col}" = \'{id_val}\' LIMIT 1'
            u_ok, u_rows, u_err = _exec_thinkingdata_sql(
                query_url=query_url, project_token=project_token, sql=u_sql, timeout_s=timeout_s
            )
            if u_ok and u_rows:
                u_row = u_rows[0]
                for prop in spec_user_props:
                    loc_vals = [
                        (e.get("properties") or {}).get(prop)
                        for e in user_set_events
                        if isinstance(e.get("properties"), dict) and prop in e["properties"]
                    ]
                    if not loc_vals:
                        continue
                    exp_v = loc_vals[-1]
                    act_v = u_row.get(prop)
                    matched = _values_equal_strict(exp_v, act_v)
                    user_checks.append({
                        "table": resolved_user_table,
                        "property": prop,
                        "local_value": exp_v,
                        "platform_value": act_v,
                        "status": "passed" if matched else "failed",
                    })
                    if not matched:
                        property_mismatches.append({
                            "uuid": "",
                            "event_name": "user_set",
                            "property": prop,
                            "local_value": exp_v,
                            "platform_value": act_v,
                            "message": f"用户表 `{resolved_user_table}` 属性 `{prop}` 落库不一致：本地={exp_v!r}，平台={act_v!r}",
                        })
            elif u_ok and not u_rows:
                query_notes.append(f"用户表 {resolved_user_table} 未查到 {id_col}={id_val}")
            else:
                query_notes.append(f"用户表 {resolved_user_table} 查询跳过：{u_err[:100]}")

    elapsed_ms = int((time.monotonic() - t_start) * 1000)
    has_failure = bool(missing) or bool(property_mismatches)
    status = "failed" if has_failure else "verified"
    parts = [f"事件表 `{table_name}` 已入库 {len(ingested)}/{len(safe_uuids)} 条（耗时 {elapsed_ms}ms）"]
    if missing:
        parts.append(f"缺失 {len(missing)} 条")
    if property_mismatches:
        parts.append(f"属性落库偏差 {len(property_mismatches)} 项")
    if user_checks:
        u_ok_cnt = sum(1 for c in user_checks if c["status"] == "passed")
        parts.append(f"用户表 `{resolved_user_table}` 属性通过 {u_ok_cnt}/{len(user_checks)}")
    parts.extend(query_notes)

    return {
        "status": status,
        "table": table_name,
        "user_table": resolved_user_table,
        "attempts": query_attempts,
        "query_ms": elapsed_ms,
        "checked_uuids": len(safe_uuids),
        "ingested_uuids": ingested,
        "missing_uuids": missing,
        "property_mismatches": property_mismatches,
        "user_property_checks": user_checks,
        "note": " · ".join(parts),
    }


def verify_tracking_events(
    spec: dict[str, Any],
    captured_by_case: dict[str, list[dict[str, Any]]],
    *,
    capture_status: str = "ok",
    capture_note: str = "",
    upload_receipts: dict[str, Any] | None = None,
    platform_reconciliation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministically verify captured ThinkingData events against a validated `tracking-spec-v1`."""
    ok, schema_errors = validate_tracking_spec(spec)
    if not ok:
        raise ValueError(f"invalid tracking_spec.json: {'; '.join(schema_errors)}")

    common_props = spec.get("common_properties") or {}
    identity_rules = spec.get("identity_rules") or {}
    req_distinct = bool(identity_rules.get("distinct_id_required", True))
    req_account = bool(identity_rules.get("account_id_when_logged_in", False))

    all_events_flat: list[tuple[str, dict[str, Any]]] = []
    for cid, evs in captured_by_case.items():
        for ev in evs:
            all_events_flat.append((cid, ev))

    results: list[dict[str, Any]] = []
    passed_count = 0
    failed_count = 0
    unavailable_count = 0
    missing_count = 0
    over_fired_count = 0
    prop_error_count = 0

    for rule in spec["events"]:
        ev_id = rule["id"]
        ev_type = str(rule.get("event_type") or "track")
        ev_name = str(rule.get("event_name") or "")
        bound_cases = list(rule.get("case_ids") or [])
        min_c = int(rule.get("min_count", 1))
        max_c = rule.get("max_count")
        order_after = list(rule.get("order_after") or [])
        prop_rules = rule.get("properties") or {}

        if capture_status != "ok":
            unavailable_count += 1
            results.append({
                "id": ev_id,
                "event_name": ev_name or ev_type,
                "event_type": ev_type,
                "case_ids": bound_cases,
                "trigger_description": str(rule.get("trigger_description") or ""),
                "status": "unavailable",
                "expected_count": f"{min_c}" if max_c == min_c else (f"{min_c}..{max_c}" if max_c is not None else f">= {min_c}"),
                "actual_count": 0,
                "issues": [{"code": "capture_unavailable", "property": "", "message": capture_note or "埋点日志采集不可用"}],
                "samples": [],
            })
            continue

        # Select scoped event stream (bound cases if specified & present, otherwise global stream)
        if bound_cases:
            scoped_stream = [
                (cid, ev) for cid in bound_cases for ev in (captured_by_case.get(cid) or [])
            ]
        else:
            scoped_stream = list(all_events_flat)

        matched_positions: list[tuple[int, str, dict[str, Any]]] = []
        rule_prop_keys = set(prop_rules.keys()) if isinstance(prop_rules, dict) else set()
        for pos, (cid, ev) in enumerate(scoped_stream):
            if ev.get("type") != ev_type:
                continue
            if ev_type == "track" and ev.get("event_name") != ev_name:
                continue
            if ev_type != "track":
                if ev_name and ev.get("event_name") not in {"", ev_name}:
                    continue
                if not ev_name and rule_prop_keys:
                    ev_props = ev.get("properties") if isinstance(ev.get("properties"), dict) else {}
                    if not (set(ev_props.keys()) & rule_prop_keys):
                        continue
            matched_positions.append((pos, cid, ev))

        actual_count = len(matched_positions)
        issues: list[dict[str, Any]] = []

        # 1. Missing event check
        if actual_count < min_c:
            missing_count += 1
            issues.append({
                "code": "missing_event",
                "property": "",
                "message": f"埋点漏报：期望至少 {min_c} 次，实际捕获 {actual_count} 次",
            })

        # 2. Over-fired / forbidden event check
        if max_c is not None and actual_count > int(max_c):
            over_fired_count += 1
            issues.append({
                "code": "over_fired",
                "property": "",
                "message": f"埋点多报/重复上报：期望最多 {max_c} 次，实际捕获 {actual_count} 次",
            })

        # 3. Order prerequisite check (`order_after`)
        if order_after and matched_positions:
            first_match_pos = matched_positions[0][0]
            for prereq in order_after:
                prereq_positions = [
                    p for p, (_, e) in enumerate(scoped_stream) if e.get("event_name") == prereq
                ]
                if not prereq_positions:
                    issues.append({
                        "code": "order_violation",
                        "property": "",
                        "message": f"前置事件 `{prereq}` 未出现，违反顺序约束 order_after",
                    })
                elif prereq_positions[0] > first_match_pos:
                    issues.append({
                        "code": "order_violation",
                        "property": "",
                        "message": f"事件 `{ev_name}` 在前置事件 `{prereq}` 之前触发",
                    })

        # 4-7. Property, type, value, common properties, and identity checks across matched instances
        for inst_idx, (_, cid, ev) in enumerate(matched_positions, start=1):
            pfx = f"[#{inst_idx}] " if len(matched_positions) > 1 else ""
            if req_distinct and not str(ev.get("distinct_id") or "").strip():
                issues.append({
                    "code": "identity_mismatch",
                    "property": "#distinct_id",
                    "message": f"{pfx}`#distinct_id` 为空",
                })
            if req_account and not str(ev.get("account_id") or "").strip():
                issues.append({
                    "code": "identity_mismatch",
                    "property": "#account_id",
                    "message": f"{pfx}登录态下 `#account_id` 为空",
                })
            actual_props = ev.get("properties") if isinstance(ev.get("properties"), dict) else {}
            issues.extend(_check_properties(actual_props, prop_rules, prefix=pfx))
            if common_props:
                issues.extend(_check_properties(actual_props, common_props, prefix=pfx))

        has_prop_err = any(
            i["code"] in {"missing_property", "empty_property", "type_mismatch", "value_mismatch", "identity_mismatch"}
            for i in issues
        )
        if has_prop_err:
            prop_error_count += 1

        status = "passed" if not issues else "failed"
        if status == "passed":
            passed_count += 1
        else:
            failed_count += 1

        expected_str = f"{min_c}" if max_c == min_c else (f"{min_c}..{max_c}" if max_c is not None else f">= {min_c}")
        results.append({
            "id": ev_id,
            "event_name": ev_name or ev_type,
            "event_type": ev_type,
            "case_ids": bound_cases,
            "trigger_description": str(rule.get("trigger_description") or ""),
            "status": status,
            "expected_count": expected_str,
            "actual_count": actual_count,
            "issues": issues,
            "samples": [ev for _, _, ev in matched_positions[:3]],
        })

    upload_verification = _evaluate_upload_receipts(
        spec.get("upload_rules") or {},
        upload_receipts,
        capture_status=capture_status,
    )
    upload_failed = 1 if upload_verification["status"] == "failed" else 0
    platform_failed = 1 if isinstance(platform_reconciliation, dict) and platform_reconciliation.get("status") == "failed" else 0

    summary: dict[str, Any] = {
        "schema": TRACKING_REPORT_SCHEMA,
        "capture_status": capture_status,
        "capture_note": capture_note,
        "spec_source": str(spec.get("source") or ""),
        "spec_version": str(spec.get("version") or ""),
        "metrics": {
            "total_events": len(results),
            "passed": passed_count,
            "failed": failed_count,
            "unavailable": unavailable_count,
            "missing_events": missing_count,
            "over_fired_events": over_fired_count,
            "property_errors": prop_error_count,
            "raw_captured_count": len(all_events_flat),
            "upload_status": upload_verification["status"],
            "upload_failed": upload_failed,
            "platform_failed": platform_failed,
        },
        "upload_verification": upload_verification,
        "events": results,
    }
    if platform_reconciliation is not None:
        summary["platform_reconciliation"] = platform_reconciliation
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p_ver = sub.add_parser("verify", help="Verify captured ThinkingData JSONL/logcat against tracking_spec.json")
    p_ver.add_argument("--spec", type=Path, required=True, help="Path to tracking_spec.json")
    p_ver.add_argument("--events", type=Path, required=True, help="Path to captured JSONL events or raw logcat file")
    p_ver.add_argument("--case-id", default="*", help="Default case_id if events file does not tag per-case")
    p_ver.add_argument("--ta-query-url", default="", help="Optional Layer 3 ThinkingData OpenAPI base or /querySql URL (or env TA_QUERY_URL / thinkingdata.local.json)")
    p_ver.add_argument("--ta-project-token", default="", help="Optional Layer 3 ThinkingData Root/Project Token (or env TA_PROJECT_TOKEN / thinkingdata.local.json)")
    p_ver.add_argument("--ta-table", default="", help="Optional Layer 3 ThinkingData SQL event table (e.g. ta.v_event_15); enables Layer 3 when credentials exist")
    p_ver.add_argument("--ta-user-table", default="", help="Optional Layer 3 ThinkingData SQL user table (auto-derived e.g. ta.v_user_15 if omitted)")
    p_ver.add_argument("--out", type=Path, default=None, help="Optional output path for tracking-summary.json")
    args = parser.parse_args(argv)

    spec = json.loads(args.spec.read_text(encoding="utf-8"))
    raw = args.events.read_text(encoding="utf-8", errors="replace")
    captured_by_case: dict[str, list[dict[str, Any]]] = {}

    # Try JSONL first (either normalized `{case_id, event}` or raw ThinkingData `{#event_name, ...}`)
    parsed_jsonl = False
    for line in raw.splitlines():
        s = line.strip()
        if not s or not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if isinstance(obj, dict):
            if "event" in obj and isinstance(obj["event"], dict):
                cid = str(obj.get("case_id") or args.case_id)
                captured_by_case.setdefault(cid, []).append(obj["event"])
                parsed_jsonl = True
            elif "event_name" in obj or "#event_name" in obj or "#type" in obj:
                ev = {
                    "event_name": str(obj.get("event_name") or obj.get("#event_name") or ""),
                    "type": str(obj.get("type") or obj.get("#type") or "track"),
                    "time": str(obj.get("time") or obj.get("#time") or ""),
                    "uuid": str(obj.get("uuid") or obj.get("#uuid") or ""),
                    "distinct_id": str(obj.get("distinct_id") or obj.get("#distinct_id") or ""),
                    "account_id": str(obj.get("account_id") or obj.get("#account_id") or ""),
                    "properties": obj.get("properties") if isinstance(obj.get("properties"), dict) else {},
                }
                cid = str(obj.get("case_id") or args.case_id)
                captured_by_case.setdefault(cid, []).append(ev)
                parsed_jsonl = True

    upload_receipts = None
    if not parsed_jsonl:
        captured_by_case[args.case_id] = parse_thinkingdata_log_text(raw)
        upload_receipts = parse_thinkingdata_upload_receipts(raw)

    ta_table = args.ta_table or os.environ.get("TA_TABLE", "")
    ta_url, ta_token = load_thinkingdata_credentials(
        query_url=args.ta_query_url,
        project_token=args.ta_project_token,
    )
    platform_rec = None
    if ta_url and ta_token and (ta_table or args.ta_query_url or args.ta_project_token):
        flat_evs = [ev for evs in captured_by_case.values() for ev in evs]
        platform_rec = reconcile_with_thinkingdata_openapi(
            query_url=ta_url,
            project_token=ta_token,
            captured_events=flat_evs,
            table_name=ta_table or "v_event",
            user_table_name=args.ta_user_table,
            spec=spec,
        )

    summary = verify_tracking_events(
        spec,
        captured_by_case,
        upload_receipts=upload_receipts,
        platform_reconciliation=platform_rec,
    )
    text = json.dumps(summary, ensure_ascii=False, indent=2) + "\n"
    if args.out is not None:
        args.out.expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    print(text, end="")
    failed_any = (
        summary["metrics"]["failed"] > 0
        or summary["metrics"]["upload_failed"] > 0
        or summary["metrics"]["platform_failed"] > 0
    )
    return 0 if not failed_any else 1


if __name__ == "__main__":
    raise SystemExit(main())
