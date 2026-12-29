#!/usr/bin/env python3
"""Render frozen mobile run evidence to deterministic JSON and polished offline HTML."""

import argparse
import base64
import binascii
from collections import Counter
from datetime import datetime
import hashlib
from html import escape
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib


MAX_MANIFEST_BYTES = 512 * 1024 * 1024
MAX_REPORT_CASES = None
MAX_LOG_BYTES = 64 * 1024
MAX_SCREENSHOT_BYTES = 2 * 1024 * 1024
HTML_PREVIEW_THRESHOLD_BYTES = 220 * 1024
HTML_PREVIEW_MAX_DIM = 1280
HTML_PREVIEW_JPEG_QUALITY = "80"

ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z", re.ASCII)
DIGEST = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
BEARER = re.compile(r"\bBearer\s+[^\s,'\"<>]+", re.IGNORECASE)
SECRET = re.compile(
    r"(?:['\"])?\b(?:authorization|(?:api|access)[ _-]?key|token|password|secret)\b(?:['\"])?\s*[:=]\s*"
    r"(?:\[redacted\]|\"[^\"]*\"|'[^']*'|[^\s,;}\]]+)",
    re.IGNORECASE,
)
DONE = {"passed", "failed", "flaky", "error"}
CASE_STATUSES = DONE | {"blocked", "unknown", "skipped", "not_run", "canceled", "interrupted"}
RUN_STATUSES = DONE | {"blocked", "unknown", "canceled", "interrupted"}
PRIORITIES = {"P0", "P1", "P2", "P3"}
CASE_BINDINGS = ("id", "title", "mode", "requirement_ids", "status")
REPRODUCTION_FIELDS = ("defect_label", "reproduction_status", "reproduction_attempts")
REPRODUCTION_STATUSES = {"reproduced", "not_reproduced", "inconclusive"}
REPRODUCTION_LABELS = {
    "confirmed_defect": {"reproduced"},
    "pending_confirmation": {"not_reproduced", "inconclusive"},
}
DIAGNOSIS_LABELS = {
    "script_syntax": "脚本语法错误",
    "transient_infra": "系统/驱动瞬态异常",
    "timeout_unknown": "执行超时（待诊断）",
    "business_assertion": "业务断言失败",
    "locator_or_interaction": "交互/定位受阻（待诊断）",
    "evidence_missing": "证据截图缺失",
    "unknown": "未知异常（待诊断）",
}
OPTIONAL_CASE_UI_FIELDS = {"priority", "summary", "steps"}
CASE_DETAILS = {"diagnosis", "needs_diagnosis", "log", "log_ref", "screenshot", "screenshot_ref", "defect", *REPRODUCTION_FIELDS, *OPTIONAL_CASE_UI_FIELDS}
BINDINGS = (
    "project_id",
    "task_id",
    "requirement_id",
    "case_revision",
    "run_id",
    "version_id",
    "digest",
    "selection_digest",
    "app_id",
    "environment_revision",
    "serial",
    "run_status",
)
OPTIONAL_MANIFEST_UI_FIELDS = {
    "title", "device_info", "generated_at", "summary_notes", "scope_notes", "defects", "execution_issues",
    "tracking_summary",
}
SIGNATURE = b"\x89PNG\r\n\x1a\n"

STATUS_META = {
    "passed": ("通过", "passed"),
    "failed": ("未通过", "failed"),
    "error": ("执行异常", "error"),
    "flaky": ("结果波动", "blocked"),
    "blocked": ("阻塞 / 部分核验", "blocked"),
    "unknown": ("状态未知", "blocked"),
    "skipped": ("已跳过", "muted-tag"),
    "not_run": ("未执行", "muted-tag"),
    "canceled": ("已取消", "blocked"),
    "interrupted": ("已中断", "blocked"),
}

ISSUE_JUDGMENT_META = {
    "system_error": ("系统执行异常（非产品缺陷）", "judgment-system"),
    "needs_review": ("执行异常 · 待人工确认", "judgment-review"),
    "product_defect": ("判定为真实缺陷", "judgment-defect"),
}
ISSUE_JUDGMENT_RANK = {"system_error": 1, "needs_review": 2, "product_defect": 3}

SYSTEM_ERROR_HINT_RE = re.compile(
    r"Parsing Failed|command timed out|TimeoutExpired|No attributable .* screenshot"
    r"|unsupported WDA|WDA request .* failed|WDA error:|非产品缺陷|脚本语法解析失败|连接中断",
    re.IGNORECASE,
)

NOISE_LOG_LINE_RE = re.compile(
    r"^\s*(?:\[engine(?:-fallback)?:|Running on\b|>\s*Flow\b|$|/.+/\.maestro/tests/|~/\.maestro/tests/"
    r"|See logs at\b|Writing logs to\b|Warning:|Possible causes:|- Element selector|- Element may be"
    r"|- This could be a real regression|==== Debug output|Assertion '.*' failed\. Check the UI hierarchy"
    r"|\[Attempt \d+(?: \(error-retry\))?:|\[Recovery:|---\s*(?:原始|Raw))|Tap on \(Optional\)|\bWARNED\b",
    re.IGNORECASE,
)
CONNECTION_ERROR_RE = re.compile(
    r"(?-i:\bUNAVAILABLE\b)|io\.grpc\.StatusRuntimeException|Command failed \((?:tcp:|host:transport:)"
    r"|device '.*' not found|adb server|unable to connect",
    re.IGNORECASE,
)
FAIL_LINE_RE = re.compile(
    r"\b(?:FAIL(?:ED)?|Assertion|Error|Timeout|TimeoutExpired|DEADLINE_EXCEEDED)\b|Exception|timed out"
    r"|not found|not visible|disconnect|No space left|No attributable .* screenshot|unsupported WDA|"
    + CONNECTION_ERROR_RE.pattern,
    re.IGNORECASE,
)


class ContractError(ValueError):
    pass


def unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ContractError("duplicate JSON field")
        value[key] = item
    return value


def fields(value, required, allowed, path):
    if not isinstance(value, dict):
        raise ContractError(f"{path} must be an object")
    for key in required:
        if key not in value:
            raise ContractError(f"{path}.{key} is required")
    if set(value) - set(required) - allowed:
        raise ContractError(f"{path} contains unsupported fields")


def identifier(value):
    return isinstance(value, str) and ID.fullmatch(value) is not None


def choice(value, valid):
    return isinstance(value, str) and value in valid


def scrub(value):
    return SECRET.sub("[redacted]", BEARER.sub("Bearer [redacted]", value))


def _valid_text(value, max_len):
    return (
        isinstance(value, str)
        and len(value) <= max_len
        and not any((ord(c) < 32 and c not in "\n\r\t") or 0xD800 <= ord(c) <= 0xDFFF for c in value)
    )


def evidence_ref(value, expected, path):
    if value == "":
        return ""
    if value != expected:
        raise ContractError(
            f"{path} must be a relative platform evidence path for the current project, run, and case"
        )
    return value


def png_details(encoded, path):
    if encoded == "":
        return None
    if not isinstance(encoded, str) or len(encoded) > 4 * ((MAX_SCREENSHOT_BYTES + 2) // 3):
        raise ContractError(f"{path} must be a bounded Base64 PNG")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise ContractError(f"{path} must be a bounded Base64 PNG") from None
    if (
        not raw.startswith(SIGNATURE)
        or len(raw) > MAX_SCREENSHOT_BYTES
        or len(raw) < 45
        or raw[8:16] != b"\0\0\0\rIHDR"
    ):
        raise ContractError(f"{path} must be a bounded Base64 PNG")
    width, height = struct.unpack(">II", raw[16:24])
    if not 1 <= width <= 4096 or not 1 <= height <= 4096:
        raise ContractError(f"{path} has unsupported PNG dimensions")
    offset = len(SIGNATURE)
    image_data = False
    while offset + 12 <= len(raw):
        size, chunk = struct.unpack_from(">I4s", raw, offset)
        end = offset + size + 12
        if end > len(raw) or zlib.crc32(raw[offset + 4 : end - 4]) != int.from_bytes(
            raw[end - 4 : end], "big"
        ):
            break
        if chunk == b"IEND":
            if size == 0 and end == len(raw) and image_data:
                return {
                    "bytes": len(raw),
                    "width": width,
                    "height": height,
                    "sha256": hashlib.sha256(raw).hexdigest(),
                }
            break
        image_data |= chunk == b"IDAT"
        offset = end
    raise ContractError(f"{path} contains invalid PNG chunks")


def defect_decision(value):
    if not isinstance(value, dict):
        return False, []
    confirmed = identifier(value.get("confirmed_by")) and identifier(value.get("confirmation_id"))
    attempts = value.get("reproductions")
    if not confirmed or not isinstance(attempts, list) or not 2 <= len(attempts) <= 16:
        return False, []
    clean = {}
    for attempt in attempts:
        if (
            isinstance(attempt, dict)
            and attempt.get("reset_verified") is True
            and attempt.get("outcome") == "assertion_failed"
            and all(identifier(attempt.get(key)) for key in ("attempt_id", "run_id", "evidence_id"))
        ):
            clean[attempt["attempt_id"]] = attempt["evidence_id"]
    evidence = sorted(set(clean.values()))
    return len(evidence) >= 2, evidence


def _validate_steps(raw_steps, path):
    if raw_steps is None:
        return []
    if not isinstance(raw_steps, list) or len(raw_steps) > 40:
        raise ContractError(f"{path}.steps must be a bounded list")
    cleaned = []
    for idx, step in enumerate(raw_steps):
        if not isinstance(step, dict):
            raise ContractError(f"{path}.steps[{idx}] must be an object")
        action = step.get("action", "")
        expected = step.get("expected", "")
        if not (_valid_text(action, 600) and _valid_text(expected, 600)):
            raise ContractError(f"{path}.steps[{idx}] has invalid text")
        cleaned.append({"action": scrub(action.strip()), "expected": scrub(expected.strip())})
    return cleaned


def case_result(case, manifest, path):
    fields(case, CASE_BINDINGS, CASE_DETAILS, path)
    title = case["title"]
    if (
        not identifier(case["id"])
        or not isinstance(title, str)
        or not title.strip()
        or len(title) > 240
        or any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in title)
    ):
        raise ContractError(f"{path} needs a valid case ID and title")
    if not choice(case["mode"], {"auto", "manual"}) or not choice(case["status"], CASE_STATUSES):
        raise ContractError(f"{path} has an unsupported mode or status")
    refs = case["requirement_ids"]
    if not isinstance(refs, list) or refs != [manifest["requirement_id"]]:
        raise ContractError(f"{path}.requirement_ids must identify the frozen requirement")
    log = case.get("log", "")
    if not isinstance(log, str) or len(log.encode("utf-8")) > MAX_LOG_BYTES:
        raise ContractError(f"{path}.log must be bounded text")
    log = scrub(log)
    case_ref = f'/api/mobile/v1/projects/{manifest["project_id"]}/runs/{manifest["run_id"]}/cases/{case["id"]}'
    log_ref = evidence_ref(case.get("log_ref", ""), f"{case_ref}/log", f"{path}.log_ref")
    screenshot_ref = evidence_ref(case.get("screenshot_ref", ""), f"{case_ref}/screenshot", f"{path}.screenshot_ref")
    png = case.get("screenshot", "")
    image = png_details(png, f"{path}.screenshot")
    evidence = []
    if case["mode"] == "auto" and case["status"] in DONE:
        if not (log.strip() or log_ref):
            evidence.append("log")
        if case["status"] != "error" and not (image or screenshot_ref):
            evidence.append("screenshot")
    reproduction = {key: case[key] for key in REPRODUCTION_FIELDS if key in case}
    if reproduction:
        label = reproduction.get("defect_label")
        attempts = reproduction.get("reproduction_attempts")
        status = reproduction.get("reproduction_status")
        if (
            case["status"] != "failed"
            or type(attempts) is not int
            or attempts != 2
            or not choice(label, REPRODUCTION_LABELS)
            or not choice(status, REPRODUCTION_STATUSES)
            or status not in REPRODUCTION_LABELS[label]
        ):
            raise ContractError(f"{path} has inconsistent reproduction fields")
    confirmed, defect_refs = defect_decision(case.get("defect"))
    confirmed &= case["status"] == "failed"

    extra = {}
    if "diagnosis" in case:
        if not choice(case["diagnosis"], DIAGNOSIS_LABELS):
            raise ContractError(f"{path}.diagnosis is unsupported")
        extra["diagnosis"] = case["diagnosis"]
    if "needs_diagnosis" in case:
        if type(case["needs_diagnosis"]) is not bool:
            raise ContractError(f"{path}.needs_diagnosis must be a boolean")
        extra["needs_diagnosis"] = case["needs_diagnosis"]
    if "priority" in case:
        if not choice(case["priority"], PRIORITIES):
            raise ContractError(f"{path}.priority must be P0..P3")
        extra["priority"] = case["priority"]
    if "summary" in case:
        if not _valid_text(case["summary"], 600):
            raise ContractError(f"{path}.summary must be bounded text")
        extra["summary"] = scrub(case["summary"].strip())
    if "steps" in case:
        extra["steps"] = _validate_steps(case["steps"], path)

    return {
        **{name: case[name] for name in CASE_BINDINGS},
        "title": scrub(title),
        "log": log,
        "log_ref": log_ref,
        "screenshot": png,
        "screenshot_ref": screenshot_ref,
        "screenshot_sha256": image["sha256"] if image else None,
        "screenshot_bytes": image["bytes"] if image else None,
        "missing_evidence": evidence,
        "defect_confirmed": confirmed,
        "defect_evidence_ids": defect_refs if confirmed else [],
        **reproduction,
        **extra,
    }


