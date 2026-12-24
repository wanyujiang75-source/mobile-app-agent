#!/usr/bin/env python3
"""Render frozen mobile run evidence to deterministic JSON and HTML."""

import argparse
import base64
import binascii
from collections import Counter
import hashlib
from html import escape
import json
import os
from pathlib import Path
import re
import struct
import sys
import tempfile
import zlib


MAX_MANIFEST_BYTES = 64 * 1024 * 1024
MAX_REPORT_CASES = 100
MAX_LOG_BYTES = 64 * 1024
MAX_SCREENSHOT_BYTES = 2 * 1024 * 1024
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z", re.ASCII)
DIGEST = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
BEARER = re.compile(r"\bBearer\s+[^\s,'\"<>]+", re.IGNORECASE)
SECRET = re.compile(r"\b(?:authorization|(?:api|access)[ _-]?key|token|password|secret)\s*[:=]\s*"
                    r"(?:\[redacted\]|\"[^\"]*\"|'[^']*'|[^\s,;]+)", re.IGNORECASE)
DONE = {"passed", "failed", "flaky", "error"}
CASE_STATUSES = DONE | {"blocked", "unknown", "skipped", "not_run", "canceled", "interrupted"}
RUN_STATUSES = DONE | {"blocked", "unknown", "canceled", "interrupted"}
CASE_BINDINGS = ("id", "title", "mode", "requirement_ids", "status")
REPRODUCTION_FIELDS = ("defect_label", "reproduction_status", "reproduction_attempts")
REPRODUCTION_LABELS = {"confirmed_defect": "reproduced", "pending_confirmation": "not_reproduced"}
CASE_DETAILS = {"log", "log_ref", "screenshot", "screenshot_ref", "defect", *REPRODUCTION_FIELDS}
BINDINGS = ("project_id", "task_id", "requirement_id", "case_revision", "run_id", "version_id", "digest",
            "selection_digest", "app_id", "environment_revision", "serial", "run_status")
MANIFEST_OPTIONAL_FIELDS = {"selected_case_ids", "coverage_scope"}
COVERAGE_SCOPES = {"full_requirement", "selected_only"}
SIGNATURE = b"\x89PNG\r\n\x1a\n"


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


def evidence_ref(value, expected, path):
    if value == "":
        return ""
    if value != expected:
        raise ContractError(f"{path} must be a relative platform evidence path for the current project, run, and case")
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
    if (not raw.startswith(SIGNATURE) or len(raw) > MAX_SCREENSHOT_BYTES or len(raw) < 45
            or raw[8:16] != b"\0\0\0\rIHDR"):
        raise ContractError(f"{path} must be a bounded Base64 PNG")
    width, height = struct.unpack(">II", raw[16:24])
    if not 1 <= width <= 4096 or not 1 <= height <= 4096:
        raise ContractError(f"{path} has unsupported PNG dimensions")
    offset = len(SIGNATURE)
    image_data = False
    while offset + 12 <= len(raw):
        size, chunk = struct.unpack_from(">I4s", raw, offset)
        end = offset + size + 12
        if end > len(raw) or zlib.crc32(raw[offset + 4:end - 4]) != int.from_bytes(raw[end - 4:end], "big"):
            break
        if chunk == b"IEND":
            if size == 0 and end == len(raw) and image_data:
                return {"bytes": len(raw), "width": width, "height": height, "sha256": hashlib.sha256(raw).hexdigest()}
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
        if (isinstance(attempt, dict) and attempt.get("reset_verified") is True
                and attempt.get("outcome") == "assertion_failed"
                and all(identifier(attempt.get(key)) for key in ("attempt_id", "run_id", "evidence_id"))):
            clean[attempt["attempt_id"]] = attempt["evidence_id"]
    evidence = sorted(set(clean.values()))
    return len(evidence) >= 2, evidence


