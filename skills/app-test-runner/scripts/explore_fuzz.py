#!/usr/bin/env python3
"""High-level Bombadil External Mobile Exploration Orchestrator (`explore-fuzz`).

Coordinates:
1. Discovering `bombadil` CLI (`v0.9.0+`) and `agent-device`.
2. Detaching long-lived host daemons (`adb start-server`) in their own session
   before invoking Bombadil so Bombadil's driver process-group cleanup NEVER
   kills host ADB or emulators (per `bombadil-rpc/PROTOCOL.md`).
3. Acquiring `device_lease` exclusive lock for the target device.
4. Running `bombadil external test` (continuous exploration) or
   `bombadil external fuzz` (multi-run campaign) with `bombadil_mobile_driver.py`.
5. Extracting binary trace states & screenshots via `bombadil trace --json --screenshots`.
6. Optionally running `bombadil external shrink` when a property violation is found.
7. Exporting the minimal violation action sequence as a runnable `launch-v1`
   standard Maestro `.yaml` reproduction flow and emitting `explore-manifest.json`
   (`schema: explore-report-v1`) compatible with `build_report.py`.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_ROOT = SCRIPT_DIR.parent
DEFAULT_BASE_SPEC = SKILL_ROOT / "templates" / "base_mobile.spec.ts"
DRIVER_SCRIPT = SCRIPT_DIR / "bombadil_mobile_driver.py"

if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
REPORT_SCRIPTS = SKILL_ROOT.parent / "app-test-report" / "scripts"
if str(REPORT_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(REPORT_SCRIPTS))

from build_report import MAX_SCREENSHOT_BYTES, atomic_write, png_details
from device_lease import acquire_leases, device_resource_key

EXPLORE_REPORT_SCHEMA = "explore-report-v1"
DURATION_RE = re.compile(r"^\d+[smhd]$")


def find_bombadil_bin() -> str | None:
    """Find installed Bombadil binary on PATH or standard user bin dirs."""
    found = shutil.which("bombadil")
    if found:
        return found
    for candidate in (
        Path.home() / ".local" / "bin" / "bombadil",
        Path.home() / ".cargo" / "bin" / "bombadil",
        Path("/opt/homebrew/bin/bombadil"),
        Path("/usr/local/bin/bombadil"),
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def ensure_detached_adb_server(adb_bin: str | None) -> None:
    """Start adb server in a detached session so Bombadil's process-group cleanup cannot kill it."""
    if not adb_bin:
        return
    try:
        subprocess.run(
            [adb_bin, "start-server"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            timeout=10.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def _yaml_quote(value: str) -> str:
    return json.dumps(str(value), ensure_ascii=False)


def action_to_maestro_lines(action: Any) -> list[str]:
    """Translate a single Bombadil concrete mobile action into standard Maestro YAML step(s)."""
    if action is None:
        return []
    if isinstance(action, str):
        kind, params = action, {}
    elif isinstance(action, dict) and len(action) == 1:
        kind, raw = next(iter(action.items()))
        params = raw if isinstance(raw, dict) else {}
    else:
        return [f"# Unsupported action: {json.dumps(action, ensure_ascii=False)[:120]}"]

    if kind == "Back":
        return ["- back"]
    if kind == "Wait":
        return ["- waitForAnimationToEnd"]
    if kind == "Relaunch":
        return ["- launchApp:\n    stopApp: true"]
    if kind == "Scroll":
        direction = str(params.get("direction") or "down").lower()
        if direction == "up":
            return ["- swipe:\n    direction: DOWN"]
        if direction == "left":
            return ["- swipe:\n    direction: RIGHT"]
        if direction == "right":
            return ["- swipe:\n    direction: LEFT"]
        return ["- scroll"]
    if kind == "Tap":
        res_id = str(params.get("resource_id") or params.get("id") or "").strip()
        label = str(params.get("label") or params.get("text") or "").strip()
        occ = int(params.get("occurrence") or 0)
        if res_id:
            if occ > 0:
                return [f"- tapOn:\n    id: {_yaml_quote(res_id)}\n    index: {occ}"]
            return [f"- tapOn:\n    id: {_yaml_quote(res_id)}"]
        if label:
            if occ > 0:
                return [f"- tapOn:\n    text: {_yaml_quote(label)}\n    index: {occ}"]
            return [f"- tapOn: {_yaml_quote(label)}"]
        return [f"# Unresolved Tap target: {json.dumps(params, ensure_ascii=False)[:120]}"]
    if kind == "TypeText":
        res_id = str(params.get("resource_id") or params.get("id") or "").strip()
        label = str(params.get("label") or "").strip()
        text = str(params.get("text") or "")
        lines: list[str] = []
        if res_id:
            lines.append(f"- tapOn:\n    id: {_yaml_quote(res_id)}")
        elif label:
            lines.append(f"- tapOn: {_yaml_quote(label)}")
        lines.append(f"- inputText: {_yaml_quote(text)}")
        return lines
    return [f"# Custom action {kind}: {json.dumps(params, ensure_ascii=False)[:120]}"]


def trace_to_maestro_yaml(
    app_id: str,
    actions_seq: list[Any],
    *,
    property_name: str = "",
    note: str = "",
) -> str:
    """Render a runnable `launch-v1` Maestro YAML reproduction flow from a Bombadil trace action list."""
    header = [
        f"# Auto-generated by mobile-app-agent explore-fuzz (Bombadil)",
    ]
    if property_name:
        header.append(f"# Violated LTL property: {property_name}")
    if note:
        header.append(f"# {note}")
    header.extend([
        f"appId: {app_id}",
        "---",
        "- launchApp:",
        "    stopApp: true",
    ])
    body: list[str] = []
    for idx, act in enumerate(actions_seq, start=1):
        converted = action_to_maestro_lines(act)
        if converted:
            body.append(f"# Step {idx}")
            body.extend(converted)
    if not body:
        body.append("- waitForAnimationToEnd")
    return "\n".join(header + body) + "\n"


def export_bombadil_trace(
    bombadil_bin: str,
    trace_path: Path,
    screenshots_dir: Path,
) -> list[dict[str, Any]]:
    """Run `bombadil trace <trace> --json --screenshots <dir>` and parse per-state JSON lines."""
    if not trace_path.is_file():
        return []
    screenshots_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [bombadil_bin, "trace", str(trace_path), "--json", "--screenshots", str(screenshots_dir)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        text=True,
        errors="replace",
        timeout=60.0,
        check=False,
    )
    records: list[dict[str, Any]] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


def _summarize_violation_detail(v: dict[str, Any]) -> str:
    name = str(v.get("name") or "unknown_property")
    raw = json.dumps(v.get("violation") or {}, ensure_ascii=False)
    m = re.search(r'"condition"\s*:\s*"([^"]+)"', raw)
    if m:
        return f"{name}: condition {m.group(1)} evaluated false"
    return f"{name}: {raw[:240]}"


def _read_screenshot_for_report(path: Path) -> tuple[str, str]:
    """Read PNG/JPEG screenshot into (base64_str, media_type) bounded by MAX_SCREENSHOT_BYTES."""
    if not path.is_file():
        return "", ""
    data = path.read_bytes()
    if not data or len(data) > MAX_SCREENSHOT_BYTES:
        return "", ""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        b64 = base64.b64encode(data).decode("ascii")
        try:
            png_details(b64, "screenshot")
            return b64, "image/png"
        except Exception:
            return "", ""
    if data.startswith(b"\xff\xd8\xff"):
        return base64.b64encode(data).decode("ascii"), "image/jpeg"
    return "", ""


def _parse_trace_summary(
    records: list[dict[str, Any]],
    screenshots_dir: Path,
) -> dict[str, Any]:
    """Extract unique screens, crashes, tracking count, and first violations from Bombadil trace records."""
    unique_screens: set[str] = set()
    crashes: list[dict[str, Any]] = []
    tracking_events_count = 0
    actions_so_far: list[Any] = []
    violations_by_name: dict[str, dict[str, Any]] = {}

    for rec in records:
        idx = int(rec.get("index") or 0)
        meta = rec.get("metadata") if isinstance(rec.get("metadata"), dict) else {}
        action = meta.get("action")
        if idx > 0 and action is not None:
            actions_so_far.append(action)
        state = meta.get("state") if isinstance(meta.get("state"), dict) else {}
        fp = str(state.get("screen_fingerprint") or "")
        if fp:
            unique_screens.add(fp)
        for cr in state.get("crashes") or []:
            if isinstance(cr, dict):
                crashes.append({**cr, "step_index": idx})
        tracking_events_count += len(state.get("tracking_events") or [])

        shot_field = rec.get("screenshot")
        shot_path = Path(shot_field) if isinstance(shot_field, str) and shot_field else None
        if shot_path is None:
            for ext in ("png", "jpg", "jpeg"):
                cand = screenshots_dir / f"{idx}.{ext}"
                if cand.is_file():
                    shot_path = cand
                    break

        for viol in meta.get("violations") or []:
            if not isinstance(viol, dict):
                continue
            vname = str(viol.get("name") or "unnamed_property")
            if vname in violations_by_name:
                continue
            b64, mime = _read_screenshot_for_report(shot_path) if shot_path else ("", "")
            violations_by_name[vname] = {
                "property": vname,
                "step_index": idx,
                "summary": _summarize_violation_detail(viol),
                "actions": list(actions_so_far),
                "foreground_app": str(state.get("foreground_app") or ""),
                "error_hints": list(state.get("error_hints") or []),
                "crashes": list(state.get("crashes") or []),
                "screenshot_path": str(shot_path) if shot_path and shot_path.is_file() else "",
                "screenshot": b64,
                "screenshot_mime": mime,
            }

    return {
        "steps_executed": max(0, len(records) - 1),
        "states_recorded": len(records),
        "unique_screens": len(unique_screens),
        "crashes": crashes,
        "tracking_events_count": tracking_events_count,
        "violations": list(violations_by_name.values()),
    }


def _find_campaign_traces(base_trace: Path, mode: str) -> list[Path]:
    if mode == "test":
        return [base_trace] if base_trace.is_file() else []
    stem = base_trace.stem
    suffix = base_trace.suffix
    parent = base_trace.parent
    matches = sorted(
        p for p in parent.glob(f"{stem}-*{suffix}")
        if p.is_file()
    )
    if base_trace.is_file() and base_trace not in matches:
        matches.insert(0, base_trace)
    return matches


def _duration_to_seconds(expr: str) -> float:
    m = re.fullmatch(r"(\d+)([smhd])", expr.strip())
    if not m:
        raise ValueError(f"invalid duration '{expr}': expected e.g. 60s, 5m, 1h")
    n = int(m.group(1))
    unit = {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]
    return float(n * unit)


def run_explore_fuzz(
    *,
    platform: str,
    serial: str,
    app_id: str,
    out_dir: Path,
    tools: dict[str, Any],
    spec_path: Path | None = None,
    mode: str = "test",
    duration: str = "3m",
    run_duration: str = "90s",
    exit_on_violation: bool = True,
    shrink: bool = False,
    shrink_timeout: str = "2m",
    swarm: bool = False,
    weights_path: Path | None = None,
    allow_logout: bool = False,
    deny_pattern: str = "",
    focus_texts: list[str] | None = None,
    enable_tracking_log: bool = False,
    no_screenshots: bool = False,
    stall_timeout_ms: int = 45_000,
    driver_cmd_override: list[str] | None = None,
    lock_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """Run Bombadil external exploration on a mobile device, optionally shrink, export YAML + manifest."""
    if mode not in {"test", "fuzz"}:
        raise ValueError(f"mode must be 'test' or 'fuzz', got {mode!r}")
    for label, val in (("duration", duration), ("run_duration", run_duration), ("shrink_timeout", shrink_timeout)):
        if not DURATION_RE.fullmatch(val.strip()):
            raise ValueError(f"invalid {label} '{val}': expected format like '60s', '5m', '1h'")

    bombadil_bin = tools.get("bombadil") or find_bombadil_bin()
    if not bombadil_bin:
        raise ValueError(
            "bombadil CLI not found. Install v0.9.0 binary: "
            "curl -fSL https://github.com/antithesishq/bombadil/releases/download/v0.9.0/bombadil-aarch64-darwin "
            "-o ~/.local/bin/bombadil && chmod +x ~/.local/bin/bombadil"
        )
    if driver_cmd_override is None and not tools.get("agent_device"):
        raise ValueError("agent-device binary not found; install via `npm install -g agent-device`")

    resolved_spec = (spec_path or DEFAULT_BASE_SPEC).expanduser().resolve()
    if not resolved_spec.is_file():
        raise ValueError(f"specification file not found: {resolved_spec}")
    if weights_path is not None and not weights_path.expanduser().resolve().is_file():
        raise ValueError(f"weights file not found: {weights_path}")

    out_dir = out_dir.expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    trace_base = out_dir / "trace.bin"
    screenshots_root = out_dir / "screenshots"
    repro_dir = out_dir / "repro"
    repro_dir.mkdir(parents=True, exist_ok=True)

    if driver_cmd_override is not None:
        driver_cmd = list(driver_cmd_override)
    else:
        driver_cmd = [
            sys.executable, "-u", str(DRIVER_SCRIPT),
            "--platform", platform,
            "--serial", serial,
            "--app-id", app_id,
            "--agent-device", str(tools["agent_device"]),
            "--stall-timeout-ms", str(stall_timeout_ms),
        ]
        if tools.get("adb"):
            driver_cmd += ["--adb", str(tools["adb"])]
        if allow_logout:
            driver_cmd.append("--allow-logout")
        if deny_pattern:
            driver_cmd += ["--deny-pattern", deny_pattern]
        for ft in (focus_texts or []):
            if ft.strip():
                driver_cmd += ["--focus-text", ft.strip()]
        if enable_tracking_log:
            driver_cmd.append("--enable-tracking-log")
        if no_screenshots:
            driver_cmd.append("--no-screenshots")

    # Detach adb server before Bombadil starts so driver-group cleanup never kills host adb!
    if platform == "android" and driver_cmd_override is None:
        ensure_detached_adb_server(tools.get("adb"))

    explore_run_id = f"explore-{int(time.time())}"
    started_at = time.time()

    with acquire_leases([device_resource_key(platform, serial)], command="explore-fuzz", lock_dir=lock_dir):
        cmd = [bombadil_bin, "external", mode, "--specification", str(resolved_spec),
               "--output-path", str(trace_base), "--output-path-overwrite"]
        if exit_on_violation:
            cmd.append("--exit-on-violation")
        if mode == "test":
            cmd += ["--time-limit", duration]
        else:
            cmd += ["--time-limit-fuzz", duration, "--time-limit-run", run_duration, "--parallelism", "1"]
            if swarm:
                cmd.append("--swarm")
            if weights_path is not None:
                cmd += ["--weights", str(weights_path.expanduser().resolve())]
        cmd += ["--", *driver_cmd]

        wall_timeout = _duration_to_seconds(duration) + 120.0
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
            errors="replace",
            timeout=wall_timeout,
            check=False,
        )
        run_log = (proc.stdout + ("\n" + proc.stderr if proc.stderr else "")).strip()
        (out_dir / "bombadil.log").write_text(run_log + "\n", encoding="utf-8")

        traces = _find_campaign_traces(trace_base, mode)
        total_steps = 0
        total_states = 0
        unique_screen_fps: set[str] = set()
        all_crashes: list[dict[str, Any]] = []
        total_tracking = 0
        all_violations: list[dict[str, Any]] = []
        first_violated_trace: Path | None = None

        for t_idx, tpath in enumerate(traces):
            sdir = screenshots_root / f"run-{t_idx}"
            recs = export_bombadil_trace(bombadil_bin, tpath, sdir)
            (out_dir / f"trace-{t_idx}.jsonl").write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in recs) + ("\n" if recs else ""),
                encoding="utf-8",
            )
            summary = _parse_trace_summary(recs, sdir)
            total_steps += summary["steps_executed"]
            total_states += summary["states_recorded"]
            for r in recs:
                fp = str(((r.get("metadata") or {}).get("state") or {}).get("screen_fingerprint") or "")
                if fp:
                    unique_screen_fps.add(fp)
            all_crashes.extend(summary["crashes"])
            total_tracking += summary["tracking_events_count"]
            for v in summary["violations"]:
                v["trace_path"] = str(tpath)
                all_violations.append(v)
                if first_violated_trace is None:
                    first_violated_trace = tpath

        shrunk_trace_path = ""
        shrink_log = ""
        if shrink and first_violated_trace is not None and all_violations:
            first_prop = all_violations[0]["property"]
            if len(all_violations[0]["actions"]) > 1:
                shrunk_out = out_dir / "shrunk.bin"
                sh_cmd = [
                    bombadil_bin, "external", "shrink",
                    "--trace", str(first_violated_trace),
                    "--specification", str(resolved_spec),
                    "--property", first_prop,
                    "--output-path", str(shrunk_out),
                    "--output-path-overwrite",
                    "--time-limit", shrink_timeout,
                    "--parallelism", "1",
                    "--calibration-runs", "1",
                    "--confirmation-runs-max", "2",
                    "--", *driver_cmd,
                ]
                sh_proc = subprocess.run(
                    sh_cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    stdin=subprocess.DEVNULL,
                    text=True,
                    errors="replace",
                    timeout=_duration_to_seconds(shrink_timeout) + 120.0,
                    check=False,
                )
                shrink_log = (sh_proc.stdout + ("\n" + sh_proc.stderr if sh_proc.stderr else "")).strip()
                (out_dir / "shrink.log").write_text(shrink_log + "\n", encoding="utf-8")
                if shrunk_out.is_file():
                    shrunk_trace_path = str(shrunk_out)
                    sh_sdir = screenshots_root / "shrunk"
                    sh_recs = export_bombadil_trace(bombadil_bin, shrunk_out, sh_sdir)
                    sh_summary = _parse_trace_summary(sh_recs, sh_sdir)
                    for sv in sh_summary["violations"]:
                        if sv["property"] == first_prop:
                            all_violations[0]["original_steps"] = len(all_violations[0]["actions"])
                            all_violations[0]["shrunk_steps"] = len(sv["actions"])
                            all_violations[0]["actions"] = sv["actions"]
                            if sv["screenshot"]:
                                all_violations[0]["screenshot"] = sv["screenshot"]
                                all_violations[0]["screenshot_mime"] = sv["screenshot_mime"]
                                all_violations[0]["screenshot_path"] = sv["screenshot_path"]
                            break

        # Export runnable standard Maestro YAML repro flow for each violated property
        for v_idx, v in enumerate(all_violations, start=1):
            safe_prop = re.sub(r"[^A-Za-z0-9_-]+", "_", v["property"]).strip("_")[:48] or f"violation_{v_idx}"
            yaml_path = repro_dir / f"repro_{v_idx:02d}_{safe_prop}.yaml"
            yaml_text = trace_to_maestro_yaml(
                app_id,
                v["actions"],
                property_name=v["property"],
                note=v["summary"],
            )
            yaml_path.write_text(yaml_text, encoding="utf-8")
            v["repro_yaml_path"] = str(yaml_path)
            v["repro_yaml"] = yaml_text

    elapsed_ms = int((time.time() - started_at) * 1000)
    if all_violations:
        run_status = "failed"
    elif proc.returncode == 0:
        run_status = "passed"
    elif proc.returncode == 2:
        run_status = "failed"
    else:
        run_status = "error"

    manifest = {
        "schema": EXPLORE_REPORT_SCHEMA,
        "explore_run_id": explore_run_id,
        "platform": platform,
        "serial": serial,
        "app_id": app_id,
        "spec_path": str(resolved_spec),
        "mode": mode,
        "duration": duration,
        "elapsed_ms": elapsed_ms,
        "run_status": run_status,
        "bombadil_exit_code": proc.returncode,
        "trace_paths": [str(p) for p in traces],
        "shrunk_trace_path": shrunk_trace_path,
        "metrics": {
            "steps_executed": total_steps,
            "states_recorded": total_states,
            "unique_screens": len(unique_screen_fps),
            "violations_count": len(all_violations),
            "crashes_count": len(all_crashes),
            "tracking_events_count": total_tracking,
        },
        "violations": all_violations,
        "crashes": all_crashes[:30],
        "log_excerpt": run_log[-4000:],
        "shrink_log_excerpt": shrink_log[-2000:],
    }
    manifest_path = out_dir / "explore-manifest.json"
    atomic_write(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")

    cli_summary = {
        "ok": run_status != "error",
        "explore_run_id": explore_run_id,
        "run_status": run_status,
        "manifest_path": str(manifest_path),
        "metrics": manifest["metrics"],
        "violations": [
            {
                "property": v["property"],
                "step_index": v["step_index"],
                "summary": v["summary"],
                "repro_steps": len(v["actions"]),
                "repro_yaml_path": v["repro_yaml_path"],
                "screenshot_path": v["screenshot_path"],
            }
            for v in all_violations
        ],
        "shrunk_trace_path": shrunk_trace_path,
    }
    exit_code = 0 if run_status == "passed" else 1
    return exit_code, cli_summary