def _bounded_text(value, limit, path):
    if not _valid_text(value, limit) or not value.strip():
        raise ContractError(f"{path} must be non-empty text of at most {limit} characters")
    return scrub(value.strip())


def _validate_executive_rows(rows, key):
    if not isinstance(rows, list) or len(rows) > 100:
        raise ContractError(f"manifest.{key} must be a list of at most 100 items")
    defects = key == "defects"
    required = ("id", "category", "description", "severity") if defects else ("id", "category", "description")
    optional = {"case_ids", "evidence"}
    optional |= {"case_scope", "confirmed", "status"} if defects else {"suggestion", "judgment"}
    limits = {"id": 64, "category": 120, "description": 2400, "case_scope": 240, "suggestion": 600}
    cleaned = []
    for index, row in enumerate(rows):
        path = f"manifest.{key}[{index}]"
        fields(row, required, optional, path)
        item = {
            name: _bounded_text(row[name], limit, f"{path}.{name}")
            for name, limit in limits.items() if name in row
        }
        if defects:
            if not choice(row["severity"], PRIORITIES):
                raise ContractError(f"{path}.severity must be P0..P3")
            item["severity"] = row["severity"]
            if "confirmed" in row:
                if not isinstance(row["confirmed"], bool):
                    raise ContractError(f"{path}.confirmed must be a boolean")
                item["confirmed"] = row["confirmed"]
            if "status" in row:
                if not choice(row["status"], {"confirmed", "pending"}):
                    raise ContractError(f"{path}.status must be confirmed or pending")
                item["status"] = row["status"]
        elif "judgment" in row:
            if not choice(row["judgment"], ISSUE_JUDGMENT_META):
                raise ContractError(f"{path}.judgment must be system_error, needs_review, or product_defect")
            item["judgment"] = row["judgment"]
        if "case_ids" in row:
            ids = row["case_ids"]
            if not isinstance(ids, list) or len(ids) > 50:
                raise ContractError(f"{path}.case_ids must be a list of at most 50 items")
            item["case_ids"] = [_bounded_text(cid, 64, f"{path}.case_ids") for cid in ids]
        if "evidence" in row:
            evidence = row["evidence"]
            if not isinstance(evidence, list) or len(evidence) > 20:
                raise ContractError(f"{path}.evidence must be a list of at most 20 items")
            item["evidence"] = []
            for n, entry in enumerate(evidence):
                ref_path = f"{path}.evidence[{n}]"
                if isinstance(entry, str):
                    item["evidence"].append(_bounded_text(entry, 240, ref_path))
                else:
                    fields(entry, ("label",), {"case_id"}, ref_path)
                    ref = {"label": _bounded_text(entry["label"], 240, f"{ref_path}.label")}
                    if "case_id" in entry:
                        ref["case_id"] = _bounded_text(entry["case_id"], 64, f"{ref_path}.case_id")
                    item["evidence"].append(ref)
        cleaned.append(item)
    return cleaned


SENSITIVE_KEY_RE = re.compile(r"^(?:authorization|(?:api|access)[ _-]?key|token|password|secret)$", re.IGNORECASE)


def _scrub_json_value(value, depth=0):
    if depth > 8:
        return "[truncated]"
    if isinstance(value, str):
        return scrub(value)
    if isinstance(value, list):
        return [_scrub_json_value(item, depth + 1) for item in value[:50]]
    if isinstance(value, dict):
        out = {}
        for k, v in list(value.items())[:80]:
            ks = str(k)
            if SENSITIVE_KEY_RE.search(ks):
                out[ks] = "[redacted]"
            else:
                out[ks] = _scrub_json_value(v, depth + 1)
        return out
    return value


def _validate_tracking_summary(raw):
    if not isinstance(raw, dict):
        raise ContractError("manifest.tracking_summary must be an object")
    if raw.get("schema") != "tracking-report-v1":
        raise ContractError("manifest.tracking_summary.schema must be 'tracking-report-v1'")
    cap_status = raw.get("capture_status")
    if cap_status not in {"ok", "unavailable", "partial"}:
        raise ContractError("manifest.tracking_summary.capture_status must be ok/unavailable/partial")
    metrics = raw.get("metrics")
    if not isinstance(metrics, dict):
        raise ContractError("manifest.tracking_summary.metrics must be an object")
    events = raw.get("events")
    if not isinstance(events, list):
        raise ContractError("manifest.tracking_summary.events must be a list")
    cleaned_events = []
    for idx, ev in enumerate(events):
        if not isinstance(ev, dict) or not isinstance(ev.get("id"), str) or not ev["id"].strip():
            raise ContractError(f"manifest.tracking_summary.events[{idx}] must be an object with non-empty id")
        status = ev.get("status")
        if status not in {"passed", "failed", "unavailable"}:
            raise ContractError(f"manifest.tracking_summary.events[{idx}].status is invalid")
        issues = ev.get("issues") if isinstance(ev.get("issues"), list) else []
        cleaned_issues = [
            {
                "code": str(item.get("code") or ""),
                "property": scrub(str(item.get("property") or "")),
                "message": scrub(str(item.get("message") or "")),
            }
            for item in issues
            if isinstance(item, dict)
        ]
        samples = ev.get("samples") if isinstance(ev.get("samples"), list) else []
        cleaned_events.append({
            "id": ev["id"].strip(),
            "event_name": scrub(str(ev.get("event_name") or "")),
            "event_type": str(ev.get("event_type") or "track"),
            "case_ids": [str(c) for c in (ev.get("case_ids") or []) if isinstance(c, str) and c.strip()],
            "trigger_description": scrub(str(ev.get("trigger_description") or "")),
            "status": status,
            "expected_count": str(ev.get("expected_count") or ""),
            "actual_count": int(ev.get("actual_count") or 0),
            "issues": cleaned_issues,
            "samples": [_scrub_json_value(s) for s in samples[:3]],
        })
    cleaned_summary = {
        "schema": "tracking-report-v1",
        "capture_status": cap_status,
        "capture_note": scrub(str(raw.get("capture_note") or "")),
        "spec_source": scrub(str(raw.get("spec_source") or "")),
        "spec_version": scrub(str(raw.get("spec_version") or "")),
        "metrics": {
            "total_events": int(metrics.get("total_events") or len(cleaned_events)),
            "passed": int(metrics.get("passed") or 0),
            "failed": int(metrics.get("failed") or 0),
            "unavailable": int(metrics.get("unavailable") or 0),
            "missing_events": int(metrics.get("missing_events") or 0),
            "over_fired_events": int(metrics.get("over_fired_events") or 0),
            "property_errors": int(metrics.get("property_errors") or 0),
            "raw_captured_count": int(metrics.get("raw_captured_count") or 0),
            "upload_status": str(metrics.get("upload_status") or "not_observed"),
            "upload_failed": int(metrics.get("upload_failed") or 0),
            "platform_failed": int(metrics.get("platform_failed") or 0),
        },
        "events": cleaned_events,
    }
    if isinstance(raw.get("upload_verification"), dict):
        cleaned_summary["upload_verification"] = _scrub_json_value(raw["upload_verification"])
    if isinstance(raw.get("platform_reconciliation"), dict):
        cleaned_summary["platform_reconciliation"] = _scrub_json_value(raw["platform_reconciliation"])
    return cleaned_summary


def _validate_optional_manifest_ui(manifest):
    ui = {}
    for key, max_len in (("title", 180), ("device_info", 220), ("generated_at", 64)):
        if key in manifest:
            if not _valid_text(manifest[key], max_len):
                raise ContractError(f"manifest.{key} must be bounded text")
            ui[key] = scrub(manifest[key].strip())
    if "summary_notes" in manifest:
        notes = manifest["summary_notes"]
        if not isinstance(notes, list) or len(notes) > 12:
            raise ContractError("manifest.summary_notes must be a bounded list")
        cleaned = []
        for idx, note in enumerate(notes):
            if not isinstance(note, dict):
                raise ContractError(f"manifest.summary_notes[{idx}] must be an object")
            title = note.get("title", "")
            body = note.get("body", "")
            level = note.get("level", "warn")
            if not (_valid_text(title, 160) and _valid_text(body, 1000) and choice(level, {"ok", "warn", "bad"})):
                raise ContractError(f"manifest.summary_notes[{idx}] has invalid fields")
            cleaned.append({"title": scrub(title.strip()), "body": scrub(body.strip()), "level": level})
        ui["summary_notes"] = cleaned
    if "scope_notes" in manifest:
        scopes = manifest["scope_notes"]
        if not isinstance(scopes, list) or len(scopes) > 16 or not all(_valid_text(s, 1000) for s in scopes):
            raise ContractError("manifest.scope_notes must be a bounded list of strings")
        ui["scope_notes"] = [scrub(s.strip()) for s in scopes if s.strip()]
    for key in ("defects", "execution_issues"):
        if key in manifest:
            ui[key] = _validate_executive_rows(manifest[key], key)
    if "tracking_summary" in manifest:
        ui["tracking_summary"] = _validate_tracking_summary(manifest["tracking_summary"])
    return ui


def build_report(manifest):
    fields(manifest, (*BINDINGS, "cases"), OPTIONAL_MANIFEST_UI_FIELDS, "manifest")
    for key in BINDINGS:
        value = manifest[key]
        if key == "run_status":
            valid = choice(value, RUN_STATUSES)
        elif key in {"digest", "selection_digest"}:
            valid = isinstance(value, str) and DIGEST.fullmatch(value) is not None
        else:
            valid = identifier(value)
        if not valid:
            raise ContractError(f"manifest.{key} has an invalid value")
    ui = _validate_optional_manifest_ui(manifest)
    source = manifest["cases"]
    if not isinstance(source, list) or not source or (MAX_REPORT_CASES is not None and len(source) > MAX_REPORT_CASES):
        limit_msg = f"1 to {MAX_REPORT_CASES}" if MAX_REPORT_CASES is not None else "at least 1"
        raise ContractError(f"manifest.cases must contain {limit_msg} cases")
    cases = [case_result(case, manifest, f"cases[{index}]") for index, case in enumerate(source)]
    if len({case["id"] for case in cases}) != len(cases):
        raise ContractError("manifest.cases contains duplicate case IDs")
    automatic = [case for case in cases if case["mode"] == "auto"]
    counts = Counter(case["status"] for case in automatic)
    completed = sum(counts[status] for status in DONE)
    verified = sum(case["status"] == "passed" and not case["missing_evidence"] for case in automatic)
    unresolved = sum(counts[status] for status in {"blocked", "unknown", "canceled", "interrupted"})
    missing = sum(bool(case["missing_evidence"]) for case in automatic)
    return {
        **{key: manifest[key] for key in BINDINGS},
        **ui,
        "cases": cases,
        "complete": manifest["run_status"] in DONE and not unresolved and not missing,
        "metrics": {
            "total": len(cases),
            "automatic": len(automatic),
            "manual": len(cases) - len(automatic),
            "completed": completed,
            "verified_passed": verified,
            "strict_pass_rate": verified / completed if completed else None,
            "execution_coverage": completed / len(automatic) if automatic else None,
            "confirmed_defects": sum(
                case["defect_confirmed"] or case.get("defect_label") == "confirmed_defect"
                for case in automatic
            ),
            "pending_defects": sum(case.get("defect_label") == "pending_confirmation" for case in automatic),
            "missing_evidence_cases": missing,
            "status_counts": dict(sorted(counts.items())),
        },
    }


def load_case_metadata(cases_path):
    """Optionally read priority, title, mode, and steps from cases.json to enrich HTML rendering only."""
    raw = json.loads(cases_path.read_text(encoding="utf-8"), object_pairs_hook=unique_object)
    if not isinstance(raw, list):
        raise ContractError("cases.json must be a JSON array")
    by_id = {}
    for idx, item in enumerate(raw):
        if not isinstance(item, dict) or not identifier(item.get("id")):
            raise ContractError(f"cases[{idx}] must be an object with a valid id")
        cid = item["id"]
        if cid in by_id:
            raise ContractError(f"cases.json contains duplicate case ID: {cid}")
        meta = {}
        if choice(item.get("priority"), PRIORITIES):
            meta["priority"] = item["priority"]
        if isinstance(item.get("title"), str) and item["title"].strip():
            meta["title"] = scrub(item["title"].strip())
        if choice(item.get("mode"), {"auto", "manual"}):
            meta["mode"] = item["mode"]
        if isinstance(item.get("steps"), list):
            meta["steps"] = _validate_steps(item["steps"], f"cases[{cid}]")
        by_id[cid] = meta
    return by_id


def enrich_report_for_html(report, case_meta):
    """Return an HTML-only copy enriched with cases.json without mutating report.json."""
    enriched_cases = []
    manifest_ids = set()
    mismatch_warnings = []
    for orig in report["cases"]:
        c = dict(orig)
        cid = c["id"]
        manifest_ids.add(cid)
        extra = case_meta.get(cid)
        if extra:
            if extra.get("priority") and not c.get("priority"):
                c["priority"] = extra["priority"]
            if extra.get("steps") and not c.get("steps"):
                c["steps"] = extra["steps"]
            if extra.get("mode") and extra["mode"] != c["mode"]:
                mismatch_warnings.append(f"{cid} 模式不一致（manifest={c['mode']}, cases.json={extra['mode']}）")
        enriched_cases.append(c)
    unselected_ids = [cid for cid in case_meta if cid not in manifest_ids]
    return {
        **report,
        "cases": enriched_cases,
        "_design_total": len(case_meta),
        "_unselected_ids": unselected_ids,
        "_case_meta_warnings": mismatch_warnings,
    }


