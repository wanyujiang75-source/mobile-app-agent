#!/usr/bin/env python3
"""Fetch & clean ThinkingData (数数) analytics tracking tables from Feishu Sheets, Bitable, Wiki, or local CSV/JSON.

Backend fallback chain (`--backend auto`, default):
  1. Official Feishu CLI (`lark-cli`):
     - Wiki URL -> `lark-cli wiki +node-get` to resolve `obj_type` (sheet / bitable) and `obj_token`
     - Feishu Sheets -> `lark-cli sheets +workbook-info` + `lark-cli sheets +csv-get`
     - Feishu Bitable -> `lark-cli base +table-list` + `+field-list` + `+record-list --format json`
  2. Automatic fallback to configured Feishu MCP (`feishu-mcp`) when `lark-cli` is unavailable or fails.
  3. Direct local `.csv` / `.json` file reading (no network required).

Cleaning features tailored for real tracking sheets:
- Merged-cell forward-fill on event identifier columns (event_name / 事件名 / 事件英文名 / #event_name)
- Deprecated / strikethrough row filtering (keeps excluded summary for auditability)
- Optional `--sheet` / `--table` and `--version` filtering
- Outputs clean Markdown (`tracking_table.md`) + structured rows JSON (`raw_tables.json`)
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sys
import urllib.request
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from fetch_feishu_prd import (
    _StdioMcpClient,
    find_lark_cli,
    find_mcp_command,
    parse_cli_json,
    run_lark_cli,
)

ROW_PREFIX_RE = re.compile(r"^\[row=\d+\]\s*")
DEPRECATED_VALUE_RE = re.compile(
    r"~~.+?~~|已废弃|已下线|已划掉|废弃|下线|删除|暂不上报|不上报|取消埋点|deprecated|removed",
    re.IGNORECASE,
)
EVENT_COL_HINTS = (
    "事件英文名", "事件名", "事件名称", "事件id", "埋点事件", "event_name", "event name", "#event_name", "event",
)
STATUS_COL_HINTS = ("状态", "是否上线", "是否上报", "备注", "status", "state", "remark", "note")
VERSION_COL_HINTS = ("版本", "版本号", "迭代", "上线版本", "version", "release")


def parse_feishu_table_ref(ref: str) -> tuple[str, str]:
    """Identify source kind ('local', 'sheets', 'bitable', 'wiki') and token/path."""
    s = ref.strip()
    p = Path(s).expanduser()
    if p.is_file():
        return "local", str(p.resolve())
    for kind, pattern in (
        ("sheets", r"/sheets/([A-Za-z0-9_-]+)"),
        ("bitable", r"/base/([A-Za-z0-9_-]+)"),
        ("wiki", r"/wiki/([A-Za-z0-9_-]+)"),
    ):
        m = re.search(pattern, s)
        if m:
            return kind, m.group(1)
    if s.startswith(("sht", "Sht")):
        return "sheets", s
    if s.startswith(("bas", "Bas", "app")):
        return "bitable", s
    raise ValueError(
        f"Unrecognized Feishu tracking table reference: {ref!r}. "
        "Provide a Feishu /sheets/, /base/, or /wiki/ URL, or a local .csv/.json file."
    )


def _cell_to_text(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, list):
        parts = [_cell_to_text(x) for x in val]
        return ", ".join(p for p in parts if p)
    if isinstance(val, dict):
        for k in ("text", "name", "value", "label", "title"):
            if k in val and val[k] is not None:
                return _cell_to_text(val[k])
        return json.dumps(val, ensure_ascii=False)
    return str(val).strip()


def parse_csv_rows(csv_text: str) -> tuple[list[str], list[dict[str, str]]]:
    """Parse RFC-4180 CSV (stripping lark-cli `[row=N]` prefixes if present) into headers + row dicts."""
    cleaned_lines = [ROW_PREFIX_RE.sub("", line) for line in csv_text.splitlines()]
    reader = list(csv.reader(io.StringIO("\n".join(cleaned_lines))))
    # Find first non-empty row as header
    header_idx = next((i for i, r in enumerate(reader) if any(c.strip() for c in r)), None)
    if header_idx is None:
        return [], []
    raw_headers = [c.strip() for c in reader[header_idx]]
    headers: list[str] = []
    seen: dict[str, int] = {}
    for idx, h in enumerate(raw_headers):
        name = h or f"col_{idx + 1}"
        if name in seen:
            seen[name] += 1
            name = f"{name}_{seen[name]}"
        else:
            seen[name] = 1
        headers.append(name)

    rows: list[dict[str, str]] = []
    for raw in reader[header_idx + 1:]:
        if not any(c.strip() for c in raw):
            continue
        row = {headers[i]: (raw[i].strip() if i < len(raw) else "") for i in range(len(headers))}
        rows.append(row)
    return headers, rows


def _is_event_col(col_name: str) -> bool:
    low = col_name.strip().lower()
    return any(hint in low for hint in EVENT_COL_HINTS)


def _is_status_col(col_name: str) -> bool:
    low = col_name.strip().lower()
    return any(hint in low for hint in STATUS_COL_HINTS)


def _is_version_col(col_name: str) -> bool:
    low = col_name.strip().lower()
    return any(hint in low for hint in VERSION_COL_HINTS)


def clean_tracking_rows(
    headers: list[str],
    rows: list[dict[str, str]],
    *,
    version_filter: str = "",
) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
    """Forward-fill merged event columns, filter deprecated/strikethrough rows, and optionally filter by version."""
    event_cols = [h for h in headers if _is_event_col(h)]
    status_cols = [h for h in headers if _is_status_col(h)]
    version_cols = [h for h in headers if _is_version_col(h)]
    last_event_vals: dict[str, str] = {}

    kept: list[dict[str, str]] = []
    excluded: list[dict[str, Any]] = []
    ver_needle = version_filter.strip().lower()

    for idx, raw_row in enumerate(rows, start=1):
        row = {h: _cell_to_text(raw_row.get(h, "")) for h in headers}
        if not any(row.values()):
            continue

        # Forward-fill merged event columns when this row carries property/detail data under the same event
        if event_cols:
            has_primary_event = any(row.get(c) for c in event_cols)
            if has_primary_event:
                for c in event_cols:
                    if row.get(c):
                        last_event_vals[c] = row[c]
            elif last_event_vals:
                for c, prev in last_event_vals.items():
                    if not row.get(c):
                        row[c] = prev

        # Check deprecated/strikethrough markers in event/status columns (or strikethrough anywhere)
        dep_reason = ""
        for c in event_cols + status_cols:
            val = row.get(c, "")
            if val and DEPRECATED_VALUE_RE.search(val):
                dep_reason = f"{c}={val[:60]}"
                break
        if not dep_reason:
            for c, val in row.items():
                if "~~" in val and DEPRECATED_VALUE_RE.search(val):
                    dep_reason = f"{c}={val[:60]}"
                    break
        if dep_reason:
            excluded.append({"row_index": idx, "reason": f"deprecated ({dep_reason})", "row": row})
            continue

        if ver_needle and version_cols:
            ver_blob = " ".join(row.get(c, "").lower() for c in version_cols)
            if ver_blob.strip() and ver_needle not in ver_blob:
                excluded.append({"row_index": idx, "reason": f"version_mismatch ({ver_blob.strip()[:40]})", "row": row})
                continue

        kept.append(row)

    return kept, excluded


def render_tables_markdown(tables: list[dict[str, Any]], *, source: str, backend: str) -> str:
    lines = [
        "# 数数（ThinkingData）埋点需求清洗结果",
        "",
        f"- 来源：`{source}`",
        f"- 提取通道：`{backend}`",
        f"- 有效子表数：{len(tables)}",
        "",
    ]
    for tbl in tables:
        title = tbl["name"]
        headers = tbl["headers"]
        rows = tbl["rows"]
        excluded = tbl.get("excluded") or []
        lines.append(f"## 表：{title}（有效 {len(rows)} 行，已过滤 {len(excluded)} 行）")
        lines.append("")
        if headers and rows:
            esc = lambda s: str(s).replace("|", "\\|").replace("\n", " ")
            lines.append("| " + " | ".join(esc(h) for h in headers) + " |")
            lines.append("| " + " | ".join("---" for _ in headers) + " |")
            for r in rows:
                lines.append("| " + " | ".join(esc(r.get(h, "")) for h in headers) + " |")
            lines.append("")
        else:
            lines.append("_（无有效数据行）_")
            lines.append("")
        if excluded:
            lines.append(f"> 已过滤 {len(excluded)} 行（废弃/删除线或非目标版本）：")
            for ex in excluded[:10]:
                lines.append(f"> - 第 {ex['row_index']} 行：{ex['reason']}")
            if len(excluded) > 10:
                lines.append(f"> - ... 另有 {len(excluded) - 10} 行省略")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _fetch_local(path_str: str, *, version_filter: str = "") -> list[dict[str, Any]]:
    path = Path(path_str)
    if path.suffix.lower() == ".json":
        obj = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(obj, list) and obj and isinstance(obj[0], dict):
            headers = list(dict.fromkeys(k for r in obj if isinstance(r, dict) for k in r.keys()))
            raw_rows = [{h: _cell_to_text(r.get(h, "")) for h in headers} for r in obj if isinstance(r, dict)]
            kept, excluded = clean_tracking_rows(headers, raw_rows, version_filter=version_filter)
            return [{"name": path.stem, "headers": headers, "rows": kept, "excluded": excluded}]
        raise ValueError("local JSON tracking table must be a non-empty array of row objects")
    csv_text = path.read_text(encoding="utf-8-sig")
    headers, raw_rows = parse_csv_rows(csv_text)
    kept, excluded = clean_tracking_rows(headers, raw_rows, version_filter=version_filter)
    return [{"name": path.stem, "headers": headers, "rows": kept, "excluded": excluded}]


def _col_index_to_letter(col_count: int) -> str:
    """Convert 1-based column count (e.g. 1->A, 26->Z, 27->AA) to Excel/Feishu column letters."""
    n = max(1, int(col_count))
    chars: list[str] = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        chars.append(chr(ord("A") + rem))
    return "".join(reversed(chars))


def _extract_mcp_app_credentials(mcp_cmd: list[str], mcp_env: dict[str, str]) -> tuple[str, str, str]:
    """Extract Feishu/Lark app_id, app_secret, and API domain from the configured MCP command/env/config."""
    app_id = mcp_env.get("LARK_APP_ID") or mcp_env.get("FEISHU_APP_ID") or ""
    app_secret = mcp_env.get("LARK_APP_SECRET") or mcp_env.get("FEISHU_APP_SECRET") or ""
    domain = mcp_env.get("LARK_DOMAIN") or mcp_env.get("FEISHU_DOMAIN") or "https://open.feishu.cn"

    i = 0
    cfg_path = ""
    while i < len(mcp_cmd):
        arg = mcp_cmd[i]
        nxt = mcp_cmd[i + 1] if i + 1 < len(mcp_cmd) else ""
        if arg in {"-a", "--app-id"} and nxt:
            app_id = nxt
            i += 2
            continue
        if arg in {"-s", "--app-secret"} and nxt:
            app_secret = nxt
            i += 2
            continue
        if arg in {"-d", "--domain"} and nxt:
            domain = nxt
            i += 2
            continue
        if arg in {"-c", "--config"} and nxt:
            cfg_path = nxt
            i += 2
            continue
        i += 1

    if cfg_path and (not app_id or not app_secret):
        p = Path(cfg_path).expanduser()
        if p.is_file():
            try:
                cfg = json.loads(p.read_text(encoding="utf-8"))
                app_id = app_id or str(cfg.get("appId") or cfg.get("app_id") or "")
                app_secret = app_secret or str(cfg.get("appSecret") or cfg.get("app_secret") or "")
                domain = str(cfg.get("domain") or domain)
            except Exception:
                pass

    if domain == "feishu":
        domain = "https://open.feishu.cn"
    elif domain == "lark":
        domain = "https://open.larksuite.com"
    return app_id.strip(), app_secret.strip(), domain.rstrip("/")


def _fetch_feishu_tenant_token(app_id: str, app_secret: str, domain: str) -> str:
    url = f"{domain}/open-apis/auth/v3/tenant_access_token/internal"
    body = json.dumps({"app_id": app_id, "app_secret": app_secret}).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json; charset=utf-8"}, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if data.get("code") != 0 or not data.get("tenant_access_token"):
        raise RuntimeError(f"Feishu tenant_access_token failed: code={data.get('code')} msg={data.get('msg')}")
    return str(data["tenant_access_token"])


def _fetch_sheet_values_v2(
    spreadsheet_token: str,
    sheet_id: str,
    *,
    row_count: int,
    col_count: int,
    tenant_token: str,
    domain: str,
) -> list[list[Any]]:
    max_r = min(max(1, int(row_count or 200)), 2000)
    max_c = min(max(1, int(col_count or 26)), 52)
    rng = f"{sheet_id}!A1:{_col_index_to_letter(max_c)}{max_r}"
    url = f"{domain}/open-apis/sheets/v2/spreadsheets/{spreadsheet_token}/values/{rng}?valueRenderOption=ToString"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {tenant_token}"}, method="GET")
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if data.get("code") != 0:
        raise RuntimeError(f"Feishu sheets v2 values read failed: code={data.get('code')} msg={data.get('msg')}")
    return ((data.get("data") or {}).get("valueRange") or {}).get("values") or []


def _grid_to_headers_and_rows(
    values: list[list[Any]],
    merges: list[dict[str, Any]] | None = None,
) -> tuple[list[str], list[dict[str, str]]]:
    if not values:
        return [], []
    width = max((len(r) for r in values if isinstance(r, list)), default=0)
    grid = [
        [_cell_to_text(r[c]) if isinstance(r, list) and c < len(r) else "" for c in range(width)]
        for r in values
    ]
    # Expand Feishu spreadsheet merges accurately across merged row/column spans
    for m in (merges or []):
        if not isinstance(m, dict):
            continue
        sr = int(m.get("start_row_index", 0))
        er = int(m.get("end_row_index", sr))
        sc = int(m.get("start_column_index", 0))
        ec = int(m.get("end_column_index", sc))
        if 0 <= sr < len(grid) and 0 <= sc < width:
            val = grid[sr][sc]
            if val:
                for rr in range(sr, min(er + 1, len(grid))):
                    for cc in range(sc, min(ec + 1, width)):
                        if not grid[rr][cc]:
                            grid[rr][cc] = val

    header_idx = next((i for i, r in enumerate(grid) if any(c.strip() for c in r)), None)
    if header_idx is None:
        return [], []
    raw_headers = grid[header_idx]
    # Trim trailing all-empty columns
    last_non_empty_col = max(
        (c for r in grid[header_idx:] for c, v in enumerate(r) if v.strip()),
        default=len(raw_headers) - 1,
    )
    headers: list[str] = []
    seen: dict[str, int] = {}
    for idx in range(last_non_empty_col + 1):
        name = raw_headers[idx].strip() or f"col_{idx + 1}"
        if name in seen:
            seen[name] += 1
            name = f"{name}_{seen[name]}"
        else:
            seen[name] = 1
        headers.append(name)

    rows: list[dict[str, str]] = []
    for r in grid[header_idx + 1:]:
        row = {headers[i]: (r[i] if i < len(r) else "") for i in range(len(headers))}
        if any(row.values()):
            rows.append(row)
    return headers, rows


def _fetch_via_cli(
    kind: str,
    token: str,
    raw_ref: str,
    *,
    lark_bin: str,
    identity: str = "auto",
    sheet_filter: str = "",
    version_filter: str = "",
) -> list[dict[str, Any]]:
    if kind == "wiki":
        node_ref = raw_ref if "http" in raw_ref else token
        node_doc = run_lark_cli(lark_bin, ["wiki", "+node-get", "--node-token", node_ref], identity=identity)
        node = (node_doc.get("data") or {}).get("node") or node_doc.get("node") or node_doc
        obj_type = str(node.get("obj_type") or "").lower()
        obj_token = str(node.get("obj_token") or "").strip()
        if obj_type == "sheet" and obj_token:
            kind, token = "sheets", obj_token
        elif obj_type == "bitable" and obj_token:
            kind, token = "bitable", obj_token
        else:
            raise RuntimeError(f"Wiki node is obj_type={obj_type!r}, expected 'sheet' or 'bitable'")

    tables: list[dict[str, Any]] = []
    filter_low = sheet_filter.strip().lower()

    if kind == "sheets":
        wb = run_lark_cli(lark_bin, ["sheets", "+workbook-info", "--spreadsheet-token", token], identity=identity)
        sheets = wb.get("sheets") or (wb.get("data") or {}).get("sheets") or []
        for sh in sheets:
            if not isinstance(sh, dict):
                continue
            sid = str(sh.get("sheet_id") or sh.get("sheetId") or "").strip()
            title = str(sh.get("title") or sid).strip()
            if not sid:
                continue
            if sh.get("hidden") and not filter_low:
                continue
            if filter_low and filter_low not in title.lower() and filter_low != sid.lower():
                continue
            csv_doc = run_lark_cli(
                lark_bin,
                ["sheets", "+csv-get", "--spreadsheet-token", token, "--sheet-id", sid],
                identity=identity,
            )
            csv_text = str(csv_doc.get("csv") or (csv_doc.get("data") or {}).get("csv") or "")
            headers, raw_rows = parse_csv_rows(csv_text)
            kept, excluded = clean_tracking_rows(headers, raw_rows, version_filter=version_filter)
            tables.append({"id": sid, "name": title, "headers": headers, "rows": kept, "excluded": excluded})
        return tables

    if kind == "bitable":
        tl = run_lark_cli(lark_bin, ["base", "+table-list", "--base-token", token, "--json"], identity=identity)
        items = tl.get("items") or tl.get("tables") or (tl.get("data") or {}).get("items") or []
        for tbl in items:
            if not isinstance(tbl, dict):
                continue
            tid = str(tbl.get("table_id") or "").strip()
            tname = str(tbl.get("name") or tid).strip()
            if not tid:
                continue
            if filter_low and filter_low not in tname.lower() and filter_low != tid.lower():
                continue
            fl = run_lark_cli(
                lark_bin,
                ["base", "+field-list", "--base-token", token, "--table-id", tid, "--json"],
                identity=identity,
            )
            field_items = fl.get("items") or fl.get("fields") or (fl.get("data") or {}).get("items") or []
            headers = [str(f.get("field_name") or f.get("name") or "").strip() for f in field_items if isinstance(f, dict)]
            headers = [h for h in headers if h]

            raw_rows: list[dict[str, str]] = []
            offset = 0
            while True:
                rl = run_lark_cli(
                    lark_bin,
                    [
                        "base", "+record-list", "--base-token", token, "--table-id", tid,
                        "--format", "json", "--limit", "200", "--offset", str(offset),
                    ],
                    identity=identity,
                )
                recs = rl.get("records") or rl.get("items") or (rl.get("data") or {}).get("items") or []
                if not recs:
                    break
                for rec in recs:
                    if not isinstance(rec, dict):
                        continue
                    fields = rec.get("fields") if isinstance(rec.get("fields"), dict) else rec
                    if not headers:
                        headers = [str(k) for k in fields.keys() if k not in {"record_id", "id"}]
                    raw_rows.append({h: _cell_to_text(fields.get(h, "")) for h in headers})
                if len(recs) < 200 or not rl.get("has_more"):
                    break
                offset += len(recs)
            kept, excluded = clean_tracking_rows(headers, raw_rows, version_filter=version_filter)
            tables.append({"id": tid, "name": tname, "headers": headers, "rows": kept, "excluded": excluded})
        return tables

    raise ValueError(f"unsupported Feishu kind: {kind}")


def _fetch_via_mcp(
    kind: str,
    token: str,
    *,
    mcp_cmd: list[str],
    mcp_env: dict[str, str],
    sheet_filter: str = "",
    version_filter: str = "",
) -> list[dict[str, Any]]:
    filter_low = sheet_filter.strip().lower()
    tables: list[dict[str, Any]] = []

    def _read_sheets_target(client: _StdioMcpClient, sp_token: str, target_sid: str = "") -> None:
        meta = client.call_tool(
            ["sheets_v3_spreadsheetSheet_query", "sheets_v3_spreadsheet_sheet_query"],
            {"path": {"spreadsheet_token": sp_token}},
        )
        sheets = (meta.get("data") or {}).get("sheets") or meta.get("sheets") or []
        app_id, app_secret, domain = _extract_mcp_app_credentials(mcp_cmd, mcp_env)
        if not app_id or not app_secret:
            raise RuntimeError(
                f"Found {len(sheets)} sheet(s) via feishu-mcp, but missing app_id/app_secret to read cell values via Sheets v2 API."
            )
        tenant_token = _fetch_feishu_tenant_token(app_id, app_secret, domain)
        for sh in sheets:
            if not isinstance(sh, dict):
                continue
            sid = str(sh.get("sheet_id") or "").strip()
            title = str(sh.get("title") or sid).strip()
            if not sid:
                continue
            if target_sid and sid != target_sid:
                continue
            if sh.get("hidden") and not filter_low and not target_sid:
                continue
            if filter_low and filter_low not in title.lower() and filter_low != sid.lower():
                continue
            gp = sh.get("grid_properties") if isinstance(sh.get("grid_properties"), dict) else {}
            values = _fetch_sheet_values_v2(
                sp_token,
                sid,
                row_count=int(gp.get("row_count") or 200),
                col_count=int(gp.get("column_count") or 20),
                tenant_token=tenant_token,
                domain=domain,
            )
            headers, raw_rows = _grid_to_headers_and_rows(values, sh.get("merges"))
            kept, excluded = clean_tracking_rows(headers, raw_rows, version_filter=version_filter)
            if headers and (kept or excluded):
                tables.append({"id": sid, "name": title, "headers": headers, "rows": kept, "excluded": excluded})

    def _read_bitable_target(client: _StdioMcpClient, app_token: str, target_tid: str = "") -> None:
        tl = client.call_tool(
            ["bitable_v1_appTable_list", "bitable_v1_app_table_list"],
            {"path": {"app_token": app_token}},
        )
        items = (tl.get("data") or {}).get("items") or tl.get("items") or []
        for tbl in items:
            if not isinstance(tbl, dict):
                continue
            tid = str(tbl.get("table_id") or "").strip()
            tname = str(tbl.get("name") or tid).strip()
            if not tid:
                continue
            if target_tid and tid != target_tid:
                continue
            if filter_low and filter_low not in tname.lower() and filter_low != tid.lower():
                continue
            fl = client.call_tool(
                ["bitable_v1_appTableField_list", "bitable_v1_app_table_field_list"],
                {"path": {"app_token": app_token, "table_id": tid}},
            )
            field_items = (fl.get("data") or {}).get("items") or fl.get("items") or []
            headers = [str(f.get("field_name") or "").strip() for f in field_items if isinstance(f, dict) and f.get("field_name")]
            raw_rows: list[dict[str, str]] = []
            page_token = ""
            while True:
                params: dict[str, Any] = {"page_size": 200}
                if page_token:
                    params["page_token"] = page_token
                rl = client.call_tool(
                    ["bitable_v1_appTableRecord_search", "bitable_v1_app_table_record_search"],
                    {"path": {"app_token": app_token, "table_id": tid}, "params": params, "data": {}},
                )
                data_obj = rl.get("data") or rl
                recs = data_obj.get("items") or []
                for rec in recs:
                    if not isinstance(rec, dict):
                        continue
                    fields = rec.get("fields") if isinstance(rec.get("fields"), dict) else {}
                    if not headers:
                        headers = list(fields.keys())
                    raw_rows.append({h: _cell_to_text(fields.get(h, "")) for h in headers})
                if not data_obj.get("has_more") or not data_obj.get("page_token"):
                    break
                page_token = str(data_obj["page_token"])
            kept, excluded = clean_tracking_rows(headers, raw_rows, version_filter=version_filter)
            tables.append({"id": tid, "name": tname, "headers": headers, "rows": kept, "excluded": excluded})

    with _StdioMcpClient(mcp_cmd, mcp_env) as client:
        if kind == "wiki":
            node_res = client.call_tool(
                ["wiki_v2_space_getNode", "wiki_v2_space_get_node"],
                {"params": {"token": token}},
            )
            node = (node_res.get("data") or {}).get("node") or node_res.get("node") or {}
            obj_type = str(node.get("obj_type") or "").lower()
            obj_token = str(node.get("obj_token") or "").strip()
            if obj_type == "sheet" and obj_token:
                kind, token = "sheets", obj_token
            elif obj_type == "bitable" and obj_token:
                kind, token = "bitable", obj_token
            elif obj_type == "docx" and obj_token:
                kind, token = "docx", obj_token
            else:
                raise RuntimeError(f"Wiki node is obj_type={obj_type!r}, expected 'sheet', 'bitable', or 'docx'")

        if kind == "docx":
            # Scan embedded sheet / bitable blocks inside the PRD document
            embedded_sheets: list[tuple[str, str]] = []
            embedded_bitables: list[tuple[str, str]] = []
            page_token = ""
            for _ in range(10):
                params: dict[str, Any] = {"page_size": 500}
                if page_token:
                    params["page_token"] = page_token
                blk_res = client.call_tool(
                    ["docx_v1_documentBlock_list", "docx_v1_document_block_list"],
                    {"path": {"document_id": token}, "params": params},
                )
                items = blk_res.get("items") or (blk_res.get("data") or {}).get("items") or []
                for it in items:
                    if not isinstance(it, dict):
                        continue
                    sht = it.get("sheet")
                    if isinstance(sht, dict) and sht.get("token"):
                        raw_tok = str(sht["token"])
                        if "_" in raw_tok:
                            sp_tok, sid = raw_tok.split("_", 1)
                            embedded_sheets.append((sp_tok, sid))
                        else:
                            embedded_sheets.append((raw_tok, ""))
                    bt = it.get("bitable")
                    if isinstance(bt, dict) and bt.get("token"):
                        raw_tok = str(bt["token"])
                        if "_" in raw_tok:
                            app_tok, tid = raw_tok.split("_", 1)
                            embedded_bitables.append((app_tok, tid))
                        else:
                            embedded_bitables.append((raw_tok, ""))
                has_more = bool(blk_res.get("has_more") or (blk_res.get("data") or {}).get("has_more"))
                page_token = str(blk_res.get("page_token") or (blk_res.get("data") or {}).get("page_token") or "")
                if not has_more or not page_token:
                    break
            for sp_tok, sid in dict.fromkeys(embedded_sheets):
                _read_sheets_target(client, sp_tok, target_sid=sid)
            for app_tok, tid in dict.fromkeys(embedded_bitables):
                _read_bitable_target(client, app_tok, target_tid=tid)
            if not tables:
                raise RuntimeError(f"No embedded Feishu sheet or bitable tracking tables found inside docx '{token}'")
            return tables

        if kind == "bitable":
            _read_bitable_target(client, token)
            return tables

        if kind == "sheets":
            _read_sheets_target(client, token)
            return tables

        raise ValueError(f"unsupported kind for MCP: {kind}")


def fetch_feishu_tracking(
    ref: str,
    *,
    out_dir: Path,
    backend: str = "auto",
    identity: str = "auto",
    sheet_filter: str = "",
    version_filter: str = "",
) -> dict[str, Any]:
    kind, token = parse_feishu_table_ref(ref)
    out_dir = out_dir.expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    used_backend = ""
    fallback_reason = ""
    if kind == "local":
        tables = _fetch_local(token, version_filter=version_filter)
        used_backend = "local"
    else:
        lark_bin = find_lark_cli() if backend in {"auto", "cli"} else None
        mcp_info = find_mcp_command() if backend in {"auto", "mcp"} else None
        tables = []
        cli_err = ""
        if lark_bin:
            try:
                tables = _fetch_via_cli(
                    kind, token, ref,
                    lark_bin=lark_bin,
                    identity=identity,
                    sheet_filter=sheet_filter,
                    version_filter=version_filter,
                )
                used_backend = "lark-cli"
            except Exception as exc:
                cli_err = str(exc)
                if backend == "cli":
                    raise
        if not used_backend:
            if mcp_info:
                fallback_reason = cli_err or "lark-cli not installed"
                tables = _fetch_via_mcp(
                    kind, token,
                    mcp_cmd=mcp_info[0],
                    mcp_env=mcp_info[1],
                    sheet_filter=sheet_filter,
                    version_filter=version_filter,
                )
                used_backend = "feishu-mcp"
            else:
                raise RuntimeError(
                    f"Unable to fetch Feishu tracking table ({cli_err or 'neither lark-cli nor feishu-mcp available'}). "
                    "Install `@larksuite/cli` (`lark-cli`) or configure `feishu-mcp`, or export the sheet to local CSV."
                )

    raw_json_path = out_dir / "raw_tables.json"
    md_path = out_dir / "tracking_table.md"
    raw_json_path.write_text(json.dumps({"source": ref, "backend": used_backend, "tables": tables}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(render_tables_markdown(tables, source=ref, backend=used_backend), encoding="utf-8")

    return {
        "ok": True,
        "source": ref,
        "kind": kind,
        "backend": used_backend,
        "fallback_reason": fallback_reason,
        "table_count": len(tables),
        "total_rows": sum(len(t["rows"]) for t in tables),
        "excluded_rows": sum(len(t.get("excluded") or []) for t in tables),
        "markdown_path": str(md_path),
        "raw_json_path": str(raw_json_path),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", help="Feishu Sheets (/sheets/), Bitable (/base/), Wiki (/wiki/) URL, or local .csv/.json path")
    parser.add_argument("--out-dir", type=Path, default=Path("./tracking"), help="Output directory (default: ./tracking)")
    parser.add_argument("--backend", choices=["auto", "cli", "mcp"], default="auto")
    parser.add_argument("--as", dest="identity", choices=["auto", "user", "bot"], default="auto")
    parser.add_argument("--sheet", dest="sheet_filter", default="", help="Optional sheet/table name or ID substring filter")
    parser.add_argument("--version", dest="version_filter", default="", help="Optional version substring filter (e.g. 3.19.1)")
    args = parser.parse_args(argv)

    try:
        result = fetch_feishu_tracking(
            args.source,
            out_dir=args.out_dir,
            backend=args.backend,
            identity=args.identity,
            sheet_filter=args.sheet_filter,
            version_filter=args.version_filter,
        )
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
