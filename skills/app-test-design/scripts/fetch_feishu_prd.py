#!/usr/bin/env python3
"""Fetch and clean Feishu/Lark PRDs via official lark-cli with automatic Feishu MCP fallback."""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

WHITEBOARD_TAG_RE = re.compile(
    r'<whiteboard\b[^>]*\btoken=["\']([A-Za-z0-9_-]+)["\'][^>]*>(?:</whiteboard>)?',
    re.IGNORECASE,
)
CITE_TAG_RE = re.compile(r"<cite\b([^>]*)>(?:</cite>)?", re.IGNORECASE)
ATTR_RE = re.compile(r'([A-Za-z0-9_-]+)=["\']([^"\']*)["\']')
FEISHU_FILE_RE = re.compile(
    r"https?://(?:[A-Za-z0-9-]+\.)?(?:feishu\.cn|larksuite\.com)/file/([A-Za-z0-9_-]+)"
)
WIKI_URL_RE = re.compile(r"/wiki/([A-Za-z0-9_-]+)")
DOCX_URL_RE = re.compile(r"/docx/([A-Za-z0-9_-]+)")


def find_lark_cli() -> str | None:
    found = shutil.which("lark-cli")
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/lark-cli", "/usr/local/bin/lark-cli"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def find_mcp_command() -> tuple[list[str], dict[str, str]] | None:
    """Resolve Feishu MCP stdio command from Antigravity/Codex/default lark-mcp config."""
    home = Path.home()
    env = dict(os.environ)
    env["PATH"] = f"/opt/homebrew/bin:/usr/local/bin:{env.get('PATH', '/usr/bin:/bin')}"

    # 1. Antigravity global mcp_config.json
    agy_mcp = home / ".gemini/config/mcp_config.json"
    if agy_mcp.is_file():
        try:
            data = json.loads(agy_mcp.read_text(encoding="utf-8"))
            servers = data.get("mcpServers") if isinstance(data, dict) else None
            if isinstance(servers, dict):
                for key in ("feishu", "lark", "lark-mcp", "feishu-mcp"):
                    srv = servers.get(key)
                    if isinstance(srv, dict) and srv.get("command"):
                        cmd = [str(srv["command"]), *[str(a) for a in (srv.get("args") or [])]]
                        if isinstance(srv.get("env"), dict):
                            env.update({str(k): str(v) for k, v in srv["env"].items()})
                        return cmd, env
        except Exception:
            pass

    # 2. Codex config.toml [mcp_servers.feishu]
    codex_cfg = home / ".codex/config.toml"
    if codex_cfg.is_file():
        try:
            import tomllib

            parsed = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
            servers = parsed.get("mcp_servers")
            if isinstance(servers, dict):
                for key in ("feishu", "lark", "lark-mcp", "feishu-mcp"):
                    srv = servers.get(key)
                    if isinstance(srv, dict) and srv.get("command"):
                        cmd = [str(srv["command"]), *[str(a) for a in (srv.get("args") or [])]]
                        if isinstance(srv.get("env"), dict):
                            env.update({str(k): str(v) for k, v in srv["env"].items()})
                        return cmd, env
        except Exception:
            pass

    # 3. Default ~/.config/lark-mcp/config.json + installed lark-mcp
    default_cfg = home / ".config/lark-mcp/config.json"
    if default_cfg.is_file():
        node_bin = shutil.which("node") or (
            "/opt/homebrew/bin/node" if os.path.isfile("/opt/homebrew/bin/node") else None
        )
        cli_js = "/opt/homebrew/lib/node_modules/@larksuiteoapi/lark-mcp/dist/cli.js"
        if node_bin and os.path.isfile(cli_js):
            return [node_bin, cli_js, "mcp", "--config", str(default_cfg)], env
        lark_mcp_bin = shutil.which("lark-mcp") or (
            "/opt/homebrew/bin/lark-mcp" if os.path.isfile("/opt/homebrew/bin/lark-mcp") else None
        )
        if lark_mcp_bin:
            return [lark_mcp_bin, "mcp", "--config", str(default_cfg)], env
    return None


def parse_cli_json(raw: str) -> dict[str, Any]:
    text = raw.strip()
    if not text:
        raise ValueError("lark-cli returned empty output")
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    if start >= 0:
        parsed = json.loads(text[start:])
        if isinstance(parsed, dict):
            return parsed
    raise ValueError(f"Unable to parse lark-cli JSON output: {text[:240]}")