def _compress_png_for_html(png_b64):
    """Shrink large PNGs to crisp JPEG previews for offline HTML while keeping report.json bound to raw PNG."""
    if not png_b64:
        return None, None
    raw = base64.b64decode(png_b64)
    if len(raw) <= HTML_PREVIEW_THRESHOLD_BYTES:
        return "image/png", png_b64
    sips_bin = shutil.which("sips") or ("/usr/bin/sips" if os.path.isfile("/usr/bin/sips") else None)
    if not sips_bin:
        return "image/png", png_b64
    try:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.png"
            dst = Path(tmp) / "preview.jpg"
            src.write_bytes(raw)
            proc = subprocess.run(
                [
                    sips_bin,
                    "-s",
                    "format",
                    "jpeg",
                    "-s",
                    "formatOptions",
                    HTML_PREVIEW_JPEG_QUALITY,
                    "-Z",
                    str(HTML_PREVIEW_MAX_DIM),
                    str(src),
                    "--out",
                    str(dst),
                ],
                capture_output=True,
                timeout=10,
            )
            if proc.returncode == 0 and dst.is_file():
                jpg = dst.read_bytes()
                if jpg.startswith(b"\xff\xd8\xff") and jpg.endswith(b"\xff\xd9") and len(jpg) < len(raw):
                    return "image/jpeg", base64.b64encode(jpg).decode("ascii")
    except Exception:
        pass
    return "image/png", png_b64


def _humanize_error_line(line: str) -> str:
    line = line.strip()
    visible = re.search(
        r'(?:Assertion is false:|Assert that)\s+"(.+?)"\s+is (not )?visible\b', line, re.I,
    )
    if visible:
        reason = "页面仍残留不应出现的内容" if visible[2] else "页面未出现预期内容"
        return f"{reason}「{visible[1]}」"
    tap = re.search(r'Tap on\s+"(.+?)"\s*\.\.\.\s*FAILED\b', line, re.I)
    if tap:
        return f"未找到可点击控件「{tap[1]}」"
    timeout = re.search(r"command timed out after (\d+(?:\.\d+)?)s\b", line, re.I)
    if timeout:
        return f"执行超时（{timeout[1]}s），设备响应过慢或流程阻塞"
    if re.search(r"Parsing Failed", line, re.I):
        return "自动化脚本语法解析失败（非 App 产品缺陷）"
    if CONNECTION_ERROR_RE.search(line):
        return "真机 USB/ADB 或测试驱动连接中断"
    if re.search(r"No attributable .* screenshot", line, re.I):
        return "未采集到有效真机截图证据"
    if re.search(r"unsupported WDA (?:syntax|command|inline fields|flow hooks)", line, re.I):
        return "iOS 测试驱动不支持当前脚本语法或步骤"
    if re.search(r"WDA request .* failed", line, re.I):
        return "iOS 测试驱动请求失败，请检查 WDA 连接"
    if re.search(r"WDA error:", line, re.I):
        return "iOS 测试驱动执行失败，请核对设备状态和原始日志"
    if re.search(r"FAIL inputText: no visible iOS text field", line, re.I):
        return "页面未找到可输入的文本框"
    wda = re.search(
        r"""FAIL (tapOn target missing:|assertVisible|assertNotVisible) .*?['"](?:text|id)['"]: ['"]([^'"]+)['"]""",
        line,
    )
    if wda:
        reason = {
            "tapOn target missing:": "未找到可点击控件",
            "assertVisible": "页面未出现预期内容",
            "assertNotVisible": "页面仍残留不应出现的内容",
        }[wda[1]]
        return f"{reason}「{wda[2]}」"
    return line[:180]


def _derive_case_summary(case):
    if case.get("summary"):
        return case["summary"]
    status = case["status"]
    mode = case["mode"]
    log = (case.get("log") or "").strip()
    lines = [ln.strip() for ln in log.splitlines() if ln.strip()]

    if mode == "manual":
        if status == "passed":
            return "人工核验通过。"
        if status == "failed":
            return "人工核验未通过，请查看下方核验记录。"
        if status == "blocked":
            return "人工核验受环境/前提条件限制，仅完成部分核验或暂阻塞。"
        return "需人工核验项目，本批次未执行自动化校验。"

    if status == "passed":
        if case["missing_evidence"]:
            return f"自动化脚本执行通过，但缺少必要证据（{', '.join(case['missing_evidence'])}）。"
        completed_steps = sum(1 for ln in lines if ln.endswith("COMPLETED") or "✓" in ln)
        if completed_steps:
            return f"自动化执行通过（共完成 {completed_steps} 个校验步骤），已附完整日志与真机截图。"
        return "自动化执行通过，已附完整日志与真机截图。"

    for line in lines:
        if line.startswith(("[QA 复核：", "[QA Audit:")):
            if line.endswith("]") and line.count("[") == line.count("]") == 1:
                line = line[1:-1].strip()
            return line[:220]

    # Filter for the summary only. The evidence block keeps the complete redacted log.
    meaningful = [
        line for line in lines if not NOISE_LOG_LINE_RE.search(line) and "COMPLETED" not in line.upper()
    ]
    if meaningful:
        picked = next((line for line in meaningful if FAIL_LINE_RE.search(line)), meaningful[-1])
        return _humanize_error_line(picked)

    if status == "failed":
        return (
            "二次复现仍失败（已归类真实缺陷）。"
            if case.get("defect_label") == "confirmed_defect"
            else "断言未通过（待人工复核）。"
        )
    if status == "error":
        return "执行过程出现工具/设备异常（未计为产品缺陷）。"
    if status == "blocked":
        return "前置条件或环境阻塞，未完成完整核验。"
    if status in {"not_run", "skipped"}:
        return "本批次未执行该用例。"
    return f"当前状态：{STATUS_META.get(status, (status, 'muted'))[0]}。"


def _build_auto_verdict_notes(report):
    metrics = report["metrics"]
    cases = report["cases"]
    notes = []
    review = [c["id"] for c in cases if c.get("needs_diagnosis")]
    if review:
        ids = "、".join(review[:8])
        suffix = " 等" if len(review) > 8 else ""
        notes.append({
            "level": "warn",
            "title": f"{len(review)} 条用例待诊断",
            "body": f"请核对 {ids}{suffix} 的现场截图、日志和可用的 UI 树，再判断失败原因。",
        })
    if report.get("summary_notes"):
        return notes + report["summary_notes"]

    failed_cases = [c for c in cases if c["status"] == "failed"]
    error_cases = [c for c in cases if c["status"] == "error"]
    blocked_cases = [c for c in cases if c["status"] in {"blocked", "unknown", "interrupted", "canceled", "flaky"}]
    passed_auto = [c for c in cases if c["mode"] == "auto" and c["status"] == "passed" and not c["missing_evidence"]]
    manual_cases = [c for c in cases if c["mode"] == "manual"]
    not_run_auto = [c for c in cases if c["mode"] == "auto" and c["status"] in {"not_run", "skipped"}]

    if failed_cases:
        ids = "、".join(c["id"] for c in failed_cases[:8])
        suffix = f" 等 {len(failed_cases)} 条" if len(failed_cases) > 8 else ""
        notes.append({
            "level": "bad",
            "title": f"发现 {len(failed_cases)} 条未通过用例（真实缺陷 {metrics['confirmed_defects']} / 待确认 {metrics['pending_defects']}）",
            "body": f"涉及用例：{ids}{suffix}。请展开对应卡片核对失败现场截图与日志，再决定是否阻断发布。",
        })

    if error_cases:
        ids = "、".join(c["id"] for c in error_cases[:8])
        suffix = f" 等 {len(error_cases)} 条" if len(error_cases) > 8 else ""
        notes.append({
            "level": "warn",
            "title": f"有 {len(error_cases)} 条用例发生执行异常（不计为产品缺陷）",
            "body": f"涉及用例：{ids}{suffix}。多为驱动断连、超时或设备环境问题，建议排除设备干扰后补跑复验。",
        })

    if not report["complete"] or blocked_cases or not_run_auto or manual_cases:
        parts = []
        if not report["complete"]:
            parts.append(f"当前运行状态为 {report['run_status']}，证据尚不完整")
        if blocked_cases:
            parts.append(f"{len(blocked_cases)} 条阻塞/部分核验")
        if not_run_auto:
            parts.append(f"{len(not_run_auto)} 条自动用例未执行")
        if manual_cases:
            parts.append(f"{len(manual_cases)} 条人工用例需独立核验")
        if metrics["missing_evidence_cases"]:
            parts.append(f"{metrics['missing_evidence_cases']} 条缺少必要日志或截图")
        notes.append({
            "level": "warn",
            "title": "发布前仍需核对的验收边界",
            "body": "；".join(parts) + "。严格通过率仅统计已完成且证据齐全的自动用例。",
        })

    if passed_auto:
        rate = metrics["strict_pass_rate"]
        rate_str = f"{rate:.1%}" if rate is not None else "—"
        sample = "、".join(c["id"] for c in passed_auto[:6])
        more = f" 等共 {len(passed_auto)} 条" if len(passed_auto) > 6 else f"（共 {len(passed_auto)} 条）"
        notes.append({
            "level": "ok",
            "title": "已验证通过的核心自动化路径",
            "body": f"已通过并附齐证据：{sample}{more}，已完成自动用例严格通过率 {rate_str}。",
        })

    unselected = report.get("_unselected_ids") or []
    meta_warnings = report.get("_case_meta_warnings") or []
    if unselected:
        sample = "、".join(unselected[:8])
        more = f" 等 {len(unselected)} 条" if len(unselected) > 8 else ""
        notes.append({
            "level": "warn",
            "title": f"本次为子集选跑：尚有 {len(unselected)} 条设计用例未纳入本批次",
            "body": f"设计总数 {report.get('_design_total')} 条，本清单包含 {metrics['total']} 条；未选跑用例：{sample}{more}。本报告仅代表本次选跑子集，不代表全量需求验收通过。",
        })
    if meta_warnings:
        notes.append({
            "level": "warn",
            "title": "manifest 与 cases.json 存在元数据差异",
            "body": "；".join(meta_warnings[:5]),
        })

    ts = report.get("tracking_summary")
    if isinstance(ts, dict):
        tm = ts.get("metrics") or {}
        if ts.get("capture_status") != "ok":
            notes.append({
                "level": "warn",
                "title": "数数埋点日志采集不可用（未计为通过）",
                "body": ts.get("capture_note") or "当前平台或设备未启用 ThinkingData SDK 日志采集，请切到 Debug/测试包或检查采集工具后复测。",
            })
        elif tm.get("failed", 0) > 0:
            notes.append({
                "level": "bad",
                "title": f"数数埋点校验未通过：{tm.get('failed', 0)}/{tm.get('total_events', 0)} 个点位异常",
                "body": (
                    f"漏报 {tm.get('missing_events', 0)} 项 · 多报 {tm.get('over_fired_events', 0)} 项 · "
                    f"属性/类型/身份异常 {tm.get('property_errors', 0)} 项（共捕获原始事件 {tm.get('raw_captured_count', 0)} 条）。详见下方「数数埋点验收总表」。"
                ),
            })
        elif tm.get("total_events", 0) > 0:
            notes.append({
                "level": "ok",
                "title": f"数数埋点 7 维验收全部通过（{tm.get('passed', 0)}/{tm.get('total_events', 0)}）",
                "body": f"共捕获 {tm.get('raw_captured_count', 0)} 条原始 ThinkingData 事件，覆盖触发次数、顺序、必填属性、严格类型、值域及身份标识检查。",
            })
        uv = ts.get("upload_verification")
        if isinstance(uv, dict):
            uv_st = uv.get("status")
            if uv_st == "failed":
                err_txt = "；".join(i.get("message", "") for i in (uv.get("issues") or [])[:4])
                notes.append({
                    "level": "bad",
                    "title": "数数 SDK 上报回执异常（Layer 2 未通过）",
                    "body": err_txt or "上报回执未通过校验，详见下方「数数埋点验收总表」。",
                })
            elif uv_st == "verified":
                urls = ", ".join(uv.get("post_urls") or []) or "数数上报接口"
                notes.append({
                    "level": "ok",
                    "title": "数数 SDK 上报回执校验通过（Layer 2）",
                    "body": f"已确认上报至 {urls}，HTTP 200 & Response.code=0，Flush {uv.get('flush_count', 0)} 次，队列余量 left={uv.get('last_queue_left')}。",
                })
        pr = ts.get("platform_reconciliation")
        if isinstance(pr, dict) and pr.get("status") in {"verified", "failed", "unavailable"}:
            notes.append({
                "level": "ok" if pr["status"] == "verified" else ("bad" if pr["status"] == "failed" else "warn"),
                "title": f"数数平台入库对账（Layer 3）：{pr['status']}",
                "body": str(pr.get("note") or ""),
            })

    if not notes:
        notes.append({
            "level": "warn",
            "title": "暂无已完成自动化用例",
            "body": "本清单尚未包含已完成的自动化执行结果，请确认设备运行与用例状态。",
        })
    return notes


