#!/usr/bin/env python3
"""Hardened cross-device multi-account stateful transaction runner (v1.3.0 MVP).

Implements `scenario-launch-v1`:
- Exclusive sorted cross-process leases for all bound devices and accounts
- Global SQLite durable write-intent + transaction-lifecycle journal
  (`~/.config/mobile-app-agent/scenario_journal.sqlite3`) checked & recorded atomically
  INSIDE held leases (immune to `--out` directory switching; blocks replay after ANY
  partial write, post-write Stage 3 failure, or approval reuse)
- Single unified `agent-device` path with pinned per-role `--state-dir` across all 4 device forms
- Exactly 1 cold launch per role at scenario start (no clearState, no relaunch between stages)
- Full 4-state exact token-boundary account verification BEFORE startup AND BEFORE every
  `write_once` (including custom regex boundary enforcement and optional read-only probe_flow)
- Unified per-stage variable scope (`stage_vars`) shared across wait_until, pre_submit_check,
  AST YAML rendering, and post-stage assertions, with unified post-write exception handling
- Exact variable token-boundary matching (`00012346` never matches `000123460`)
- `wait_until` refuses refresh if `page_anchor` is absent, uses `agent-device 0.22.8`-compatible
  `press id="..." --settle --timeout <ms>` / `scroll refresh --settle --timeout <ms>`, and never
  expands remaining monotonic timeout budget
- Actual `ios_iap_sandbox` IAP submission stays fail-closed in v1.3.0 until verified build proof
- Parallel dual-device failure screenshots + `scenario-report-v1` manifest output
"""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
REPORT_SCRIPTS = SCRIPT_DIR.parents[1] / "app-test-report" / "scripts"
if str(REPORT_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(REPORT_SCRIPTS))

from build_report import MAX_MANIFEST_BYTES, MAX_SCREENSHOT_BYTES, atomic_write, png_details
from device_lease import (
    DeviceLeaseError,
    account_resource_key,
    acquire_leases,
    device_resource_key,
)
from scenario_contract import (
    PLACEHOLDER_RE,
    SWITCH_BUILTIN_VARS,
    CompiledScenario,
    CompiledStage,
    ScenarioContractError,
    load_and_validate_scenario,
    redact_text,
    render_stage_yaml,
)


SCENARIO_REPORT_SCHEMA = "scenario-report-v1"
DEFAULT_LOGGED_OUT_HINTS = ("登录", "注册", "Sign in", "Log in", "Login")
MIN_STEP_BUDGET_S = 0.25

TOKEN_LEFT_BOUNDARY_RE = re.compile(r"[A-Za-z0-9_.-]")
TOKEN_RIGHT_BOUNDARY_RE = re.compile(r"[A-Za-z0-9_.:-]")

ASSERTION_RE = re.compile(
    r"assert(?:ion|Visible|NotVisible)|not[ _-]visible|element[ _-]not[ _-]found|"
    r"wait[ _-]deadline[ _-]exceeded|wait timed out|maestro[ _-]test[ _-]failure|"
    r"(?:not )?visible condition did not match|expected .* not (?:found|visible)",
    re.IGNORECASE,
)


class ScenarioExecutionError(RuntimeError):
    """Non-assertion execution or preflight failure."""


@dataclass
class RoleRuntime:
    role: str
    platform: str
    device_kind: str
    serial: str
    app_id: str
    account_id: str
    account_label: str
    expected_id_text: str
    account_check: dict[str, Any]
    payment_policy: dict[str, Any]
    login_identifier: str = ""
    login_secret_env: str = ""
    session: str = ""
    state_dir: str = ""
    launched: bool = False
    initial_lines: list[str] | None = None


def default_journal_db_path() -> Path:
    override = os.environ.get("MOBILE_APP_AGENT_JOURNAL_DB", "").strip()
    path = Path(override).expanduser() if override else (Path.home() / ".config" / "mobile-app-agent" / "scenario_journal.sqlite3")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    return path


