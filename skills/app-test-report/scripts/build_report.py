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


def build_report(manifest):
    fields(manifest, (*BINDINGS, "cases"), set(), "manifest")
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
    counts = Counter(case["status"] for case in automatic)
    completed = sum(counts[status] for status in DONE)
    verified = sum(case["status"] == "passed" and not case["missing_evidence"] for case in automatic)
    unresolved = sum(counts[status] for status in {"blocked", "unknown", "canceled", "interrupted"})
    missing = sum(bool(case["missing_evidence"]) for case in automatic)
    return {**{key: manifest[key] for key in BINDINGS}, "cases": cases,
            "complete": manifest["run_status"] in DONE and not unresolved and not missing,
            "metrics": {"total": len(cases), "automatic": len(automatic), "manual": len(cases) - len(automatic),
                        "completed": completed, "verified_passed": verified, "strict_pass_rate": verified / completed if completed else None,
                        "execution_coverage": completed / len(automatic) if automatic else None,
                        "confirmed_defects": sum(case["defect_confirmed"] or case.get("defect_label") == "confirmed_defect"
                                                 for case in automatic),
                        "pending_defects": sum(case.get("defect_label") == "pending_confirmation" for case in automatic),
                        "missing_evidence_cases": missing, "status_counts": dict(sorted(counts.items()))}}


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
    completion = "证据完整" if report["complete"] else "证据不完整"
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
            f"<p>{completion} · 严格通过率 {percent} · 已完成 {metrics['completed']} 条</p>"
            f"<p>自动化 {metrics['automatic']} 条 · 人工 {metrics['manual']} 条 · 真实缺陷 {metrics['confirmed_defects']} 项"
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, help="Frozen report manifest exported by the platform")
    parser.add_argument("--output-dir", type=Path, default=os.environ.get("WEKNORA_SKILL_OUTPUT_DIR"))
    args = parser.parse_args()
    try:
        output_dir = args.output_dir or args.manifest.parent
        with args.manifest.open("rb") as file:
            raw = file.read(MAX_MANIFEST_BYTES + 1)
        if len(raw) > MAX_MANIFEST_BYTES:
            raise ContractError(f"manifest exceeds {MAX_MANIFEST_BYTES // (1024 * 1024)} MiB")
        report = build_report(json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object))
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
    print(json.dumps({"ok": True, "artifacts": ["report.html", "report.json"], "run_id": report["run_id"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