def _header_verdict(report):
    metrics = report["metrics"]
    cases = report["cases"]
    failed_count = sum(1 for c in cases if c["status"] == "failed")
    error_count = sum(1 for c in cases if c["status"] == "error")
    flaky_or_blocked = sum(
        1 for c in cases if c["status"] in {"flaky", "blocked", "unknown", "interrupted", "canceled"}
    )
    not_run_auto = sum(1 for c in cases if c["mode"] == "auto" and c["status"] in {"not_run", "skipped"})
    unselected = report.get("_unselected_ids") or []
    manual_unpassed = sum(1 for c in cases if c["mode"] == "manual" and c["status"] != "passed")

    ts = report.get("tracking_summary")
    tm_hdr = (ts.get("metrics") or {}) if isinstance(ts, dict) else {}
    tracking_failed = isinstance(ts, dict) and (
        tm_hdr.get("failed", 0) > 0
        or tm_hdr.get("upload_failed", 0) > 0
        or tm_hdr.get("platform_failed", 0) > 0
    )
    tracking_unavailable = isinstance(ts, dict) and ts.get("capture_status") != "ok"

    if metrics["confirmed_defects"] > 0:
        return "发现缺陷", "badge-bad"
    if failed_count > 0 or tracking_failed:
        return "存在未通过项（待复核）", "badge-bad"
    if any(c.get("needs_diagnosis") for c in cases):
        return "待诊断 · 暂缓全量验收", "badge-warn"
    if (
        error_count > 0
        or flaky_or_blocked > 0
        or not_run_auto > 0
        or not report["complete"]
        or metrics["missing_evidence_cases"] > 0
        or unselected
        or tracking_unavailable
    ):
        return "暂缓全量验收", "badge-warn"
    if metrics["automatic"] == 0:
        return "待人工核验" if manual_unpassed > 0 else "人工验收通过", "badge-warn" if manual_unpassed > 0 else "badge-ok"
    if report["run_status"] == "passed" and metrics["verified_passed"] == metrics["automatic"]:
        if manual_unpassed > 0:
            return "自动化通过 · 待人工补齐", "badge-warn"
        return "验收通过", "badge-ok"
    return "暂缓全量验收", "badge-warn"


def _infer_issue_judgment(case=None, *, category="", description=""):
    if case is not None:
        if case.get("defect_confirmed") or case.get("defect_label") == "confirmed_defect":
            return "product_defect"
        if case.get("diagnosis") in {"script_syntax", "transient_infra", "evidence_missing"}:
            return "system_error"
        if case.get("diagnosis") or case.get("needs_diagnosis"):
            return "needs_review"
        text = f"{case.get('summary') or ''}\n{case.get('log') or ''}"
        if case["status"] == "error" and (
            SYSTEM_ERROR_HINT_RE.search(text) or CONNECTION_ERROR_RE.search(text)
        ):
            return "system_error"
        return "needs_review"
    text = f"{category} {description}"
    if ("真实缺陷" in text or "产品缺陷" in text) and "非产品缺陷" not in text:
        return "product_defect"
    if SYSTEM_ERROR_HINT_RE.search(text) or CONNECTION_ERROR_RE.search(text) or "脚本" in text:
        return "system_error"
    return "needs_review"


def _resolve_issue_rows(report):
    cases = report["cases"]
    raw_rows = report["execution_issues"] if "execution_issues" in report else _auto_executive_rows(cases, "execution_issues")
    resolved = []
    case_judgments = {}
    for row in raw_rows:
        judgment = row.get("judgment") or _infer_issue_judgment(
            category=row.get("category", ""),
            description=row.get("description", ""),
        )
        enriched = {**row, "judgment": judgment}
        resolved.append(enriched)
        rank = ISSUE_JUDGMENT_RANK[judgment]
        for cid in row.get("case_ids", []):
            prev = case_judgments.get(cid)
            if prev is None or rank > ISSUE_JUDGMENT_RANK[prev]:
                case_judgments[cid] = judgment
    for case in cases:
        if case["status"] in {"error", "blocked"} and case["id"] not in case_judgments:
            case_judgments[case["id"]] = _infer_issue_judgment(case)
    return resolved, case_judgments


def _auto_executive_rows(cases, key):
    defects = key == "defects"
    statuses = {"failed"} if defects else {"error", "blocked"}
    prefix = "DEF" if defects else "ERR"
    rows = []
    for case in cases:
        if case["status"] not in statuses:
            continue
        cid = case["id"]
        label = f"{cid}_failure.png" if case.get("screenshot") else f"{cid}.log"
        row = {
            "id": f"{prefix}-{len(rows) + 1:02d}",
            "case_ids": [cid],
            "description": _derive_case_summary(case),
            "evidence": [{"label": label, "case_id": cid}],
        }
        if defects:
            confirmed = case.get("defect_confirmed") or case.get("defect_label") == "confirmed_defect"
            category = "功能断言失败" if confirmed else "待确认缺陷"
            if not confirmed and case.get("needs_diagnosis"):
                category = "待诊断交互失败"
            row.update(
                severity=case.get("priority") or "P1",
                category=category,
                confirmed=bool(confirmed),
            )
        else:
            row["category"] = "执行异常" if case["status"] == "error" else "前置条件或环境阻塞"
            row["judgment"] = _infer_issue_judgment(case)
        rows.append(row)
    return rows


def _render_executive_tables(report, resolved_issues=None):
    cases = report["cases"]
    case_ids = {case["id"] for case in cases}
    if resolved_issues is None:
        resolved_issues, _ = _resolve_issue_rows(report)

    def badge(label, cid, kind):
        text = escape(label)
        if cid in case_ids:
            return f'<a class="pill {kind}" href="#case-{escape(cid)}">{text}</a>'
        return f'<span class="pill {kind}">{text}</span>'

    def row_html(row, defects):
        cells = [f'<span class="key">{escape(row["id"])}</span>']
        if defects:
            severity = escape(row["severity"])
            pending = row.get("status") == "pending" if "status" in row else not row.get("confirmed", True)
            tag = f'<span class="tag severity-{severity}">{severity}</span>'
            cells.append(tag + ('<small>待确认</small>' if pending else ""))
        else:
            j_key = row.get("judgment") or "needs_review"
            j_label, j_cls = ISSUE_JUDGMENT_META[j_key]
            cells.append(f'<span class="tag {j_cls}">{escape(j_label)}</span>')
        cells.append(escape(row["category"]))
        links = [badge(cid, cid, "case-link") for cid in row.get("case_ids", [])]
        if row.get("case_scope"):
            links.append(f'<small>{escape(row["case_scope"])}</small>')
        cells.append(" ".join(links) or "—")
        cells.append(re.sub(r"`([^`\r\n]+)`", r'<code class="inline-code">\1</code>', escape(row["description"])))
        evidence = []
        for entry in row.get("evidence", []):
            if isinstance(entry, str):
                evidence.append(badge(entry, None, "evidence-link"))
            else:
                evidence.append(badge(entry["label"], entry.get("case_id"), "evidence-link"))
        if row.get("suggestion"):
            evidence.append(f'<small>建议：{escape(row["suggestion"])}</small>')
        cells.append(" ".join(evidence) or "—")
        return "<tr>" + "".join(f"<td>{cell}</td>" for cell in cells) + "</tr>"

    sections = []
    for key, title, columns in (
        ("defects", "缺陷跟踪总表", ("缺陷编号", "严重度", "类型", "关联用例", "缺陷描述与复现现象", "证据文件")),
        ("execution_issues", "执行异常与边界汇总表", ("异常编号", "性质判定", "归因类型", "关联用例", "现象与根因说明", "证据与建议")),
    ):
        defects = key == "defects"
        rows = (report[key] if key in report else _auto_executive_rows(cases, key)) if defects else resolved_issues
        intro = ""
        if not rows:
            if defects:
                body = '<p class="empty-ok">本轮实测未发现确认产品缺陷（0 条）。</p>'
            elif any(case["status"] in {"error", "blocked"} for case in cases):
                body = '<p class="muted">未列出执行异常明细，请查看下方异常或阻塞用例。</p>'
            else:
                continue
        else:
            if not defects:
                by_j = {k: {"rows": 0, "cases": set()} for k in ISSUE_JUDGMENT_META}
                for row in rows:
                    bucket = by_j[row["judgment"]]
                    bucket["rows"] += 1
                    bucket["cases"].update(row.get("case_ids", []))
                intro = (
                    '<p class="judgment-summary">'
                    f'性质判定汇总：'
                    f'<span class="tag judgment-system">系统执行异常（非产品缺陷）</span> '
                    f'<b>{by_j["system_error"]["rows"]}</b> 类 / <b>{len(by_j["system_error"]["cases"])}</b> 条 · '
                    f'<span class="tag judgment-review">执行异常 · 待人工确认</span> '
                    f'<b>{by_j["needs_review"]["rows"]}</b> 类 / <b>{len(by_j["needs_review"]["cases"])}</b> 条 · '
                    f'<span class="tag judgment-defect">判定为真实缺陷</span> '
                    f'<b>{by_j["product_defect"]["rows"]}</b> 类 / <b>{len(by_j["product_defect"]["cases"])}</b> 条'
                    '</p>'
                )
            headers = "".join(f'<th scope="col">{column}</th>' for column in columns)
            body = (
                f'{intro}<div class="scroll"><table class="executive">'
                f'<thead><tr>{headers}</tr></thead><tbody>{"".join(row_html(row, defects) for row in rows)}</tbody>'
                '</table></div>'
            )
        sections.append(f'<section class="box"><h2>{title}</h2>{body}</section>')
    return "".join(sections)


def _render_tracking_table(report):
    ts = report.get("tracking_summary")
    if not isinstance(ts, dict):
        return ""
    tm = ts.get("metrics") or {}
    events = ts.get("events") or []
    case_ids = {case["id"] for case in report["cases"]}

    def case_pill(cid):
        text = escape(cid)
        if cid in case_ids:
            return f'<a class="pill case-link" href="#case-{text}">{text}</a>'
        return f'<span class="pill case-link">{text}</span>'

    banner = ""
    if ts.get("capture_status") != "ok":
        banner = (
            '<div class="note"><b>采集状态：不可用（未计为通过）</b>'
            f'{escape(ts.get("capture_note") or "当前未捕获到 ThinkingData 日志流")}</div>'
        )
    uv = ts.get("upload_verification")
    if isinstance(uv, dict):
        uv_st = uv.get("status", "not_observed")
        uv_urls = "、".join(uv.get("post_urls") or []) or "未捕获"
        uv_sufs = "、".join(uv.get("app_id_suffixes") or []) or "—"
        uv_http = ", ".join(str(x) for x in (uv.get("http_codes") or [])) or "—"
        uv_resp = ", ".join(str(x) for x in (uv.get("response_codes") or [])) or "—"
        uv_left = "—" if uv.get("last_queue_left") is None else str(uv.get("last_queue_left"))
        if uv_st == "verified":
            banner += (
                f'<div class="note ok"><b>Layer 2 · SDK 上报回执已验证</b>'
                f'目标地址：{escape(uv_urls)} · AppID 尾号：{escape(uv_sufs)} · '
                f'HTTP：{escape(uv_http)} · Response.code：{escape(uv_resp)} · '
                f'Flush {int(uv.get("flush_count") or 0)} 次（队列余量 left={escape(uv_left)}）</div>'
            )
        elif uv_st == "failed":
            err_msg = "；".join(i.get("message", "") for i in (uv.get("issues") or [])) or "上报校验失败"
            banner += (
                f'<div class="note bad"><b>Layer 2 · SDK 上报回执异常</b>'
                f'{escape(err_msg)}（URL：{escape(uv_urls)} · HTTP：{escape(uv_http)} · code：{escape(uv_resp)}）</div>'
            )
        elif uv_st == "not_observed":
            banner += (
                '<div class="note"><b>Layer 2 · 未观察到 Flush 回执</b>'
                f'已捕获入队日志（AppID 尾号：{escape(uv_sufs)}），但本次窗口内未观察到 HTTP /sync 上报回执。</div>'
            )
    pr = ts.get("platform_reconciliation")
    if isinstance(pr, dict) and pr.get("status") in {"verified", "failed", "unavailable"}:
        pr_cls = "ok" if pr["status"] == "verified" else ("bad" if pr["status"] == "failed" else "")
        banner += (
            f'<div class="note {pr_cls}"><b>Layer 3 · 数数平台入库对账（{escape(pr["status"])}）</b>'
            f'{escape(str(pr.get("note") or ""))}</div>'
        )
    meta_line = ""
    meta_parts = []
    if ts.get("spec_version"):
        meta_parts.append(f"规格版本：{ts['spec_version']}")
    if ts.get("spec_source"):
        meta_parts.append(f"来源：{ts['spec_source']}")
    meta_parts.append(f"捕获原始事件：{tm.get('raw_captured_count', 0)} 条")
    if meta_parts:
        meta_line = f'<p class="muted" style="margin-bottom:10px">{escape(" · ".join(meta_parts))}</p>'

    miss_over = tm.get("missing_events", 0) + tm.get("over_fired_events", 0)
    prop_err = tm.get("property_errors", 0)
    kpi_html = (
        '<div class="stats" style="margin:10px 0 14px">'
        f'<div class="tile"><span>验收点位总数</span><b>{tm.get("total_events", len(events))}</b></div>'
        f'<div class="tile ok"><span>7 维通过</span><b>{tm.get("passed", 0)}</b></div>'
        f'<div class="tile {"bad" if miss_over else ""}"><span>漏报 / 多报</span><b>{tm.get("missing_events", 0)} / {tm.get("over_fired_events", 0)}</b></div>'
        f'<div class="tile {"bad" if prop_err else ""}"><span>属性 / 类型 / 身份异常</span><b>{prop_err}</b></div>'
        '</div>'
    )

    rows_html = []
    for ev in events:
        st = ev.get("status", "failed")
        st_label, st_cls = {
            "passed": ("通过", "passed"),
            "failed": ("未通过", "failed"),
            "unavailable": ("采集不可用", "blocked"),
        }.get(st, (st, "muted-tag"))
        links = " ".join(case_pill(c) for c in (ev.get("case_ids") or [])) or "—"
        count_cell = f"<b>{ev.get('actual_count', 0)}</b> / {escape(str(ev.get('expected_count') or '—'))}"
        detail_parts = []
        if ev.get("trigger_description"):
            detail_parts.append(f'<small style="margin-top:0">触发场景：{escape(ev["trigger_description"])}</small>')
        issues = ev.get("issues") or []
        if issues:
            bullets = "".join(
                f'<li><code class="inline-code">{escape(i.get("code", ""))}</code> '
                f'{escape(i.get("message", ""))}</li>'
                for i in issues
            )
            detail_parts.append(f'<ul style="margin:6px 0 6px 18px;padding:0">{bullets}</ul>')
        elif st == "passed":
            detail_parts.append('<span class="muted">7 维检查全部通过（次数/顺序/必填/类型/枚举/身份）</span>')
        samples = ev.get("samples") or []
        if samples:
            sample_json = json.dumps(samples, ensure_ascii=False, indent=2)
            detail_parts.append(
                f'<details><summary>查看脱敏原始 JSON（{len(samples)} 条样本）</summary>'
                f'<pre>{escape(sample_json)}</pre></details>'
            )
        ev_label = escape(ev.get("event_name") or "")
        if ev.get("event_type") and ev["event_type"] != "track":
            ev_label += f' <small>({escape(ev["event_type"])})</small>'
        rows_html.append(
            "<tr>"
            f'<td><span class="key">{escape(ev["id"])}</span></td>'
            f'<td><span class="tag {st_cls}">{escape(st_label)}</span></td>'
            f'<td><code class="inline-code">{ev_label}</code></td>'
            f"<td>{links}</td>"
            f"<td>{count_cell}</td>"
            f'<td>{"".join(detail_parts)}</td>'
            "</tr>"
        )

    table_html = (
        '<div class="scroll"><table class="executive">'
        '<thead><tr>'
        '<th scope="col">点位编号</th><th scope="col">状态</th><th scope="col">事件名</th>'
        '<th scope="col">关联用例</th><th scope="col">实测 / 期望</th><th scope="col">7 维异常说明与样本</th>'
        '</tr></thead>'
        f'<tbody>{"".join(rows_html)}</tbody></table></div>'
        if rows_html
        else '<p class="muted">埋点规格中未定义事件规则。</p>'
    )
    return f'<section class="box"><h2>数数埋点验收总表</h2>{meta_line}{banner}{kpi_html}{table_html}</section>'