def case_result(case, manifest, path):
    fields(case, CASE_BINDINGS, CASE_DETAILS, path)
    title = case["title"]
    if (not identifier(case["id"]) or not isinstance(title, str) or not title.strip() or len(title) > 240
            or any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in title)):
        raise ContractError(f"{path} needs a valid case ID and title")
    if not choice(case["mode"], {"auto", "manual"}) or not choice(case["status"], CASE_STATUSES):
        raise ContractError(f"{path} has an unsupported mode or status")
    refs = case["requirement_ids"]
    if (
        not isinstance(refs, list)
        or not refs
        or not all(identifier(r) for r in refs)
        or len(set(refs)) != len(refs)
        or manifest["requirement_id"] not in refs
    ):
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
        if (case["status"] != "failed" or type(attempts) is not int or attempts != 2
                or not choice(label, REPRODUCTION_LABELS)
                or reproduction.get("reproduction_status") != REPRODUCTION_LABELS[label]):
            raise ContractError(f"{path} has inconsistent reproduction fields")
    confirmed, defect_refs = defect_decision(case.get("defect"))
    confirmed &= case["status"] == "failed"
    return {**{name: case[name] for name in CASE_BINDINGS}, "title": scrub(title), "log": log, "log_ref": log_ref,
            "screenshot": png, "screenshot_ref": screenshot_ref, "screenshot_sha256": image["sha256"] if image else None,
            "screenshot_bytes": image["bytes"] if image else None,
            "missing_evidence": evidence, "defect_confirmed": confirmed,
            "defect_evidence_ids": defect_refs if confirmed else [], **reproduction}


def _expected_run_status(selected_cases):
    statuses = {c["status"] for c in selected_cases}
    if not selected_cases:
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