def run_lark_cli(
    cli_bin: str,
    args: list[str],
    *,
    identity: str = "auto",
    timeout: int = 60,
    cwd: Path | None = None,
) -> dict[str, Any]:
    cmd = [cli_bin, *args]
    if identity in ("user", "bot"):
        cmd.extend(["--as", identity])
    env = dict(os.environ)
    env["LARK_CLI_NO_PROXY_WARN"] = "1"
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        env=env,
        cwd=str(cwd) if cwd else None,
        timeout=timeout,
    )
    output = proc.stdout.strip() or proc.stderr.strip()
    if proc.returncode != 0:
        try:
            err_json = parse_cli_json(output)
            err_msg = (
                err_json.get("error", {}).get("message")
                if isinstance(err_json.get("error"), dict)
                else err_json.get("error") or err_json.get("message") or output
            )
        except Exception:
            err_msg = output or f"exit code {proc.returncode}"
        raise RuntimeError(f"lark-cli {' '.join(args[:2])} failed: {err_msg}")
    data = parse_cli_json(proc.stdout)
    if data.get("ok") is False:
        err = data.get("error") or data.get("message") or data
        raise RuntimeError(f"lark-cli {' '.join(args[:2])} error: {err}")
    return data


def _clean_text(text: str) -> str:
    cleaned = html.unescape(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned


def _node_text_info(node: dict[str, Any]) -> tuple[str, bool]:
    txt_obj = node.get("text")
    if isinstance(txt_obj, dict):
        raw = _clean_text(str(txt_obj.get("text") or ""))
        line_through = bool(txt_obj.get("line_through"))
        return raw, line_through
    if isinstance(txt_obj, str):
        return _clean_text(txt_obj), False
    return "", False


def _node_pos(node: dict[str, Any]) -> tuple[float, float]:
    y = node.get("y")
    x = node.get("x")
    try:
        yf = float(y) if y is not None else 0.0
    except (TypeError, ValueError):
        yf = 0.0
    try:
        xf = float(x) if x is not None else 0.0
    except (TypeError, ValueError):
        xf = 0.0
    return (yf, xf)


def _format_label(text: str, line_through: bool) -> str:
    single = re.sub(r"\s*\n\s*", " / ", text).strip()
    if line_through:
        return f"~~{single}~~ [删除线/已废弃]"
    return single


def _extract_connector_endpoints(node: dict[str, Any]) -> tuple[str | None, str | None, str]:
    conn = node.get("connector")
    if not isinstance(conn, dict):
        return None, None, ""
    start_id = (
        (conn.get("start") or {}).get("attached_object", {}).get("id")
        or (conn.get("start_object") or {}).get("id")
    )
    end_id = (
        (conn.get("end") or {}).get("attached_object", {}).get("id")
        or (conn.get("end_object") or {}).get("id")
    )
    caption_parts: list[str] = []
    captions = conn.get("captions")
    if isinstance(captions, dict):
        for item in captions.get("data") or []:
            if isinstance(item, dict) and item.get("text"):
                caption_parts.append(_clean_text(str(item["text"])))
    elif isinstance(captions, list):
        for item in captions:
            if isinstance(item, dict) and item.get("text"):
                caption_parts.append(_clean_text(str(item["text"])))
    text, _ = _node_text_info(node)
    if text:
        caption_parts.append(text)
    caption = " / ".join(re.sub(r"\s*\n\s*", " / ", p).strip() for p in caption_parts if p)
    return start_id, end_id, caption


def render_whiteboard_markdown(
    token: str,
    nodes: list[dict[str, Any]],
    *,
    preview_relpath: str | None = None,
) -> tuple[str, dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for n in nodes:
        nid = str(n.get("id") or "")
        if nid:
            by_id[nid] = n

    mind_nodes: dict[str, dict[str, Any]] = {}
    mind_children: dict[str, list[str]] = {}
    mind_parents: dict[str, str] = {}
    section_nodes: list[dict[str, Any]] = []
    image_tokens: list[str] = []
    connectors: list[dict[str, Any]] = []

    for n in nodes:
        ntype = str(n.get("type") or "")
        nid = str(n.get("id") or "")
        if ntype == "mind_map" and nid:
            mind_nodes[nid] = n
            mm = n.get("mind_map") or n.get("mind_map_node") or {}
            pid = str(mm.get("parent_id") or "") if isinstance(mm, dict) else ""
            if pid:
                mind_parents[nid] = pid
                mind_children.setdefault(pid, []).append(nid)
        elif ntype == "section":
            section_nodes.append(n)
        elif ntype == "image":
            img = n.get("image")
            if isinstance(img, dict) and img.get("token"):
                image_tokens.append(str(img["token"]))
        elif ntype == "connector":
            connectors.append(n)

    node_to_section: dict[str, str] = {}
    section_titles: dict[str, str] = {}
    for sec in section_nodes:
        sid = str(sec.get("id") or "")
        sec_info = sec.get("section") if isinstance(sec.get("section"), dict) else {}
        title = _clean_text(str(sec_info.get("title") or "")) or sid or "未命名分区"
        section_titles[sid] = title
        queue = [str(c) for c in (sec.get("children") or []) if c]
        seen_q: set[str] = set()
        while queue:
            cid = queue.pop(0)
            if cid in seen_q:
                continue
            seen_q.add(cid)
            node_to_section[cid] = sid
            child = by_id.get(cid)
            if child and isinstance(child.get("children"), list):
                queue.extend(str(gc) for gc in child["children"] if gc)
    for nid, n in by_id.items():
        if nid in node_to_section:
            continue
        cur = n.get("parent_id")
        hops = 0
        while cur and hops < 10:
            cur_s = str(cur)
            if cur_s in section_titles:
                node_to_section[nid] = cur_s
                break
            parent_node = by_id.get(cur_s)
            cur = parent_node.get("parent_id") if parent_node else None
            hops += 1

    lines: list[str] = [f"### 飞书画板 `{token}`（共 {len(nodes)} 节点）"]
    if preview_relpath:
        lines.append(f"- 预览图：`{preview_relpath}`")

    if mind_nodes:
        lines.append("")
        lines.append("#### 思维导图结构")
        roots = [
            nid
            for nid in mind_nodes
            if not mind_parents.get(nid) or mind_parents[nid] not in mind_nodes
        ]
        roots.sort(key=lambda nid: _node_pos(mind_nodes[nid]))
        visited: set[str] = set()

        def emit_mind(nid: str, depth: int) -> None:
            if nid in visited or depth > 20:
                return
            visited.add(nid)
            node = mind_nodes[nid]
            text, lt = _node_text_info(node)
            label = _format_label(text, lt) if text else "(空节点)"
            lines.append(f"{'  ' * depth}- {label}")
            kids = list(mind_children.get(nid, []))
            kids.sort(key=lambda cid: _node_pos(mind_nodes[cid]))
            for cid in kids:
                emit_mind(cid, depth + 1)

        for r in roots:
            emit_mind(r, 0)
        for nid in sorted(mind_nodes, key=lambda x: _node_pos(mind_nodes[x])):
            if nid not in visited:
                emit_mind(nid, 0)

    text_nodes_by_sec: dict[str, list[dict[str, Any]]] = {}
    node_labels: dict[str, str] = {}
    for n in nodes:
        ntype = str(n.get("type") or "")
        if ntype in ("mind_map", "connector", "paint", "section", "group"):
            continue
        text, lt = _node_text_info(n)
        if not text:
            continue
        nid = str(n.get("id") or "")
        label = _format_label(text, lt)
        if nid:
            node_labels[nid] = label
        sid = node_to_section.get(nid, "")
        text_nodes_by_sec.setdefault(sid, []).append(n)

    if text_nodes_by_sec:
        lines.append("")
        lines.append("#### 画板文本与流程节点")
        sec_keys = sorted(
            text_nodes_by_sec.keys(),
            key=lambda s: (0 if s == "" else 1, section_titles.get(s, "")),
        )
        for sid in sec_keys:
            if sid:
                lines.append(f"- **分区：{section_titles[sid]}**")
                indent = "  - "
            else:
                indent = "- "
            items = sorted(text_nodes_by_sec[sid], key=_node_pos)
            for item in items:
                text, lt = _node_text_info(item)
                lines.append(f"{indent}{_format_label(text, lt)}")

    edges: list[str] = []
    for c in connectors:
        s_id, e_id, cap = _extract_connector_endpoints(c)
        if s_id and e_id and s_id in node_labels and e_id in node_labels:
            if cap:
                edges.append(f"- {node_labels[s_id]} --[{cap}]--> {node_labels[e_id]}")
            else:
                edges.append(f"- {node_labels[s_id]} --> {node_labels[e_id]}")
    if edges:
        lines.append("")
        lines.append("#### 流程连线关系")
        lines.extend(edges)

    unique_imgs = list(dict.fromkeys(image_tokens))
    if unique_imgs:
        lines.append("")
        lines.append(
            f"- 画板内嵌图片：共 {len(unique_imgs)} 张（如需视觉细节，可用 `lark-cli docs +media-download --token <token> --type media --output <path>` 或 `--download-previews` 查看）"
        )

    stats = {
        "token": token,
        "node_count": len(nodes),
        "mind_map_count": len(mind_nodes),
        "text_node_count": len(node_labels),
        "edge_count": len(edges),
        "image_count": len(unique_imgs),
        "image_tokens": unique_imgs,
        "sections": list(section_titles.values()),
    }
    return "\n".join(lines).strip(), stats


def extract_citations(markdown: str) -> list[dict[str, str]]:
    cites: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for m in CITE_TAG_RE.finditer(markdown):
        attrs = dict(ATTR_RE.findall(m.group(1)))
        key = (attrs.get("doc-id", ""), attrs.get("file-type", ""), attrs.get("title", ""))
        if key not in seen and any(key):
            seen.add(key)
            cites.append(attrs)
    return cites


def parse_feishu_doc_ref(doc: str) -> tuple[str, str]:
    m_wiki = WIKI_URL_RE.search(doc)
    if m_wiki:
        return "wiki", m_wiki.group(1)
    m_docx = DOCX_URL_RE.search(doc)
    if m_docx:
        return "docx", m_docx.group(1)
    cleaned = doc.strip().split("?")[0].rstrip("/")
    return "docx", cleaned


class _StdioMcpClient:
    def __init__(self, cmd: list[str], env: dict[str, str]) -> None:
        self._cmd = cmd
        self._env = env
        self._proc: subprocess.Popen[str] | None = None
        self._next_id = 1
        self.tools: set[str] = set()

    def __enter__(self) -> "_StdioMcpClient":
        self._proc = subprocess.Popen(
            self._cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=self._env,
        )
        self._rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "mobile-app-agent", "version": "1.2.1"},
            },
        )
        assert self._proc.stdin is not None
        self._proc.stdin.write(
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
        )
        self._proc.stdin.flush()
        listed = self._rpc("tools/list", {})
        self.tools = {
            str(t.get("name"))
            for t in (listed.get("result", {}).get("tools") or [])
            if isinstance(t, dict) and t.get("name")
        }
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=5)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None

    def _rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
        req_id = self._next_id
        self._next_id += 1
        self._proc.stdin.write(
            json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}) + "\n"
        )
        self._proc.stdin.flush()
        while True:
            line = self._proc.stdout.readline()
            if not line:
                err = self._proc.stderr.read() if self._proc.stderr else ""
                raise RuntimeError(f"Feishu MCP EOF while calling {method}: {err[:300]}")
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(msg, dict) and msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"Feishu MCP {method} error: {msg['error']}")
                return msg

    def call_tool(self, candidates: list[str], arguments: dict[str, Any]) -> dict[str, Any]:
        tool_name = next((c for c in candidates if c in self.tools), None)
        if not tool_name:
            raise RuntimeError(f"Feishu MCP missing required tool: {candidates}")
        resp = self._rpc("tools/call", {"name": tool_name, "arguments": arguments})
        result = resp.get("result") or {}
        text = ""
        for item in result.get("content") or []:
            if isinstance(item, dict) and item.get("type") == "text":
                text += str(item.get("text") or "")
        if result.get("isError"):
            raise RuntimeError(f"Feishu MCP tool {tool_name} failed: {text[:300]}")
        parsed = json.loads(text) if text.strip() else {}
        if not isinstance(parsed, dict):
            return {"raw": parsed}
        return parsed