def render_case(case, *, compress_images=True, issue_judgment=None):
    status = case["status"]
    mode = case["mode"]
    priority = case.get("priority", "")
    status_label, status_cls = STATUS_META.get(status, (status, "muted"))
    mode_label = "自动" if mode == "auto" else "人工"
    meta_text = f"{priority} · {mode_label}" if priority else mode_label

    # Normalize filter bucket for clean JS filtering
    if status == "passed":
        data_state = "passed"
    elif status == "failed":
        data_state = "failed"
    elif status == "error":
        data_state = "error"
    elif status in {"blocked", "flaky", "unknown", "interrupted", "canceled"}:
        data_state = "blocked"
    else:
        data_state = "not_run"

    badges = [f'<span class="tag {status_cls}">{escape(status_label)}</span>']
    defect_label = case.get("defect_label")
    if defect_label == "confirmed_defect":
        badges.append('<span class="tag failed">真实缺陷 · 二次复现</span>')
    elif defect_label == "pending_confirmation":
        outcome = "复现受阻" if case.get("reproduction_status") == "inconclusive" else "二次未复现"
        badges.append(f'<span class="tag blocked">待确认 · {outcome}</span>')
    if case.get("needs_diagnosis"):
        badges.append('<span class="tag blocked">待诊断 · 需分析现场</span>')
    if case.get("diagnosis"):
        badges.append(f'<span class="tag blocked">{DIAGNOSIS_LABELS[case["diagnosis"]]}</span>')
    if case.get("defect_confirmed"):
        badges.append('<span class="tag failed">测试者已确认</span>')
    if status in {"error", "blocked"} and issue_judgment in ISSUE_JUDGMENT_META:
        j_label, j_cls = ISSUE_JUDGMENT_META[issue_judgment]
        badges.append(f'<span class="tag {j_cls}">{escape(j_label)}</span>')

    summary_text = _derive_case_summary(case)
    missing_html = (
        f'<p class="warn-line">⚠ 证据缺失：{escape("、".join(case["missing_evidence"]))}</p>'
        if case["missing_evidence"]
        else ""
    )

    # Evidence gallery
    gallery_items = []
    if case.get("screenshot"):
        mime, b64_img = (
            _compress_png_for_html(case["screenshot"]) if compress_images else ("image/png", case["screenshot"])
        )
        caption = "失败现场截图" if status == "failed" else ("异常现场截图" if status == "error" else "执行结果截图")
        gallery_items.append(
            f'<figure><img loading="lazy" tabindex="0" alt="{escape(caption, quote=True)}" '
            f'src="data:{mime};base64,{escape(b64_img, quote=True)}"><figcaption>{escape(caption)}</figcaption></figure>'
        )

    refs_html = ""
    for key, label in (("log_ref", "原始运行日志"), ("screenshot_ref", "原始执行截图")):
        if case.get(key):
            refs_html += f' <a href="{escape(case[key], quote=True)}">{label}</a>'
    if refs_html:
        refs_html = f'<p class="muted">平台证据链接：{refs_html}</p>'

    # Optional steps table
    steps_html = ""
    steps = case.get("steps") or []
    if steps:
        rows = "".join(
            f"<tr><td>{escape(s['action'])}</td><td>{escape(s['expected'])}</td></tr>"
            for s in steps
        )
        steps_html = (
            "<details><summary>确认版步骤与预期</summary>"
            '<div class="scroll"><table class="steps"><thead><tr><th>操作与前提</th><th>验收条件</th></tr></thead>'
            f"<tbody>{rows}</tbody></table></div></details>"
        )

    log_html = (
        f'<details><summary>执行日志（{len(case["log"].splitlines())} 行）</summary><pre>{escape(case["log"])}</pre></details>'
        if case.get("log")
        else ""
    )

    gallery_html = f'<div class="gallery">{"".join(gallery_items)}</div>' if gallery_items else ""

    details_parts = [p for p in (gallery_html, refs_html, steps_html, log_html) if p]
    details_block = ""
    if details_parts:
        img_hint = f" · {len(gallery_items)} 张图" if gallery_items else ""
        step_hint = f" · {len(steps)} 步" if steps else ""
        open_attr = " open" if status in {"failed", "error"} else ""
        details_block = (
            f"<details{open_attr}><summary>查看证据与日志{img_hint}{step_hint}</summary>"
            f'{"".join(details_parts)}</details>'
        )

    return (
        f'<article class="case" id="case-{escape(case["id"])}" tabindex="-1" '
        f'data-state="{data_state}" data-mode="{escape(mode, quote=True)}" data-p="{escape(priority, quote=True)}">'
        f'<div class="line">'
        f'<span class="key">{escape(case["id"])}</span>'
        f'<span class="title">{escape(case["title"])}</span>'
        f'<small>{escape(meta_text)}</small>'
        f'{"".join(badges)}'
        f"</div>"
        f"<p>{escape(summary_text)}</p>"
        f"{missing_html}"
        f"{details_block}"
        f"</article>"
    )


REPORT_CSS = """
*{box-sizing:border-box}
body{margin:0;background:#f6f7fa;color:#17243a;font:15px/1.65 -apple-system,BlinkMacSystemFont,'PingFang SC','Microsoft YaHei',sans-serif}
main{max-width:1130px;margin:auto;padding:36px 24px 64px}
h1,h2,p{margin:0}
h1{font-size:clamp(24px,4vw,36px);letter-spacing:-.5px;line-height:1.3;margin:14px 0 8px}
h2{font-size:20px;margin:26px 0 12px}
a{color:#394eb2;text-underline-offset:3px}
header{background:#1c2544;color:#fff;padding:28px 30px;border-radius:20px}
.line{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap}
.eyebrow{font-size:12px;letter-spacing:.12em;font-weight:650;color:#b9c7e6;text-transform:uppercase}
header p{color:#d5dcef;font-size:14px}
.badge,.tag{font-weight:600;display:inline-block;font-size:12px;padding:3px 10px;border-radius:7px;white-space:nowrap}
.badge-warn{color:#754416;background:#ffedc9}
.badge-ok{color:#08664e;background:#d3f7e8}
.badge-bad{color:#9e232b;background:#ffe0e2}
.tag{background:#eceff6;color:#566175}
.passed{color:#087058;background:#dbf5eb}
.failed,.error{color:#b62e36;background:#ffe5e5}
.blocked{color:#915211;background:#fff0d6}
.muted-tag{background:#eceff6;color:#566175}
.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:15px 0 10px}
.tile,.box,article{background:#fff;border-radius:14px;border:1px solid #e0e5ee}
.tile{padding:15px 20px}
.tile b{display:block;font-size:28px;color:#253462;font-variant-numeric:tabular-nums;margin-top:2px}
.tile.bad b{color:#b62e36}
.tile.warn b{color:#915211}
.tile.ok b{color:#087058}
.tile span,small,.muted{color:#657187;font-size:13px}
.box{padding:20px 22px;margin-top:16px}
.box h2{margin-top:0}
.note{border-left:3px solid #cb852b;padding-left:13px;margin:13px 0}
.note b{display:block;margin-bottom:2px}
.note.ok{border-color:#198463}
.note.bad{border-color:#ce464a}
.filters{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:12px 0}
button,input{font:inherit;border:1px solid #d8deea;border-radius:8px;padding:6px 13px;background:#fff;color:#2c3b54;font-size:14px}
button,summary{cursor:pointer}
button[aria-pressed=true]{background:#2e4076;color:#fff;border-color:#2e4076}
input{flex:1;min-width:150px}
article{padding:17px 21px;margin:9px 0}
article p{font-size:14px;margin-top:8px;color:#47556d}
.warn-line{color:#915211;font-weight:600}
.title{font-size:16px;font-weight:630;flex:1;min-width:220px}
.key{font:600 13px ui-monospace,Menlo,monospace;color:#415592}
summary{color:#405693;font-size:14px;margin-top:9px;user-select:none}
details[open]>summary{margin-bottom:10px}
.gallery{display:flex;gap:13px;overflow:auto;padding:4px 0 10px}
.gallery figure{margin:0;flex-shrink:0;text-align:center}
figcaption{font-size:12px;color:#657187;margin-top:4px}
.gallery img{height:306px;width:auto;border-radius:9px;border:1px solid #dde2eb;cursor:zoom-in;display:block}
pre{background:#f2f4f8;color:#20314c;border-radius:10px;padding:14px;white-space:pre-wrap;overflow-wrap:anywhere;font:12px/1.7 ui-monospace,Menlo,monospace;margin:6px 0 0;max-height:420px;overflow:auto}
table{border-collapse:collapse;width:100%;font-size:13px}
td,th{padding:8px 10px;border-bottom:1px solid #e5e9ef;text-align:left;vertical-align:top}
th{color:#46546f;background:#f1f4fa}
.scroll{overflow:auto}
.executive{min-width:790px;line-height:1.6;overflow-wrap:anywhere}
.executive th{background:#f8fafc;white-space:nowrap}
.executive td,.executive th{padding:12px 10px;border-color:#e6ebf2}
.executive td:first-child{width:100px}
.executive td:nth-last-child(2){width:34%;white-space:pre-wrap}
.executive td:last-child{width:20%}
.executive small{display:block;margin-top:4px}
.pill,.inline-code{display:inline-block;padding:2px 7px;border-radius:6px;background:#eef2f8;color:#354669;font-size:12px}
.pill{margin:0 3px 4px 0;max-width:100%;text-decoration:none}
a.pill{color:#334ca3;background:#edf2ff}
a.pill:hover,a.pill:focus-visible{text-decoration:underline;background:#e0e8ff}
.case-link,.inline-code{font-family:ui-monospace,Menlo,monospace}
.severity-P0{color:#a01832;background:#ffe2e6}
.severity-P1{color:#93410c;background:#ffebd7}
.severity-P2{color:#705314;background:#fff4c8}
.severity-P3{color:#375580;background:#e6f0ff}
.judgment-system{color:#25528a;background:#e8f1fb}
.judgment-review{color:#915211;background:#fff0d6}
.judgment-defect{color:#a01832;background:#ffe2e6}
.judgment-summary{margin:0 0 12px;font-size:13px;color:#46546f;display:flex;flex-wrap:wrap;align-items:center;gap:6px}
.empty-ok{padding:10px 14px;border-radius:9px;background:#e9f8f1;color:#08664e;font-size:14px}
.case{scroll-margin-top:16px}
.case:focus{outline:2px solid #8195d2;outline-offset:3px}
@media(prefers-reduced-motion:no-preference){html{scroll-behavior:smooth}}
.steps td{width:50%}
.meta-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:10px 18px;margin:10px 0 14px}
.meta-item span{display:block;font-size:12px;color:#657187}
.meta-item strong{display:block;font-size:14px;color:#17243a;font-weight:600;overflow-wrap:anywhere}
.foot{margin-top:16px;padding-top:12px;border-top:1px solid #e5e9ef;overflow-wrap:anywhere}
.mono{font-family:ui-monospace,Menlo,monospace;overflow-wrap:anywhere;font-size:12px}
dialog{border:none;border-radius:14px;padding:10px;max-width:95vw;background:#fff}
dialog::backdrop{background:#10172bbe}
dialog img{display:block;height:auto;max-width:87vw;max-height:88vh;cursor:zoom-out;border-radius:8px}
#count{min-width:52px;text-align:right}
article[hidden]{display:none}
@media(max-width:670px){
  main{padding:16px 12px}
  .stats,.meta-grid{grid-template-columns:repeat(2,1fr)}
  .box,article,header{padding:15px}
  .title{order:5;flex-basis:100%}
  article p{margin-top:4px}
  .tile b{font-size:23px}
  .tile{padding:12px}
  input{width:100%}
}
@media print{
  main{padding:0}
  .executive{min-width:0}
  .filters,dialog{display:none}
  article{break-inside:avoid}
  .gallery{flex-wrap:wrap}
  article[hidden]{display:block}
  header{background:#fff;color:#17243a;border:1px solid #ccc}
  header p,.eyebrow{color:#39445e}
}
""".strip()

