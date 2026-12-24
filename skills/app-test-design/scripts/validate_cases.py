#!/usr/bin/env python3
"""Check the mobile case draft format before submitting it to the platform."""

import argparse
import json
from pathlib import Path
import re
import sys


MAX_JSON_BYTES = 16 * 1024 * 1024
MAX_CASES = None
MAX_STEPS = 30
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z", re.ASCII)
PRIORITIES = {"P0", "P1", "P2", "P3"}
MODES = {"auto", "manual"}
CASE_FIELDS = ("id", "title", "priority", "mode", "requirement_ids", "steps")


class ContractError(ValueError):
    pass


def unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ContractError("duplicate JSON field")
        value[key] = item
    return value


def invalid_constant(_value):
    raise ContractError("non-finite numbers are outside the case contract")


def decode_json(raw):
    if len(raw) > MAX_JSON_BYTES:
        raise ContractError(f"case JSON exceeds {MAX_JSON_BYTES // 1024} KiB")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object, parse_constant=invalid_constant)
    except json.JSONDecodeError as error:
        raise ContractError(f"invalid JSON at line {error.lineno} column {error.colno}") from None
    except (UnicodeError, RecursionError):
        raise ContractError("case JSON must be bounded UTF-8") from None


def object_fields(value, fields, path):
    if not isinstance(value, dict):
        raise ContractError(f"{path} must be a JSON object")
    for key in fields:
        if key not in value:
            raise ContractError(f"{path}.{key} is required")
    if len(value) != len(fields):
        raise ContractError(f"{path} contains unsupported fields")


def string(value, path, limit):
    if (not isinstance(value, str) or not value.strip() or len(value) > limit
            or any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in value)):
        raise ContractError(f"{path} must be a nonblank string of at most {limit} characters")


def validate_cases(value, requirement_ids):
    needs = set(requirement_ids)
    if not needs or any(not IDENTIFIER.fullmatch(name) for name in needs):
        raise ContractError("provide valid requirement IDs")
    if not isinstance(value, list) or not value or (MAX_CASES is not None and len(value) > MAX_CASES):
        limit_msg = f"1 to {MAX_CASES}" if MAX_CASES is not None else "at least 1"
        raise ContractError(f"cases must be a JSON array with {limit_msg} items")
    seen, covered = set(), set()
    for index, case in enumerate(value):
        path = f"cases[{index}]"
        object_fields(case, CASE_FIELDS, path)
        case_id = case["id"]
        if not isinstance(case_id, str) or not IDENTIFIER.fullmatch(case_id) or case_id in seen:
            raise ContractError(f"{path}.id must be a unique stable identifier")
        seen.add(case_id)
        string(case["title"], f"{path}.title", 120)
        for field, choices in (("priority", PRIORITIES), ("mode", MODES)):
            if not isinstance(case[field], str) or case[field] not in choices:
                raise ContractError(f"{path}.{field} must be one of {', '.join(sorted(choices))}")
        references = case["requirement_ids"]
        if not isinstance(references, list) or not 1 <= len(references) <= len(needs):
            raise ContractError(f"{path}.requirement_ids must be a nonempty array of source IDs")
        unique = set()
        for ref_index, reference in enumerate(references):
            if not isinstance(reference, str) or reference not in needs or reference in unique:
                raise ContractError(f"{path}.requirement_ids[{ref_index}] must identify a distinct input requirement")
            unique.add(reference)
        covered.update(unique)
        steps = case["steps"]
        if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_STEPS:
            raise ContractError(f"{path}.steps must be a JSON array with 1 to {MAX_STEPS} items")
        for step_index, step in enumerate(steps):
            step_path = f"{path}.steps[{step_index}]"
            object_fields(step, ("action", "expected"), step_path)
            for field in ("action", "expected"):
                string(step[field], f"{step_path}.{field}", 500)
    if covered != needs:
        raise ContractError("cases must cover each input requirement")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="JSON file containing the cases array")
    parser.add_argument("--requirement-id", action="append", dest="requirements")
    args = parser.parse_args()
    try:
        with args.source.open("rb") as input_file:
            value = decode_json(input_file.read(MAX_JSON_BYTES + 1))
        cases = validate_cases(value, args.requirements or ["REQ-001"])
    except ContractError as error:
        print(json.dumps({"valid": False, "error": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 1
    except OSError:
        print('{"valid": false, "error": "case file is unavailable"}', file=sys.stderr)
        return 1
    print(json.dumps({"valid": True, "case_count": len(cases)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