def _fetch_via_cli(
    doc: str,
    *,
    out_dir: Path | None,
    identity: str,
    download_previews: bool,
    max_whiteboards: int,
    cli_bin: str,
) -> dict[str, Any]:
    doc_resp = run_lark_cli(
        cli_bin,
        ["docs", "+fetch", "--doc", doc, "--doc-format", "markdown"],
        identity=identity,
    )
    doc_data = doc_resp.get("data", {}).get("document", {})
    raw_markdown = str(doc_data.get("content") or "")
    if not raw_markdown.strip():
        raise RuntimeError(f"lark-cli docs +fetch 返回空内容: {doc}")

    title = ""
    for line in raw_markdown.splitlines():
        s = line.strip()
        if s.startswith("# "):
            title = s[2:].strip()
            break

    wb_tokens = list(dict.fromkeys(WHITEBOARD_TAG_RE.findall(raw_markdown)))
    wb_limited = wb_tokens[:max_whiteboards]
    wb_rendered: dict[str, str] = {}
    wb_meta: list[dict[str, Any]] = []

    wb_dir = (out_dir / "whiteboards") if out_dir else None
    if wb_dir and wb_limited:
        wb_dir.mkdir(parents=True, exist_ok=True)

    for tok in wb_limited:
        preview_rel: str | None = None
        if download_previews and wb_dir:
            try:
                prev_resp = run_lark_cli(
                    cli_bin,
                    [
                        "whiteboard",
                        "+export",
                        "--whiteboard-token",
                        tok,
                        "--output-type",
                        "preview",
                        "--output",
                        tok,
                        "--overwrite",
                    ],
                    identity=identity,
                    cwd=wb_dir,
                )
                saved = (
                    (prev_resp.get("data") or {}).get("output_path")
                    or (prev_resp.get("data") or {}).get("path")
                    or (prev_resp.get("data") or {}).get("file")
                )
                if saved:
                    preview_rel = f"whiteboards/{Path(str(saved)).name}"
                else:
                    matches = [p for p in wb_dir.glob(f"{tok}.*") if p.suffix.lower() != ".md"]
                    preview_rel = f"whiteboards/{matches[0].name}" if matches else f"whiteboards/{tok}"
            except Exception as exc:
                preview_rel = f"(预览图导出失败: {exc})"
        try:
            wb_resp = run_lark_cli(
                cli_bin,
                ["whiteboard", "+export", "--whiteboard-token", tok, "--output-type", "raw"],
                identity=identity,
            )
            nodes = wb_resp.get("data", {}).get("nodes") or []
            md_block, stats = render_whiteboard_markdown(tok, nodes, preview_relpath=preview_rel)
            wb_rendered[tok] = md_block
            wb_meta.append(stats)
            if wb_dir:
                (wb_dir / f"{tok}.md").write_text(md_block + "\n", encoding="utf-8")
        except Exception as exc:
            err_block = f"### 飞书画板 `{tok}`\n- 画板提取失败：{exc}"
            wb_rendered[tok] = err_block
            wb_meta.append({"token": tok, "error": str(exc)})

    def _replace_wb(match: re.Match[str]) -> str:
        tok = match.group(1)
        if tok in wb_rendered:
            return "\n" + wb_rendered[tok] + "\n"
        return f"\n> 飞书画板 `{tok}`（超出 `--max-whiteboards={max_whiteboards}` 限制，未展开）\n"

    combined_md = WHITEBOARD_TAG_RE.sub(_replace_wb, raw_markdown).strip() + "\n"
    citations = extract_citations(raw_markdown)
    file_tokens = list(dict.fromkeys(FEISHU_FILE_RE.findall(raw_markdown)))

    return {
        "backend": "lark-cli",
        "source": doc,
        "title": title,
        "identity": doc_resp.get("identity"),
        "raw_markdown_chars": len(raw_markdown),
        "combined_markdown_chars": len(combined_md),
        "whiteboard_count": len(wb_tokens),
        "whiteboards_extracted": len(wb_limited),
        "whiteboards": wb_meta,
        "citations": citations,
        "file_tokens": file_tokens,
        "markdown": combined_md,
    }


