#!/usr/bin/env python3
"""Entry-level human approval & review-manifest verification for mobile-app-agent v1.3.0.

Keeps `cases.json` strictly 6-field compatible while adding:
- `review-manifest.json` (`schema: case-review-v1`): binds `cases_digest` to per-case route,
  readiness (`ready` / `needs_confirmation` / `blocked` / `manual`), preconditions, and blockers.
- `approval.json` (`schema: mobile-approval-v1`): binds `cases_digest`, `review_digest`,
  `selected_case_ids`, `confirmed_preconditions`, `allowed_routes`, and exact execution content
  digests (`case_flows` for flow/suite; `scenario_sha256` + `bindings_sha256` + `scenario_bundle_sha256`
  covering every stage YAML and probe flow for scenario).

Trust boundary note: in a local workspace-write Codex session without an OS-isolated host broker,
this provides an entry-level execution gate preventing accidental AI jump-the-gun, route mismatch,
or post-approval script tampering (distinct from the online platform's backend-isolated `ApprovalID`).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

try:
    import yaml as _pyyaml
except ImportError:  # pragma: no cover
    _pyyaml = None


SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

REVIEW_MANIFEST_SCHEMA = "case-review-v1"
APPROVAL_SCHEMA = "mobile-approval-v1"
MAX_CONTRACT_BYTES = 1024 * 1024
MAX_FLOW_BYTES = 256 * 1024
DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
ALLOWED_ROUTES = {"flow", "suite", "scenario"}
ALLOWED_READINESS = {"ready", "needs_confirmation", "blocked", "manual"}
FLOW_SUFFIXES = {".ad", ".yaml", ".yml"}


class ApprovalContractError(ValueError):
    """Raised when an approval or review manifest is missing, stale, or does not authorize execution."""


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ApprovalContractError(f"duplicate JSON key: {k}")
        out[k] = v
    return out


def read_bounded_json(path: Path, label: str) -> tuple[Any, str]:
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise ApprovalContractError(f"{label} not found: {resolved}")
    with resolved.open("rb") as fh:
        raw = fh.read(MAX_CONTRACT_BYTES + 1)
    if len(raw) > MAX_CONTRACT_BYTES:
        raise ApprovalContractError(f"{label} exceeds {MAX_CONTRACT_BYTES // 1024} KiB")
    digest = hashlib.sha256(raw).hexdigest()
    try:
        parsed = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ApprovalContractError(f"invalid {label} JSON: {exc}") from None
    return parsed, digest


def compute_file_digest(path: Path, label: str = "file") -> str:
    _, digest = read_bounded_json(path, label)
    return digest


def _validate_subflow_target(path: Path, raw_target: str) -> str:
    target = raw_target.strip()
    if "$" in target or target.startswith(("{", "[", "*")):
        raise ValueError(f"{path.name}: launch-v1 requires a static flow path or block commands")
    if not target or Path(target).is_absolute() or target.startswith("~"):
        raise ValueError(
            f"{path.name}: sub-flow reference '{target}' must be a relative path inside the flow root directory"
        )
    return target


def extract_flow_reference_targets(path: Path, text: str):
    """Yield raw static sub-flow target strings from `.ad` (`include`) or Maestro YAML AST (`runFlow`)."""
    if path.suffix.lower() == ".ad":
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            match = re.fullmatch(r"include\s+(.+)", stripped)
            if match:
                raw = re.split(r"\s+#", match[1], maxsplit=1)[0].strip().strip("'\"")
                yield _validate_subflow_target(path, raw)
        return

    if _pyyaml is None:
        raise ValueError(f"{path.name}: PyYAML is required for AST-based Maestro runFlow verification")
    try:
        docs = list(_pyyaml.safe_load_all(text))
    except Exception as exc:
        raise ValueError(f"{path.name}: invalid YAML syntax (cannot safely inspect runFlow dependencies): {exc}") from None

    def walk(node: Any):
        if isinstance(node, dict):
            for k, v in node.items():
                if str(k) == "runFlow":
                    if isinstance(v, str):
                        yield _validate_subflow_target(path, v)
                    elif isinstance(v, dict):
                        if "file" in v:
                            file_val = v["file"]
                            if not isinstance(file_val, str):
                                raise ValueError(f"{path.name}: runFlow.file must be a static string path")
                            yield _validate_subflow_target(path, file_val)
                        # Also recurse into nested commands/hooks inside runFlow mapping
                        yield from walk(v)
                    elif v is None and ("file" in node or "commands" in node):
                        # Maestro 2-space YAML shorthand: `- runFlow:\n  file: helpers/sub.yaml`
                        if "file" in node:
                            file_val = node["file"]
                            if not isinstance(file_val, str):
                                raise ValueError(f"{path.name}: runFlow.file must be a static string path")
                            yield _validate_subflow_target(path, file_val)
                    else:
                        raise ValueError(f"{path.name}: unsupported runFlow value type")
                else:
                    yield from walk(v)
        elif isinstance(node, list):
            for item in node:
                yield from walk(item)

    for doc in docs:
        if doc is not None:
            yield from walk(doc)


def _resolve_contained_child(cur: Path, raw_target: str, root_dir: Path) -> Path:
    """Resolve `raw_target` relative to `cur.parent`, rejecting any intermediate traversal above `root_dir`."""
    try:
        rel_dir_parts = list(cur.parent.relative_to(root_dir).parts)
    except ValueError:
        raise ValueError(f"{cur.name}: flow file lies outside root directory {root_dir}") from None
    depth_parts = list(rel_dir_parts)
    for part in Path(raw_target).parts:
        if part in ("", "."):
            continue
        if part == "..":
            if not depth_parts:
                raise ValueError(
                    f"{cur.name}: sub-flow reference '{raw_target}' traverses outside the frozen flow root directory"
                )
            depth_parts.pop()
        else:
            depth_parts.append(part)
    resolved = (cur.parent / raw_target).resolve()
    if not resolved.is_relative_to(root_dir):
        raise ValueError(
            f"{cur.name}: sub-flow reference '{raw_target}' resolves outside the frozen flow root directory"
        )
    return resolved


def extract_flow_references(path: Path, text: str, *, root_dir: Path | None = None):
    """Single shared static sub-flow parser used by BOTH approval_contract and local_device."""
    resolved_path = path.expanduser().resolve()
    effective_root = (root_dir or resolved_path.parent).expanduser().resolve()
    for target in extract_flow_reference_targets(resolved_path, text):
        yield _resolve_contained_child(resolved_path, target, effective_root)


def collect_flow_bundle(flow_path: Path) -> tuple[dict[Path, bytes], str]:
    """Read a flow and all contained static local sub-flows once, returning `(path->raw_bytes, bundle_sha256)`."""
    root = flow_path.expanduser().resolve()
    root_dir = root.parent
    if not root.is_file():
        raise ApprovalContractError(f"flow file not found: {root}")
    raw_by_path: dict[Path, bytes] = {}
    digests: dict[Path, str] = {}

    def walk(cur: Path) -> None:
        if cur in raw_by_path:
            return
        if cur.suffix.lower() not in FLOW_SUFFIXES or not cur.is_file():
            raise ApprovalContractError(f"referenced flow not found or unsupported: {cur.name}")
        with cur.open("rb") as fh:
            raw = fh.read(MAX_FLOW_BYTES + 1)
        if len(raw) > MAX_FLOW_BYTES:
            raise ApprovalContractError(f"flow file exceeds {MAX_FLOW_BYTES // 1024} KiB: {cur}")
        raw_by_path[cur] = raw
        digests[cur] = hashlib.sha256(raw).hexdigest()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeError as exc:
            raise ApprovalContractError(f"flow file is not valid UTF-8: {cur.name}: {exc}") from None
        try:
            children = list(extract_flow_references(cur, text, root_dir=root_dir))
        except ValueError as exc:
            raise ApprovalContractError(str(exc)) from None
        for child in children:
            walk(child)

    walk(root)
    if len(digests) == 1:
        return raw_by_path, digests[root]
    ordered = [
        [str(p.relative_to(root_dir)), digests[p]]
        for p in sorted(digests)
    ]
    payload = json.dumps({"root": digests[root], "files": ordered}, separators=(",", ":"), sort_keys=True)
    return raw_by_path, hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compute_flow_bundle_digest(flow_path: Path) -> str:
    """Compute a deterministic SHA-256 digest over a flow file and all static local sub-flows."""
    _, digest = collect_flow_bundle(flow_path)
    return digest


def load_review_manifest(
    review_path: Path,
    *,
    cases_path: Path | None = None,
    expected_cases_digest: str | None = None,
) -> tuple[dict[str, Any], str]:
    doc, review_digest = read_bounded_json(review_path, "review manifest")
    if not isinstance(doc, dict) or doc.get("schema") != REVIEW_MANIFEST_SCHEMA:
        raise ApprovalContractError(f"review manifest schema must be '{REVIEW_MANIFEST_SCHEMA}'")
    cases_digest = str(doc.get("cases_digest") or "")
    if not DIGEST_RE.fullmatch(cases_digest):
        raise ApprovalContractError("review manifest cases_digest must be a 64-char sha256 hex digest")
    if expected_cases_digest is not None:
        if cases_digest != expected_cases_digest:
            raise ApprovalContractError(
                "review manifest cases_digest does not match current cases.json; re-run lint_cases.py and re-confirm"
            )
    elif cases_path is not None:
        actual_cases_digest = compute_file_digest(cases_path, "cases.json")
        if cases_digest != actual_cases_digest:
            raise ApprovalContractError(
                "review manifest cases_digest does not match current cases.json; re-run lint_cases.py and re-confirm"
            )
    global_blockers = doc.get("global_blockers") or []
    if not isinstance(global_blockers, list):
        raise ApprovalContractError("review manifest global_blockers must be a list")
    items = doc.get("items")
    if not isinstance(items, list) or not items:
        raise ApprovalContractError("review manifest items must be a non-empty list")
    by_id: dict[str, dict[str, Any]] = {}
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise ApprovalContractError(f"review manifest items[{idx}] must be an object")
        cid = str(item.get("case_id") or "")
        readiness = str(item.get("readiness") or "")
        route = str(item.get("route") or "")
        if not ID_RE.fullmatch(cid) or cid in by_id:
            raise ApprovalContractError(f"review manifest items[{idx}].case_id invalid or duplicate")
        if readiness not in ALLOWED_READINESS:
            raise ApprovalContractError(f"review manifest items[{idx}].readiness invalid: {readiness}")
        if route not in {"suite", "scenario", "manual"}:
            raise ApprovalContractError(f"review manifest items[{idx}].route invalid: {route}")
        by_id[cid] = item
    doc["_by_id"] = by_id
    return doc, review_digest


def _check_route_compatibility(cid: str, item_route: str, exec_route: str) -> None:
    if item_route == "manual":
        raise ApprovalContractError(f"case '{cid}' route is 'manual' and cannot run in automated execution")
    if item_route == "scenario" and exec_route != "scenario":
        raise ApprovalContractError(
            f"case '{cid}' is bound to route 'scenario' and MUST ONLY run via 'run-scenario' (refusing '{exec_route}')"
        )
    if item_route == "suite" and exec_route not in {"flow", "suite"}:
        raise ApprovalContractError(
            f"case '{cid}' is bound to route 'suite' and cannot run via '{exec_route}'"
        )


def verify_approval(
    approval_path: Path,
    *,
    requested_case_ids: list[str],
    route: str,
    cases_path: Path | None = None,
    review_path: Path | None = None,
    requested_flow_digests: dict[str, str] | None = None,
    scenario_sha256: str = "",
    bindings_sha256: str = "",
    scenario_bundle_sha256: str = "",
) -> dict[str, Any]:
    """Verify an approval receipt authorizes every requested case ID, route, and execution content digest."""
    if route not in ALLOWED_ROUTES:
        raise ApprovalContractError(f"unsupported execution route: {route}")
    if not requested_case_ids:
        raise ApprovalContractError("requested_case_ids must be non-empty")

    resolved_approval = approval_path.expanduser().resolve()
    doc, approval_digest = read_bounded_json(resolved_approval, "approval")
    if not isinstance(doc, dict) or doc.get("schema") != APPROVAL_SCHEMA:
        raise ApprovalContractError(f"approval schema must be '{APPROVAL_SCHEMA}'")
    approval_id = str(doc.get("approval_id") or "").strip()
    approved_by = str(doc.get("approved_by") or "").strip()
    cases_digest = str(doc.get("cases_digest") or "").strip()
    expected_review_digest = str(doc.get("review_digest") or "").strip()
    if not ID_RE.fullmatch(approval_id):
        raise ApprovalContractError("approval.approval_id must be a valid identifier")
    if not approved_by or len(approved_by) > 120:
        raise ApprovalContractError("approval.approved_by is required")
    if not DIGEST_RE.fullmatch(cases_digest):
        raise ApprovalContractError("approval.cases_digest must be a 64-char sha256 hex digest")
    if not DIGEST_RE.fullmatch(expected_review_digest):
        raise ApprovalContractError(
            "approval.review_digest is required (64-char sha256); generate receipts via approval_contract.py create"
        )

    expires_at = doc.get("expires_at")
    if expires_at is not None:
        if type(expires_at) is not int or expires_at <= int(time.time()):
            raise ApprovalContractError("approval receipt has expired; request fresh human confirmation")

    allowed_routes = doc.get("allowed_routes")
    if not isinstance(allowed_routes, list) or route not in allowed_routes:
        raise ApprovalContractError(f"approval does not authorize execution route '{route}'")

    selected = doc.get("selected_case_ids")
    if not isinstance(selected, list) or not selected or not all(isinstance(c, str) and ID_RE.fullmatch(c) for c in selected):
        raise ApprovalContractError("approval.selected_case_ids must be a non-empty list of valid case IDs")
    selected_set = set(selected)
    if len(selected_set) != len(selected):
        raise ApprovalContractError("approval.selected_case_ids contains duplicate IDs")

    unapproved = [cid for cid in requested_case_ids if cid not in selected_set]
    if unapproved:
        raise ApprovalContractError(
            f"case(s) {unapproved} are NOT in human-approved selected_case_ids; refusing execution"
        )

    # Resolve cases.json path (explicit arg or recorded in approval) and verify digest ONCE (no TOCTOU double-read)
    effective_cases_path = cases_path
    if effective_cases_path is None and doc.get("cases_path"):
        cand = Path(str(doc["cases_path"]))
        if not cand.is_absolute():
            cand = (resolved_approval.parent / cand).resolve()
        effective_cases_path = cand
    frozen_cases_doc: list[dict[str, Any]] | None = None
    verified_cases_digest: str | None = None
    if effective_cases_path is not None:
        parsed_cases, actual_cases_digest = read_bounded_json(effective_cases_path, "cases.json")
        if cases_digest != actual_cases_digest:
            raise ApprovalContractError(
                "cases.json changed after human approval (cases_digest mismatch); re-confirm revised cases first"
            )
        if not isinstance(parsed_cases, list):
            raise ApprovalContractError("cases.json root must be a JSON array")
        frozen_cases_doc = parsed_cases
        verified_cases_digest = actual_cases_digest

    # Resolve review-manifest.json (MANDATORY for formal execution verification)
    effective_review_path = review_path
    if effective_review_path is None and doc.get("review_manifest_path"):
        cand = Path(str(doc["review_manifest_path"]))
        if not cand.is_absolute():
            cand = (resolved_approval.parent / cand).resolve()
        effective_review_path = cand
    if effective_review_path is None:
        raise ApprovalContractError(
            "review-manifest.json is required to verify approval (missing --review and approval.review_manifest_path)"
        )

    review_doc, actual_review_digest = load_review_manifest(
        effective_review_path,
        expected_cases_digest=verified_cases_digest,
    )
    if review_doc["cases_digest"] != cases_digest:
        raise ApprovalContractError("approval.cases_digest does not match review manifest cases_digest")
    if expected_review_digest != actual_review_digest:
        raise ApprovalContractError(
            "review-manifest.json changed after approval (review_digest mismatch); re-confirm first"
        )
    if review_doc.get("global_blockers"):
        raise ApprovalContractError(
            f"review manifest has unresolved global blocker(s): {review_doc['global_blockers']}; refusing execution"
        )

    confirmed_pre = set(str(x) for x in (doc.get("confirmed_preconditions") or []) if isinstance(x, str))
    by_id = review_doc["_by_id"]
    for cid in requested_case_ids:
        item = by_id.get(cid)
        if item is None:
            raise ApprovalContractError(f"case '{cid}' missing from review manifest")
        readiness = item["readiness"]
        if readiness == "blocked":
            raise ApprovalContractError(
                f"case '{cid}' is marked BLOCKED in review manifest ({item.get('blockers')}); "
                "human selection cannot bypass hard execution blockers"
            )
        if readiness == "manual":
            raise ApprovalContractError(f"case '{cid}' is marked manual and cannot run in automated execution")
        if readiness == "needs_confirmation":
            missing_pre = [
                p["id"] for p in (item.get("preconditions") or [])
                if isinstance(p, dict) and p.get("id") not in confirmed_pre
            ]
            if missing_pre:
                raise ApprovalContractError(
                    f"case '{cid}' has unconfirmed precondition(s) {missing_pre}; "
                    "confirm required test account/data before executing"
                )
        # Bidirectional route enforcement!
        _check_route_compatibility(cid, str(item.get("route") or ""), route)

    # Verify exact execution content binding
    if route in {"flow", "suite"}:
        bound_flows = doc.get("case_flows")
        if not isinstance(bound_flows, dict) or not bound_flows:
            raise ApprovalContractError(
                "approval.case_flows content digest map is required for flow/suite execution; "
                "bind exact flow files via approval_contract.py create --flow-map/--suite/--flows-dir"
            )
        if not isinstance(requested_flow_digests, dict):
            raise ApprovalContractError("requested_flow_digests is required to verify flow/suite execution content")
        for cid in requested_case_ids:
            expected_fd = str(bound_flows.get(cid) or "").strip()
            actual_fd = str(requested_flow_digests.get(cid) or "").strip()
            if not DIGEST_RE.fullmatch(expected_fd):
                raise ApprovalContractError(f"approval.case_flows missing valid sha256 digest for case '{cid}'")
            if expected_fd != actual_fd:
                raise ApprovalContractError(
                    f"flow content for case '{cid}' changed or does not match approved digest; re-confirm first"
                )
    elif route == "scenario":
        bound_sc_sha = str(doc.get("scenario_sha256") or "").strip()
        bound_bind_sha = str(doc.get("bindings_sha256") or "").strip()
        bound_bundle_sha = str(doc.get("scenario_bundle_sha256") or "").strip()
        if not (
            DIGEST_RE.fullmatch(bound_sc_sha)
            and DIGEST_RE.fullmatch(bound_bind_sha)
            and DIGEST_RE.fullmatch(bound_bundle_sha)
        ):
            raise ApprovalContractError(
                "scenario approval must bind scenario_sha256, bindings_sha256, and scenario_bundle_sha256 "
                "(create via approval_contract.py create --scenario <scenario.json> --bindings <bindings.local.json>)"
            )
        if not scenario_sha256 or bound_sc_sha != scenario_sha256:
            raise ApprovalContractError(
                "scenario.json changed after human approval (scenario_sha256 mismatch); re-confirm scenario first"
            )
        if not bindings_sha256 or bound_bind_sha != bindings_sha256:
            raise ApprovalContractError(
                "bindings.local.json changed after human approval (bindings_sha256 mismatch); re-confirm scenario first"
            )
        if not scenario_bundle_sha256 or bound_bundle_sha != scenario_bundle_sha256:
            raise ApprovalContractError(
                "scenario stage YAML/probe flow changed after human approval (scenario_bundle_sha256 mismatch); re-confirm scenario first"
            )

    return {
        "approval_id": approval_id,
        "approved_by": approved_by,
        "approval_digest": approval_digest,
        "cases_digest": cases_digest,
        "review_digest": actual_review_digest,
        "approved_case_ids": list(selected),
        "selected_case_ids": list(selected),
        "requested_case_ids": list(requested_case_ids),
        "confirmed_preconditions": sorted(confirmed_pre),
        "cases_doc": frozen_cases_doc,
    }


def create_approval_receipt(
    *,
    cases_path: Path,
    review_path: Path,
    selected_case_ids: list[str],
    approved_by: str,
    allowed_routes: list[str],
    confirmed_preconditions: list[str] | None = None,
    flow_map: dict[str, Path] | None = None,
    scenario_path: Path | None = None,
    bindings_path: Path | None = None,
    forbidden_binding_roots: tuple[Path, ...] = (),
    require_private_bindings: bool = True,
    ttl_seconds: int = 86400,
) -> dict[str, Any]:
    """Create a normalized `mobile-approval-v1` receipt bound to exact cases, review, routes, and execution content."""
    if not selected_case_ids:
        raise ApprovalContractError("selected_case_ids must be non-empty")
    if len(set(selected_case_ids)) != len(selected_case_ids):
        raise ApprovalContractError("selected_case_ids contains duplicate IDs")
    if not allowed_routes or not set(allowed_routes).issubset(ALLOWED_ROUTES):
        raise ApprovalContractError(f"allowed_routes must be a non-empty subset of {sorted(ALLOWED_ROUTES)}")

    resolved_cases = cases_path.expanduser().resolve()
    resolved_review = review_path.expanduser().resolve()
    _, cases_digest = read_bounded_json(resolved_cases, "cases.json")
    review_doc, review_digest = load_review_manifest(resolved_review, expected_cases_digest=cases_digest)
    if review_doc.get("global_blockers"):
        raise ApprovalContractError(
            f"cannot create approval while review manifest has unresolved global blocker(s): {review_doc['global_blockers']}"
        )
    by_id = review_doc["_by_id"]

    confirmed_set = set(confirmed_preconditions or [])
    route_set = set(allowed_routes)
    selected_suite_ids: list[str] = []
    selected_scenario_ids: list[str] = []

    for cid in selected_case_ids:
        item = by_id.get(cid)
        if item is None:
            raise ApprovalContractError(f"selected case '{cid}' does not exist in review manifest")
        if item["readiness"] == "blocked":
            raise ApprovalContractError(f"cannot approve blocked case '{cid}' ({item.get('blockers')})")
        if item["readiness"] == "manual":
            raise ApprovalContractError(f"cannot approve manual case '{cid}' for automated execution")
        if item["readiness"] == "needs_confirmation":
            missing_pre = [p["id"] for p in (item.get("preconditions") or []) if p.get("id") not in confirmed_set]
            if missing_pre:
                raise ApprovalContractError(
                    f"case '{cid}' requires confirming precondition(s) {missing_pre} via --confirm-precondition"
                )
        item_route = str(item.get("route") or "")
        if item_route == "scenario":
            if "scenario" not in route_set:
                raise ApprovalContractError(
                    f"case '{cid}' has route='scenario' in review manifest; allowed_routes must include 'scenario'"
                )
            selected_scenario_ids.append(cid)
        elif item_route == "suite":
            if not (route_set & {"flow", "suite"}):
                raise ApprovalContractError(
                    f"case '{cid}' has route='suite' in review manifest; allowed_routes must include 'flow' or 'suite'"
                )
            selected_suite_ids.append(cid)
        else:
            raise ApprovalContractError(f"cannot approve case '{cid}' with route '{item_route}'")

    if selected_suite_ids and not (route_set & {"flow", "suite"}):
        raise ApprovalContractError("suite cases selected without flow/suite route")
    if "scenario" in route_set and not selected_scenario_ids:
        raise ApprovalContractError("allowed_routes includes 'scenario' but no selected case has route='scenario'")
    if (route_set & {"flow", "suite"}) and not selected_suite_ids:
        raise ApprovalContractError("allowed_routes includes 'flow'/'suite' but no selected case has route='suite'")

    case_flows: dict[str, str] = {}
    if selected_suite_ids:
        fmap = flow_map or {}
        for cid in selected_suite_ids:
            if cid not in fmap:
                raise ApprovalContractError(
                    f"case '{cid}' requires an explicit approved flow binding (--flow-map {cid}=<path>, --suite, or --flows-dir)"
                )
            case_flows[cid] = compute_flow_bundle_digest(fmap[cid])

    scenario_sha = ""
    bindings_sha = ""
    bundle_sha = ""
    stage_digests: dict[str, str] = {}
    if selected_scenario_ids:
        if scenario_path is None or bindings_path is None:
            raise ApprovalContractError(
                "approving scenario case(s) requires both --scenario <scenario.json> and --bindings <bindings.local.json>"
            )
        from scenario_contract import ScenarioContractError, load_and_validate_scenario

        try:
            compiled = load_and_validate_scenario(
                scenario_path,
                bindings_path=bindings_path,
                forbidden_binding_roots=forbidden_binding_roots,
                require_private_bindings=require_private_bindings,
            )
        except ScenarioContractError as exc:
            raise ApprovalContractError(f"scenario validation failed during approval creation: {exc}") from None
        if compiled.case_id not in selected_scenario_ids:
            raise ApprovalContractError(
                f"scenario case_id '{compiled.case_id}' is not among selected scenario case IDs {selected_scenario_ids}"
            )
        if len(selected_scenario_ids) != 1:
            raise ApprovalContractError("each scenario approval receipt binds exactly one scenario case in v1.3.0")
        scenario_sha = compiled.scenario_sha256
        bindings_sha = compiled.bindings_sha256
        bundle_sha = compiled.bundle_sha256
        stage_digests = dict(compiled.stage_digests)

    now = int(time.time())
    receipt: dict[str, Any] = {
        "schema": APPROVAL_SCHEMA,
        "approval_id": f"appr-{uuid4().hex[:16]}",
        "approved_by": approved_by.strip(),
        "approved_at": now,
        "expires_at": now + max(60, int(ttl_seconds)),
        "cases_path": str(resolved_cases),
        "cases_digest": cases_digest,
        "review_digest": review_digest,
        "review_manifest_path": str(resolved_review),
        "selected_case_ids": list(selected_case_ids),
        "confirmed_preconditions": sorted(confirmed_set),
        "allowed_routes": list(allowed_routes),
    }
    if case_flows:
        receipt["case_flows"] = case_flows
    if scenario_sha:
        receipt["scenario_sha256"] = scenario_sha
        receipt["bindings_sha256"] = bindings_sha
        receipt["scenario_bundle_sha256"] = bundle_sha
        receipt["scenario_stage_digests"] = stage_digests
    return receipt


def _collect_flow_map_from_cli(args: argparse.Namespace) -> dict[str, Path]:
    fmap: dict[str, Path] = {}
    if args.suite:
        raw = json.loads(Path(args.suite).expanduser().read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            raise ApprovalContractError("--suite expects a JSON array")
        for idx, entry in enumerate(raw):
            if not isinstance(entry, dict) or not isinstance(entry.get("flow"), str):
                raise ApprovalContractError(f"--suite[{idx}] missing flow path")
            cid = str(entry.get("id") or f"TC-{idx+1:03d}")
            fmap[cid] = Path(entry["flow"])
    if args.flows_dir:
        paths = Path(args.flows_dir).expanduser().iterdir()
        flows = sorted(p for p in paths if p.suffix.lower() in {".ad", ".yaml", ".yml"} and p.is_file())
        for idx, fpath in enumerate(flows):
            cid = re.sub(r"[^A-Za-z0-9_-]", "-", fpath.stem).lstrip("-_")[:64] or f"TC-{idx+1:03d}"
            fmap[cid] = fpath
    for mapping in args.flow_map or []:
        if "=" not in mapping:
            raise ApprovalContractError(f"--flow-map '{mapping}' must be in CASE_ID=PATH format")
        cid, fpath_str = mapping.split("=", 1)
        fmap[cid.strip()] = Path(fpath_str.strip())
    return fmap


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_create = sub.add_parser("create", help="Create a mobile-approval-v1 receipt after human confirmation")
    p_create.add_argument("--cases", type=Path, required=True)
    p_create.add_argument("--review", type=Path, required=True)
    p_create.add_argument("--select", required=True, help="Comma-separated human-approved case IDs")
    p_create.add_argument("--approved-by", required=True, help="Human reviewer identifier")
    p_create.add_argument("--routes", default="flow,suite", help="Comma-separated allowed routes (flow,suite,scenario)")
    p_create.add_argument("--confirm-precondition", action="append", default=[], help="Confirmed precondition ID (repeatable)")
    p_create.add_argument("--flow-map", action="append", default=[], help="Bind approved flow content as CASE_ID=PATH (repeatable)")
    p_create.add_argument("--suite", type=Path, default=None, help="Bind approved flow content from suite.json")
    p_create.add_argument("--flows-dir", type=Path, default=None, help="Bind approved flow content from flows directory")
    p_create.add_argument("--scenario", type=Path, default=None)
    p_create.add_argument("--bindings", type=Path, default=None)
    p_create.add_argument("--ttl-seconds", type=int, default=86400)
    p_create.add_argument("--out", type=Path, required=True)

    args = parser.parse_args()
    try:
        selected = [c.strip() for c in args.select.split(",") if c.strip()]
        routes = [r.strip() for r in args.routes.split(",") if r.strip()]
        fmap = _collect_flow_map_from_cli(args)
        receipt = create_approval_receipt(
            cases_path=args.cases,
            review_path=args.review,
            selected_case_ids=selected,
            approved_by=args.approved_by,
            allowed_routes=routes,
            confirmed_preconditions=args.confirm_precondition,
            flow_map=fmap,
            scenario_path=args.scenario,
            bindings_path=args.bindings,
            ttl_seconds=args.ttl_seconds,
        )
        args.out.expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
        args.out.expanduser().resolve().write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"ok": True, "approval_path": str(args.out.expanduser().resolve()), "approval_id": receipt["approval_id"]}, ensure_ascii=False))
        return 0
    except ApprovalContractError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