REPORT_JS = """
let mode='all';
const articles=[...document.querySelectorAll('article')];
const q=document.getElementById('q');
const countEl=document.getElementById('count');
function show(){
  let n=0;
  const kw=(q.value||'').trim().toLowerCase();
  for(const a of articles){
    const st=a.dataset.state||'';
    const md=a.dataset.mode||'';
    const pr=a.dataset.p||'';
    const matchMode=(
      mode==='all' ||
      (mode==='todo' && st!=='passed') ||
      (mode==='p0' && pr==='P0' && st!=='passed') ||
      st===mode ||
      md===mode
    );
    const matchKw=!kw || a.textContent.toLowerCase().includes(kw);
    a.hidden=!(matchMode && matchKw);
    if(!a.hidden)n++;
  }
  countEl.textContent=n+' 条';
}
function syncToggleLabel(){
  if(!toggleBtn)return;
  const visibleDetails=articles.filter(a=>!a.hidden).map(a=>a.querySelector(':scope > details')).filter(Boolean);
  const allOpen=visibleDetails.length>0 && visibleDetails.every(d=>d.open);
  toggleBtn.textContent=allOpen?'收起当前':'展开当前';
}
document.querySelectorAll('button[data-s]').forEach(b=>{
  b.onclick=()=>{
    mode=b.dataset.s;
    document.querySelectorAll('button[data-s]').forEach(x=>x.setAttribute('aria-pressed',String(x===b)));
    show();
    syncToggleLabel();
  };
});
const toggleBtn=document.getElementById('toggle-all');
if(toggleBtn){
  toggleBtn.onclick=()=>{
    const visibleDetails=articles.filter(a=>!a.hidden).map(a=>a.querySelector(':scope > details')).filter(Boolean);
    const shouldOpen=!visibleDetails.every(d=>d.open);
    for(const d of visibleDetails){d.open=shouldOpen;}
    syncToggleLabel();
  };
}
q.addEventListener('input',()=>{show();syncToggleLabel();});
const dialog=document.querySelector('dialog');
const dImg=dialog?dialog.querySelector('img'):null;
document.querySelectorAll('.executive a.pill').forEach(link=>{
  link.onclick=ev=>{
    const card=document.getElementById(link.hash.slice(1));
    if(!card)return;
    const img=card.querySelector('.gallery img');
    if(link.classList.contains('evidence-link') && img && dialog && dImg){
      ev.preventDefault();
      img.click();
      return;
    }
    if(card.hidden){
      q.value='';
      document.querySelector('button[data-s="all"]').click();
    }
    card.querySelectorAll('details').forEach(d=>{d.open=true;});
    syncToggleLabel();
    card.focus({preventScroll:true});
  };
});
document.querySelectorAll('.gallery img').forEach(img=>{
  img.onclick=()=>{if(dialog&&dImg){dImg.src=img.src;dImg.alt=img.alt||'截图放大';dialog.showModal();}};
  img.onkeydown=ev=>{if(ev.key==='Enter'||ev.key===' '){ev.preventDefault();img.click();}};
});
if(dialog){dialog.onclick=()=>dialog.close();}
show();
syncToggleLabel();
""".strip()


def render_html(report, *, compress_images=True):
    metrics = report["metrics"]
    cases = report["cases"]
    rate = metrics["strict_pass_rate"]
    cov = metrics["execution_coverage"]
    percent = f"{rate:.1%}" if rate is not None else "无已完成用例"
    cov_str = f"{cov:.1%}" if cov is not None else "—"
    completion = "证据完整" if report["complete"] else "证据不完整"
    verdict_text, verdict_cls = _header_verdict(report)

    passed_total = sum(
        1 for c in cases if c["status"] == "passed" and not c["missing_evidence"]
    )
    failed_or_err = sum(1 for c in cases if c["status"] in {"failed", "error"})
    blocked_or_pending = sum(
        1 for c in cases if c["status"] in {"blocked", "flaky", "unknown", "interrupted", "canceled"}
    )
    not_run_total = sum(1 for c in cases if c["status"] in {"not_run", "skipped"})
    design_total = report.get("_design_total")
    unselected_cnt = len(report.get("_unselected_ids") or [])

    page_title = report.get("title") or f"{report['requirement_id']} 真机验收报告"
    eyebrow = f"{report['project_id']} / {report['requirement_id']} · {report['version_id']}"
    device_desc = report.get("device_info") or f"设备 {report['serial']} · {report['app_id']}"
    scope_prefix = (
        f"设计 {design_total} 条 · 本次选跑 {metrics['total']} 条（未选跑 {unselected_cnt} 条）"
        if design_total and unselected_cnt > 0
        else f"共 {metrics['total']} 条用例"
    )
    subtitle = (
        f"{scope_prefix} · 自动 {metrics['automatic']} 条 · 人工 {metrics['manual']} 条 · "
        f"{device_desc}"
    )

    notes_html = "".join(
        f'<div class="note {"ok" if n["level"] == "ok" else ("bad" if n["level"] == "bad" else "")}">'
        f'<b>{escape(n["title"])}</b>{escape(n["body"])}</div>'
        for n in _build_auto_verdict_notes(report)
    )

    has_p0 = any(c.get("priority") == "P0" for c in cases)
    filter_buttons = [
        '<button data-s="all" aria-pressed="true">全部</button>',
        '<button data-s="todo" aria-pressed="false">需处理</button>',
        '<button data-s="passed" aria-pressed="false">通过</button>',
        '<button data-s="failed" aria-pressed="false">未通过</button>',
        '<button data-s="error" aria-pressed="false">执行异常</button>',
        '<button data-s="blocked" aria-pressed="false">阻塞/波动</button>',
        '<button data-s="not_run" aria-pressed="false">未执行/跳过</button>',
        '<button data-s="auto" aria-pressed="false">自动</button>',
        '<button data-s="manual" aria-pressed="false">人工</button>',
    ]
    if has_p0:
        filter_buttons.append('<button data-s="p0" aria-pressed="false">P0 未通过</button>')

    resolved_issues, case_judgments = _resolve_issue_rows(report)
    body = "".join(
        render_case(
            case,
            compress_images=compress_images,
            issue_judgment=case_judgments.get(case["id"]),
        )
        for case in cases
    )

    meta_items = "".join(
        f'<div class="meta-item"><span>{title}</span><strong>{escape(str(val))}</strong></div>'
        for title, val in (
            ("需求标识", report["requirement_id"]),
            ("用例修订", report["case_revision"]),
            ("运行 ID", report["run_id"]),
            ("发布版本", report["version_id"]),
            ("应用标识", report["app_id"]),
            ("执行环境", report["environment_revision"]),
            ("测试设备", report["serial"]),
            ("运行状态", f"{report['run_status']}（{completion}）"),
            ("真实 / 待确认缺陷", f"{metrics['confirmed_defects']} / {metrics['pending_defects']}"),
        )
    )

    scope_paragraphs = "".join(
        f"<p style=\"margin-top:8px;color:#47556d;font-size:14px\">{escape(p)}</p>"
        for p in (report.get("scope_notes") or [])
    )
    gen_time = report.get("generated_at") or datetime.now().strftime("%Y-%m-%d %H:%M")

    return (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{escape(page_title)}</title>"
        f"<style>{REPORT_CSS}</style></head><body><main>"
        f'<header><div class="line"><span class="eyebrow">{escape(eyebrow)}</span>'
        f'<span class="badge {verdict_cls}">{escape(verdict_text)}</span></div>'
        f"<h1>{escape(page_title)}</h1>"
        f"<p>{escape(subtitle)}</p></header>"
        f'<div class="stats">'
        f'<div class="tile ok"><span>通过 / 总数</span><b>{passed_total} / {metrics["total"]}</b></div>'
        f'<div class="tile {"bad" if failed_or_err else ""}"><span>未通过 / 异常</span><b>{failed_or_err}</b></div>'
        f'<div class="tile {"warn" if blocked_or_pending else ""}"><span>阻塞 / 部分核验</span><b>{blocked_or_pending}</b></div>'
        f'<div class="tile"><span>未执行 / 跳过</span><b>{not_run_total}</b></div>'
        f"</div>"
        f'<p class="muted">自动用例完成 {metrics["completed"]}/{metrics["automatic"]}（执行覆盖率 {cov_str}） · '
        f'已完成自动用例严格通过率 {percent} · 真实缺陷 {metrics["confirmed_defects"]} 项 · '
        f'待确认缺陷 {metrics["pending_defects"]} 项 · {completion}</p>'
        f'<div class="box"><h2>验收判断</h2>{notes_html}</div>'
        f"{_render_executive_tables(report, resolved_issues=resolved_issues)}"
        f"{_render_tracking_table(report)}"
        f"<h2>逐项结果</h2>"
        f'<div class="filters">{"".join(filter_buttons)}'
        f'<input id="q" type="search" placeholder="搜索用例编号、标题或日志关键词…">'
        f'<button id="toggle-all" type="button">展开当前</button>'
        f'<span id="count" class="muted">{len(cases)} 条</span></div>'
        f"{body}"
        f'<div class="box"><h2>执行与证据范围</h2>'
        f'<div class="meta-grid">{meta_items}</div>'
        f"{scope_paragraphs}"
        f'<p class="foot muted">'
        f'制品摘要 SHA-256：<span class="mono">{escape(report["digest"])}</span><br>'
        f'选跑摘要 SHA-256：<span class="mono">{escape(report["selection_digest"])}</span><br>'
        f"生成于 {escape(gen_time)}（本地时间） · 全部日志与截图均已内嵌本文件，可离线展开和点击放大。</p>"
        f"</div></main>"
        f'<dialog aria-label="点击关闭"><img alt="真机截图放大"></dialog>'
        f"<script>{REPORT_JS}</script></body></html>\n"
    )


SCENARIO_REPORT_SCHEMA = "scenario-report-v1"
ALLOWED_SCENARIO_TYPES = {"peer_trade"}
ALLOWED_SCENARIO_EXECUTION_MODES = {"multi_device", "single_device_switch"}
ALLOWED_SCENARIO_EFFECTS = {"observe", "navigate", "write_once", "switch_account"}
SCENARIO_STATUSES = {"passed", "failed", "error", "unknown", "blocked"}
SCENARIO_STAGE_STATUSES = {"passed", "failed", "error", "unknown", "blocked", "not_attempted"}
SCENARIO_COMMIT_STATUSES = {"not_applicable", "not_attempted", "PREPARED", "SUBMITTING", "CONFIRMED", "REJECTED", "UNKNOWN"}