def _fetch_via_mcp(
    doc: str,
    *,
    out_dir: Path | None,
    max_whiteboards: int,
    mcp_cmd: tuple[list[str], dict[str, str]],
) -> dict[str, Any]:
    ref_kind, ref_token = parse_feishu_doc_ref(doc)
    cmd, env = mcp_cmd
    with _StdioMcpClient(cmd, env) as client:
        title = ""
        doc_token = ref_token
        if ref_kind == "wiki":
            wiki_resp = client.call_tool(
                ["wiki_v2_space_getNode", "wiki_v2_space_get_node"],
                {"params": {"token": ref_token}},
            )
            node = wiki_resp.get("node") or (wiki_resp.get("data") or {}).get("node") or {}
            doc_token = str(node.get("obj_token") or "")
            title = str(node.get("title") or "")
            if not doc_token:
                raise RuntimeError(f"Feishu MCP 未能从 Wiki 节点解析 obj_token: {ref_token}")

        raw_resp = client.call_tool(
            ["docx_v1_document_rawContent", "docx_v1_document_raw_content"],
            {"path": {"document_id": doc_token}},
        )
        raw_text = str(raw_resp.get("content") or (raw_resp.get("data") or {}).get("content") or "")
        if not title:
            for line in raw_text.splitlines():
                if line.strip():
                    title = line.strip()
                    break

        # Discover embedded boards & images via documentBlock.list (paginated)
        wb_tokens: list[str] = []
        file_tokens: list[str] = []
        citations: list[dict[str, str]] = []
        if "docx_v1_documentBlock_list" in client.tools or "docx_v1_document_block_list" in client.tools:
            page_token: str | None = None
            for _ in range(10):
                params: dict[str, Any] = {"page_size": 500}
                if page_token:
                    params["page_token"] = page_token
                blk_resp = client.call_tool(
                    ["docx_v1_documentBlock_list", "docx_v1_document_block_list"],
                    {"path": {"document_id": doc_token}, "params": params},
                )
                items = blk_resp.get("items") or (blk_resp.get("data") or {}).get("items") or []
                for it in items:
                    if not isinstance(it, dict):
                        continue
                    bd = it.get("board")
                    if isinstance(bd, dict) and bd.get("token"):
                        wb_tokens.append(str(bd["token"]))
                    img = it.get("image")
                    if isinstance(img, dict) and img.get("token"):
                        file_tokens.append(str(img["token"]))
                    sht = it.get("sheet")
                    if isinstance(sht, dict) and sht.get("token"):
                        citations.append({"doc-id": str(sht["token"]), "file-type": "sheets"})
                has_more = bool(blk_resp.get("has_more") or (blk_resp.get("data") or {}).get("has_more"))
                page_token = blk_resp.get("page_token") or (blk_resp.get("data") or {}).get("page_token")
                if not has_more or not page_token:
                    break

        wb_tokens = list(dict.fromkeys(wb_tokens))
        file_tokens = list(dict.fromkeys(file_tokens))
        wb_limited = wb_tokens[:max_whiteboards]
        wb_meta: list[dict[str, Any]] = []
        wb_blocks: list[str] = []
        wb_dir = (out_dir / "whiteboards") if out_dir else None
        if wb_dir and wb_limited:
            wb_dir.mkdir(parents=True, exist_ok=True)

        for tok in wb_limited:
            try:
                wb_resp = client.call_tool(
                    ["board_v1_whiteboardNode_list", "board_v1_whiteboard_node_list"],
                    {"path": {"whiteboard_id": tok}},
                )
                nodes = wb_resp.get("nodes") or (wb_resp.get("data") or {}).get("nodes") or []
                md_block, stats = render_whiteboard_markdown(tok, nodes)
                wb_blocks.append(md_block)
                wb_meta.append(stats)
                if wb_dir:
                    (wb_dir / f"{tok}.md").write_text(md_block + "\n", encoding="utf-8")
            except Exception as exc:
                err_block = f"### 飞书画板 `{tok}`\n- 画板提取失败：{exc}"
                wb_blocks.append(err_block)
                wb_meta.append({"token": tok, "error": str(exc)})

    sections = [raw_text.strip()]
    if wb_blocks:
        sections.append("## 内嵌飞书画板（经飞书 MCP 兜底提取与清洗）\n\n" + "\n\n".join(wb_blocks))
    combined_md = "\n\n".join(s for s in sections if s).strip() + "\n"

    return {
        "backend": "feishu-mcp",
        "source": doc,
        "title": title,
        "identity": "mcp",
        "raw_markdown_chars": len(raw_text),
        "combined_markdown_chars": len(combined_md),
        "whiteboard_count": len(wb_tokens),
        "whiteboards_extracted": len(wb_limited),
        "whiteboards": wb_meta,
        "citations": citations,
        "file_tokens": file_tokens,
        "markdown": combined_md,
    }


