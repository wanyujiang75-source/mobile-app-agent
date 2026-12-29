#!/usr/bin/env python3
"""Strict schema validator for `tracking_spec.json` (`schema: tracking-spec-v1`)."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

TRACKING_SPEC_SCHEMA = "tracking-spec-v1"
ALLOWED_EVENT_TYPES = {"track", "user_set", "user_setOnce", "user_add", "user_append", "user_unset"}
ALLOWED_PROP_TYPES = {"string", "int", "float", "number", "bool", "list", "object", "any"}
EVENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
EVENT_NAME_RE = re.compile(r"^[A-Za-z_#][A-Za-z0-9_#-]{0,127}$")


def _validate_property_rules(props: Any, path_prefix: str, errors: list[str]) -> None:
    if not isinstance(props, dict):
        errors.append(f"{path_prefix} must be an object")
        return
    for prop_name, rule in props.items():
        if not isinstance(prop_name, str) or not prop_name.strip():
            errors.append(f"{path_prefix}: property name must be a non-empty string")
            continue
        if not isinstance(rule, dict):
            errors.append(f"{path_prefix}.{prop_name}: rule must be an object")
            continue
        ptype = str(rule.get("type") or "any")
        if ptype not in ALLOWED_PROP_TYPES:
            errors.append(f"{path_prefix}.{prop_name}.type must be one of {sorted(ALLOWED_PROP_TYPES)}")
        if "required" in rule and not isinstance(rule["required"], bool):
            errors.append(f"{path_prefix}.{prop_name}.required must be boolean")
        if "non_empty" in rule and not isinstance(rule["non_empty"], bool):
            errors.append(f"{path_prefix}.{prop_name}.non_empty must be boolean")
        if "enum" in rule and (not isinstance(rule["enum"], list) or not rule["enum"]):
            errors.append(f"{path_prefix}.{prop_name}.enum must be a non-empty list")
        if "regex" in rule:
            if not isinstance(rule["regex"], str) or not rule["regex"]:
                errors.append(f"{path_prefix}.{prop_name}.regex must be a non-empty string")
            else:
                try:
                    re.compile(rule["regex"])
                except re.error as exc:
                    errors.append(f"{path_prefix}.{prop_name}.regex invalid: {exc}")
        for bound in ("min", "max"):
            if bound in rule and (isinstance(rule[bound], bool) or not isinstance(rule[bound], (int, float))):
                errors.append(f"{path_prefix}.{prop_name}.{bound} must be numeric")
        if "min" in rule and "max" in rule and isinstance(rule["min"], (int, float)) and isinstance(rule["max"], (int, float)):
            if rule["min"] > rule["max"]:
                errors.append(f"{path_prefix}.{prop_name}: min ({rule['min']}) > max ({rule['max']})")


def validate_tracking_spec(spec: Any, *, known_case_ids: set[str] | None = None) -> tuple[bool, list[str]]:
    errors: list[str] = []
    if not isinstance(spec, dict):
        return False, ["tracking_spec.json root must be a JSON object"]
    if spec.get("schema") != TRACKING_SPEC_SCHEMA:
        errors.append(f"schema must be '{TRACKING_SPEC_SCHEMA}'")
    if "common_properties" in spec and spec["common_properties"] is not None:
        _validate_property_rules(spec["common_properties"], "common_properties", errors)
    if "identity_rules" in spec and spec["identity_rules"] is not None:
        if not isinstance(spec["identity_rules"], dict):
            errors.append("identity_rules must be an object")
    if "upload_rules" in spec and spec["upload_rules"] is not None:
        ur = spec["upload_rules"]
        if not isinstance(ur, dict):
            errors.append("upload_rules must be an object")
        else:
            for bkey in ("require_upload_ack", "require_queue_empty"):
                if bkey in ur and not isinstance(ur[bkey], bool):
                    errors.append(f"upload_rules.{bkey} must be boolean")
            for skey in ("expected_server_url_contains", "expected_app_id_suffix"):
                if skey in ur and (not isinstance(ur[skey], str) or not ur[skey].strip()):
                    errors.append(f"upload_rules.{skey} must be a non-empty string")
            if "flush_timeout_s" in ur:
                ft = ur["flush_timeout_s"]
                if isinstance(ft, bool) or not isinstance(ft, (int, float)) or ft < 0 or ft > 120:
                    errors.append("upload_rules.flush_timeout_s must be a number in [0, 120]")

    events = spec.get("events")
    if not isinstance(events, list) or not events:
        errors.append("events must be a non-empty array")
        return False, errors

    seen_ids: set[str] = set()
    for idx, ev in enumerate(events):
        pfx = f"events[{idx}]"
        if not isinstance(ev, dict):
            errors.append(f"{pfx} must be an object")
            continue
        eid = ev.get("id")
        if not isinstance(eid, str) or not EVENT_ID_RE.fullmatch(eid):
            errors.append(f"{pfx}.id must match {EVENT_ID_RE.pattern}")
        elif eid in seen_ids:
            errors.append(f"{pfx}.id duplicate: {eid}")
        else:
            seen_ids.add(eid)

        etype = str(ev.get("event_type") or "track")
        if etype not in ALLOWED_EVENT_TYPES:
            errors.append(f"{pfx}.event_type must be one of {sorted(ALLOWED_EVENT_TYPES)}")
        ename = ev.get("event_name")
        if etype == "track":
            if not isinstance(ename, str) or not EVENT_NAME_RE.fullmatch(ename):
                errors.append(f"{pfx}.event_name is invalid for track event: {ename!r}")
        elif ename is not None and (not isinstance(ename, str) or (ename and not EVENT_NAME_RE.fullmatch(ename))):
            errors.append(f"{pfx}.event_name is invalid: {ename!r}")

        case_ids = ev.get("case_ids")
        if case_ids is not None:
            if not isinstance(case_ids, list) or not all(isinstance(c, str) and c.strip() for c in case_ids):
                errors.append(f"{pfx}.case_ids must be an array of non-empty strings")
            elif known_case_ids is not None:
                unknown = [c for c in case_ids if c not in known_case_ids]
                if unknown:
                    errors.append(f"{pfx}.case_ids references unknown cases: {unknown}")

        min_c = ev.get("min_count", 1)
        max_c = ev.get("max_count", None)
        if isinstance(min_c, bool) or not isinstance(min_c, int) or min_c < 0:
            errors.append(f"{pfx}.min_count must be an integer >= 0")
        if max_c is not None:
            if isinstance(max_c, bool) or not isinstance(max_c, int) or max_c < 0:
                errors.append(f"{pfx}.max_count must be an integer >= 0")
            elif isinstance(min_c, int) and not isinstance(min_c, bool) and max_c < min_c:
                errors.append(f"{pfx}: max_count ({max_c}) < min_count ({min_c})")

        if "order_after" in ev and ev["order_after"] is not None:
            if not isinstance(ev["order_after"], list) or not all(isinstance(x, str) and x.strip() for x in ev["order_after"]):
                errors.append(f"{pfx}.order_after must be an array of non-empty event names")

        if "properties" in ev and ev["properties"] is not None:
            _validate_property_rules(ev["properties"], f"{pfx}.properties", errors)

    return len(errors) == 0, errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("spec", type=Path, help="Path to tracking_spec.json")
    parser.add_argument("--cases", type=Path, default=None, help="Optional cases.json to verify case_ids references")
    args = parser.parse_args(argv)

    try:
        spec = json.loads(args.spec.read_text(encoding="utf-8"))
        known_cases: set[str] | None = None
        if args.cases is not None:
            cases_obj = json.loads(args.cases.read_text(encoding="utf-8"))
            if isinstance(cases_obj, list):
                known_cases = {str(c.get("id")) for c in cases_obj if isinstance(c, dict) and c.get("id")}
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "errors": [str(exc)]}, ensure_ascii=False), file=sys.stderr)
        return 2

    ok, errors = validate_tracking_spec(spec, known_case_ids=known_cases)
    payload = {
        "ok": ok,
        "event_count": len(spec.get("events") or []) if isinstance(spec, dict) else 0,
        "errors": errors,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