class GlobalTransactionJournal:
    """Global SQLite write-intent + transaction-lifecycle journal decoupled from `--out`."""

    def __init__(
        self,
        db_path: Path,
        out_dir: Path,
        *,
        scope_key: str,
        scenario_id: str,
        scenario_run_id: str,
        approval_id: str = "",
    ):
        self.db_path = db_path
        self.out_dir = out_dir
        self.scope_key = scope_key
        self.scenario_id = scenario_id
        self.scenario_run_id = scenario_run_id
        self.approval_id = approval_id
        self.journal_path = out_dir / "journal.jsonl"
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS scenario_writes (
                    scope_key TEXT NOT NULL,
                    scenario_id TEXT NOT NULL,
                    scenario_run_id TEXT NOT NULL,
                    stage_id TEXT NOT NULL,
                    commit_status TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT '',
                    updated_at_ms INTEGER NOT NULL,
                    PRIMARY KEY (scope_key, scenario_run_id, stage_id)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_scenario_writes_scope_status "
                "ON scenario_writes (scope_key, commit_status)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS scenario_transactions (
                    scope_key TEXT NOT NULL,
                    scenario_id TEXT NOT NULL,
                    scenario_run_id TEXT NOT NULL,
                    approval_id TEXT NOT NULL DEFAULT '',
                    tx_status TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT '',
                    updated_at_ms INTEGER NOT NULL,
                    PRIMARY KEY (scope_key, scenario_run_id)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_scenario_tx_scope_status "
                "ON scenario_transactions (scope_key, tx_status)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_scenario_tx_approval "
                "ON scenario_transactions (approval_id)"
            )
        finally:
            conn.close()
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    def _append_jsonl(self, event: dict[str, Any]) -> None:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        with self.journal_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    def check_unresolved_prior_writes(self) -> dict[str, Any] | None:
        """Must be called AFTER acquiring device & account leases."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT scenario_run_id, stage_id, commit_status, updated_at_ms, detail
                FROM scenario_writes
                WHERE scope_key = ? AND commit_status IN ('SUBMITTING', 'UNKNOWN')
                ORDER BY updated_at_ms DESC
                LIMIT 1
                """,
                (self.scope_key,),
            ).fetchone()
            if row:
                conn.execute("COMMIT")
                return {
                    "kind": "stage_write",
                    "prior_run_id": row[0],
                    "stage_id": row[1],
                    "commit_status": row[2],
                    "updated_at_ms": row[3],
                    "detail": row[4],
                }
            tx_row = conn.execute(
                """
                SELECT scenario_run_id, tx_status, updated_at_ms, detail
                FROM scenario_transactions
                WHERE scope_key = ? AND tx_status IN ('IN_PROGRESS', 'RECONCILIATION_REQUIRED')
                ORDER BY updated_at_ms DESC
                LIMIT 1
                """,
                (self.scope_key,),
            ).fetchone()
            if tx_row:
                conn.execute("COMMIT")
                return {
                    "kind": "transaction",
                    "prior_run_id": tx_row[0],
                    "stage_id": "<transaction>",
                    "commit_status": tx_row[1],
                    "updated_at_ms": tx_row[2],
                    "detail": tx_row[3],
                }
            if self.approval_id:
                appr_row = conn.execute(
                    """
                    SELECT scenario_run_id, tx_status, updated_at_ms, detail
                    FROM scenario_transactions
                    WHERE approval_id = ?
                    ORDER BY updated_at_ms DESC
                    LIMIT 1
                    """,
                    (self.approval_id,),
                ).fetchone()
                if appr_row:
                    conn.execute("COMMIT")
                    return {
                        "kind": "approval_reused",
                        "prior_run_id": appr_row[0],
                        "stage_id": "<approval>",
                        "commit_status": appr_row[1],
                        "updated_at_ms": appr_row[2],
                        "detail": f"approval_id '{self.approval_id}' already consumed by run {appr_row[0]}",
                    }
            conn.execute("COMMIT")
            return None
        finally:
            conn.close()

    def record(self, stage_id: str, commit_status: str, *, detail: str = "", secrets: tuple[str, ...] = ()) -> None:
        now_ms = int(time.time() * 1000)
        safe_detail = redact_text(detail, secrets)[:1000]
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if commit_status == "SUBMITTING":
                existing = conn.execute(
                    """
                    SELECT scenario_run_id, stage_id, commit_status
                    FROM scenario_writes
                    WHERE scope_key = ? AND commit_status IN ('SUBMITTING', 'UNKNOWN')
                    LIMIT 1
                    """,
                    (self.scope_key,),
                ).fetchone()
                if existing:
                    conn.execute("ROLLBACK")
                    raise ScenarioExecutionError(
                        f"unresolved prior write '{existing[1]}' ({existing[2]}) in run {existing[0]}; refusing duplicate submit"
                    )
                prior_tx = conn.execute(
                    """
                    SELECT scenario_run_id, tx_status
                    FROM scenario_transactions
                    WHERE scope_key = ? AND scenario_run_id != ? AND tx_status IN ('IN_PROGRESS', 'RECONCILIATION_REQUIRED')
                    LIMIT 1
                    """,
                    (self.scope_key, self.scenario_run_id),
                ).fetchone()
                if prior_tx:
                    conn.execute("ROLLBACK")
                    raise ScenarioExecutionError(
                        f"prior transaction {prior_tx[0]} is '{prior_tx[1]}'; refusing duplicate transaction until reconciled"
                    )
                if self.approval_id:
                    reused = conn.execute(
                        """
                        SELECT scenario_run_id, tx_status
                        FROM scenario_transactions
                        WHERE approval_id = ? AND scenario_run_id != ?
                        LIMIT 1
                        """,
                        (self.approval_id, self.scenario_run_id),
                    ).fetchone()
                    if reused:
                        conn.execute("ROLLBACK")
                        raise ScenarioExecutionError(
                            f"approval_id '{self.approval_id}' was already used by run {reused[0]} ({reused[1]}); request fresh approval"
                        )
                # Atomically register transaction-level IN_PROGRESS intent inside the same SQLite transaction!
                conn.execute(
                    """
                    INSERT INTO scenario_transactions
                        (scope_key, scenario_id, scenario_run_id, approval_id, tx_status, detail, updated_at_ms)
                    VALUES (?, ?, ?, ?, 'IN_PROGRESS', ?, ?)
                    ON CONFLICT(scope_key, scenario_run_id)
                    DO UPDATE SET tx_status = 'IN_PROGRESS',
                                  detail = excluded.detail,
                                  updated_at_ms = excluded.updated_at_ms
                    """,
                    (self.scope_key, self.scenario_id, self.scenario_run_id, self.approval_id, safe_detail, now_ms),
                )

            conn.execute(
                """
                INSERT INTO scenario_writes
                    (scope_key, scenario_id, scenario_run_id, stage_id, commit_status, detail, updated_at_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(scope_key, scenario_run_id, stage_id)
                DO UPDATE SET commit_status = excluded.commit_status,
                              detail = excluded.detail,
                              updated_at_ms = excluded.updated_at_ms
                """,
                (self.scope_key, self.scenario_id, self.scenario_run_id, stage_id, commit_status, safe_detail, now_ms),
            )
            conn.execute("COMMIT")
        finally:
            conn.close()

        self._append_jsonl({
            "ts_ms": now_ms,
            "kind": "stage_write",
            "scope_key": self.scope_key,
            "scenario_id": self.scenario_id,
            "scenario_run_id": self.scenario_run_id,
            "stage_id": stage_id,
            "commit_status": commit_status,
            "detail": safe_detail,
        })

    def finalize_transaction(self, tx_status: str, *, detail: str = "", secrets: tuple[str, ...] = ()) -> None:
        """Persist final transaction lifecycle status (`COMPLETED` or `RECONCILIATION_REQUIRED`)."""
        if tx_status not in {"COMPLETED", "RECONCILIATION_REQUIRED"}:
            raise ValueError(f"invalid final tx_status: {tx_status}")
        now_ms = int(time.time() * 1000)
        safe_detail = redact_text(detail, secrets)[:1000]
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO scenario_transactions
                    (scope_key, scenario_id, scenario_run_id, approval_id, tx_status, detail, updated_at_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(scope_key, scenario_run_id)
                DO UPDATE SET tx_status = excluded.tx_status,
                              detail = excluded.detail,
                              updated_at_ms = excluded.updated_at_ms
                """,
                (self.scope_key, self.scenario_id, self.scenario_run_id, self.approval_id, tx_status, safe_detail, now_ms),
            )
            conn.execute("COMMIT")
        finally:
            conn.close()

        self._append_jsonl({
            "ts_ms": now_ms,
            "kind": "transaction",
            "scope_key": self.scope_key,
            "scenario_id": self.scenario_id,
            "scenario_run_id": self.scenario_run_id,
            "tx_status": tx_status,
            "detail": safe_detail,
        })


def _extract_agent_json(stdout: str) -> dict[str, Any] | None:
    for line in reversed((stdout or "").splitlines()):
        stripped = line.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    return parsed
            except ValueError:
                pass
    try:
        parsed = json.loads(stdout or "")
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        return None


def _agent_error(res: Any) -> str:
    doc = _extract_agent_json(getattr(res, "stdout", ""))
    if doc is not None:
        if doc.get("success") is False:
            err = doc.get("error") or {}
            if isinstance(err, dict):
                code = str(err.get("code") or "ERROR")
                msg = str(err.get("message") or "").strip()
                details = err.get("details") or {}
                reason = str(details.get("reason") or "").strip() if isinstance(details, dict) else ""
                parts = [p for p in (code, msg, reason) if p]
                return ": ".join(parts)
            return str(err)
        if getattr(res, "code", 0) == 0:
            return ""
    if getattr(res, "code", 0) != 0:
        return (getattr(res, "stderr", "") or getattr(res, "stdout", "") or f"exit {res.code}").strip()
    return ""


def _snapshot_lines(res: Any) -> tuple[list[str], str]:
    """Parse structured UI lines from `agent-device snapshot --json`. Fails closed on unparseable output."""
    doc = _extract_agent_json(getattr(res, "stdout", ""))
    if doc is None:
        return [], "snapshot returned non-JSON output"
    lines: list[str] = []

    def walk(obj: Any) -> None:
        if isinstance(obj, str):
            for ln in obj.splitlines():
                clean = ln.strip()
                if clean:
                    lines.append(clean)
        elif isinstance(obj, dict):
            node_parts = []
            for k in ("id", "identifier", "resourceId", "text", "label", "value", "title", "contentDesc"):
                v = obj.get(k)
                if isinstance(v, str) and v.strip():
                    node_parts.append(v.strip())
            if node_parts:
                lines.append(" | ".join(node_parts))
            for k, v in obj.items():
                if k in {"snapshot", "tree", "nodes", "elements", "children", "data", "lines", "raw"}:
                    walk(v)
        elif isinstance(obj, list):
            for item in obj:
                walk(item)

    walk(doc.get("data", doc))
    if not lines:
        return [], "snapshot contained zero readable UI nodes"
    return lines, ""


def _encode_png(raw: bytes, label: str = "screenshot") -> str:
    if len(raw) > MAX_SCREENSHOT_BYTES:
        raise ValueError(f"screenshot exceeds {MAX_SCREENSHOT_BYTES // (1024 * 1024)} MiB")
    encoded = base64.b64encode(raw).decode("ascii")
    png_details(encoded, label)
    return encoded


def _encode_png_file(path: Path, run_cmd: Callable[..., Any], label: str = "screenshot") -> str:
    with path.open("rb") as fh:
        raw = fh.read(MAX_SCREENSHOT_BYTES + 1)
    if len(raw) <= MAX_SCREENSHOT_BYTES:
        return _encode_png(raw, label=label)
    scaled_path = path.with_name(f"{path.stem}.scaled.png")
    for dim in (1280, 800, 640):
        scaled_path.unlink(missing_ok=True)
        res = run_cmd(["sips", "-Z", str(dim), str(path), "--out", str(scaled_path)], timeout=20.0)
        if getattr(res, "code", 1) != 0:
            continue
        try:
            with scaled_path.open("rb") as fh:
                return _encode_png(fh.read(MAX_SCREENSHOT_BYTES + 1), label=label)
        except (OSError, ValueError):
            continue
    scaled_path.unlink(missing_ok=True)
    raise ValueError(f"screenshot exceeds {MAX_SCREENSHOT_BYTES // (1024 * 1024)} MiB")


def _resolve_placeholders(text: str, variables: dict[str, str]) -> str:
    def repl(m: re.Match) -> str:
        name = m.group(1)
        if name not in variables:
            raise ScenarioExecutionError(f"missing runtime variable '${{{name}}}'")
        return str(variables[name])

    return PLACEHOLDER_RE.sub(repl, text)


def _token_boundary_match(token: str, haystack: str) -> bool:
    """Exact token match preventing prefix false positives like `UID-123` matching `UID-12345`."""
    if not token:
        return False
    pattern = re.compile(r"(?<![A-Za-z0-9_.-])" + re.escape(token) + r"(?![A-Za-z0-9_.:-])")
    return pattern.search(haystack) is not None


def _match_text_with_var_boundaries(template: str, text: str, stage_vars: dict[str, str]) -> bool:
    """Match a template against UI text, enforcing token boundaries around every `${var}` value.

    Prevents prefix false positives such as `${order_id}` (`00012346`) matching `000123460`.
    """
    if not PLACEHOLDER_RE.search(template):
        return template in text

    parts: list[str] = []
    pos = 0
    for m in PLACEHOLDER_RE.finditer(template):
        literal = template[pos : m.start()]
        if literal:
            parts.append(re.escape(literal))
        var_name = m.group(1)
        if var_name not in stage_vars:
            raise ScenarioExecutionError(f"missing runtime variable '${{{var_name}}}'")
        val = str(stage_vars[var_name])
        prev_char = template[m.start() - 1] if m.start() > 0 else ""
        next_char = template[m.end()] if m.end() < len(template) else ""
        need_left = bool(val and TOKEN_LEFT_BOUNDARY_RE.match(val[0]) and not (prev_char and TOKEN_LEFT_BOUNDARY_RE.match(prev_char)))
        need_right = bool(val and TOKEN_LEFT_BOUNDARY_RE.match(val[-1]) and not (next_char and TOKEN_RIGHT_BOUNDARY_RE.match(next_char)))
        seg = ""
        if need_left:
            seg += r"(?<![A-Za-z0-9_.-])"
        seg += re.escape(val)
        if need_right:
            seg += r"(?![A-Za-z0-9_.:-])"
        parts.append(seg)
        pos = m.end()
    tail = template[pos:]
    if tail:
        parts.append(re.escape(tail))
    return re.search("".join(parts), text) is not None


def _has_logged_out_hint(lines: list[str], hints: tuple[str, ...]) -> bool:
    for ln in lines:
        ln_lower = ln.lower()
        for h in hints:
            if not h:
                continue
            h_lower = h.lower()
            if h_lower not in ln_lower:
                continue
            # Avoid false-positive on logged-in profile settings containing "退出登录"
            if h == "登录" and ("退出登录" in ln or "注销登录" in ln):
                cleaned = ln.replace("退出登录", "").replace("注销登录", "")
                if "登录" not in cleaned:
                    continue
            return True
    return False


def _evaluate_account_identity(
    lines: list[str],
    role: RoleRuntime,
    other_role_ids: set[str],
    *,
    phase: str = "startup",
) -> tuple[str, str, str]:
    """Evaluate 4-state account identity (`MATCH` / `LOGGED_OUT` / `MISMATCH` / `UNKNOWN`).

    Expected identity ALWAYS comes from the bound `RoleRuntime` (bindings.local.json), NEVER scenario.json.
    Custom regex captures are verified against original line token boundaries so prefix truncation
    like `(UID-[0-9]{3})` on `UID-12345` expands to `UID-12345` and returns `MISMATCH`.
    Returns `(state, detail, observed_id)`.
    """
    joined = "\n".join(lines)
    check = role.account_check or {}
    expected = (role.expected_id_text or role.account_id).strip()
    raw_anchor = check.get("write_page_anchor") if phase == "pre_write" else check.get("page_anchor")
    page_anchor = str(raw_anchor or "").strip()
    regex_pat = str(check.get("regex") or "").strip()
    logged_out_hints = tuple(check.get("logged_out_hints") or DEFAULT_LOGGED_OUT_HINTS)

    # Check logged-out state FIRST so a login screen prefilling the last-used account ID is NEVER treated as MATCH!
    if _has_logged_out_hint(lines, logged_out_hints):
        return "LOGGED_OUT", "login/sign-in screen detected; pre-login test account before running scenario", ""

    if page_anchor and page_anchor not in joined:
        return "UNKNOWN", f"account verification page anchor '{page_anchor}' not visible", ""

    observed_id = ""
    if regex_pat:
        matches: list[str] = []
        compiled = re.compile(regex_pat)
        grp_idx = 1 if compiled.groups >= 1 else 0
        for ln in lines:
            for m in compiled.finditer(ln):
                raw_val = m.group(grp_idx)
                val = raw_val.strip()
                if not val:
                    continue
                s, e = m.span(grp_idx)
                # Trim leading/trailing whitespace within span
                while s < e and ln[s].isspace():
                    s += 1
                while e > s and ln[e - 1].isspace():
                    e -= 1
                # Expand across adjacent token chars if regex truncated a larger identifier (e.g. UID-12345 -> UID-123)!
                orig_s, orig_e = s, e
                while s > 0 and TOKEN_LEFT_BOUNDARY_RE.match(ln[s - 1]):
                    s -= 1
                while e < len(ln) and TOKEN_RIGHT_BOUNDARY_RE.match(ln[e]):
                    e += 1
                full_token = ln[s:e] if (s != orig_s or e != orig_e) else val
                matches.append(full_token)
        distinct = set(matches)
        if len(distinct) == 1:
            observed_id = next(iter(distinct))
        elif len(distinct) > 1:
            return "UNKNOWN", f"ambiguous account identities visible ({len(distinct)} distinct IDs)", ""
    else:
        matched_expected = _token_boundary_match(expected, joined) or _token_boundary_match(role.account_id, joined)
        matched_others = [
            oid for oid in sorted(other_role_ids)
            if oid and oid != expected and oid != role.account_id and _token_boundary_match(oid, joined)
        ]
        if matched_expected and matched_others:
            return "UNKNOWN", "both expected and counterparty account IDs visible on screen; add account_check.regex", ""
        if matched_others:
            return "MISMATCH", "device appears logged into counterparty account instead of bound account", matched_others[0]
        if matched_expected:
            observed_id = role.account_id

    if observed_id:
        if observed_id == expected or observed_id == role.account_id:
            return "MATCH", f"verified bound account_id={role.account_id}", observed_id
        return "MISMATCH", f"observed account '{observed_id}' != bound account '{role.account_id}'", observed_id

    return "UNKNOWN", f"unable to confirm bound account '{role.account_id}' on screen", ""


def _match_wait_conditions(lines: list[str], match: dict[str, Any], stage_vars: dict[str, str]) -> bool:
    joined = "\n".join(lines)
    if "text_contains" in match:
        if not _match_text_with_var_boundaries(str(match["text_contains"]), joined, stage_vars):
            return False
    if "status_text" in match:
        if not _match_text_with_var_boundaries(str(match["status_text"]), joined, stage_vars):
            return False
    if "same_row_fields" in match:
        fields = [str(f) for f in match["same_row_fields"]]
        if not fields:
            return False
        matching_rows = [
            line for line in lines
            if all(_match_text_with_var_boundaries(field, line, stage_vars) for field in fields)
        ]
        if len(set(matching_rows)) != 1:
            return False
    return True


def _extract_variable(lines: list[str], spec: dict[str, Any], var_name: str) -> str:
    """Extract a unique variable from UI snapshot lines (fails closed on 0 or >1 matching nodes)."""
    page_anchor = spec.get("page_anchor") or ""
    container = spec.get("container") or ""
    joined = "\n".join(lines)
    if page_anchor and page_anchor not in joined:
        raise ScenarioExecutionError(f"export '{var_name}': required page_anchor '{page_anchor}' not visible")
    scoped_lines = [ln for ln in lines if container in ln] if container else lines
    if not scoped_lines:
        raise ScenarioExecutionError(f"export '{var_name}': container '{container}' matched no UI nodes")

    pattern = re.compile(spec["regex"])
    group_idx = int(spec.get("group", 1))
    occurrences: list[str] = []
    for ln in scoped_lines:
        for m in pattern.finditer(ln):
            val = m.group(group_idx).strip()
            if val:
                occurrences.append(val)
    if not occurrences:
        raise ScenarioExecutionError(f"export '{var_name}': regex '{spec['regex']}' matched no value")
    if len(occurrences) > 1:
        raise ScenarioExecutionError(
            f"export '{var_name}': ambiguous extraction ({len(occurrences)} matching nodes); narrow page_anchor/container/regex"
        )
    return occurrences[0]


class ScenarioAgentAdapter:
    """Thin adapter around `agent-device` commands with pinned per-role `--state-dir`."""

    def __init__(self, tools: dict[str, Any], run_cmd: Callable[..., Any]):
        self.tools = tools
        self.run_cmd = run_cmd
        self.binary = str(tools.get("agent_device") or "")

    def _device_flags(self, role: RoleRuntime) -> list[str]:
        flags = ["--platform", role.platform, "--serial" if role.platform == "android" else "--udid", role.serial]
        if role.state_dir:
            flags.extend(["--state-dir", role.state_dir])
        return flags

    def _session_flags(self, role: RoleRuntime) -> list[str]:
        flags = ["--session", role.session]
        if role.state_dir:
            flags.extend(["--state-dir", role.state_dir])
        return flags

    def open_once(self, role: RoleRuntime, *, state_root: Path) -> str:
        """Cold-launch the role's app ONCE at scenario start without clearing data. Never steals foreign sessions."""
        if not role.session:
            role.session = f"scenario-{role.role}-{uuid4().hex[:16]}"
        role_state = state_root / role.role
        role_state.mkdir(parents=True, exist_ok=True)
        role.state_dir = str(role_state)
        cmd = [
            self.binary,
            "open",
            role.app_id,
            *self._device_flags(role),
            "--session",
            role.session,
            "--relaunch",
            "--json",
        ]
        res = self.run_cmd(cmd, timeout=120.0)
        err = _agent_error(res)
        if not err:
            role.launched = True
            init_lines, _ = _snapshot_lines(res)
            role.initial_lines = init_lines or None
        return err

    def snapshot(self, role: RoleRuntime, *, timeout_s: float = 30.0) -> tuple[list[str], str]:
        if timeout_s < MIN_STEP_BUDGET_S:
            return [], f"monotonic timeout budget exhausted ({timeout_s:.3f}s < {MIN_STEP_BUDGET_S}s)"
        timeout_ms = max(250, int(timeout_s * 1000))
        cmd = [self.binary, "snapshot", "-i", "--timeout", str(timeout_ms), *self._session_flags(role), "--json"]
        res = self.run_cmd(cmd, timeout=timeout_s + 5.0)
        err = _agent_error(res)
        if err:
            return [], err
        return _snapshot_lines(res)

    def refresh(self, role: RoleRuntime, action: str, target_id: str = "", *, timeout_s: float = 20.0) -> str:
        if timeout_s < MIN_STEP_BUDGET_S:
            return f"monotonic timeout budget exhausted ({timeout_s:.3f}s < {MIN_STEP_BUDGET_S}s)"
        timeout_ms = max(250, int(timeout_s * 1000))
        if action == "pull_to_refresh":
            cmd = [
                self.binary,
                "scroll",
                "refresh",
                "--settle",
                "--timeout",
                str(timeout_ms),
                *self._session_flags(role),
                "--json",
            ]
        elif action == "tap_refresh_id":
            if not target_id:
                return "tap_refresh_id requires refresh_target_id"
            escaped_id = target_id.replace("\\", "\\\\").replace('"', '\\"')
            # Exact ID selector via `press` (supported by agent-device 0.22.8 with `--settle` + `--timeout`
            # and refuses AMBIGUOUS_MATCH instead of partial-matching like `find id`).
            cmd = [
                self.binary,
                "press",
                f'id="{escaped_id}"',
                "--settle",
                "--timeout",
                str(timeout_ms),
                *self._session_flags(role),
                "--json",
            ]
        else:
            return f"unsupported refresh_action '{action}'"
        res = self.run_cmd(cmd, timeout=timeout_s)
        return _agent_error(res)

    def replay_stage_yaml(self, role: RoleRuntime, yaml_path: Path, *, timeout_s: float = 180.0) -> tuple[str, str]:
        """Run a stage YAML inside the role's pinned session & state-dir (NO relaunch, NO engine fallback)."""
        cmd = [
            self.binary,
            "replay",
            str(yaml_path),
            "--maestro",
            *self._device_flags(role),
            "--session",
            role.session,
            "--timeout",
            str(int(timeout_s * 1000)),
            "--json",
        ]
        res = self.run_cmd(cmd, timeout=timeout_s + 15.0)
        err = _agent_error(res)
        raw_log = (getattr(res, "stdout", "") or "") + ("\n" + getattr(res, "stderr", "") if getattr(res, "stderr", "") else "")
        return err, raw_log.strip()

    def screenshot(self, role: RoleRuntime, dest: Path) -> tuple[str, int, str]:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.unlink(missing_ok=True)
        cmd = [self.binary, "screenshot", str(dest), *self._session_flags(role), "--json"]
        res = self.run_cmd(cmd, timeout=45.0)
        captured_ms = int(time.time() * 1000)
        err = _agent_error(res)
        if err:
            return "", captured_ms, err
        try:
            return _encode_png_file(dest, self.run_cmd), captured_ms, ""
        except (OSError, ValueError) as exc:
            return "", captured_ms, str(exc)

    def close(self, role: RoleRuntime) -> None:
        if not role.session:
            return
        cmd = [self.binary, "close", *self._session_flags(role), "--json"]
        try:
            self.run_cmd(cmd, timeout=20.0)
        finally:
            role.session = ""
            role.launched = False


def run_scenario(
    scenario_path: Path,
    bindings_path: Path,
    out_dir: Path,
    *,
    tools: dict[str, Any],
    run_cmd: Callable[..., Any],
    verify_device_ready: Callable[[RoleRuntime], tuple[bool, str]] | None = None,
    validate_only: bool = False,
    lock_dir: Path | None = None,
    journal_db_path: Path | None = None,
    forbidden_binding_roots: tuple[Path, ...] = (),
    require_private_bindings: bool = True,
    compiled_scenario: CompiledScenario | None = None,
    approval_id: str = "",
) -> tuple[int, dict[str, Any]]:
    """Validate and execute a v1.3.0 cross-device scenario, returning `(exit_code, summary_payload)`."""
    compiled = compiled_scenario or load_and_validate_scenario(
        scenario_path,
        bindings_path=bindings_path,
        forbidden_binding_roots=forbidden_binding_roots,
        require_private_bindings=require_private_bindings,
    )

    if validate_only:
        return 0, {
            "ok": True,
            "validate_only": True,
            "scenario_id": compiled.id,
            "scenario_type": compiled.scenario_type,
            "execution_mode": compiled.execution_mode,
            "restores_initial_role": compiled.restores_initial_role,
            "case_id": compiled.case_id,
            "environment": compiled.environment,
            "scenario_sha256": compiled.scenario_sha256,
            "bindings_sha256": compiled.bindings_sha256,
            "bundle_sha256": compiled.bundle_sha256,
            "roles": {
                k: {
                    "platform": v["platform"],
                    "device_kind": v["device_kind"],
                    "device_ref": v["device_ref"],
                    "account_ref": v["account_ref"],
                    "payment_policy": v["payment_policy"]["mode"],
                }
                for k, v in compiled.roles.items()
            },
            "stages": [{"id": s.id, "role": s.role, "effect": s.effect} for s in compiled.stages],
        }

    plugins = set(tools.get("agent_device_plugins") or ())
    if not tools.get("agent_device") or "@agent-device/maestro" not in plugins:
        raise ScenarioContractError(
            "run-scenario v1.3.0 requires agent-device + @agent-device/maestro installed "
            "(unified 4-form execution path; WDA fallback is disabled in scenario mode)"
        )

    runtimes: dict[str, RoleRuntime] = {}
    for role_name, r in compiled.roles.items():
        dev = r["device"]
        acct = r["account"]
        assert dev is not None and acct is not None
        runtimes[role_name] = RoleRuntime(
            role=role_name,
            platform=r["platform"],
            device_kind=r["device_kind"],
            serial=dev["serial"],
            app_id=r["app_id"],
            account_id=acct["account_id"],
            account_label=acct["display_label"],
            expected_id_text=acct["expected_id_text"],
            account_check=r["account_check"],
            payment_policy=r["payment_policy"],
            login_identifier=str(acct.get("login_identifier") or ""),
            login_secret_env=str(acct.get("login_secret_env") or ""),
        )

    # P0-6: Actual ios_iap_sandbox submission is fail-closed in v1.3.0 until verified build/env proof exists.
    for rt in runtimes.values():
        if rt.payment_policy["mode"] == "ios_iap_sandbox":
            return 1, {
                "ok": False,
                "status": "blocked",
                "error": (
                    f"role '{rt.role}' requests ios_iap_sandbox payment, which is fail-closed in v1.3.0 MVP "
                    "until trusted iOS test-build & StoreKit environment proof integration is completed; "
                    "use payment_policy.mode='none' for pre-funded/virtual in-app trades"
                ),
            }

    out_dir = out_dir.expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    scenario_run_id = f"scrun-{uuid4().hex[:16]}"
    acct_pair = ",".join(sorted(rt.account_id for rt in runtimes.values()))
    scope_key = f"{compiled.project_id}|{compiled.environment}|{compiled.id}|{acct_pair}"

    lease_keys: list[str] = []
    for rt in runtimes.values():
        lease_keys.append(device_resource_key(rt.platform, rt.serial))
        lease_keys.append(account_resource_key(compiled.environment, rt.account_id))
    lease_keys = list(dict.fromkeys(lease_keys))

    try:
        lease_group = acquire_leases(
            lease_keys,
            command=f"run-scenario:{compiled.id}",
            owner_id=scenario_run_id,
            timeout_s=0.0,
            lock_dir=lock_dir,
        ).acquire()
    except DeviceLeaseError as exc:
        return 1, {"ok": False, "status": "blocked", "error": str(exc)}

    adapter = ScenarioAgentAdapter(tools, run_cmd)
    journal = GlobalTransactionJournal(
        journal_db_path or default_journal_db_path(),
        out_dir,
        scope_key=scope_key,
        scenario_id=compiled.id,
        scenario_run_id=scenario_run_id,
        approval_id=approval_id,
    )
    variables: dict[str, str] = {}
    sensitive_values: list[str] = []
    stage_records: list[dict[str, Any]] = []
    overall_status = "passed"
    defect_label = ""
    reproduction_status = ""
    failure_evidence: dict[str, Any] = {}
    stop_reason = ""
    write_committed_or_unknown = False
    tx_finalized = False
    is_single_device = compiled.execution_mode == "single_device_switch"
    active_role = compiled.stages[0].role
    role_checkpoints: dict[str, dict[str, Any]] = {}

    def verify_role_identity(
        rt: RoleRuntime,
        *,
        phase: str = "startup",
        existing_lines: list[str] | None = None,
    ) -> tuple[bool, str, str, list[str]]:
        if existing_lines is not None:
            lines = existing_lines
        else:
            lines, snap_err = adapter.snapshot(rt, timeout_s=50.0)
            if snap_err:
                return (
                    False,
                    "error",
                    f"role '{rt.role}' account verification snapshot failed: {redact_text(snap_err, tuple(sensitive_values))}",
                    [],
                )
        other_ids = {
            other.expected_id_text for other in runtimes.values() if other.role != rt.role
        } | {other.account_id for other in runtimes.values() if other.role != rt.role}

        id_state, id_detail, observed = _evaluate_account_identity(lines, rt, other_ids, phase=phase)
        if id_state == "UNKNOWN" and phase in {"startup", "pre_write", "post_switch"} and rt.account_check.get("_probe_flow_text"):
            # Controlled navigation/read-only identity probe when the active page doesn't display the account ID
            probe_dir = out_dir / "probes"
            probe_dir.mkdir(parents=True, exist_ok=True)
            fd, tmp_probe = tempfile.mkstemp(prefix=f"probe-{rt.role}-", suffix=".yaml", dir=str(probe_dir))
            os.close(fd)
            tmp_probe_path = Path(tmp_probe)
            try:
                tmp_probe_path.write_text(str(rt.account_check["_probe_flow_text"]), encoding="utf-8")
                probe_err, _ = adapter.replay_stage_yaml(rt, tmp_probe_path, timeout_s=60.0)
                if probe_err:
                    return (
                        False,
                        "blocked",
                        f"role '{rt.role}' account probe failed: {redact_text(probe_err, tuple(sensitive_values))}",
                        lines,
                    )
                probe_lines, p_snap_err = adapter.snapshot(rt, timeout_s=50.0)
                if p_snap_err:
                    return (
                        False,
                        "error",
                        f"role '{rt.role}' post-probe snapshot failed: {redact_text(p_snap_err, tuple(sensitive_values))}",
                        lines,
                    )
                id_state, id_detail, observed = _evaluate_account_identity(
                    probe_lines, rt, other_ids, phase=phase
                )
                # RC-03: NEVER return stale pre-probe `lines`! Re-use the live post-probe snapshot for pre_submit_check!
                lines = probe_lines
            finally:
                tmp_probe_path.unlink(missing_ok=True)

        if id_state != "MATCH":
            return (
                False,
                "blocked",
                f"role '{rt.role}' {phase} account check={id_state}: {redact_text(id_detail, tuple(sensitive_values))}",
                lines,
            )
        return True, "passed", observed, lines

    def capture_single_role_evidence(rt: RoleRuntime, tag: str) -> dict[str, Any]:
        ev_dir = out_dir / tag
        ev_dir.mkdir(parents=True, exist_ok=True)
        t0 = int(time.time() * 1000)
        shot_path = ev_dir / f"{rt.role}.png"
        if rt.launched:
            try:
                png_b64, shot_ms, shot_err = adapter.screenshot(rt, shot_path)
            except Exception as exc:
                png_b64, shot_ms, shot_err = "", int(time.time() * 1000), f"screenshot exception: {exc}"
            try:
                lines, snap_err = adapter.snapshot(rt, timeout_s=45.0)
            except Exception as exc:
                lines, snap_err = [], f"snapshot exception: {exc}"
        else:
            png_b64, shot_ms, shot_err = "", int(time.time() * 1000), "role session not launched"
            lines, snap_err = [], "role session not launched"
        snap_ms = int(time.time() * 1000)
        redacted_lines = [redact_text(ln, tuple(sensitive_values)) for ln in lines[:120]]
        return {
            "role": rt.role,
            "platform": rt.platform,
            "device_kind": rt.device_kind,
            "serial": rt.serial,
            "captured_at_ms": shot_ms,
            "snapshot_at_ms": snap_ms,
            "duration_ms": snap_ms - t0,
            "screenshot": png_b64,
            "screenshot_path": str(shot_path) if png_b64 else "",
            "screenshot_error": redact_text(shot_err, tuple(sensitive_values)) if shot_err else "",
            "ui_excerpt": "\n".join(redacted_lines)[:8000],
            "snapshot_error": redact_text(snap_err, tuple(sensitive_values)) if snap_err else "",
        }

    def capture_all_roles_evidence(tag: str) -> dict[str, Any]:
        if is_single_device:
            roles_ev: dict[str, Any] = {}
            active_rt = runtimes[active_role]
            roles_ev[active_role] = capture_single_role_evidence(active_rt, tag)
            for rname, rt in runtimes.items():
                if rname == active_role:
                    continue
                if rname in role_checkpoints:
                    roles_ev[rname] = role_checkpoints[rname]
                else:
                    roles_ev[rname] = {
                        "role": rt.role,
                        "platform": rt.platform,
                        "device_kind": rt.device_kind,
                        "serial": rt.serial,
                        "captured_at_ms": 0,
                        "snapshot_at_ms": 0,
                        "duration_ms": 0,
                        "screenshot": "",
                        "screenshot_path": "",
                        "screenshot_error": "role not yet activated on shared device before switch",
                        "ui_excerpt": "",
                        "snapshot_error": "role not yet activated on shared device before switch",
                    }
            ts_vals = [int(ev.get("captured_at_ms") or 0) for ev in roles_ev.values() if ev.get("captured_at_ms")]
            skew_ms = (max(ts_vals) - min(ts_vals)) if len(ts_vals) >= 2 else 0
            return {"capture_skew_ms": skew_ms, "roles": roles_ev}

        def _cap(rt: RoleRuntime) -> tuple[str, dict[str, Any]]:
            return rt.role, capture_single_role_evidence(rt, tag)

        roles_ev = {}
        with ThreadPoolExecutor(max_workers=len(runtimes)) as pool:
            for rname, rec in pool.map(_cap, runtimes.values()):
                roles_ev[rname] = rec
        ts_vals = [int(ev.get("captured_at_ms") or 0) for ev in roles_ev.values() if ev.get("captured_at_ms")]
        skew_ms = (max(ts_vals) - min(ts_vals)) if len(ts_vals) >= 2 else 0
        return {"capture_skew_ms": skew_ms, "roles": roles_ev}

    try:
        # 0. Check global SQLite journal (both stage-level AND transaction-level + approval reuse) INSIDE the held lease
        prior = journal.check_unresolved_prior_writes()
        if prior is not None:
            return 1, {
                "ok": False,
                "status": "blocked",
                "error": (
                    f"unresolved prior {prior['kind']} '{prior['stage_id']}' ({prior['commit_status']}) "
                    f"for scope '{scope_key}' (prior run {prior['prior_run_id']}); "
                    "refusing duplicate transaction until manually reconciled or newly approved"
                ),
                "prior_write": prior,
            }

        # 1. Pre-flight device readiness verification
        if verify_device_ready is not None:
            for rt in runtimes.values():
                ok_dev, reason = verify_device_ready(rt)
                if not ok_dev:
                    overall_status = "blocked"
                    stop_reason = f"device preflight failed for role '{rt.role}' ({rt.device_kind} {rt.serial}): {reason}"
                    break

        # 2. Launch app(s) EXACTLY ONCE with pinned --state-dir
        state_root = out_dir / "sessions"
        if overall_status == "passed":
            if is_single_device:
                init_rt = runtimes[active_role]
                err = adapter.open_once(init_rt, state_root=state_root)
                if err:
                    overall_status = "blocked" if "DEVICE_IN_USE" in err else "error"
                    stop_reason = f"shared device initial launch failed: {redact_text(err)}"
                else:
                    for other_rt in runtimes.values():
                        if other_rt.role != init_rt.role:
                            other_rt.session = init_rt.session
                            other_rt.state_dir = init_rt.state_dir
                            other_rt.launched = init_rt.launched
            else:
                for rt in runtimes.values():
                    err = adapter.open_once(rt, state_root=state_root)
                    if err:
                        overall_status = "blocked" if "DEVICE_IN_USE" in err else "error"
                        stop_reason = f"role '{rt.role}' initial launch failed: {redact_text(err)}"
                        break

        # 3. Startup 4-state account identity verification
        if overall_status == "passed":
            if is_single_device:
                if compiled.stages[0].effect != "switch_account":
                    ok_id, id_status, detail_or_obs, _ = verify_role_identity(
                        runtimes[active_role], phase="startup", existing_lines=runtimes[active_role].initial_lines
                    )
                    if not ok_id:
                        overall_status = id_status
                        stop_reason = detail_or_obs
            else:
                observed_identities: dict[str, str] = {}
                for rt in runtimes.values():
                    ok_id, id_status, detail_or_obs, _ = verify_role_identity(
                        rt, phase="startup", existing_lines=rt.initial_lines
                    )
                    if not ok_id:
                        overall_status = id_status
                        stop_reason = detail_or_obs
                        break
                    observed_identities[rt.role] = detail_or_obs
                if overall_status == "passed" and len(set(observed_identities.values())) != len(runtimes):
                    overall_status = "blocked"
                    stop_reason = "distinct roles observed identical account identity on devices"

        # 4. Execute stages sequentially with preserved App state
        if overall_status == "passed":
            for stage in compiled.stages:
                rt = runtimes[stage.role]
                started_ms = int(time.time() * 1000)
                rec: dict[str, Any] = {
                    "id": stage.id,
                    "role": stage.role,
                    "platform": rt.platform,
                    "device_kind": rt.device_kind,
                    "serial": rt.serial,
                    "effect": stage.effect,
                    "status": "passed",
                    "execution_status": "passed",
                    "assertion_status": "passed",
                    "commit_status": "PREPARED" if stage.effect == "write_once" else "not_applicable",
                    "observation_outcome": "",
                    "refreshes_used": 0,
                    "started_at_ms": started_ms,
                    "ended_at_ms": started_ms,
                    "log": "",
                }

                try:
                    # RC-02: Build ONE unified per-stage local variable scope used by wait_until,
                    # pre_submit_check, YAML rendering, and post-stage assertions (plus this stage's own exports).
                    stage_vars: dict[str, str] = {}
                    for local_name, upstream_name in stage.inputs.items():
                        if upstream_name not in variables:
                            raise ScenarioExecutionError(
                                f"missing upstream variable '${{{upstream_name}}}' for input '{local_name}'"
                            )
                        stage_vars[local_name] = variables[upstream_name]

                    # 4a. Optional wait_until (strict monotonic budget; NEVER refreshes when page_anchor is missing!)
                    if stage.wait_until is not None:
                        wait_cfg = stage.wait_until
                        deadline = time.monotonic() + (wait_cfg["timeout_ms"] / 1000.0)
                        interval_s = wait_cfg["interval_ms"] / 1000.0
                        refreshes = 0
                        matched = False
                        last_err = ""
                        while True:
                            remaining = deadline - time.monotonic()
                            if remaining < MIN_STEP_BUDGET_S:
                                rec["observation_outcome"] = "timeout"
                                rec["refreshes_used"] = refreshes
                                rec["status"] = "failed"
                                rec["assertion_status"] = "failed"
                                last_err = last_err or f"wait_until timed out after {wait_cfg['timeout_ms']}ms"
                                break

                            lines, snap_err = adapter.snapshot(rt, timeout_s=min(20.0, remaining))
                            if snap_err:
                                last_err = f"snapshot error during wait_until: {snap_err}"
                                rec["status"] = "error"
                                rec["execution_status"] = "error"
                                break

                            if time.monotonic() > deadline:
                                rec["observation_outcome"] = "timeout"
                                rec["refreshes_used"] = refreshes
                                rec["status"] = "failed"
                                rec["assertion_status"] = "failed"
                                last_err = f"wait_until exceeded deadline ({wait_cfg['timeout_ms']}ms)"
                                break

                            joined = "\n".join(lines)
                            anchor_present = wait_cfg["page_anchor"] in joined
                            if not anchor_present:
                                last_err = f"page_anchor '{wait_cfg['page_anchor']}' missing during wait_until; refresh suppressed"
                                rec["observation_outcome"] = "timeout"
                                rec["refreshes_used"] = refreshes
                                rec["status"] = "failed"
                                rec["assertion_status"] = "failed"
                                break

                            if _match_wait_conditions(lines, wait_cfg["match"], stage_vars):
                                matched = True
                                rec["observation_outcome"] = (
                                    "observed_passively" if refreshes == 0 else "observed_after_refresh"
                                )
                                rec["refreshes_used"] = refreshes
                                break

                            remaining = deadline - time.monotonic()
                            if remaining < MIN_STEP_BUDGET_S:
                                rec["observation_outcome"] = "timeout"
                                rec["refreshes_used"] = refreshes
                                rec["status"] = "failed"
                                rec["assertion_status"] = "failed"
                                last_err = f"wait_until timed out after {wait_cfg['timeout_ms']}ms"
                                break

                            if wait_cfg["mode"] == "active_refresh" and refreshes < wait_cfg["max_refreshes"]:
                                ref_err = adapter.refresh(
                                    rt,
                                    wait_cfg["refresh_action"],
                                    wait_cfg["refresh_target_id"],
                                    timeout_s=min(15.0, remaining),
                                )
                                refreshes += 1
                                if ref_err:
                                    last_err = f"refresh '{wait_cfg['refresh_action']}' failed: {ref_err}"
                                    rec["status"] = "error"
                                    rec["execution_status"] = "error"
                                    break

                            sleep_left = deadline - time.monotonic()
                            if sleep_left > 0:
                                time.sleep(min(interval_s, sleep_left))

                        if not matched:
                            rec["ended_at_ms"] = int(time.time() * 1000)
                            rec["log"] = redact_text(last_err, tuple(sensitive_values))
                            stage_records.append(rec)
                            overall_status = rec["status"]
                            stop_reason = redact_text(f"stage '{stage.id}' wait_until {rec['status']}: {rec['log']}", tuple(sensitive_values))
                            if overall_status == "failed":
                                defect_label = "pending_confirmation"
                                reproduction_status = "not_attempted"
                            break

                    # 4b. Pre-submit checks BEFORE ANY write_once action (FULL 4-state account identity check + pre_submit_check)
                    if stage.effect == "write_once":
                        ok_id, id_status, detail_or_obs, lines = verify_role_identity(rt, phase="pre_write")
                        if not ok_id:
                            rec["status"] = id_status
                            rec["execution_status"] = id_status
                            rec["assertion_status"] = "unknown" if id_status == "error" else "blocked"
                            rec["log"] = detail_or_obs
                            rec["ended_at_ms"] = int(time.time() * 1000)
                            stage_records.append(rec)
                            overall_status = id_status
                            stop_reason = detail_or_obs
                            break

                        joined = "\n".join(lines)
                        if stage.pre_submit_check:
                            anchor = stage.pre_submit_check.get("page_anchor") or ""
                            if anchor and anchor not in joined:
                                rec["status"] = "failed"
                                rec["assertion_status"] = "failed"
                                rec["log"] = redact_text(
                                    f"pre_submit_check page_anchor '{anchor}' not visible", tuple(sensitive_values)
                                )
                            else:
                                for req_raw in stage.pre_submit_check.get("required_texts", []):
                                    if not _match_text_with_var_boundaries(req_raw, joined, stage_vars):
                                        req_resolved = _resolve_placeholders(req_raw, stage_vars)
                                        rec["status"] = "failed"
                                        rec["assertion_status"] = "failed"
                                        rec["log"] = redact_text(
                                            f"pre_submit_check required text '{req_resolved}' not visible",
                                            tuple(sensitive_values),
                                        )
                                        break
                            if rec["status"] != "passed":
                                rec["ended_at_ms"] = int(time.time() * 1000)
                                stage_records.append(rec)
                                overall_status = "failed"
                                defect_label = "pending_confirmation"
                                reproduction_status = "not_attempted"
                                stop_reason = redact_text(f"stage '{stage.id}': {rec['log']}", tuple(sensitive_values))
                                break

                    # 4b-switch. In single_device_switch mode, capture previous role's checkpoint evidence before switching away
                    if stage.effect == "switch_account":
                        if active_role != stage.role:
                            role_checkpoints[active_role] = capture_single_role_evidence(
                                runtimes[active_role], f"checkpoint-{active_role}-before-{stage.id}"
                            )
                        if rt.login_identifier:
                            stage_vars["login_identifier"] = rt.login_identifier
                        if rt.login_secret_env:
                            sec_val = os.environ.get(rt.login_secret_env, "")
                            if not sec_val:
                                rec["status"] = "blocked"
                                rec["execution_status"] = "blocked"
                                rec["assertion_status"] = "blocked"
                                rec["log"] = (
                                    f"switch_account requires env var '{rt.login_secret_env}' to be set for role '{rt.role}'"
                                )
                                rec["ended_at_ms"] = int(time.time() * 1000)
                                stage_records.append(rec)
                                overall_status = "blocked"
                                stop_reason = rec["log"]
                                break
                            stage_vars["login_secret"] = sec_val
                            sensitive_values.append(sec_val)

                    # 4c. Execute Stage YAML (if present) with AST-safe rendering + global SQLite write_once journal
                    if stage.flow_path is not None:
                        allowed_render_vars = (
                            set(stage.inputs.keys()) | SWITCH_BUILTIN_VARS
                            if stage.effect == "switch_account"
                            else set(stage.inputs.keys())
                        )
                        rendered_yaml = render_stage_yaml(
                            stage.flow_text,
                            stage_vars,
                            allowed_vars=allowed_render_vars,
                            expected_app_id=rt.app_id,
                            effect=stage.effect,
                            payment_mode=rt.payment_policy["mode"],
                            stage_id=stage.id,
                        )
                        stage_dir = out_dir / "stages" / stage.id
                        stage_dir.mkdir(parents=True, exist_ok=True)
                        fd, tmp_yaml = tempfile.mkstemp(prefix=f"{stage.id}-", suffix=".yaml", dir=str(stage_dir))
                        os.close(fd)
                        tmp_yaml_path = Path(tmp_yaml)
                        try:
                            tmp_yaml_path.write_text(rendered_yaml, encoding="utf-8")
                            if stage.effect == "write_once":
                                journal.record(stage.id, "PREPARED", detail=f"role={stage.role} sha={stage.flow_sha256[:12]}")
                                journal.record(stage.id, "SUBMITTING", detail=f"role={stage.role}")
                                rec["commit_status"] = "SUBMITTING"
                                write_committed_or_unknown = True

                            err, raw_log = adapter.replay_stage_yaml(rt, tmp_yaml_path)
                            rec["log"] = redact_text(err or raw_log or "passed", tuple(sensitive_values))[:8000]

                            if err:
                                is_assert = bool(ASSERTION_RE.search(err))
                                if stage.effect == "write_once":
                                    rec["commit_status"] = "UNKNOWN"
                                    rec["execution_status"] = "failed" if is_assert else "error"
                                    rec["assertion_status"] = "failed" if is_assert else "unknown"
                                    rec["status"] = "unknown"
                                    journal.record(stage.id, "UNKNOWN", detail=err, secrets=tuple(sensitive_values))
                                else:
                                    rec["execution_status"] = "failed" if is_assert else "error"
                                    rec["assertion_status"] = "failed" if is_assert else "unknown"
                                    rec["status"] = "failed" if is_assert else "error"
                                    if rec["status"] == "failed":
                                        defect_label = "pending_confirmation"
                                        reproduction_status = "not_attempted"
                                rec["ended_at_ms"] = int(time.time() * 1000)
                                stage_records.append(rec)
                                overall_status = rec["status"]
                                stop_reason = redact_text(
                                    f"stage '{stage.id}' {rec['status']}: {err[:300]}", tuple(sensitive_values)
                                )
                                break
                        finally:
                            tmp_yaml_path.unlink(missing_ok=True)

                    # 4c-post-switch. Immediately confirm switched-to role identity via 4-state verification
                    if stage.effect == "switch_account":
                        ok_id, id_status, detail_or_obs, _ = verify_role_identity(rt, phase="post_switch")
                        if not ok_id:
                            rec["status"] = id_status
                            rec["execution_status"] = id_status
                            rec["assertion_status"] = "unknown" if id_status == "error" else "blocked"
                            rec["log"] = detail_or_obs
                            rec["ended_at_ms"] = int(time.time() * 1000)
                            stage_records.append(rec)
                            overall_status = id_status
                            stop_reason = detail_or_obs
                            break
                        active_role = stage.role

                    # 4d. Variable export & post-stage assertions (ONLY confirm write_once AFTER receipt checks pass!)
                    if stage.exports or stage.assert_spec:
                        lines, snap_err = adapter.snapshot(rt, timeout_s=50.0)
                        if snap_err:
                            if stage.effect == "write_once":
                                rec["status"] = "unknown"
                                rec["commit_status"] = "UNKNOWN"
                                rec["execution_status"] = "error"
                                rec["assertion_status"] = "unknown"
                                journal.record(stage.id, "UNKNOWN", detail=f"post-write snapshot failed: {snap_err}")
                            else:
                                rec["status"] = "error"
                                rec["execution_status"] = "error"
                                rec["assertion_status"] = "unknown"
                            rec["log"] = redact_text(f"post-stage snapshot error: {snap_err}", tuple(sensitive_values))
                            rec["ended_at_ms"] = int(time.time() * 1000)
                            stage_records.append(rec)
                            overall_status = rec["status"]
                            stop_reason = rec["log"]
                            break

                        try:
                            for var_name, spec in stage.exports.items():
                                val = _extract_variable(lines, spec, var_name)
                                variables[var_name] = val
                                stage_vars[var_name] = val
                                if spec.get("sensitive"):
                                    sensitive_values.append(val)
                        except ScenarioExecutionError as exc:
                            rec["log"] = redact_text(str(exc), tuple(sensitive_values))
                            rec["assertion_status"] = "failed"
                            if stage.effect == "write_once":
                                rec["status"] = "unknown"
                                rec["commit_status"] = "UNKNOWN"
                                journal.record(stage.id, "UNKNOWN", detail=str(exc), secrets=tuple(sensitive_values))
                            else:
                                rec["status"] = "failed"
                                defect_label = "pending_confirmation"
                                reproduction_status = "not_attempted"
                            rec["ended_at_ms"] = int(time.time() * 1000)
                            stage_records.append(rec)
                            overall_status = rec["status"]
                            stop_reason = rec["log"]
                            break

                        if stage.assert_spec:
                            joined = "\n".join(lines)
                            for req_raw in stage.assert_spec.get("required_texts", []):
                                if not _match_text_with_var_boundaries(req_raw, joined, stage_vars):
                                    req_resolved = _resolve_placeholders(req_raw, stage_vars)
                                    rec["assertion_status"] = "failed"
                                    rec["log"] = redact_text(
                                        f"stage assert failed: expected '{req_resolved}' not visible",
                                        tuple(sensitive_values),
                                    )
                                    break
                            if rec["assertion_status"] == "passed" and stage.assert_spec.get("same_row_fields"):
                                row_fields = stage.assert_spec["same_row_fields"]
                                matched_rows = [
                                    ln for ln in lines
                                    if all(_match_text_with_var_boundaries(f, ln, stage_vars) for f in row_fields)
                                ]
                                if len(set(matched_rows)) != 1:
                                    rec["assertion_status"] = "failed"
                                    rec["log"] = redact_text(
                                        f"stage assert same_row_fields matched {len(set(matched_rows))} distinct rows (expected 1)",
                                        tuple(sensitive_values),
                                    )
                            if rec["assertion_status"] != "passed":
                                if stage.effect == "write_once":
                                    rec["status"] = "unknown"
                                    rec["commit_status"] = "UNKNOWN"
                                    journal.record(stage.id, "UNKNOWN", detail=rec["log"], secrets=tuple(sensitive_values))
                                else:
                                    rec["status"] = "failed"
                                    defect_label = "pending_confirmation"
                                    reproduction_status = "not_attempted"
                                rec["ended_at_ms"] = int(time.time() * 1000)
                                stage_records.append(rec)
                                overall_status = rec["status"]
                                stop_reason = redact_text(f"stage '{stage.id}': {rec['log']}", tuple(sensitive_values))
                                break

                    # Only mark CONFIRMED once replay + post-write export/assert all succeeded!
                    if stage.effect == "write_once" and rec["commit_status"] == "SUBMITTING":
                        rec["commit_status"] = "CONFIRMED"
                        journal.record(stage.id, "CONFIRMED", detail=f"role={stage.role}")

                    rec["ended_at_ms"] = int(time.time() * 1000)
                    stage_records.append(rec)

                except Exception as exc:
                    # RC-02: Unified exception收口 — post-write exceptions MUST persist UNKNOWN, capture evidence, and write manifest!
                    safe_err = redact_text(str(exc), tuple(sensitive_values))
                    if rec["commit_status"] == "SUBMITTING":
                        rec["commit_status"] = "UNKNOWN"
                        rec["status"] = "unknown"
                        rec["execution_status"] = "error"
                        rec["assertion_status"] = "unknown"
                        rec["log"] = f"post-write exception: {safe_err}"[:8000]
                        journal.record(stage.id, "UNKNOWN", detail=safe_err, secrets=tuple(sensitive_values))
                        overall_status = "unknown"
                    else:
                        rec["status"] = "error"
                        rec["execution_status"] = "error"
                        rec["assertion_status"] = "unknown"
                        rec["log"] = f"stage exception: {safe_err}"[:8000]
                        overall_status = "error"
                    rec["ended_at_ms"] = int(time.time() * 1000)
                    stage_records.append(rec)
                    stop_reason = f"stage '{stage.id}' exception: {safe_err}"
                    break

        # Mark remaining unexecuted stages explicitly as `not_attempted`
        executed_ids = {s["id"] for s in stage_records}
        for stage in compiled.stages:
            if stage.id not in executed_ids:
                rt = runtimes[stage.role]
                stage_records.append({
                    "id": stage.id,
                    "role": stage.role,
                    "platform": rt.platform,
                    "device_kind": rt.device_kind,
                    "serial": rt.serial,
                    "effect": stage.effect,
                    "status": "not_attempted",
                    "execution_status": "not_attempted",
                    "assertion_status": "not_attempted",
                    "commit_status": "not_attempted",
                    "observation_outcome": "",
                    "refreshes_used": 0,
                    "started_at_ms": 0,
                    "ended_at_ms": 0,
                    "log": "",
                })

        # Capture parallel dual-device evidence (final on pass, or synchronized failure scene)
        evidence_tag = "final" if overall_status == "passed" else "failure"
        failure_evidence = capture_all_roles_evidence(evidence_tag)

        # Check dual-device final screenshots BEFORE persisting manifest & finalizing transaction!
        missing_shots = [
            rname for rname, rev in (failure_evidence.get("roles") or {}).items()
            if not rev.get("screenshot")
        ]
        if overall_status == "passed" and missing_shots:
            overall_status = "error"
            stop_reason = f"incomplete dual-device evidence: missing screenshot(s) for {missing_shots}"

        redacted_vars = {
            k: ("[redacted]" if v in sensitive_values else redact_text(v, tuple(sensitive_values)))
            for k, v in variables.items()
        }
        manifest = {
            "schema": SCENARIO_REPORT_SCHEMA,
            "scenario_run_id": scenario_run_id,
            "project_id": compiled.project_id,
            "requirement_id": compiled.requirement_id,
            "scenario_id": compiled.id,
            "scenario_type": compiled.scenario_type,
            "execution_mode": compiled.execution_mode,
            "case_id": compiled.case_id,
            "title": compiled.title,
            "environment": compiled.environment,
            "environment_revision": "scenario-launch-v1",
            "scenario_sha256": compiled.scenario_sha256,
            "bindings_sha256": compiled.bindings_sha256,
            "bundle_sha256": compiled.bundle_sha256,
            "run_status": overall_status,
            "stop_reason": redact_text(stop_reason, tuple(sensitive_values)),
            "defect_label": defect_label,
            "reproduction_status": reproduction_status,
            "reproduction_attempts": 1 if overall_status == "failed" else 0,
            "retry_policy": "forbidden_after_commit" if write_committed_or_unknown else "single_pass",
            "roles": {
                rname: {
                    "role": rt.role,
                    "platform": rt.platform,
                    "device_kind": rt.device_kind,
                    "serial": rt.serial,
                    "app_id": rt.app_id,
                    "account_id": rt.account_id,
                    "payment_policy": rt.payment_policy["mode"],
                }
                for rname, rt in runtimes.items()
            },
            "variables": redacted_vars,
            "stages": stage_records,
            "evidence": failure_evidence,
        }
        manifest_path = out_dir / "scenario-manifest.json"
        payload = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
        if len(payload.encode("utf-8")) > MAX_MANIFEST_BYTES:
            raise ScenarioExecutionError(f"scenario manifest exceeds {MAX_MANIFEST_BYTES // (1024 * 1024)} MiB limit")
        # RC-01: Atomically persist scenario-manifest.json WHILE leases are held and BEFORE recording COMPLETED!
        atomic_write(manifest_path, payload)

        if write_committed_or_unknown:
            if overall_status == "passed":
                journal.finalize_transaction("COMPLETED", detail="manifest persisted; all stages and dual-device evidence verified")
            else:
                journal.finalize_transaction(
                    "RECONCILIATION_REQUIRED",
                    detail=stop_reason or overall_status,
                    secrets=tuple(sensitive_values),
                )
            tx_finalized = True

    finally:
        if write_committed_or_unknown and not tx_finalized:
            try:
                journal.finalize_transaction(
                    "RECONCILIATION_REQUIRED",
                    detail=stop_reason or "aborted before manifest persistence / transaction finalization",
                    secrets=tuple(sensitive_values),
                )
            except Exception:
                pass
        closed_sessions: set[str] = set()
        for rt in runtimes.values():
            if rt.session and rt.session not in closed_sessions:
                closed_sessions.add(rt.session)
                try:
                    adapter.close(rt)
                except Exception:
                    pass
            else:
                rt.session = ""
                rt.launched = False
        lease_group.release()

    exit_code = 0 if overall_status == "passed" else 1
    return exit_code, {
        "ok": overall_status == "passed",
        "scenario_run_id": scenario_run_id,
        "scenario_id": compiled.id,
        "execution_mode": compiled.execution_mode,
        "status": overall_status,
        "defect_label": defect_label,
        "reproduction_status": reproduction_status,
        "stop_reason": manifest["stop_reason"],
        "manifest_path": str(manifest_path),
        "journal_path": str(journal.journal_path),
        "stages": [
            {
                "id": s["id"],
                "role": s["role"],
                "status": s["status"],
                "execution_status": s["execution_status"],
                "commit_status": s["commit_status"],
                "assertion_status": s["assertion_status"],
            }
            for s in stage_records
        ],
    }