def fetch_feishu_prd(
    doc: str,
    *,
    out_dir: Path | None = None,
    identity: str = "auto",
    download_previews: bool = False,
    max_whiteboards: int = 12,
    backend: str = "auto",
    cli_bin: str | None = None,
    mcp_cmd: tuple[list[str], dict[str, str]] | None = None,
) -> dict[str, Any]:
    fallback_reason: str | None = None
    result: dict[str, Any] | None = None

    if backend in ("auto", "cli"):
        resolved_cli = cli_bin or find_lark_cli()
        if resolved_cli:
            try:
                result = _fetch_via_cli(
                    doc,
                    out_dir=out_dir,
                    identity=identity,
                    download_previews=download_previews,
                    max_whiteboards=max_whiteboards,
                    cli_bin=resolved_cli,
                )
            except Exception as exc:
                if backend == "cli":
                    raise
                fallback_reason = f"lark-cli failed: {exc}"
        else:
            msg = (
                "未检测到官方飞书 CLI (`lark-cli`)。"
                "安装命令: npm install -g @larksuite/cli && lark-cli config init --brand feishu"
            )
            if backend == "cli":
                raise RuntimeError(msg)
            fallback_reason = msg

    if result is None:
        resolved_mcp = mcp_cmd or find_mcp_command()
        if not resolved_mcp:
            detail = f"（前置 CLI 原因：{fallback_reason}）" if fallback_reason else ""
            raise RuntimeError(
                f"飞书 CLI 与飞书 MCP 均不可用{detail}。\n"
                "请安装官方飞书 CLI（`npm install -g @larksuite/cli`）或配置飞书 MCP（`~/.config/lark-mcp/config.json`）。"
            )
        result = _fetch_via_mcp(
            doc,
            out_dir=out_dir,
            max_whiteboards=max_whiteboards,
            mcp_cmd=resolved_mcp,
        )
        if fallback_reason:
            result["fallback_reason"] = fallback_reason

    combined_md = str(result.pop("markdown"))
    if out_dir:
        out_dir.mkdir(parents=True, exist_ok=True)
        prd_path = out_dir / "prd.md"
        meta_path = out_dir / "prd-meta.json"
        prd_path.write_text(combined_md, encoding="utf-8")
        meta_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        result["prd_path"] = str(prd_path)
        result["meta_path"] = str(meta_path)
    else:
        result["markdown"] = combined_md

    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="优先使用官方飞书 CLI (lark-cli) 拉取并清洗飞书需求文档与画板，CLI 不可用时自动兜底切换到飞书 MCP。"
    )
    parser.add_argument("doc", help="飞书文档或知识库 URL / token")
    parser.add_argument("--out-dir", type=Path, help="输出目录（写入 prd.md、prd-meta.json 与 whiteboards/*.md）")
    parser.add_argument(
        "--backend",
        choices=("auto", "cli", "mcp"),
        default="auto",
        help="拉取后端：auto（默认：优先 lark-cli，不可用/失败自动切 feishu-mcp）、cli、mcp",
    )
    parser.add_argument(
        "--as",
        dest="identity",
        choices=("auto", "user", "bot"),
        default="auto",
        help="飞书 CLI 身份（默认 auto；个人私有文档可先 lark-cli auth login 再传 --as user）",
    )
    parser.add_argument(
        "--download-previews",
        action="store_true",
        help="同时导出每个内嵌画板的预览图到 whiteboards/<token>.<ext>（CLI 模式支持）",
    )
    parser.add_argument(
        "--max-whiteboards",
        type=int,
        default=12,
        help="单文档最多自动展开的内嵌画板数（默认 12）",
    )
    parser.add_argument("--json", action="store_true", help="将结构化元数据 JSON 输出到 stdout")
    args = parser.parse_args(argv)

    try:
        result = fetch_feishu_prd(
            args.doc,
            out_dir=args.out_dir,
            identity=args.identity,
            download_previews=args.download_previews,
            max_whiteboards=args.max_whiteboards,
            backend=args.backend,
        )
    except Exception as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1

    if args.out_dir:
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            fb = f" [已从 CLI 自动兜底切换: {result['fallback_reason']}]" if result.get("fallback_reason") else ""
            print(f"✅ 已提取飞书 PRD（backend={result['backend']}）：{result['title'] or args.doc}{fb}")
            print(f"   Markdown: {result['prd_path']} ({result['combined_markdown_chars']} 字符)")
            print(
                f"   画板展开: {result['whiteboards_extracted']}/{result['whiteboard_count']}，"
                f"引用表格/文档: {len(result['citations'])}，文件/图片链接: {len(result['file_tokens'])}"
            )
    else:
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(result["markdown"], end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
