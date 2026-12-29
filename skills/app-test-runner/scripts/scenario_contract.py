#!/usr/bin/env python3
"""Contract validator, payment-policy guard, and AST-safe YAML renderer for scenario-v1.

Hardened v1.3.0 MVP cross-device multi-account transaction safety rules:
- Strictly 2 distinct roles (initiator & responder) across 4 device forms (16 ordered pairs)
- `peer_trade` completeness: both roles must execute controlled write_once stages linked by
  an exported unique correlation variable plus terminal state assertion (no empty observe pass)
- `ios_iap_sandbox` statically limited to `ios-physical` (and runtime-disabled in v1.3.0 MVP)
- Pre-logged-in account bindings outside repo/plugin dirs with private `0600` permissions and
  zero plaintext passwords/secrets; scenarios CANNOT override expected account identity
- Strict PyYAML duplicate-key-rejecting parser: Header allowlist (`appId`, `name` only — bans
  `onFlowStart`/`onFlowComplete` hooks), per-`effect` command allowlists (`observe` strictly
  read-only; `write_once` bans `repeat`/`retry`/`doubleTapOn`/`openLink`/`launchApp`/`clearState`)
- Explicit `stage.inputs` symbol table shared verbatim between static checks, wait_until, and runtime
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import yaml as _pyyaml
except ImportError:  # pragma: no cover
    _pyyaml = None


SCENARIO_SCHEMA = "scenario-v1"
STAGE_MARKER = "mobile-app-agent: scenario-stage-v1"
MAX_SCENARIO_BYTES = 256 * 1024
MAX_BINDINGS_BYTES = 128 * 1024
MAX_STAGE_YAML_BYTES = 64 * 1024
MAX_STAGES = 20

IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
VAR_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z0-9_.-]+)\}")
APP_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{1,127}$")
ELEMENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{1,127}$")

DEVICE_KINDS = {
    "android-physical": "android",
    "android-emulator": "android",
    "ios-physical": "ios",
    "ios-simulator": "ios",
}

ALLOWED_ENVIRONMENTS = {"sandbox", "staging", "test", "qa", "dev"}
FORBIDDEN_ENVIRONMENTS = {"prod", "production", "release", "live", "online"}
ALLOWED_SCENARIO_TYPES = {"peer_trade"}
ALLOWED_EXECUTION_MODES = {"multi_device", "single_device_switch"}
ALLOWED_EFFECTS = {"observe", "navigate", "write_once", "switch_account"}
ALLOWED_WAIT_MODES = {"passive_observe", "active_refresh"}
ALLOWED_REFRESH_ACTIONS = {"pull_to_refresh", "tap_refresh_id"}
SWITCH_BUILTIN_VARS = {"login_identifier", "login_secret"}
ENV_VAR_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")

ALLOWED_YAML_HEADER_KEYS = {"appId", "name"}

OBSERVE_ALLOWED_COMMANDS = {
    "assertVisible",
    "assertNotVisible",
    "extendedWaitUntil",
    "scroll",
    "scrollUntilVisible",
    "waitForAnimationToEnd",
}

NAVIGATE_ALLOWED_COMMANDS = OBSERVE_ALLOWED_COMMANDS | {
    "tapOn",
    "hideKeyboard",
    "back",
}

WRITE_ONCE_ALLOWED_COMMANDS = {
    "tapOn",
    "inputText",
    "eraseText",
    "hideKeyboard",
    "back",
    "scroll",
    "scrollUntilVisible",
    "extendedWaitUntil",
    "waitForAnimationToEnd",
    "assertVisible",
    "assertNotVisible",
}

SWITCH_ACCOUNT_ALLOWED_COMMANDS = WRITE_ONCE_ALLOWED_COMMANDS | {"back"}

WRITE_INTERACTION_COMMANDS = {"tapOn", "inputText"}

ALLOWED_SUBSTITUTION_COMMANDS = {
    "tapOn",
    "assertVisible",
    "assertNotVisible",
    "inputText",
    "extendedWaitUntil",
    "scrollUntilVisible",
}

FORBIDDEN_WRITE_ONCE_FIELDS = {
    "retryTapIfNoChange",
    "repeat",
    "maxRetries",
    "retry",
}

FORBIDDEN_BINDING_SECRET_KEYS = {
    "password",
    "passwd",
    "pwd",
    "secret",
    "token",
    "access_token",
    "refresh_token",
    "cookie",
    "private_key",
    "passcode",
    "pin",
    "otp",
    "apple_password",
}

STORE_PAYMENT_TEXT_RE = re.compile(
    r"App\s*Store|Apple\s*Pay|Google\s*Play|微信支付|支付宝|真实支付|内购扣款|StoreKit|in[-_ ]?app[-_ ]?purchase",
    re.IGNORECASE,
)

SENSITIVE_REDACT_PATTERNS = [
    (re.compile(r"\bBearer\s+[^\s,'\"<>]+", re.IGNORECASE), "Bearer [redacted]"),
    (
        re.compile(
            r"\b(authorization|(?:api|access|refresh)[ _-]?key|token|password|passwd|secret|cookie|otp|passcode)\s*([:=])\s*"
            r"(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)",
            re.IGNORECASE,
        ),
        r"\1\2[redacted]",
    ),
]


class ScenarioContractError(ValueError):
    """Raised when a scenario, bindings file, or stage flow violates v1.3.0 safety contracts."""


def is_scenario_stage_flow(text: str, *, strict_header: bool = False) -> bool:
    """Return True if a flow carries the dedicated scenario-stage-v1 guard marker."""
    if not text:
        return False
    if strict_header:
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            return stripped == f"# {STAGE_MARKER}"
        return False
    return STAGE_MARKER in text


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def redact_text(text: str, extra_secrets: tuple[str, ...] = ()) -> str:
    result = str(text or "")
    for secret in extra_secrets:
        if secret and len(secret) >= 3:
            result = result.replace(secret, "[redacted]")
    for pattern, repl in SENSITIVE_REDACT_PATTERNS:
        result = pattern.sub(repl, result)
    return result


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in pairs:
        if key in out:
            raise ScenarioContractError(f"duplicate JSON field: {key}")
        out[key] = val
    return out


def _read_bounded_json(path: Path, max_bytes: int, label: str) -> tuple[dict[str, Any], str]:
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise ScenarioContractError(f"{label} file not found: {resolved}")
    with resolved.open("rb") as fh:
        raw = fh.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ScenarioContractError(f"{label} exceeds {max_bytes // 1024} KiB limit")
    digest = sha256_bytes(raw)
    try:
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ScenarioContractError(f"invalid {label} JSON: {exc}") from None
    if not isinstance(doc, dict):
        raise ScenarioContractError(f"{label} must be a JSON object")
    return doc, digest


def _read_bounded_text(path: Path, max_bytes: int, label: str) -> tuple[str, str]:
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise ScenarioContractError(f"{label} file not found: {resolved}")
    with resolved.open("rb") as fh:
        raw = fh.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ScenarioContractError(f"{label} exceeds {max_bytes // 1024} KiB limit")
    digest = sha256_bytes(raw)
    try:
        return raw.decode("utf-8"), digest
    except UnicodeError as exc:
        raise ScenarioContractError(f"{label} must be valid UTF-8: {exc}") from None


def _check_no_secret_keys(obj: Any, path: str) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            lowered = str(k).strip().lower()
            if lowered in FORBIDDEN_BINDING_SECRET_KEYS:
                raise ScenarioContractError(
                    f"{path}.{k}: plaintext credentials/passwords are forbidden in v1.3.0 MVP bindings; "
                    "pre-login test accounts on devices instead"
                )
            _check_no_secret_keys(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _check_no_secret_keys(item, f"{path}[{idx}]")


def load_bindings(
    path: Path,
    *,
    forbidden_roots: tuple[Path, ...] = (),
    require_private_perms: bool = True,
) -> dict[str, Any]:
    """Load and validate `~/.config/mobile-app-agent/bindings.local.json`."""
    resolved = path.expanduser().resolve()
    for root in forbidden_roots:
        resolved_root = root.expanduser().resolve()
        if resolved.is_relative_to(resolved_root):
            raise ScenarioContractError(
                f"bindings file must live outside repository/plugin directory ({resolved_root}); "
                "store it under ~/.config/mobile-app-agent/bindings.local.json with chmod 600"
            )

    if not resolved.is_file():
        raise ScenarioContractError(f"bindings file not found: {resolved}")
    st = resolved.stat()
    if require_private_perms and (st.st_mode & 0o077):
        raise ScenarioContractError(
            f"bindings file '{resolved}' has overly broad permissions ({oct(stat.S_IMODE(st.st_mode))}); "
            "run `chmod 600` before running scenarios"
        )

    doc, bindings_sha = _read_bounded_json(resolved, MAX_BINDINGS_BYTES, "bindings")
    _check_no_secret_keys(doc, "bindings")

    raw_devices = doc.get("devices")
    raw_accounts = doc.get("accounts")
    if not isinstance(raw_devices, dict) or not raw_devices:
        raise ScenarioContractError("bindings.devices must be a non-empty object")
    if not isinstance(raw_accounts, dict) or not raw_accounts:
        raise ScenarioContractError("bindings.accounts must be a non-empty object")

    devices: dict[str, dict[str, Any]] = {}
    for ref, entry in raw_devices.items():
        if not IDENTIFIER_RE.fullmatch(str(ref)) or not isinstance(entry, dict):
            raise ScenarioContractError(f"bindings.devices.{ref} must be an object with valid ref name")
        if entry.get("wda_url"):
            raise ScenarioContractError(
                f"bindings.devices.{ref}.wda_url is forbidden in scenario mode; "
                "v1.3.0 uses the unified agent-device path with verified device ownership"
            )
        platform = str(entry.get("platform") or "").strip().lower()
        device_kind = str(entry.get("device_kind") or "").strip().lower()
        serial = str(entry.get("serial") or "").strip()
        if device_kind not in DEVICE_KINDS:
            raise ScenarioContractError(
                f"bindings.devices.{ref}.device_kind must be one of {sorted(DEVICE_KINDS)}"
            )
        if platform and platform != DEVICE_KINDS[device_kind]:
            raise ScenarioContractError(
                f"bindings.devices.{ref}: platform '{platform}' conflicts with device_kind '{device_kind}'"
            )
        platform = DEVICE_KINDS[device_kind]
        if not serial or not IDENTIFIER_RE.fullmatch(serial):
            raise ScenarioContractError(f"bindings.devices.{ref}.serial must be a valid device serial/UDID")
        devices[str(ref)] = {
            "device_ref": str(ref),
            "platform": platform,
            "device_kind": device_kind,
            "serial": serial,
            "label": str(entry.get("label") or f"{ref} ({device_kind})").strip()[:120],
        }

    accounts: dict[str, dict[str, Any]] = {}
    for ref, entry in raw_accounts.items():
        if not IDENTIFIER_RE.fullmatch(str(ref)) or not isinstance(entry, dict):
            raise ScenarioContractError(f"bindings.accounts.{ref} must be an object with valid ref name")
        account_id = str(entry.get("account_id") or "").strip()
        environment = str(entry.get("environment") or "").strip().lower()
        if not account_id or len(account_id) > 128:
            raise ScenarioContractError(f"bindings.accounts.{ref}.account_id is required")
        if environment in FORBIDDEN_ENVIRONMENTS or environment not in ALLOWED_ENVIRONMENTS:
            raise ScenarioContractError(
                f"bindings.accounts.{ref}.environment must be a test/sandbox environment "
                f"({sorted(ALLOWED_ENVIRONMENTS)}), never production"
            )
        login_identifier = str(entry.get("login_identifier") or "").strip()[:128]
        login_secret_env = str(entry.get("login_secret_env") or "").strip()
        if login_secret_env and not ENV_VAR_NAME_RE.fullmatch(login_secret_env):
            raise ScenarioContractError(
                f"bindings.accounts.{ref}.login_secret_env must be an uppercase env var name (e.g. POKEHUB_TEST_PWD), never a plaintext password"
            )
        accounts[str(ref)] = {
            "account_ref": str(ref),
            "account_id": account_id,
            "display_label": str(entry.get("display_label") or account_id).strip()[:120],
            "environment": environment,
            "tenant": str(entry.get("tenant") or "").strip()[:64],
            "expected_id_text": str(entry.get("expected_id_text") or account_id).strip()[:128],
            "login_identifier": login_identifier,
            "login_secret_env": login_secret_env,
        }

    return {
        "path": str(resolved),
        "sha256": bindings_sha,
        "devices": devices,
        "accounts": accounts,
    }


def _make_strict_yaml_loader():
    if _pyyaml is None:
        raise ScenarioContractError(
            "PyYAML is required for strict scenario-v1 YAML parsing and AST safety checks; install pyyaml"
        )

    class _StrictSafeLoader(_pyyaml.SafeLoader):
        pass

    def _construct_mapping(loader, node, deep=False):
        mapping = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            if key in mapping:
                raise ScenarioContractError(f"duplicate YAML key: {key}")
            mapping[key] = loader.construct_object(value_node, deep=deep)
        return mapping

    _StrictSafeLoader.add_constructor(
        _pyyaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
        _construct_mapping,
    )
    return _StrictSafeLoader


def parse_maestro_yaml_documents(text: str) -> tuple[dict[str, Any], list[Any]]:
    """Strictly parse a Maestro YAML flow into `(header_dict, steps_list)` using PyYAML SafeLoader."""
    if not text or not text.strip():
        raise ScenarioContractError("stage YAML is empty")
    if len(text.encode("utf-8")) > MAX_STAGE_YAML_BYTES:
        raise ScenarioContractError(f"stage YAML exceeds {MAX_STAGE_YAML_BYTES // 1024} KiB")
    loader_cls = _make_strict_yaml_loader()
    try:
        docs = list(_pyyaml.load_all(text, Loader=loader_cls))
    except ScenarioContractError:
        raise
    except Exception as exc:
        raise ScenarioContractError(f"invalid stage YAML syntax: {exc}") from None
    docs = [d for d in docs if d is not None]
    if len(docs) == 2 and isinstance(docs[0], dict) and isinstance(docs[1], list):
        return docs[0], docs[1]
    if len(docs) == 1 and isinstance(docs[0], list):
        return {}, docs[0]
    raise ScenarioContractError("stage YAML must contain Maestro header + '---' + command list")


def dump_maestro_yaml_documents(header: dict[str, Any], steps: list[Any], *, marker: bool = True) -> str:
    if _pyyaml is None:
        raise ScenarioContractError("PyYAML is required to render scenario-v1 YAML")
    prefix = f"# {STAGE_MARKER}\n" if marker else ""
    hdr = _pyyaml.safe_dump(header, allow_unicode=True, sort_keys=False).strip() if header else ""
    body = _pyyaml.safe_dump(steps, allow_unicode=True, sort_keys=False).strip()
    return f"{prefix}{hdr}\n---\n{body}\n" if hdr else f"{prefix}{body}\n"


def _audit_header(header: dict[str, Any], *, expected_app_id: str, stage_id: str) -> None:
    for key in header:
        if str(key) not in ALLOWED_YAML_HEADER_KEYS:
            raise ScenarioContractError(
                f"stage '{stage_id}': header key '{key}' is forbidden in scenario-v1 "
                f"(hooks like onFlowStart/onFlowComplete/env are disallowed; allowed: {sorted(ALLOWED_YAML_HEADER_KEYS)})"
            )
    if header.get("appId") is not None and str(header["appId"]) != expected_app_id:
        raise ScenarioContractError(
            f"stage '{stage_id}': YAML appId '{header['appId']}' does not match role app_id '{expected_app_id}'"
        )


def _walk_yaml_for_audit(
    steps: list[Any],
    *,
    effect: str,
    payment_mode: str,
    stage_id: str,
) -> tuple[set[str], set[str]]:
    if not steps:
        raise ScenarioContractError(f"stage '{stage_id}': flow must contain at least one Maestro command")
    if effect == "observe":
        allowed_cmds = OBSERVE_ALLOWED_COMMANDS
    elif effect == "navigate":
        allowed_cmds = NAVIGATE_ALLOWED_COMMANDS
    elif effect == "switch_account":
        allowed_cmds = SWITCH_ACCOUNT_ALLOWED_COMMANDS
    else:
        allowed_cmds = WRITE_ONCE_ALLOWED_COMMANDS
    placeholders: set[str] = set()
    commands_seen: set[str] = set()

    def scan_node(node: Any, cmd_name: str, allow_placeholders: bool) -> None:
        if isinstance(node, str):
            found = PLACEHOLDER_RE.findall(node)
            if found and not allow_placeholders:
                raise ScenarioContractError(
                    f"stage '{stage_id}': placeholder(s) {found} not allowed in command '{cmd_name}'"
                )
            placeholders.update(found)
            if payment_mode == "none" and STORE_PAYMENT_TEXT_RE.search(node):
                raise ScenarioContractError(
                    f"stage '{stage_id}': store/real payment text detected in flow under payment_policy=none"
                )
        elif isinstance(node, dict):
            for k, v in node.items():
                key_str = str(k)
                if key_str == "clearState" or key_str == "clearKeychain":
                    raise ScenarioContractError(f"stage '{stage_id}': '{key_str}' is forbidden")
                if effect == "write_once" and key_str in FORBIDDEN_WRITE_ONCE_FIELDS:
                    raise ScenarioContractError(
                        f"stage '{stage_id}': field '{key_str}' is forbidden in write_once stages to prevent double submit"
                    )
                if effect == "write_once" and key_str == "optional" and str(v).lower() == "true":
                    raise ScenarioContractError(
                        f"stage '{stage_id}': optional: true is forbidden inside write_once stages"
                    )
                scan_node(v, cmd_name, allow_placeholders)
        elif isinstance(node, list):
            for item in node:
                scan_node(item, cmd_name, allow_placeholders)

    for idx, step in enumerate(steps):
        if isinstance(step, str):
            cmd_name = step.strip()
            if PLACEHOLDER_RE.search(cmd_name):
                raise ScenarioContractError(
                    f"stage '{stage_id}' step[{idx}]: placeholders cannot be used as command names"
                )
            if cmd_name not in allowed_cmds:
                raise ScenarioContractError(
                    f"stage '{stage_id}' step[{idx}]: command '{cmd_name}' is not permitted in effect='{effect}' stage"
                )
            commands_seen.add(cmd_name)
        elif isinstance(step, dict):
            if len(step) != 1:
                raise ScenarioContractError(f"stage '{stage_id}' step[{idx}]: Maestro step must have one command key")
            cmd, val = next(iter(step.items()))
            cmd_name = str(cmd)
            if PLACEHOLDER_RE.search(cmd_name):
                raise ScenarioContractError(
                    f"stage '{stage_id}' step[{idx}]: placeholders cannot be used in command names"
                )
            if cmd_name not in allowed_cmds:
                raise ScenarioContractError(
                    f"stage '{stage_id}' step[{idx}]: command '{cmd_name}' is not permitted in effect='{effect}' stage"
                )
            commands_seen.add(cmd_name)
            scan_node(val, cmd_name, cmd_name in ALLOWED_SUBSTITUTION_COMMANDS)
        else:
            raise ScenarioContractError(f"stage '{stage_id}' step[{idx}]: unsupported Maestro step type")

    if effect in {"write_once", "switch_account"} and not (commands_seen & WRITE_INTERACTION_COMMANDS):
        kind_desc = "assert-only pseudo-write flows are forbidden" if effect == "write_once" else "assert-only switch flows are forbidden"
        raise ScenarioContractError(
            f"stage '{stage_id}': {effect} stage must contain at least one UI action "
            f"({sorted(WRITE_INTERACTION_COMMANDS)}); {kind_desc}"
        )

    return placeholders, commands_seen


def render_stage_yaml(
    text: str,
    variables: dict[str, str],
    *,
    allowed_vars: set[str],
    expected_app_id: str,
    effect: str,
    payment_mode: str,
    stage_id: str,
) -> str:
    """AST-level scalar-only `${var}` replacement for a validated scenario stage YAML."""
    header, steps = parse_maestro_yaml_documents(text)
    _audit_header(header, expected_app_id=expected_app_id, stage_id=stage_id)
    header["appId"] = expected_app_id

    used, _ = _walk_yaml_for_audit(steps, effect=effect, payment_mode=payment_mode, stage_id=stage_id)
    undeclared = used - allowed_vars
    if undeclared:
        raise ScenarioContractError(
            f"stage '{stage_id}': undeclared variable placeholder(s) {sorted(undeclared)} in YAML"
        )
    missing = [v for v in sorted(used) if v not in variables or not str(variables[v])]
    if missing:
        raise ScenarioContractError(f"stage '{stage_id}': missing runtime value(s) for {missing}")

    def substitute(node: Any) -> Any:
        if isinstance(node, str):
            def repl(m: re.Match) -> str:
                name = m.group(1)
                if name not in allowed_vars or name not in variables:
                    raise ScenarioContractError(f"stage '{stage_id}': unresolved placeholder '${{{name}}}'")
                return str(variables[name])

            rendered = PLACEHOLDER_RE.sub(repl, node)
            if PLACEHOLDER_RE.search(rendered):
                raise ScenarioContractError(f"stage '{stage_id}': nested/unresolved placeholder detected after substitution")
            return rendered
        if isinstance(node, dict):
            return {k: substitute(v) for k, v in node.items()}
        if isinstance(node, list):
            return [substitute(item) for item in node]
        return node

    rendered_steps = substitute(steps)
    return dump_maestro_yaml_documents(header, rendered_steps, marker=True)


@dataclass
class CompiledStage:
    id: str
    role: str
    effect: str
    flow_path: Path | None
    flow_text: str
    flow_sha256: str
    inputs: dict[str, str]
    exports: dict[str, dict[str, Any]]
    wait_until: dict[str, Any] | None
    pre_submit_check: dict[str, Any] | None
    assert_spec: dict[str, Any] | None


@dataclass
class CompiledScenario:
    schema: str
    scenario_type: str
    id: str
    case_id: str
    title: str
    project_id: str
    requirement_id: str
    environment: str
    scenario_path: Path
    scenario_sha256: str
    bindings_sha256: str
    bundle_sha256: str
    stage_digests: dict[str, str]
    roles: dict[str, dict[str, Any]]
    stages: list[CompiledStage]
    execution_mode: str = "multi_device"
    restores_initial_role: bool = False


def _validate_payment_policy(policy: Any, *, role_name: str, platform: str, device_kind: str) -> dict[str, Any]:
    if policy is None:
        return {"mode": "none", "allowed_product_ids": [], "max_purchases": 0, "require_environment_proof": False}
    if not isinstance(policy, dict):
        raise ScenarioContractError(f"roles.{role_name}.payment_policy must be an object")
    mode = str(policy.get("mode") or "none").strip().lower()
    if mode == "none":
        return {"mode": "none", "allowed_product_ids": [], "max_purchases": 0, "require_environment_proof": False}
    if mode == "ios_iap_sandbox":
        if platform != "ios" or device_kind != "ios-physical":
            raise ScenarioContractError(
                f"roles.{role_name}.payment_policy.mode='ios_iap_sandbox' is ONLY permitted on ios-physical "
                f"(got platform={platform}, device_kind={device_kind or 'unspecified'}); "
                "Apple Simulator cannot use App Store Sandbox and Android does not support sandbox billing"
            )
        products = policy.get("allowed_product_ids")
        if not isinstance(products, list) or not products or not all(isinstance(p, str) and p.strip() for p in products):
            raise ScenarioContractError(
                f"roles.{role_name}.payment_policy.allowed_product_ids must be a non-empty list of product IDs"
            )
        max_purchases = policy.get("max_purchases", 1)
        if type(max_purchases) is not int or max_purchases != 1:
            raise ScenarioContractError(
                f"roles.{role_name}.payment_policy.max_purchases must be exactly 1 in v1.3.0 MVP"
            )
        if policy.get("require_environment_proof", True) is not True:
            raise ScenarioContractError(
                f"roles.{role_name}.payment_policy.require_environment_proof must be true"
            )
        return {
            "mode": "ios_iap_sandbox",
            "allowed_product_ids": [p.strip() for p in products],
            "max_purchases": 1,
            "require_environment_proof": True,
        }
    raise ScenarioContractError(
        f"roles.{role_name}.payment_policy.mode '{mode}' is forbidden (only 'none' or ios-physical 'ios_iap_sandbox' allowed)"
    )


def _validate_wait_until(wait: Any, *, stage_id: str, declared_inputs: set[str]) -> dict[str, Any]:
    if not isinstance(wait, dict):
        raise ScenarioContractError(f"stage '{stage_id}'.wait_until must be an object")
    mode = str(wait.get("mode") or "passive_observe").strip().lower()
    if mode not in ALLOWED_WAIT_MODES:
        raise ScenarioContractError(f"stage '{stage_id}'.wait_until.mode must be one of {sorted(ALLOWED_WAIT_MODES)}")
    page_anchor = str(wait.get("page_anchor") or "").strip()
    if not page_anchor:
        raise ScenarioContractError(f"stage '{stage_id}'.wait_until.page_anchor is required to prevent wrong-page polling")
    match = wait.get("match")
    if not isinstance(match, dict) or not match:
        raise ScenarioContractError(f"stage '{stage_id}'.wait_until.match must be a non-empty object")
    for k, v in match.items():
        if k in {"text_contains", "status_text"}:
            if not isinstance(v, str) or not v.strip():
                raise ScenarioContractError(f"stage '{stage_id}'.wait_until.match.{k} must be a nonblank string")
            vals = [v]
        elif k == "same_row_fields":
            if not isinstance(v, list) or len(v) < 2 or not all(isinstance(x, str) and x.strip() for x in v):
                raise ScenarioContractError(
                    f"stage '{stage_id}'.wait_until.match.same_row_fields must be a list of at least 2 nonblank strings"
                )
            vals = v
        else:
            raise ScenarioContractError(f"stage '{stage_id}'.wait_until.match.{k} is unsupported")
        for item in vals:
            for var in PLACEHOLDER_RE.findall(item):
                if var not in declared_inputs:
                    raise ScenarioContractError(
                        f"stage '{stage_id}'.wait_until references '${{{var}}}' which is not declared in stage.inputs"
                    )

    timeout_ms = wait.get("timeout_ms", 30000)
    interval_ms = wait.get("interval_ms", 1500)
    if type(timeout_ms) is not int or not (1000 <= timeout_ms <= 180000):
        raise ScenarioContractError(f"stage '{stage_id}'.wait_until.timeout_ms must be 1000..180000")
    if type(interval_ms) is not int or not (200 <= interval_ms <= 10000):
        raise ScenarioContractError(f"stage '{stage_id}'.wait_until.interval_ms must be 200..10000")

    refresh_action = ""
    refresh_target_id = ""
    max_refreshes = 0
    if mode == "active_refresh":
        refresh_action = str(wait.get("refresh_action") or "").strip()
        if refresh_action not in ALLOWED_REFRESH_ACTIONS:
            raise ScenarioContractError(
                f"stage '{stage_id}'.wait_until.refresh_action must be one of {sorted(ALLOWED_REFRESH_ACTIONS)} "
                "(free-text refresh targets are forbidden to prevent accidental button clicks)"
            )
        if refresh_action == "tap_refresh_id":
            refresh_target_id = str(wait.get("refresh_target_id") or "").strip()
            if not refresh_target_id or not ELEMENT_ID_RE.fullmatch(refresh_target_id):
                raise ScenarioContractError(
                    f"stage '{stage_id}'.wait_until.refresh_target_id must be a stable element ID for 'tap_refresh_id'"
                )
        max_refreshes = wait.get("max_refreshes", 6)
        if type(max_refreshes) is not int or not (1 <= max_refreshes <= 15):
            raise ScenarioContractError(f"stage '{stage_id}'.wait_until.max_refreshes must be 1..15")
    elif wait.get("refresh_action") or wait.get("refresh_target_id"):
        raise ScenarioContractError(f"stage '{stage_id}'.wait_until refresh fields are only allowed when mode='active_refresh'")

    return {
        "mode": mode,
        "page_anchor": page_anchor,
        "match": match,
        "timeout_ms": timeout_ms,
        "interval_ms": interval_ms,
        "refresh_action": refresh_action,
        "refresh_target_id": refresh_target_id,
        "max_refreshes": max_refreshes,
    }


def load_and_validate_scenario(
    scenario_path: Path,
    *,
    bindings_path: Path | None = None,
    forbidden_binding_roots: tuple[Path, ...] = (),
    require_private_bindings: bool = True,
) -> CompiledScenario:
    """Parse, statically validate, and freeze a scenario-v1 definition and all referenced stage YAMLs."""
    resolved = scenario_path.expanduser().resolve()
    doc, scenario_sha = _read_bounded_json(resolved, MAX_SCENARIO_BYTES, "scenario")

    if doc.get("schema") != SCENARIO_SCHEMA:
        raise ScenarioContractError(f"scenario.schema must be '{SCENARIO_SCHEMA}'")
    scenario_type = str(doc.get("scenario_type") or "peer_trade").strip().lower()
    if scenario_type not in ALLOWED_SCENARIO_TYPES:
        raise ScenarioContractError(f"scenario.scenario_type must be one of {sorted(ALLOWED_SCENARIO_TYPES)}")
    execution_mode = str(doc.get("execution_mode") or "multi_device").strip().lower()
    if execution_mode not in ALLOWED_EXECUTION_MODES:
        raise ScenarioContractError(f"scenario.execution_mode must be one of {sorted(ALLOWED_EXECUTION_MODES)}")
    scenario_id = str(doc.get("id") or "").strip()
    case_id = str(doc.get("case_id") or "").strip()
    requirement_id = str(doc.get("requirement_id") or "").strip()
    project_id = str(doc.get("project_id") or "local-project").strip()
    title = str(doc.get("title") or scenario_id).strip()
    environment = str(doc.get("environment") or "").strip().lower()

    for field_name, val in (
        ("id", scenario_id),
        ("case_id", case_id),
        ("requirement_id", requirement_id),
        ("project_id", project_id),
    ):
        if not val or not IDENTIFIER_RE.fullmatch(val):
            raise ScenarioContractError(f"scenario.{field_name} must be a valid identifier")
    if not title or len(title) > 240 or "\n" in title or "\r" in title:
        raise ScenarioContractError("scenario.title must be a single line of up to 240 chars")
    if environment in FORBIDDEN_ENVIRONMENTS or environment not in ALLOWED_ENVIRONMENTS:
        raise ScenarioContractError(
            f"scenario.environment must be a test/sandbox environment ({sorted(ALLOWED_ENVIRONMENTS)}), never production"
        )

    bindings = (
        load_bindings(
            bindings_path,
            forbidden_roots=forbidden_binding_roots,
            require_private_perms=require_private_bindings,
        )
        if bindings_path
        else None
    )

    raw_roles = doc.get("roles")
    if not isinstance(raw_roles, dict) or len(raw_roles) != 2:
        raise ScenarioContractError("scenario.roles must define exactly 2 distinct roles in v1.3.0 MVP")

    roles: dict[str, dict[str, Any]] = {}
    seen_device_refs: set[str] = set()
    seen_account_refs: set[str] = set()
    seen_device_identities: set[tuple[str, str]] = set()
    seen_account_ids: set[str] = set()

    for role_name, raw_role in raw_roles.items():
        if not IDENTIFIER_RE.fullmatch(str(role_name)) or not isinstance(raw_role, dict):
            raise ScenarioContractError(f"roles.{role_name} must be a valid object")
        if raw_role.get("wda_url"):
            raise ScenarioContractError(
                f"roles.{role_name}.wda_url is forbidden in scenario mode; use verified agent-device ownership"
            )
        platform = str(raw_role.get("platform") or "").strip().lower()
        device_kind = str(raw_role.get("device_kind") or "").strip().lower()
        device_ref = str(raw_role.get("device_ref") or "").strip()
        account_ref = str(raw_role.get("account_ref") or "").strip()
        app_id = str(raw_role.get("app_id") or "").strip()

        if platform not in {"android", "ios"}:
            raise ScenarioContractError(f"roles.{role_name}.platform must be 'android' or 'ios'")
        if device_kind:
            if device_kind not in DEVICE_KINDS or DEVICE_KINDS[device_kind] != platform:
                raise ScenarioContractError(
                    f"roles.{role_name}.device_kind '{device_kind}' does not match platform '{platform}'"
                )
        if not device_ref or not IDENTIFIER_RE.fullmatch(device_ref):
            raise ScenarioContractError(f"roles.{role_name}.device_ref is required")
        if not account_ref or not IDENTIFIER_RE.fullmatch(account_ref):
            raise ScenarioContractError(f"roles.{role_name}.account_ref is required")
        if not app_id or not APP_ID_RE.fullmatch(app_id):
            raise ScenarioContractError(f"roles.{role_name}.app_id must be a valid package/bundle ID")
        if execution_mode == "multi_device":
            if device_ref in seen_device_refs:
                raise ScenarioContractError(f"roles.{role_name}.device_ref '{device_ref}' duplicates another role")
        else:
            if seen_device_refs and device_ref not in seen_device_refs:
                raise ScenarioContractError(
                    f"roles.{role_name}.device_ref '{device_ref}' must match shared device_ref in single_device_switch mode"
                )
        seen_device_refs.add(device_ref)
        if account_ref in seen_account_refs:
            raise ScenarioContractError(f"roles.{role_name}.account_ref '{account_ref}' duplicates another role")
        seen_account_refs.add(account_ref)

        resolved_device: dict[str, Any] | None = None
        resolved_account: dict[str, Any] | None = None
        if bindings is not None:
            if device_ref not in bindings["devices"]:
                raise ScenarioContractError(f"roles.{role_name}.device_ref '{device_ref}' missing from bindings.devices")
            if account_ref not in bindings["accounts"]:
                raise ScenarioContractError(f"roles.{role_name}.account_ref '{account_ref}' missing from bindings.accounts")
            resolved_device = bindings["devices"][device_ref]
            resolved_account = bindings["accounts"][account_ref]
            if resolved_device["platform"] != platform:
                raise ScenarioContractError(
                    f"roles.{role_name}: bindings device platform '{resolved_device['platform']}' != scenario platform '{platform}'"
                )
            if device_kind and resolved_device["device_kind"] != device_kind:
                raise ScenarioContractError(
                    f"roles.{role_name}: bindings device_kind '{resolved_device['device_kind']}' != scenario '{device_kind}'"
                )
            device_kind = resolved_device["device_kind"]
            if resolved_account["environment"] != environment:
                raise ScenarioContractError(
                    f"roles.{role_name}: account environment '{resolved_account['environment']}' != scenario '{environment}'"
                )
            dev_ident = (resolved_device["platform"], resolved_device["serial"])
            if execution_mode == "multi_device":
                if dev_ident in seen_device_identities:
                    raise ScenarioContractError(f"roles.{role_name}: physical/simulator serial '{dev_ident[1]}' shared by two roles")
            else:
                if seen_device_identities and dev_ident not in seen_device_identities:
                    raise ScenarioContractError(
                        f"roles.{role_name}: single_device_switch mode requires both roles to share one physical/simulator serial"
                    )
            seen_device_identities.add(dev_ident)
            acct_id = resolved_account["account_id"]
            if acct_id in seen_account_ids:
                raise ScenarioContractError(
                    f"roles.{role_name}: account_id '{acct_id}' shared by two roles; cross-account trades require distinct accounts"
                )
            seen_account_ids.add(acct_id)

        payment_policy = _validate_payment_policy(
            raw_role.get("payment_policy"),
            role_name=str(role_name),
            platform=platform,
            device_kind=device_kind,
        )

        raw_acct_check = raw_role.get("account_check") or {}
        if not isinstance(raw_acct_check, dict):
            raise ScenarioContractError(f"roles.{role_name}.account_check must be an object")
        allowed_acct_check_keys = {"page_anchor", "write_page_anchor", "regex", "logged_out_hints", "probe_flow"}
        unknown_acct_keys = set(raw_acct_check.keys()) - allowed_acct_check_keys
        if "expected_id" in unknown_acct_keys:
            raise ScenarioContractError(
                f"roles.{role_name}.account_check.expected_id is forbidden; "
                "expected account identity MUST come exclusively from bindings.local.json"
            )
        if unknown_acct_keys:
            raise ScenarioContractError(
                f"roles.{role_name}.account_check contains unsupported/internal key(s) {sorted(unknown_acct_keys)}; "
                f"allowed: {sorted(allowed_acct_check_keys)}"
            )
        account_check = dict(raw_acct_check)
        if account_check.get("regex"):
            try:
                re.compile(str(account_check["regex"]))
            except re.error as exc:
                raise ScenarioContractError(f"roles.{role_name}.account_check.regex invalid: {exc}") from None
        if "logged_out_hints" in account_check:
            hints = account_check["logged_out_hints"]
            if not isinstance(hints, list) or not all(isinstance(h, str) and h.strip() for h in hints):
                raise ScenarioContractError(f"roles.{role_name}.account_check.logged_out_hints must be nonblank strings")
        if account_check.get("probe_flow") is not None:
            probe_rel = account_check["probe_flow"]
            if not isinstance(probe_rel, str) or not probe_rel.strip():
                raise ScenarioContractError(f"roles.{role_name}.account_check.probe_flow must be a relative YAML path")
            base_sc_dir = resolved.parent
            probe_cand = (base_sc_dir / probe_rel).resolve()
            if not probe_cand.is_relative_to(base_sc_dir):
                raise ScenarioContractError(f"roles.{role_name}.account_check.probe_flow must stay inside scenario directory")
            if probe_cand.suffix.lower() not in {".yaml", ".yml"}:
                raise ScenarioContractError(f"roles.{role_name}.account_check.probe_flow must be .yaml/.yml")
            probe_text, probe_sha = _read_bounded_text(
                probe_cand, MAX_STAGE_YAML_BYTES, f"roles.{role_name}.account_check.probe_flow"
            )
            if not is_scenario_stage_flow(probe_text, strict_header=True):
                raise ScenarioContractError(
                    f"roles.{role_name}.account_check.probe_flow must start with '# {STAGE_MARKER}'"
                )
            p_hdr, p_steps = parse_maestro_yaml_documents(probe_text)
            _audit_header(p_hdr, expected_app_id=app_id, stage_id=f"account_probe:{role_name}")
            p_used, _ = _walk_yaml_for_audit(
                p_steps, effect="navigate", payment_mode=payment_policy["mode"], stage_id=f"account_probe:{role_name}"
            )
            if p_used:
                raise ScenarioContractError(
                    f"roles.{role_name}.account_check.probe_flow must not contain variable placeholders"
                )
            account_check["_probe_flow_text"] = probe_text
            account_check["_probe_flow_sha256"] = probe_sha

        roles[str(role_name)] = {
            "role": str(role_name),
            "platform": platform,
            "device_kind": device_kind,
            "device_ref": device_ref,
            "account_ref": account_ref,
            "app_id": app_id,
            "payment_policy": payment_policy,
            "account_check": account_check,
            "device": resolved_device,
            "account": resolved_account,
        }

    raw_stages = doc.get("stages")
    if not isinstance(raw_stages, list) or not (1 <= len(raw_stages) <= MAX_STAGES):
        raise ScenarioContractError(f"scenario.stages must contain 1 to {MAX_STAGES} stages")

    compiled_stages: list[CompiledStage] = []
    seen_stage_ids: set[str] = set()
    available_vars: dict[str, str] = {}  # var_name -> producer_role
    write_exported_vars: dict[str, str] = {}  # var_name -> producer_role (exported by a write_once stage)
    write_roles: set[str] = set()
    write_stage_indices: list[tuple[int, str]] = []
    stage_consumed_upstream: dict[int, set[str]] = {}  # stage idx -> set of upstream var names consumed in flow/pre_submit/wait
    stage_terminal_info: dict[int, dict[str, Any]] = {}
    base_dir = resolved.parent

    for idx, raw_stage in enumerate(raw_stages):
        if not isinstance(raw_stage, dict):
            raise ScenarioContractError(f"stages[{idx}] must be an object")
        stage_id = str(raw_stage.get("id") or "").strip()
        role_name = str(raw_stage.get("role") or "").strip()
        effect = str(raw_stage.get("effect") or "").strip().lower()
        if not stage_id or not IDENTIFIER_RE.fullmatch(stage_id) or stage_id in seen_stage_ids:
            raise ScenarioContractError(f"stages[{idx}].id must be a unique identifier")
        seen_stage_ids.add(stage_id)
        if role_name not in roles:
            raise ScenarioContractError(f"stage '{stage_id}'.role '{role_name}' is not declared in scenario.roles")
        if effect not in ALLOWED_EFFECTS:
            raise ScenarioContractError(f"stage '{stage_id}'.effect must be one of {sorted(ALLOWED_EFFECTS)}")
        if effect == "switch_account" and execution_mode != "single_device_switch":
            raise ScenarioContractError(
                f"stage '{stage_id}': effect='switch_account' is only permitted when execution_mode='single_device_switch'"
            )

        role_info = roles[role_name]
        payment_mode = role_info["payment_policy"]["mode"]
        if effect == "write_once":
            write_roles.add(role_name)
            write_stage_indices.append((idx, role_name))

        # Explicit inputs symbol table (shared across wait_until, pre_submit_check, flow, and assert)
        inputs: dict[str, str] = {}
        raw_inputs = raw_stage.get("inputs") or {}
        if not isinstance(raw_inputs, dict):
            raise ScenarioContractError(f"stage '{stage_id}'.inputs must be an object")
        for var_key, var_expr in raw_inputs.items():
            if not VAR_NAME_RE.fullmatch(str(var_key)) or not isinstance(var_expr, str):
                raise ScenarioContractError(f"stage '{stage_id}'.inputs.{var_key} is invalid")
            refs = PLACEHOLDER_RE.findall(var_expr)
            if len(refs) != 1 or var_expr.strip() != f"${{{refs[0]}}}":
                raise ScenarioContractError(
                    f"stage '{stage_id}'.inputs.{var_key} must reference an upstream variable as '${{var}}'"
                )
            if refs[0] not in available_vars:
                raise ScenarioContractError(
                    f"stage '{stage_id}'.inputs.{var_key} references unknown upstream variable '${{{refs[0]}}}'"
                )
            inputs[str(var_key)] = refs[0]

        declared_input_names = set(inputs.keys())
        referenced_input_names: set[str] = set()
        active_write_consumed_inputs: set[str] = set()

        # wait_until (strictly validated against declared_input_names without mutating it)
        wait_until = None
        if raw_stage.get("wait_until") is not None:
            wait_until = _validate_wait_until(
                raw_stage["wait_until"],
                stage_id=stage_id,
                declared_inputs=declared_input_names,
            )
            for mk, mv in wait_until["match"].items():
                vals = mv if isinstance(mv, list) else [mv]
                for item in vals:
                    referenced_input_names.update(PLACEHOLDER_RE.findall(str(item)))

        # pre_submit_check
        pre_submit_check = None
        if raw_stage.get("pre_submit_check") is not None:
            raw_pre = raw_stage["pre_submit_check"]
            if not isinstance(raw_pre, dict):
                raise ScenarioContractError(f"stage '{stage_id}'.pre_submit_check must be an object")
            req_texts = raw_pre.get("required_texts") or []
            if not isinstance(req_texts, list) or not req_texts or not all(isinstance(x, str) and x.strip() for x in req_texts):
                raise ScenarioContractError(f"stage '{stage_id}'.pre_submit_check.required_texts must be non-empty strings")
            for item in req_texts:
                found = PLACEHOLDER_RE.findall(item)
                for var in found:
                    if var not in declared_input_names:
                        raise ScenarioContractError(
                            f"stage '{stage_id}'.pre_submit_check references '${{{var}}}' not declared in stage.inputs"
                        )
                referenced_input_names.update(found)
                active_write_consumed_inputs.update(found)
            pre_submit_check = {
                "page_anchor": str(raw_pre.get("page_anchor") or "").strip(),
                "required_texts": list(req_texts),
            }

        # Flow file validation & freezing (bounded single read)
        flow_rel = raw_stage.get("flow")
        flow_path: Path | None = None
        flow_text = ""
        flow_sha = ""
        if flow_rel is not None:
            if not isinstance(flow_rel, str) or not flow_rel.strip():
                raise ScenarioContractError(f"stage '{stage_id}'.flow must be a relative YAML path")
            candidate = (base_dir / flow_rel).resolve()
            if not candidate.is_relative_to(base_dir):
                raise ScenarioContractError(f"stage '{stage_id}'.flow must stay inside scenario directory")
            if candidate.suffix.lower() not in {".yaml", ".yml"}:
                raise ScenarioContractError(
                    f"stage '{stage_id}'.flow must be .yaml/.yml (.ad is not permitted in stateful scenario stages)"
                )
            flow_text, flow_sha = _read_bounded_text(candidate, MAX_STAGE_YAML_BYTES, f"stage '{stage_id}'.flow")
            if not is_scenario_stage_flow(flow_text, strict_header=True):
                raise ScenarioContractError(
                    f"stage '{stage_id}'.flow must start with the header marker '# {STAGE_MARKER}' "
                    "so ordinary run-suite/run-flow cannot accidentally replay it"
                )
            header, steps = parse_maestro_yaml_documents(flow_text)
            _audit_header(header, expected_app_id=role_info["app_id"], stage_id=stage_id)
            used_placeholders, _ = _walk_yaml_for_audit(
                steps, effect=effect, payment_mode=payment_mode, stage_id=stage_id
            )
            allowed_flow_vars = (
                declared_input_names | SWITCH_BUILTIN_VARS
                if effect == "switch_account"
                else declared_input_names
            )
            undeclared = used_placeholders - allowed_flow_vars
            if undeclared:
                raise ScenarioContractError(
                    f"stage '{stage_id}': flow uses undeclared placeholder(s) {sorted(undeclared)}; declare them in stage.inputs"
                )
            if effect == "switch_account" and bindings is not None:
                acct_meta = role_info["account"] or {}
                if "login_identifier" in used_placeholders and not acct_meta.get("login_identifier"):
                    raise ScenarioContractError(
                        f"stage '{stage_id}': switch_account flow uses '${{login_identifier}}' but "
                        f"bindings.accounts.{role_info['account_ref']}.login_identifier is missing"
                    )
                if "login_secret" in used_placeholders and not acct_meta.get("login_secret_env"):
                    raise ScenarioContractError(
                        f"stage '{stage_id}': switch_account flow uses '${{login_secret}}' but "
                        f"bindings.accounts.{role_info['account_ref']}.login_secret_env is missing"
                    )
            used_stage_inputs = used_placeholders - (SWITCH_BUILTIN_VARS if effect == "switch_account" else set())
            referenced_input_names.update(used_stage_inputs)
            active_write_consumed_inputs.update(used_stage_inputs)
            flow_path = candidate
        elif effect in {"write_once", "switch_account"}:
            raise ScenarioContractError(f"stage '{stage_id}': {effect} stage requires a flow YAML file")

        # Exports (unique, never overwrite earlier variables)
        exports: dict[str, dict[str, Any]] = {}
        raw_exports = raw_stage.get("export") or {}
        if not isinstance(raw_exports, dict):
            raise ScenarioContractError(f"stage '{stage_id}'.export must be an object")
        for var_name, spec in raw_exports.items():
            if not VAR_NAME_RE.fullmatch(str(var_name)):
                raise ScenarioContractError(f"stage '{stage_id}'.export.{var_name}: invalid variable name")
            if var_name in available_vars or var_name in exports or var_name in declared_input_names:
                raise ScenarioContractError(
                    f"stage '{stage_id}'.export.{var_name}: variable overwrite/shadowing of upstream or stage input alias is forbidden in scenario-v1"
                )
            if not isinstance(spec, dict):
                raise ScenarioContractError(f"stage '{stage_id}'.export.{var_name} must be an object")
            regex_pat = str(spec.get("regex") or "").strip()
            if not regex_pat or len(regex_pat) > 200:
                raise ScenarioContractError(f"stage '{stage_id}'.export.{var_name}.regex must be 1..200 chars")
            try:
                compiled_re = re.compile(regex_pat)
            except re.error as exc:
                raise ScenarioContractError(f"stage '{stage_id}'.export.{var_name}.regex invalid: {exc}") from None
            group_idx = spec.get("group", 1)
            if type(group_idx) is not int or group_idx < 0 or group_idx > compiled_re.groups:
                raise ScenarioContractError(
                    f"stage '{stage_id}'.export.{var_name}.group={group_idx} out of range for regex groups ({compiled_re.groups})"
                )
            exports[str(var_name)] = {
                "regex": regex_pat,
                "group": group_idx,
                "page_anchor": str(spec.get("page_anchor") or "").strip(),
                "container": str(spec.get("container") or "").strip(),
                "sensitive": bool(spec.get("sensitive", False)),
            }

        for exported_name in exports:
            available_vars[exported_name] = role_name
            if effect == "write_once":
                write_exported_vars[exported_name] = role_name

        assert_spec = raw_stage.get("assert")
        assert_vars_used: set[str] = set()
        assert_has_literal_status = False
        assert_same_row_fields: list[str] = []
        assert_terminal_status = ""
        if assert_spec is not None:
            if not isinstance(assert_spec, dict):
                raise ScenarioContractError(f"stage '{stage_id}'.assert must be an object")
            allowed_assert_keys = {"required_texts", "same_row_fields", "terminal_status_text"}
            unknown_assert_keys = set(assert_spec.keys()) - allowed_assert_keys
            if unknown_assert_keys:
                raise ScenarioContractError(
                    f"stage '{stage_id}'.assert contains unsupported key(s) {sorted(unknown_assert_keys)}"
                )
            req_texts = assert_spec.get("required_texts") or []
            same_row_assert = assert_spec.get("same_row_fields") or []
            term_status_raw = assert_spec.get("terminal_status_text")
            if term_status_raw is not None:
                if not isinstance(term_status_raw, str) or not term_status_raw.strip() or PLACEHOLDER_RE.search(term_status_raw):
                    raise ScenarioContractError(
                        f"stage '{stage_id}'.assert.terminal_status_text must be a nonblank literal string without placeholders"
                    )
                assert_terminal_status = term_status_raw.strip()
            if not req_texts and not same_row_assert:
                raise ScenarioContractError(
                    f"stage '{stage_id}'.assert must specify required_texts and/or same_row_fields"
                )
            if req_texts and (not isinstance(req_texts, list) or not all(isinstance(x, str) and x.strip() for x in req_texts)):
                raise ScenarioContractError(f"stage '{stage_id}'.assert.required_texts must be non-empty strings")
            if same_row_assert and (
                not isinstance(same_row_assert, list)
                or len(same_row_assert) < 2
                or not all(isinstance(x, str) and x.strip() for x in same_row_assert)
            ):
                raise ScenarioContractError(
                    f"stage '{stage_id}'.assert.same_row_fields must be a list of at least 2 nonblank strings"
                )
            allowed_for_assert = declared_input_names | set(exports.keys())
            for item in [*req_texts, *same_row_assert]:
                found = PLACEHOLDER_RE.findall(item)
                for var in found:
                    if var not in allowed_for_assert:
                        raise ScenarioContractError(
                            f"stage '{stage_id}'.assert references '${{{var}}}' not in stage.inputs/export"
                        )
                    if var in declared_input_names:
                        referenced_input_names.add(var)
                        assert_vars_used.add(inputs[var])
                    else:
                        assert_vars_used.add(var)
                literal_part = PLACEHOLDER_RE.sub("", item).strip()
                if literal_part:
                    assert_has_literal_status = True
            assert_same_row_fields = list(same_row_assert)
            if assert_terminal_status and assert_terminal_status not in assert_same_row_fields:
                raise ScenarioContractError(
                    f"stage '{stage_id}'.assert.terminal_status_text ('{assert_terminal_status}') must appear in assert.same_row_fields"
                )
            assert_spec = {
                "required_texts": list(req_texts),
                **({"same_row_fields": assert_same_row_fields} if assert_same_row_fields else {}),
                **({"terminal_status_text": assert_terminal_status} if assert_terminal_status else {}),
            }

        # Every declared input MUST actually be consumed by this stage (prevents fake unused cross-role bindings!)
        unused_inputs = declared_input_names - referenced_input_names
        if unused_inputs:
            raise ScenarioContractError(
                f"stage '{stage_id}': declared input(s) {sorted(unused_inputs)} are never used in wait_until/pre_submit_check/flow/assert"
            )

        stage_consumed_upstream[idx] = {inputs[k] for k in active_write_consumed_inputs if k in inputs}

        assert_same_row_vars: set[str] = set()
        if assert_same_row_fields and assert_terminal_status and assert_terminal_status in assert_same_row_fields:
            for f in assert_same_row_fields:
                for v in PLACEHOLDER_RE.findall(f):
                    assert_same_row_vars.add(inputs[v] if v in inputs else v)

        stage_terminal_info[idx] = {
            "has_assert": assert_spec is not None,
            "assert_same_row_vars": assert_same_row_vars,
        }

        # Reject no-op empty observe/navigate stages
        if effect in {"observe", "navigate"} and flow_path is None and wait_until is None and not exports and assert_spec is None:
            raise ScenarioContractError(
                f"stage '{stage_id}': empty {effect} stage with no flow/wait_until/export/assert is forbidden"
            )

        compiled_stages.append(
            CompiledStage(
                id=stage_id,
                role=role_name,
                effect=effect,
                flow_path=flow_path,
                flow_text=flow_text,
                flow_sha256=flow_sha,
                inputs=inputs,
                exports=exports,
                wait_until=wait_until,
                pre_submit_check=pre_submit_check,
                assert_spec=assert_spec,
            )
        )

    # Enforce explicit switch_account transitions when two roles share one device
    restores_initial_role = False
    if execution_mode == "single_device_switch":
        active_role = compiled_stages[0].role
        initial_role = active_role
        switch_count = 0
        for st in compiled_stages[1:]:
            if st.role != active_role:
                if st.effect != "switch_account":
                    raise ScenarioContractError(
                        f"stage '{st.id}' changes active role from '{active_role}' to '{st.role}' "
                        "without an explicit effect='switch_account' transition stage"
                    )
                switch_count += 1
                active_role = st.role
            elif st.effect == "switch_account":
                switch_count += 1
        restores_initial_role = (active_role == initial_role and switch_count >= 2)

    # Enforce peer_trade completeness: prevents empty/single-sided/pseudo-write/uncorrelated scenarios from falsely passing!
    if scenario_type == "peer_trade":
        if len(write_roles) < 2:
            raise ScenarioContractError(
                "peer_trade scenario requires both distinct roles to execute at least one write_once stage "
                "(initiator submit + responder accept)"
            )
        first_write_idx, initiator_role = write_stage_indices[0]
        last_write_idx, _ = write_stage_indices[-1]
        initiator_vars = {v for v, producer in write_exported_vars.items() if producer == initiator_role}
        if not initiator_vars:
            raise ScenarioContractError(
                f"peer_trade scenario requires initiator role '{initiator_role}' to export a unique correlation variable "
                "(e.g. order_id) from its write_once stage"
            )
        consumed_initiator_vars: set[str] = set()
        for w_idx, w_role in write_stage_indices:
            if w_role != initiator_role:
                consumed_initiator_vars.update(stage_consumed_upstream.get(w_idx, set()) & initiator_vars)
        if not consumed_initiator_vars:
            raise ScenarioContractError(
                "peer_trade scenario requires the counterparty role's write_once stage (flow or pre_submit_check) "
                "to actively consume an exported correlation variable from the initiator"
            )
        has_correlated_terminal = any(
            stage_terminal_info[s_idx]["has_assert"]
            and bool(stage_terminal_info[s_idx]["assert_same_row_vars"] & consumed_initiator_vars)
            for s_idx in range(last_write_idx, len(compiled_stages))
        )
        if not has_correlated_terminal:
            raise ScenarioContractError(
                "peer_trade scenario requires a post-write terminal assertion at or after the final write_once stage "
                "verifying both the initiator-exported consumed correlation variable and explicit terminal_status_text in assert.same_row_fields"
            )

    stage_digests = {s.id: s.flow_sha256 for s in compiled_stages if s.flow_sha256}
    bundle_payload = {
        "scenario_sha256": scenario_sha,
        "bindings_sha256": bindings["sha256"] if bindings else "",
        "stages": [[s.id, s.flow_sha256] for s in compiled_stages],
        "role_probes": [
            [rname, str(roles[rname]["account_check"].get("_probe_flow_sha256") or "")]
            for rname in sorted(roles)
        ],
    }
    bundle_sha256 = sha256_text(json.dumps(bundle_payload, separators=(",", ":"), sort_keys=True))

    return CompiledScenario(
        schema=SCENARIO_SCHEMA,
        scenario_type=scenario_type,
        id=scenario_id,
        case_id=case_id,
        title=title,
        project_id=project_id,
        requirement_id=requirement_id,
        environment=environment,
        scenario_path=resolved,
        scenario_sha256=scenario_sha,
        bindings_sha256=bindings["sha256"] if bindings else "",
        bundle_sha256=bundle_sha256,
        stage_digests=stage_digests,
        roles=roles,
        stages=compiled_stages,
        execution_mode=execution_mode,
        restores_initial_role=restores_initial_role,
    )