def build_scenario_report(manifest):
    """Validate and summarize a `scenario-report-v1` multi-device transaction manifest."""
    if not isinstance(manifest, dict) or manifest.get("schema") != SCENARIO_REPORT_SCHEMA:
        raise ContractError(f"scenario manifest.schema must be '{SCENARIO_REPORT_SCHEMA}'")
    required_ids = (
        "scenario_run_id", "project_id", "requirement_id", "scenario_id", "case_id",
        "environment", "environment_revision",
    )
    for key in required_ids:
        if not identifier(manifest.get(key)):
            raise ContractError(f"scenario manifest.{key} has an invalid value")
    if manifest["environment_revision"] != "scenario-launch-v1":
        raise ContractError("scenario manifest.environment_revision must be 'scenario-launch-v1'")
    sha = manifest.get("scenario_sha256")
    if not isinstance(sha, str) or DIGEST.fullmatch(sha) is None:
        raise ContractError("scenario manifest.scenario_sha256 must be a 64-char hex digest")
    title = manifest.get("title")
    if (not isinstance(title, str) or not title.strip() or len(title) > 240
            or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in title)):
        raise ContractError("scenario manifest.title is invalid")
    run_status = manifest.get("run_status")
    if not isinstance(run_status, str) or run_status not in SCENARIO_STATUSES:
        raise ContractError("scenario manifest.run_status is invalid")
    scenario_type = str(manifest.get("scenario_type") or "").strip().lower()
    if scenario_type not in ALLOWED_SCENARIO_TYPES:
        raise ContractError(f"scenario manifest.scenario_type must be one of {sorted(ALLOWED_SCENARIO_TYPES)}")
    execution_mode = str(manifest.get("execution_mode") or "multi_device").strip().lower()
    if execution_mode not in ALLOWED_SCENARIO_EXECUTION_MODES:
        raise ContractError(
            f"scenario manifest.execution_mode must be one of {sorted(ALLOWED_SCENARIO_EXECUTION_MODES)}"
        )

    roles = manifest.get("roles")
    if not isinstance(roles, dict) or len(roles) != 2:
        raise ContractError("scenario manifest.roles must contain exactly 2 distinct roles")
    seen_role_devices = set()
    seen_role_accounts = set()
    for rname, rinfo in roles.items():
        if not identifier(rname) or not isinstance(rinfo, dict):
            raise ContractError(f"scenario manifest.roles.{rname} must be a valid object")
        for rfield in ("platform", "device_kind", "serial", "app_id", "account_id"):
            if not isinstance(rinfo.get(rfield), str) or not rinfo[rfield].strip():
                raise ContractError(f"scenario manifest.roles.{rname}.{rfield} is required")
        dev_key = (rinfo["platform"].strip().lower(), rinfo["serial"].strip())
        if execution_mode == "multi_device":
            if dev_key in seen_role_devices:
                raise ContractError(f"scenario manifest.roles.{rname} shares device '{dev_key[1]}' with another role")
        else:
            if seen_role_devices and dev_key not in seen_role_devices:
                raise ContractError(
                    f"scenario manifest.roles.{rname} must share the same device in single_device_switch mode"
                )
        seen_role_devices.add(dev_key)
        acct_key = rinfo["account_id"].strip()
        if acct_key in seen_role_accounts:
            raise ContractError(f"scenario manifest.roles.{rname} shares account_id '{acct_key}' with another role")
        seen_role_accounts.add(acct_key)
    stages_in = manifest.get("stages")
    if not isinstance(stages_in, list) or not (1 <= len(stages_in) <= 20):
        raise ContractError("scenario manifest.stages must contain 1 to 20 stages")

    cleaned_stages = []
    seen_stage_ids = set()
    unresolved_writes = 0
    confirmed_write_roles = set()
    for idx, st in enumerate(stages_in):
        if not isinstance(st, dict):
            raise ContractError(f"stages[{idx}] must be an object")
        sid = st.get("id")
        role = st.get("role")
        status = st.get("status")
        effect = str(st.get("effect") or "observe")
        commit_status = st.get("commit_status", "not_applicable")
        if not identifier(sid) or sid in seen_stage_ids or role not in roles:
            raise ContractError(f"stages[{idx}] has invalid/duplicate id or unknown role")
        seen_stage_ids.add(sid)
        if effect not in ALLOWED_SCENARIO_EFFECTS:
            raise ContractError(f"stages[{idx}].effect must be one of {sorted(ALLOWED_SCENARIO_EFFECTS)}")
        if status not in SCENARIO_STAGE_STATUSES:
            raise ContractError(f"stages[{idx}].status is invalid")
        if commit_status not in SCENARIO_COMMIT_STATUSES:
            raise ContractError(f"stages[{idx}].commit_status is invalid")
        if effect == "write_once" and status == "passed" and commit_status != "CONFIRMED":
            raise ContractError(
                f"stages[{idx}]: write_once stage cannot have status='passed' with commit_status='{commit_status}'"
            )
        if effect == "write_once" and commit_status == "CONFIRMED":
            confirmed_write_roles.add(role)
        if commit_status in {"SUBMITTING", "UNKNOWN"}:
            unresolved_writes += 1
        st_platform = str(st.get("platform") or roles[role]["platform"])
        st_serial = str(st.get("serial") or roles[role]["serial"])
        if st_platform != roles[role]["platform"] or st_serial != roles[role]["serial"]:
            raise ContractError(f"stages[{idx}] platform/serial does not match bound role '{role}'")
        raw_exec = st.get("execution_status")
        raw_assert = st.get("assertion_status")
        if not isinstance(raw_exec, str) or raw_exec not in SCENARIO_STAGE_STATUSES:
            raise ContractError(f"stages[{idx}].execution_status must be a valid status string (got {raw_exec!r})")
        if not isinstance(raw_assert, str) or raw_assert not in SCENARIO_STAGE_STATUSES:
            raise ContractError(f"stages[{idx}].assertion_status must be a valid status string (got {raw_assert!r})")
        exec_status = raw_exec
        assert_status = raw_assert
        if status == "passed" and (exec_status != "passed" or assert_status != "passed"):
            raise ContractError(
                f"stages[{idx}]: status='passed' contradicts execution_status='{exec_status}' / assertion_status='{assert_status}'"
            )
        if status == "not_attempted" and (exec_status != "not_attempted" or assert_status != "not_attempted"):
            raise ContractError(f"stages[{idx}]: status='not_attempted' contradicts sub-statuses")
        cleaned_stages.append({
            "id": sid,
            "role": role,
            "platform": st_platform,
            "device_kind": str(st.get("device_kind") or roles[role]["device_kind"]),
            "serial": st_serial,
            "effect": effect,
            "status": status,
            "execution_status": exec_status,
            "assertion_status": assert_status,
            "commit_status": commit_status,
            "observation_outcome": str(st.get("observation_outcome") or ""),
            "refreshes_used": int(st.get("refreshes_used") or 0),
            "started_at_ms": int(st.get("started_at_ms") or 0),
            "ended_at_ms": int(st.get("ended_at_ms") or 0),
            "log": scrub(str(st.get("log") or ""))[:MAX_LOG_BYTES],
        })

    # Validate reproduction / defect semantics (post-commit failures MUST NOT fake attempt 2)
    defect_label = str(manifest.get("defect_label") or "")
    repro_status = str(manifest.get("reproduction_status") or "")
    repro_attempts = int(manifest.get("reproduction_attempts") or 0)
    if defect_label:
        if run_status != "failed":
            raise ContractError("scenario defect_label requires run_status == 'failed'")
        if defect_label == "pending_confirmation" and repro_status == "not_attempted":
            if repro_attempts != 1:
                raise ContractError("not_attempted post-commit failure must record reproduction_attempts == 1")
        elif defect_label in REPRODUCTION_LABELS and repro_status == REPRODUCTION_LABELS[defect_label]:
            if repro_attempts != 2:
                raise ContractError("reproduced/not_reproduced failure requires reproduction_attempts == 2")
        else:
            raise ContractError("invalid scenario defect_label/reproduction_status combination")

    # Validate dual-device evidence screenshots
    raw_ev = manifest.get("evidence") or {}
    if not isinstance(raw_ev, dict):
        raise ContractError("scenario manifest.evidence must be an object")
    ev_roles_in = raw_ev.get("roles") or {}
    if not isinstance(ev_roles_in, dict):
        raise ContractError("scenario manifest.evidence.roles must be an object")

    cleaned_ev_roles = {}
    missing_evidence_roles = []
    for rname in roles:
        rev = ev_roles_in.get(rname) or {}
        if not isinstance(rev, dict):
            raise ContractError(f"evidence.roles.{rname} must be an object")
        shot = str(rev.get("screenshot") or "")
        shot_meta = {}
        if shot:
            info = png_details(shot, f"evidence.roles.{rname}.screenshot")
            shot_meta = {
                "screenshot_sha256": info["sha256"],
                "screenshot_bytes": info["bytes"],
                "screenshot_width": info["width"],
                "screenshot_height": info["height"],
            }
        elif run_status in {"passed", "failed"}:
            missing_evidence_roles.append(rname)
        cleaned_ev_roles[rname] = {
            "role": rname,
            "platform": str(rev.get("platform") or roles[rname].get("platform") or ""),
            "device_kind": str(rev.get("device_kind") or roles[rname].get("device_kind") or ""),
            "serial": str(rev.get("serial") or roles[rname].get("serial") or ""),
            "captured_at_ms": int(rev.get("captured_at_ms") or 0),
            "duration_ms": int(rev.get("duration_ms") or 0),
            "screenshot": shot,
            **shot_meta,
            "screenshot_error": scrub(str(rev.get("screenshot_error") or ""))[:500],
            "ui_excerpt": scrub(str(rev.get("ui_excerpt") or ""))[:8000],
            "snapshot_error": scrub(str(rev.get("snapshot_error") or ""))[:500],
        }

    stages_passed = sum(1 for s in cleaned_stages if s["status"] == "passed")
    stages_failed = sum(1 for s in cleaned_stages if s["status"] == "failed")
    stages_not_attempted = sum(1 for s in cleaned_stages if s["status"] == "not_attempted")
    stages_unknown = sum(1 for s in cleaned_stages if s["status"] == "unknown")

    if run_status == "passed":
        if stages_passed != len(cleaned_stages) or stages_not_attempted > 0 or unresolved_writes > 0:
            raise ContractError("scenario manifest run_status='passed' contradicts incomplete/unresolved stages")
        if missing_evidence_roles:
            raise ContractError(
                f"scenario manifest run_status='passed' contradicts missing dual-device screenshot(s): {missing_evidence_roles}"
            )
        if scenario_type == "peer_trade" and len(confirmed_write_roles) < 2:
            raise ContractError("peer_trade manifest cannot claim run_status='passed' without both roles confirming write_once")

    all_passed = (
        run_status == "passed"
        and stages_passed == len(cleaned_stages)
        and stages_not_attempted == 0
        and unresolved_writes == 0
        and not missing_evidence_roles
        and (scenario_type != "peer_trade" or len(confirmed_write_roles) >= 2)
    )
    complete = (
        run_status in {"passed", "failed"}
        and unresolved_writes == 0
        and not missing_evidence_roles
        and (run_status != "passed" or stages_not_attempted == 0)
    )
    if run_status in {"passed", "failed", "error"}:
        strict_pass_rate = 1.0 if all_passed else 0.0
    else:
        strict_pass_rate = None

    return {
        "schema": SCENARIO_REPORT_SCHEMA,
        "scenario_run_id": manifest["scenario_run_id"],
        "project_id": manifest["project_id"],
        "requirement_id": manifest["requirement_id"],
        "scenario_id": manifest["scenario_id"],
        "execution_mode": execution_mode,
        "case_id": manifest["case_id"],
        "title": title,
        "environment": manifest["environment"],
        "environment_revision": manifest["environment_revision"],
        "scenario_sha256": sha,
        "run_status": run_status,
        "stop_reason": scrub(str(manifest.get("stop_reason") or ""))[:1000],
        "defect_label": defect_label,
        "reproduction_status": repro_status,
        "reproduction_attempts": repro_attempts,
        "retry_policy": str(manifest.get("retry_policy") or "single_pass"),
        "roles": roles,
        "variables": {str(k): scrub(str(v)) for k, v in (manifest.get("variables") or {}).items()},
        "stages": cleaned_stages,
        "evidence": {
            "capture_skew_ms": int(raw_ev.get("capture_skew_ms") or 0),
            "roles": cleaned_ev_roles,
        },
        "complete": complete,
        "metrics": {
            "logical_cases": 1,
            "transaction_passed": 1 if all_passed else 0,
            "strict_pass_rate": strict_pass_rate,
            "stages_total": len(cleaned_stages),
            "stages_passed": stages_passed,
            "stages_failed": stages_failed,
            "stages_not_attempted": stages_not_attempted,
            "stages_unknown": stages_unknown,
            "unresolved_writes": unresolved_writes,
            "missing_evidence_roles": missing_evidence_roles,
            "confirmed_defects": 1 if defect_label == "confirmed_defect" else 0,
            "pending_defects": 1 if defect_label == "pending_confirmation" else 0,
        },
    }


def render_scenario_html(report, *, compress_images=True):
    metrics = report["metrics"]
    rate = metrics["strict_pass_rate"]
    percent = f"{rate:.1%}" if rate is not None else "未完成 / 阻断"
    completion = "双端证据完整" if report["complete"] else "证据不完整 / 存在未决写入"
    badge = ""
    if report["defect_label"] == "confirmed_defect":
        badge = '<p><strong class="badge confirmed">真实缺陷</strong></p>'
    elif report["defect_label"] == "pending_confirmation":
        reason_label = "写后禁重跑，待人工核对" if report["reproduction_status"] == "not_attempted" else "待确认缺陷"
        badge = f'<p><strong class="badge pending">{escape(reason_label)}</strong></p>'

    roles_html = "".join(
        f"<li><strong>{escape(rname)}</strong> · {escape(str(r.get('device_kind') or r.get('platform')))} · "
        f"<code>{escape(str(r.get('serial')))}</code> · App <code>{escape(str(r.get('app_id')))}</code> · "
        f"账号 <code>{escape(str(r.get('account_id')))}</code> · 支付策略 <code>{escape(str(r.get('payment_policy', 'none')))}</code></li>"
        for rname, r in report["roles"].items()
    )
    stages_html = "".join(
        f"<article><h3>{escape(s['id'])} · {escape(s['role'])} ({escape(s['device_kind'])})</h3>"
        f"<p>状态：{escape(s['status'])} · 副作用：{escape(s['effect'])} · 提交态：{escape(s['commit_status'])}"
        + (f" · 观测：{escape(s['observation_outcome'])}（刷新 {s['refreshes_used']} 次）" if s["observation_outcome"] else "")
        + "</p>"
        + (f"<details><summary>阶段日志</summary><pre>{escape(s['log'])}</pre></details>" if s["log"] else "")
        + "</article>"
        for s in report["stages"]
    )
    ev_cards = []
    for rname, ev in report["evidence"]["roles"].items():
        if ev["screenshot"]:
            mime, encoded = (
                _compress_png_for_html(ev["screenshot"]) if compress_images else ("image/png", ev["screenshot"])
            )
            src = f"data:{mime};base64,{encoded}"
            img_html = f'<img src="{escape(src, quote=True)}" alt="{escape(rname)} 截图">'
        else:
            img_html = f"<p>截图缺失：{escape(ev['screenshot_error'] or '未采集')}</p>"
        excerpt_html = (
            f"<details><summary>脱敏 UI 摘录</summary><pre>{escape(ev['ui_excerpt'])}</pre></details>"
            if ev["ui_excerpt"] else ""
        )
        ev_cards.append(
            f"<div class='ev-card'><h4>{escape(rname)} ({escape(ev['device_kind'])} · {escape(ev['serial'])})</h4>"
            f"{img_html}{excerpt_html}</div>"
        )
    stop_html = f"<p><strong>终止原因</strong>：{escape(report['stop_reason'])}</p>" if report["stop_reason"] else ""
    mode_label = (
        "单机切号交易模式（single_device_switch）"
        if report.get("execution_mode") == "single_device_switch"
        else "跨端双机交易模式（multi_device）"
    )
    heading_title = (
        "单机切号交易测试报告（scenario-report-v1）"
        if report.get("execution_mode") == "single_device_switch"
        else "跨端交易测试报告（scenario-report-v1）"
    )
    ev_heading = (
        f"双角色分时现场证据（切换间隔 {report['evidence']['capture_skew_ms']} ms）"
        if report.get("execution_mode") == "single_device_switch"
        else f"双端现场证据（采集时间差 {report['evidence']['capture_skew_ms']} ms）"
    )
    return (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width,initial-scale=1"><title>{escape(heading_title)}</title>'
        "<style>body{margin:2rem auto;padding:0 1rem;max-width:72rem;font:1rem/1.5 system-ui;color:#202d35}"
        "article{border-top:1px solid #d6dee2;padding:1rem 0}pre{white-space:pre-wrap;overflow-wrap:anywhere}"
        ".ev-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(20rem,1fr));gap:1rem}"
        ".ev-card{border:1px solid #d6dee2;border-radius:.5rem;padding:1rem}"
        "img{max-width:100%;max-height:28rem;cursor:zoom-in}dt{font-weight:650}dd{overflow-wrap:anywhere}"
        ".badge{display:inline-block;padding:.1rem .55rem;border-radius:.4rem}"
        ".confirmed{background:#fee4e2;color:#8b2020}.pending{background:#fef0c7;color:#6e4400}"
        "summary{cursor:pointer}</style></head><body><main>"
        f"<h1>{escape(heading_title)}</h1>"
        f"<p><strong>{escape(report['scenario_id'])} · {escape(report['title'])}</strong> · <code>{escape(mode_label)}</code></p>"
        f"<p>{completion} · 交易状态 <strong>{escape(report['run_status'])}</strong> · 交易通过率 {percent} "
        f"· 阶段 {metrics['stages_passed']}/{metrics['stages_total']} 通过 · 未执行 {metrics['stages_not_attempted']} "
        f"· 未决写入 {metrics['unresolved_writes']}</p>"
        f"{badge}{stop_html}"
        f"<h2>参与角色与设备</h2><ul>{roles_html}</ul>"
        f"<h2>{escape(ev_heading)}</h2><div class='ev-grid'>{''.join(ev_cards)}</div>"
        f"<h2>阶段时间线</h2>{stages_html}</main></body></html>\n"
    )