def build_report(manifest):
    fields(manifest, (*BINDINGS, "cases"), MANIFEST_OPTIONAL_FIELDS, "manifest")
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
    source = manifest["cases"]
    if not isinstance(source, list) or not 1 <= len(source) <= MAX_REPORT_CASES:
        raise ContractError(f"manifest.cases must contain 1 to {MAX_REPORT_CASES} cases")
    cases = [case_result(case, manifest, f"cases[{index}]") for index, case in enumerate(source)]
    if len({case["id"] for case in cases}) != len(cases):
        raise ContractError("manifest.cases contains duplicate case IDs")

    automatic = [case for case in cases if case["mode"] == "auto"]
    auto_by_id = {case["id"]: case for case in automatic}
    has_selected_list = "selected_case_ids" in manifest
    if has_selected_list:
        raw_selected = manifest["selected_case_ids"]
        if (
            not isinstance(raw_selected, list)
            or not raw_selected
            or not all(identifier(cid) for cid in raw_selected)
            or len(set(raw_selected)) != len(raw_selected)
        ):
            raise ContractError("manifest.selected_case_ids must be a non-empty list of unique case IDs")
        selected_ids = list(raw_selected)
        selected_set = set(selected_ids)
        unknown_selected = [cid for cid in selected_ids if cid not in auto_by_id]
        if unknown_selected:
            raise ContractError(f"manifest.selected_case_ids references non-auto or missing case(s): {unknown_selected}")
        expected_sel_digest = hashlib.sha256(
            json.dumps(selected_ids, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        if manifest["selection_digest"] != expected_sel_digest:
            raise ContractError("manifest.selection_digest does not match manifest.selected_case_ids")
        for case in cases:
            if case["mode"] == "manual" and case["status"] != "not_run":
                raise ContractError(f"manual case '{case['id']}' must have status 'not_run' in automated manifest")
            if case["mode"] == "auto" and case["id"] not in selected_set and case["status"] != "not_run":
                raise ContractError(
                    f"unselected auto case '{case['id']}' must have status 'not_run', got '{case['status']}'"
                )
        selected_cases = [auto_by_id[cid] for cid in selected_ids]
        expected_status = _expected_run_status(selected_cases)
        if manifest["run_status"] == "passed" and expected_status != "passed":
            raise ContractError(
                f"manifest.run_status='passed' contradicts selected case outcomes (expected '{expected_status}')"
            )
    else:
        selected_ids = [case["id"] for case in automatic]
        selected_set = set(selected_ids)
        selected_cases = list(automatic)

    coverage_scope = manifest.get("coverage_scope")
    if coverage_scope is not None:
        if not choice(coverage_scope, COVERAGE_SCOPES):
            raise ContractError("manifest.coverage_scope must be 'full_requirement' or 'selected_only'")
    else:
        coverage_scope = "full_requirement" if has_selected_list else "selected_only"

    counts = Counter(case["status"] for case in automatic)
    selected_counts = Counter(case["status"] for case in selected_cases)
    completed = sum(selected_counts[status] for status in DONE)
    executed = sum(selected_counts[status] for status in {"passed", "failed", "flaky"})
    verified = sum(case["status"] == "passed" and not case["missing_evidence"] for case in selected_cases)
    if has_selected_list:
        selected_unresolved = sum(1 for case in selected_cases if case["status"] not in DONE)
    else:
        selected_unresolved = sum(counts[status] for status in {"blocked", "unknown", "canceled", "interrupted"})
    missing = sum(bool(case["missing_evidence"]) for case in selected_cases)
    full_auto_coverage = (
        (bool(automatic) and executed == len(automatic))
        if coverage_scope == "full_requirement"
        else None
    )

    out = {
        **{key: manifest[key] for key in BINDINGS},
        "coverage_scope": coverage_scope,
        "cases": cases,
        "complete": manifest["run_status"] in DONE and not selected_unresolved and not missing,
        "metrics": {
            "total": len(cases),
            "automatic": len(automatic),
            "manual": len(cases) - len(automatic),
            "selected": len(selected_cases),
            "unselected_auto": len(automatic) - len(selected_cases),
            "completed": completed,
            "executed": executed,
            "verified_passed": verified,
            "strict_pass_rate": verified / completed if completed else None,
            "execution_coverage": completed / len(automatic) if automatic else None,
            "full_auto_coverage": full_auto_coverage,
            "confirmed_defects": sum(case["defect_confirmed"] or case.get("defect_label") == "confirmed_defect"
                                     for case in selected_cases),
            "pending_defects": sum(case.get("defect_label") == "pending_confirmation" for case in selected_cases),
            "missing_evidence_cases": missing,
            "status_counts": dict(sorted(counts.items())),
        },
    }
    if has_selected_list:
        out["selected_case_ids"] = selected_ids
    return out


def render_case(case):
    image = (f'<img src="data:image/png;base64,{escape(case["screenshot"], quote=True)}" alt="执行截图">'
             if case["screenshot"] else "")
    for key, label in (("log_ref", "运行日志"), ("screenshot_ref", "执行截图")):
        if case[key]:
            image += f'<p><a href="{escape(case[key], quote=True)}">{label}</a></p>'
    log = f'<details><summary>日志摘录</summary><pre>{escape(case["log"])}</pre></details>' if case["log"] else ""
    missing = f'<p>证据缺失：{escape(", ".join(case["missing_evidence"]))}</p>' if case["missing_evidence"] else ""
    label = case.get("defect_label")
    defect = ""
    if label == "confirmed_defect":
        defect = '<p><strong class="badge confirmed">真实缺陷（二次复现）</strong></p>'
    elif label == "pending_confirmation":
        defect = '<p><strong class="badge pending">待确认缺陷（二次未复现）</strong></p>'
    if case["defect_confirmed"]:
        defect += "<p>测试者已确认产品缺陷</p>"
    return (f'<article><h3>{escape(case["id"])} · {escape(case["title"])}</h3>'
            f'<p>{escape(case["mode"])} · {escape(case["status"])}</p>{missing}{defect}{image}{log}</article>')


def render_html(report):
    metrics = report["metrics"]
    rate = metrics["strict_pass_rate"]
    percent = f"{rate:.1%}" if rate is not None else "无已完成用例"
    cov = metrics.get("execution_coverage")
    cov_percent = f"{cov:.1%}" if cov is not None else "未知"
    scope = report.get("coverage_scope", "selected_only")
    scope_label = "全需求视图" if scope == "full_requirement" else "仅本批选跑视图"
    completion = "本批证据完整" if report["complete"] else "本批证据不完整"
    selected_count = metrics.get("selected", metrics["automatic"])
    unselected_auto = metrics.get("unselected_auto", 0)
    identity = "".join(f"<dt>{title}</dt><dd>{escape(report[key])}</dd>" for key, title in (
        ("requirement_id", "需求"), ("case_revision", "用例修订"), ("run_id", "运行"),
        ("version_id", "发布版本"), ("digest", "制品摘要"), ("selection_digest", "选跑摘要"),
        ("environment_revision", "环境"), ("serial", "设备"), ("run_status", "运行状态")))
    body = "".join(render_case(case) for case in report["cases"])
    return ("<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\"><title>移动端测试报告</title>"
            "<style>body{margin:2rem auto;padding:0 1rem;max-width:64rem;font:1rem/1.5 system-ui;color:#202d35}"
            "article{border-top:1px solid #d6dee2;padding:1rem 0}pre{white-space:pre-wrap;overflow-wrap:anywhere}"
            "img{max-width:100%;max-height:24rem}dt{font-weight:650}dd{overflow-wrap:anywhere}"
            ".badge{display:inline-block;padding:.1rem .55rem;border-radius:.4rem}"
            ".confirmed{background:#fee4e2;color:#8b2020}.pending{background:#fef0c7;color:#6e4400}"
            "summary{cursor:pointer}</style></head><body><main><h1>移动端测试报告</h1>"
            f"<p>{completion} · 严格通过率 {percent} · 本批已完成 {metrics['completed']}/{selected_count} 条</p>"
            f"<p>覆盖范围：{scope_label} · 自动化覆盖率 {cov_percent}（已完成 {metrics['completed']}/{metrics['automatic']}，未选跑 {unselected_auto}）"
            f" · 人工 {metrics['manual']} 条 · 真实缺陷 {metrics['confirmed_defects']} 项"
            f" · 待确认缺陷 {metrics['pending_defects']} 项</p>"
            f"<dl>{identity}</dl><h2>逐用例结果</h2>{body}</main></body></html>\n")


def atomic_write(path, value):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(value)
            file.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


SCENARIO_REPORT_SCHEMA = "scenario-report-v1"
ALLOWED_SCENARIO_TYPES = {"peer_trade"}
SCENARIO_STATUSES = {"passed", "failed", "error", "unknown", "blocked"}
SCENARIO_STAGE_STATUSES = {"passed", "failed", "error", "unknown", "blocked", "not_attempted"}
SCENARIO_COMMIT_STATUSES = {"not_applicable", "not_attempted", "PREPARED", "SUBMITTING", "CONFIRMED", "REJECTED", "UNKNOWN"}


def build_scenario_report(manifest):
    """Validate and summarize a v1.3.0 `scenario-report-v1` multi-device transaction manifest."""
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
        if dev_key in seen_role_devices:
            raise ContractError(f"scenario manifest.roles.{rname} shares device '{dev_key[1]}' with another role")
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
        if effect not in {"observe", "write_once"}:
            raise ContractError(f"stages[{idx}].effect must be observe or write_once")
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


def render_scenario_html(report):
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
    ev_cards = "".join(
        f"<div class='ev-card'><h4>{escape(rname)} ({escape(ev['device_kind'])} · {escape(ev['serial'])})</h4>"
        + (f'<img src="data:image/png;base64,{escape(ev["screenshot"], quote=True)}" alt="{escape(rname)} 截图">'
           if ev["screenshot"] else f"<p>截图缺失：{escape(ev['screenshot_error'] or '未采集')}</p>")
        + (f"<details><summary>脱敏 UI 摘录</summary><pre>{escape(ev['ui_excerpt'])}</pre></details>" if ev["ui_excerpt"] else "")
        + "</div>"
        for rname, ev in report["evidence"]["roles"].items()
    )
    stop_html = f"<p><strong>终止原因</strong>：{escape(report['stop_reason'])}</p>" if report["stop_reason"] else ""
    return (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1"><title>跨端交易测试报告</title>'
        "<style>body{margin:2rem auto;padding:0 1rem;max-width:72rem;font:1rem/1.5 system-ui;color:#202d35}"
        "article{border-top:1px solid #d6dee2;padding:1rem 0}pre{white-space:pre-wrap;overflow-wrap:anywhere}"
        ".ev-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(20rem,1fr));gap:1rem}"
        ".ev-card{border:1px solid #d6dee2;border-radius:.5rem;padding:1rem}"
        "img{max-width:100%;max-height:28rem}dt{font-weight:650}dd{overflow-wrap:anywhere}"
        ".badge{display:inline-block;padding:.1rem .55rem;border-radius:.4rem}"
        ".confirmed{background:#fee4e2;color:#8b2020}.pending{background:#fef0c7;color:#6e4400}"
        "summary{cursor:pointer}</style></head><body><main><h1>跨端交易测试报告（scenario-report-v1）</h1>"
        f"<p><strong>{escape(report['scenario_id'])} · {escape(report['title'])}</strong></p>"
        f"<p>{completion} · 交易状态 <strong>{escape(report['run_status'])}</strong> · 交易通过率 {percent} "
        f"· 阶段 {metrics['stages_passed']}/{metrics['stages_total']} 通过 · 未执行 {metrics['stages_not_attempted']} "
        f"· 未决写入 {metrics['unresolved_writes']}</p>"
        f"{badge}{stop_html}"
        f"<h2>参与角色与设备</h2><ul>{roles_html}</ul>"
        f"<h2>双端现场证据（采集时间差 {report['evidence']['capture_skew_ms']} ms）</h2><div class='ev-grid'>{ev_cards}</div>"
        f"<h2>阶段时间线</h2>{stages_html}</main></body></html>\n"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, help="Frozen report manifest exported by the platform or run-scenario")
    parser.add_argument("--output-dir", type=Path, default=os.environ.get("WEKNORA_SKILL_OUTPUT_DIR"))
    args = parser.parse_args()
    try:
        output_dir = args.output_dir or args.manifest.parent
        with args.manifest.open("rb") as file:
            raw = file.read(MAX_MANIFEST_BYTES + 1)
        if len(raw) > MAX_MANIFEST_BYTES:
            raise ContractError(f"manifest exceeds {MAX_MANIFEST_BYTES // (1024 * 1024)} MiB")
        parsed = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
        if isinstance(parsed, dict) and parsed.get("schema") == SCENARIO_REPORT_SCHEMA:
            report = build_scenario_report(parsed)
            output_dir.mkdir(parents=True, exist_ok=True)
            stripped_roles = {
                rname: {k: v for k, v in rev.items() if k != "screenshot"}
                for rname, rev in report["evidence"]["roles"].items()
            }
            payload = {**report, "evidence": {**report["evidence"], "roles": stripped_roles}}
            atomic_write(output_dir / "report.html", render_scenario_html(report))
            atomic_write(output_dir / "report.json", json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        else:
            report = build_report(parsed)
            output_dir.mkdir(parents=True, exist_ok=True)
            payload = {**report, "cases": [{name: value for name, value in case.items() if name != "screenshot"}
                                            for case in report["cases"]]}
            atomic_write(output_dir / "report.html", render_html(report))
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
        "run_id": report.get("run_id") or report.get("scenario_run_id", ""),
    }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