EXPLORE_REPORT_SCHEMA = "explore-report-v1"
EXPLORE_STATUSES = {"passed", "failed", "error"}


def build_explore_report(manifest):
    """Validate and summarize an `explore-report-v1` Bombadil exploration manifest."""
    if not isinstance(manifest, dict) or manifest.get("schema") != EXPLORE_REPORT_SCHEMA:
        raise ContractError(f"explore manifest.schema must be '{EXPLORE_REPORT_SCHEMA}'")
    for key in ("explore_run_id", "platform", "serial", "app_id"):
        if not identifier(manifest.get(key)):
            raise ContractError(f"explore manifest.{key} has an invalid value")
    run_status = str(manifest.get("run_status") or "")
    if run_status not in EXPLORE_STATUSES:
        raise ContractError(f"explore manifest.run_status is invalid: {run_status!r}")
    metrics = manifest.get("metrics") or {}
    if not isinstance(metrics, dict):
        raise ContractError("explore manifest.metrics must be an object")
    raw_violations = manifest.get("violations") or []
    if not isinstance(raw_violations, list):
        raise ContractError("explore manifest.violations must be a list")

    cleaned_violations = []
    for idx, v in enumerate(raw_violations):
        if not isinstance(v, dict):
            raise ContractError(f"explore manifest.violations[{idx}] must be an object")
        shot = str(v.get("screenshot") or "")
        mime = str(v.get("screenshot_mime") or "")
        if shot and mime == "image/png":
            png_details(shot, f"violations[{idx}].screenshot")
        cleaned_violations.append({
            "property": str(v.get("property") or f"property_{idx + 1}"),
            "step_index": int(v.get("step_index") or 0),
            "summary": scrub(str(v.get("summary") or ""))[:1000],
            "actions": v.get("actions") if isinstance(v.get("actions"), list) else [],
            "original_steps": int(v.get("original_steps") or len(v.get("actions") or [])),
            "shrunk_steps": int(v.get("shrunk_steps") or len(v.get("actions") or [])),
            "foreground_app": str(v.get("foreground_app") or ""),
            "error_hints": [scrub(str(x))[:300] for x in (v.get("error_hints") or [])],
            "crashes": v.get("crashes") if isinstance(v.get("crashes"), list) else [],
            "repro_yaml_path": str(v.get("repro_yaml_path") or ""),
            "repro_yaml": scrub(str(v.get("repro_yaml") or ""))[:20000],
            "screenshot": shot,
            "screenshot_mime": mime or ("image/png" if shot else ""),
        })

    return {
        "schema": EXPLORE_REPORT_SCHEMA,
        "explore_run_id": manifest["explore_run_id"],
        "platform": manifest["platform"],
        "serial": manifest["serial"],
        "app_id": manifest["app_id"],
        "spec_path": str(manifest.get("spec_path") or ""),
        "mode": str(manifest.get("mode") or "test"),
        "duration": str(manifest.get("duration") or ""),
        "elapsed_ms": int(manifest.get("elapsed_ms") or 0),
        "run_status": run_status,
        "shrunk_trace_path": str(manifest.get("shrunk_trace_path") or ""),
        "metrics": {
            "steps_executed": int(metrics.get("steps_executed") or 0),
            "states_recorded": int(metrics.get("states_recorded") or 0),
            "unique_screens": int(metrics.get("unique_screens") or 0),
            "violations_count": len(cleaned_violations),
            "crashes_count": int(metrics.get("crashes_count") or 0),
            "tracking_events_count": int(metrics.get("tracking_events_count") or 0),
        },
        "violations": cleaned_violations,
        "crashes": manifest.get("crashes") if isinstance(manifest.get("crashes"), list) else [],
        "log_excerpt": scrub(str(manifest.get("log_excerpt") or ""))[:MAX_LOG_BYTES],
    }


def render_explore_html(report, *, compress_images=True):
    m = report["metrics"]
    badge_cls = "badge-ok" if report["run_status"] == "passed" else ("badge-bad" if report["run_status"] == "failed" else "badge-warn")
    badge_txt = "探索通过 · 未违背不变量" if report["run_status"] == "passed" else (
        f"发现 {m['violations_count']} 项不变量违背" if report["run_status"] == "failed" else "探索运行异常"
    )
    cards = []
    for idx, v in enumerate(report["violations"], start=1):
        img_html = ""
        if v["screenshot"]:
            if v["screenshot_mime"] == "image/png" and compress_images:
                mime, enc = _compress_png_for_html(v["screenshot"])
            else:
                mime, enc = v["screenshot_mime"] or "image/png", v["screenshot"]
            img_html = f'<div class="gallery"><figure><img src="data:{escape(mime)};base64,{escape(enc, quote=True)}" alt="违背现场截图"><figcaption>步骤 #{v["step_index"]} 现场截图</figcaption></figure></div>'
        shrink_note = (
            f"（已由 {v['original_steps']} 步缩减至 {v['shrunk_steps']} 步）"
            if v["original_steps"] > v["shrunk_steps"] else f"（共 {len(v['actions'])} 步）"
        )
        steps_li = "".join(
            f"<li><code>{escape(json.dumps(act, ensure_ascii=False))}</code></li>"
            for act in v["actions"]
        )
        yaml_block = (
            f"<details><summary>自动导出的 Maestro 复现脚本（{escape(Path(v['repro_yaml_path']).name if v['repro_yaml_path'] else 'repro.yaml')}）</summary>"
            f"<pre>{escape(v['repro_yaml'])}</pre></details>"
            if v["repro_yaml"] else ""
        )
        cards.append(
            f'<div class="box"><div class="line"><h3>EXPL-{idx:02d} · {escape(v["property"])}</h3>'
            f'<span class="badge badge-bad">不变量违背</span></div>'
            f'<p>{escape(v["summary"])} {escape(shrink_note)}</p>'
            f"{img_html}"
            f"<details open><summary>复现动作序列</summary><ol>{steps_li}</ol></details>"
            f"{yaml_block}</div>"
        )
    if not cards:
        cards.append('<div class="box"><p class="muted">本次探索未发现违背不变量的缺陷或崩溃。</p></div>')
    log_html = (
        f'<div class="box"><details><summary>Bombadil 运行日志</summary><pre>{escape(report["log_excerpt"])}</pre></details></div>'
        if report["log_excerpt"] else ""
    )
    return (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>移动端属性探索测试报告 · {escape(report["app_id"])}</title>'
        f'<style>{REPORT_CSS}</style></head><body><main>'
        f'<header><div class="line"><span class="eyebrow">Bombadil External · explore-report-v1</span>'
        f'<span class="badge {badge_cls}">{escape(badge_txt)}</span></div>'
        f'<h1>移动端属性探索测试报告</h1>'
        f'<p>应用 <code>{escape(report["app_id"])}</code> · 设备 {escape(report["platform"])}:{escape(report["serial"])} · 模式 {escape(report["mode"])}（限时 {escape(report["duration"])}）</p></header>'
        f'<div class="stats">'
        f'<div class="tile"><span>探索步数</span><b>{m["steps_executed"]}</b></div>'
        f'<div class="tile"><span>发现页面指纹</span><b>{m["unique_screens"]}</b></div>'
        f'<div class="tile {"bad" if m["violations_count"] else "ok"}"><span>违背不变量</span><b>{m["violations_count"]}</b></div>'
        f'<div class="tile {"bad" if m["crashes_count"] else ""}"><span>崩溃 / ANR</span><b>{m["crashes_count"]}</b></div>'
        f'</div>'
        f'<h2>探索发现明细</h2>{"".join(cards)}{log_html}</main>'
        f'<dialog aria-label="点击关闭"><img alt="真机截图放大"></dialog>'
        f'<script>{REPORT_JS}</script></body></html>\n'
    )


def atomic_write(path, value):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(value)
            file.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, help="Frozen report manifest exported by the platform or runner")
    parser.add_argument("--output-dir", type=Path, default=os.environ.get("WEKNORA_SKILL_OUTPUT_DIR"))
    parser.add_argument(
        "--cases",
        type=Path,
        default=None,
        help="Optional cases.json to enrich HTML report with priority badges and step-by-step expected tables",
    )
    parser.add_argument(
        "--no-compress-images",
        action="store_true",
        help="Embed original uncompressed Base64 PNGs in report.html instead of JPEG preview thumbnails",
    )
    args = parser.parse_args()
    try:
        output_dir = args.output_dir or args.manifest.parent
        with args.manifest.open("rb") as file:
            raw = file.read(MAX_MANIFEST_BYTES + 1)
        if len(raw) > MAX_MANIFEST_BYTES:
            raise ContractError(f"manifest exceeds {MAX_MANIFEST_BYTES // (1024 * 1024)} MiB")
        manifest_obj = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
        if isinstance(manifest_obj, dict) and manifest_obj.get("schema") == EXPLORE_REPORT_SCHEMA:
            report = build_explore_report(manifest_obj)
            output_dir.mkdir(parents=True, exist_ok=True)
            stripped_viols = [
                {k: v for k, v in item.items() if k != "screenshot"}
                for item in report["violations"]
            ]
            payload = {**report, "violations": stripped_viols}
            atomic_write(
                output_dir / "report.html",
                render_explore_html(report, compress_images=not args.no_compress_images),
            )
            atomic_write(output_dir / "report.json", json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        elif isinstance(manifest_obj, dict) and manifest_obj.get("schema") == SCENARIO_REPORT_SCHEMA:
            report = build_scenario_report(manifest_obj)
            output_dir.mkdir(parents=True, exist_ok=True)
            stripped_roles = {
                rname: {k: v for k, v in rev.items() if k != "screenshot"}
                for rname, rev in report["evidence"]["roles"].items()
            }
            payload = {**report, "evidence": {**report["evidence"], "roles": stripped_roles}}
            atomic_write(
                output_dir / "report.html",
                render_scenario_html(report, compress_images=not args.no_compress_images),
            )
            atomic_write(output_dir / "report.json", json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        else:
            report = build_report(manifest_obj)

            # Keep report.json strictly deterministic from manifest; enrich only HTML copy with --cases
            html_report = report
            if args.cases is not None:
                case_meta = load_case_metadata(args.cases)
                html_report = enrich_report_for_html(report, case_meta)

            output_dir.mkdir(parents=True, exist_ok=True)
            payload = {
                **report,
                "cases": [{name: value for name, value in case.items() if name != "screenshot"} for case in report["cases"]],
            }
            atomic_write(output_dir / "report.html", render_html(html_report, compress_images=not args.no_compress_images))
            atomic_write(output_dir / "report.json", json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    except ContractError as error:
        print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 1
    except (OSError, UnicodeError, ValueError, RecursionError):
        print('{"ok": false, "error": "unable to read the manifest or write reports"}', file=sys.stderr)
        return 1
    print(json.dumps({
        "ok": True,
        "artifacts": ["report.html", "report.json"],
        "run_id": report.get("run_id") or report.get("scenario_run_id") or report.get("explore_run_id", ""),
    }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
