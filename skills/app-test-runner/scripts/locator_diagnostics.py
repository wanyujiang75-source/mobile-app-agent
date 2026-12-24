#!/usr/bin/env python3
"""Pure read-only, cross-framework UI locator diagnostic analyzer for mobile-app-agent.

Analyzes accessibility/UI snapshots (agent-device JSON, iOS WDA XML, Android UIAutomator XML,
or compact_tree.json) without touching devices or mutating Maestro YAMLs.

Detects:
  - duplicate_label: same visible label/text matches multiple visible nodes
  - container_shadowing_candidate: an ancestor container role overlaps semantically and
    geometrically with a smaller descendant node (e.g., Flutter/RN/Compose merged wrappers)
  - ambiguous_locator: multiple matching targets with no unique ID or spatial anchor

Always reports `input_quality` honestly (`complete_geometry`, `partial_tree`, or
`insufficient_geometry`) so missing geometry is never mistaken for "no shadowing".
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
from typing import Any
import xml.etree.ElementTree as ET


CONTAINER_ROLES = {
    # iOS / XCUIElementType
    "other", "group", "scrollview", "application", "window", "layoutarea", "table", "collectionview",
    "xcuielementtypeother", "xcuielementtypegroup", "xcuielementtypescrollview",
    "xcuielementtypeapplication", "xcuielementtypewindow", "xcuielementtypetable",
    "xcuielementtypecollectionview",
    # Android / Flutter / RN / Compose generic layout containers
    "view", "viewgroup", "framelayout", "linearlayout", "relativelayout", "constraintlayout",
    "coordinatorlayout", "scrollview", "nestedscrollview", "recyclerview", "listview", "composeview",
}

INTERACTIVE_ROLES = {
    "button", "switch", "checkbox", "textfield", "securetextfield", "searchfield", "textview",
    "tab", "link", "cell", "segmentedcontrol", "slider", "stepper", "menuitem",
    "xcuielementtypebutton", "xcuielementtypeswitch", "xcuielementtypecheckbox",
    "xcuielementtypetextfield", "xcuielementtypesecuretextfield", "xcuielementtypesearchfield",
    "xcuielementtypetextview", "xcuielementtypetab", "xcuielementtypelink", "xcuielementtypecell",
    "edittext", "imagebutton", "compoundbutton", "radiobutton", "togglebutton",
}

ANDROID_BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")
MAESTRO_REGEX_SPECIAL_RE = re.compile(r"[.+*?^$()[\]{}|\\]")


@dataclass(frozen=True)
class UiRect:
    x: float
    y: float
    width: float
    height: float

    @property
    def area(self) -> float:
        return max(0.0, self.width) * max(0.0, self.height)

    @property
    def cx(self) -> float:
        return self.x + self.width / 2.0

    @property
    def cy(self) -> float:
        return self.y + self.height / 2.0

    @property
    def right(self) -> float:
        return self.x + self.width

    @property
    def bottom(self) -> float:
        return self.y + self.height

    def contains(self, other: "UiRect", *, tolerance: float = 4.0) -> bool:
        return (
            self.x - tolerance <= other.x
            and self.y - tolerance <= other.y
            and self.right + tolerance >= other.right
            and self.bottom + tolerance >= other.bottom
        )

    def as_dict(self) -> dict[str, float]:
        return {
            "x": round(self.x, 1),
            "y": round(self.y, 1),
            "width": round(self.width, 1),
            "height": round(self.height, 1),
        }


@dataclass(frozen=True)
class UiNode:
    index: int
    parent_index: int | None
    role: str
    label: str
    identifier: str
    rect: UiRect | None
    visible: bool
    clickable: bool | None


def _norm_role(raw: str) -> str:
    cleaned = str(raw or "").strip()
    if "." in cleaned:
        cleaned = cleaned.rsplit(".", 1)[-1]
    return cleaned.lower()


def _norm_label(raw: str) -> str:
    return re.sub(r"\s+", " ", str(raw or "")).strip()


def _parse_rect(raw: Any) -> UiRect | None:
    if isinstance(raw, dict):
        try:
            x = float(raw.get("x", raw.get("left", 0.0)))
            y = float(raw.get("y", raw.get("top", 0.0)))
            if "width" in raw and "height" in raw:
                w = float(raw["width"])
                h = float(raw["height"])
            elif "right" in raw and "bottom" in raw:
                w = float(raw["right"]) - x
                h = float(raw["bottom"]) - y
            else:
                return None
            if w <= 0 or h <= 0:
                return None
            return UiRect(x, y, w, h)
        except (TypeError, ValueError):
            return None
    if isinstance(raw, str):
        m = ANDROID_BOUNDS_RE.fullmatch(raw.strip())
        if m:
            x1, y1, x2, y2 = (float(g) for g in m.groups())
            if x2 > x1 and y2 > y1:
                return UiRect(x1, y1, x2 - x1, y2 - y1)
    return None


def _parse_xml_nodes(xml_text: str) -> tuple[list[UiNode], UiRect | None, bool]:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ValueError(f"invalid UI XML: {exc}") from None

    nodes: list[UiNode] = []
    viewport: UiRect | None = None

    def walk(el: ET.Element, parent_idx: int | None):
        nonlocal viewport
        tag = str(el.tag or "")
        is_android = tag == "node" or "class" in el.attrib or "bounds" in el.attrib
        if is_android:
            role = el.attrib.get("class") or tag
            label = _norm_label(el.attrib.get("text") or el.attrib.get("content-desc") or "")
            ident = str(el.attrib.get("resource-id") or "").strip()
            rect = _parse_rect(el.attrib.get("bounds", ""))
            visible = el.attrib.get("visible-to-user", "true").lower() != "false"
            clickable_raw = el.attrib.get("clickable")
            clickable = clickable_raw.lower() == "true" if isinstance(clickable_raw, str) else None
        else:
            role = el.attrib.get("type") or tag
            label = _norm_label(el.attrib.get("label") or el.attrib.get("value") or el.attrib.get("name") or "")
            # WDA sets name == label when no accessibilityIdentifier exists; keep only when distinct or explicit.
            raw_name = str(el.attrib.get("name") or "").strip()
            ident = raw_name if raw_name and raw_name != label else ""
            rect = _parse_rect(el.attrib)
            visible = el.attrib.get("visible", "true").lower() != "false"
            clickable = _norm_role(role) in INTERACTIVE_ROLES or None

        idx = len(nodes)
        if rect is not None and (viewport is None or rect.area > viewport.area):
            viewport = rect
        nodes.append(UiNode(
            index=idx,
            parent_index=parent_idx,
            role=role,
            label=label,
            identifier=ident,
            rect=rect,
            visible=visible,
            clickable=clickable,
        ))
        for child in el:
            walk(child, idx)

    walk(root, None)
    return nodes, viewport, False


def _parse_json_nodes(doc: Any) -> tuple[list[UiNode], UiRect | None, bool]:
    truncated = False
    viewport: UiRect | None = None
    raw_items: list[dict[str, Any]] = []

    if isinstance(doc, list):
        raw_items = [item for item in doc if isinstance(item, dict)]
    elif isinstance(doc, dict):
        data = doc.get("data") if isinstance(doc.get("data"), dict) else doc
        truncated = bool(data.get("truncated") or doc.get("truncated"))
        vp = data.get("viewport") or doc.get("viewport")
        if isinstance(vp, dict):
            viewport = _parse_rect({"x": 0, "y": 0, "width": vp.get("width", 0), "height": vp.get("height", 0)})
        for key in ("nodes", "elements", "items"):
            if isinstance(data.get(key), list):
                raw_items = [item for item in data[key] if isinstance(item, dict)]
                break

    nodes: list[UiNode] = []
    for idx, item in enumerate(raw_items):
        role = str(item.get("role") or item.get("type") or item.get("class") or "")
        label = _norm_label(
            item.get("label") or item.get("text") or item.get("content_desc") or item.get("value") or ""
        )
        ident = str(item.get("identifier") or item.get("resource_id") or item.get("id") or "").strip()
        if ident == label:
            ident = ""
        rect = _parse_rect(item.get("rect") or item.get("bounds"))
        parent_raw = item.get("parentIndex", item.get("parent_index"))
        parent_idx = parent_raw if type(parent_raw) is int and 0 <= parent_raw < len(raw_items) else None
        visible = item.get("visible", True) is not False and item.get("displayed", True) is not False
        clickable = item.get("clickable") if isinstance(item.get("clickable"), bool) else None
        if rect is not None and (viewport is None or rect.area > viewport.area):
            viewport = rect
        nodes.append(UiNode(
            index=idx,
            parent_index=parent_idx,
            role=role,
            label=label,
            identifier=ident,
            rect=rect,
            visible=visible,
            clickable=clickable,
        ))
    return nodes, viewport, truncated


def _is_ancestor(nodes_by_idx: dict[int, UiNode], ancestor_idx: int, node_idx: int) -> bool:
    cur = nodes_by_idx.get(node_idx)
    seen: set[int] = set()
    while cur is not None and cur.parent_index is not None and cur.parent_index not in seen:
        if cur.parent_index == ancestor_idx:
            return True
        seen.add(cur.parent_index)
        cur = nodes_by_idx.get(cur.parent_index)
    return False


def _pick_spatial_anchor(
    target: UiNode,
    unique_anchors: list[UiNode],
    viewport_area: float,
) -> dict[str, Any] | None:
    if target.rect is None or viewport_area <= 0:
        return None
    best: tuple[float, str, UiNode] | None = None
    for anchor in unique_anchors:
        if anchor.index == target.index or anchor.rect is None:
            continue
        if anchor.rect.area / viewport_area >= 0.25:
            continue
        if _norm_role(anchor.role) in CONTAINER_ROLES and anchor.clickable is not True:
            continue
        dx = target.rect.cx - anchor.rect.cx
        dy = target.rect.cy - anchor.rect.cy
        dist = math.hypot(dx, dy)
        if dist < 4.0:
            continue
        # Determine clear directional relation without overlapping boxes
        relation = ""
        if target.rect.y >= anchor.rect.bottom - 2.0 and abs(dx) <= max(anchor.rect.width, target.rect.width, 120.0):
            relation = "below"
        elif anchor.rect.y >= target.rect.bottom - 2.0 and abs(dx) <= max(anchor.rect.width, target.rect.width, 120.0):
            relation = "above"
        elif target.rect.x >= anchor.rect.right - 2.0 and abs(dy) <= max(anchor.rect.height, target.rect.height, 48.0):
            relation = "rightOf"
        elif anchor.rect.x >= target.rect.right - 2.0 and abs(dy) <= max(anchor.rect.height, target.rect.height, 48.0):
            relation = "leftOf"
        if not relation:
            continue
        if best is None or dist < best[0]:
            best = (dist, relation, anchor)
    if best is None:
        return None
    dist, relation, anchor = best
    return {
        "strategy": "relational_selector",
        "selector": {"text": target.label, relation: {"text": anchor.label}},
        "anchor_label": anchor.label,
        "relation": relation,
        "distance_px": round(dist, 1),
        "engines": ["agent-device", "maestro"],
        "wda_compatible": False,
        "note": "Relational selectors are supported by agent-device and Maestro CLI, not by the local WDA fallback.",
    }


def _maestro_regex_warning(label: str) -> bool:
    return bool(MAESTRO_REGEX_SPECIAL_RE.search(label))


def analyze_ui_snapshot(
    *,
    raw_text: str | None = None,
    json_doc: Any = None,
    shadow_area_ratio: float = 0.35,
) -> dict[str, Any]:
    """Analyze a UI snapshot and return structured locator risk diagnostics."""
    if json_doc is not None:
        nodes, viewport, truncated = _parse_json_nodes(json_doc)
        input_format = "json"
    elif raw_text is not None:
        stripped = raw_text.lstrip()
        if stripped.startswith("<"):
            nodes, viewport, truncated = _parse_xml_nodes(raw_text)
            input_format = "xml"
        elif stripped.startswith(("{", "[")):
            try:
                parsed = json.loads(raw_text)
            except ValueError as exc:
                raise ValueError(f"invalid UI JSON: {exc}") from None
            nodes, viewport, truncated = _parse_json_nodes(parsed)
            input_format = "json"
        else:
            raise ValueError("unsupported snapshot format; provide agent-device JSON, WDA XML, or Android UIAutomator XML")
    else:
        raise ValueError("either raw_text or json_doc is required")

    visible_nodes = [n for n in nodes if n.visible]
    nodes_by_idx = {n.index: n for n in nodes}
    has_rects = any(n.rect is not None for n in visible_nodes)
    has_parents = any(n.parent_index is not None for n in visible_nodes)

    if not has_rects or viewport is None or viewport.area <= 0:
        input_quality = "insufficient_geometry"
    elif truncated or not has_parents:
        input_quality = "partial_tree"
    else:
        input_quality = "complete_geometry"

    viewport_area = viewport.area if viewport is not None else 0.0

    # Group visible nodes by normalized label
    by_label: dict[str, list[UiNode]] = {}
    for node in visible_nodes:
        if node.label:
            by_label.setdefault(node.label, []).append(node)

    id_counts: dict[str, int] = {}
    for node in visible_nodes:
        if node.identifier:
            id_counts[node.identifier] = id_counts.get(node.identifier, 0) + 1

    unique_anchors = [
        group[0]
        for group in by_label.values()
        if len(group) == 1 and group[0].rect is not None
    ]

    duplicate_labels: list[dict[str, Any]] = []
    container_shadowing: list[dict[str, Any]] = []
    ambiguous_locators: list[dict[str, Any]] = []

    for label, group in sorted(by_label.items()):
        if len(group) < 2:
            continue
        candidates_info = []
        recommendations = []
        has_proven_disambiguator = False

        for pos, node in enumerate(group):
            area_ratio = round(node.rect.area / viewport_area, 4) if (node.rect and viewport_area > 0) else None
            is_container = _norm_role(node.role) in CONTAINER_ROLES
            candidates_info.append({
                "match_order": pos,
                "node_index": node.index,
                "parent_index": node.parent_index,
                "role": node.role,
                "is_container_role": is_container,
                "identifier": node.identifier,
                "rect": node.rect.as_dict() if node.rect else None,
                "area_ratio": area_ratio,
            })
            if node.identifier and id_counts.get(node.identifier) == 1:
                has_proven_disambiguator = True
                recommendations.append({
                    "strategy": "unique_id",
                    "target_node_index": node.index,
                    "selector": {"id": node.identifier},
                    "engines": ["agent-device", "maestro", "wda"],
                    "wda_compatible": True,
                })
            elif input_quality != "insufficient_geometry":
                rel = _pick_spatial_anchor(node, unique_anchors, viewport_area)
                if rel is not None:
                    has_proven_disambiguator = True
                    recommendations.append({"target_node_index": node.index, **rel})

        duplicate_labels.append({
            "label": label,
            "count": len(group),
            "regex_metacharacters": _maestro_regex_warning(label),
            "candidates": candidates_info,
            "recommendations": recommendations,
        })
        if not has_proven_disambiguator:
            ambiguous_locators.append({
                "label": label,
                "reason": "no_unique_id_or_spatial_anchor",
                "count": len(group),
                "note": (
                    "Element index ordering differs across agent-device, Maestro CLI, and WDA; "
                    "verify on target engine or mark blocked rather than guessing coordinates."
                ),
            })

    # Detect container_shadowing_candidate ONLY when geometry + parent hierarchy exist
    if input_quality != "insufficient_geometry" and has_parents and viewport_area > 0:
        for node in visible_nodes:
            if not node.label or node.rect is None:
                continue
            if _norm_role(node.role) not in CONTAINER_ROLES:
                continue
            area_ratio = node.rect.area / viewport_area
            if area_ratio < shadow_area_ratio:
                continue
            # Look for smaller visible descendants with overlapping label semantics
            descendants = []
            for other in visible_nodes:
                if other.index == node.index or not other.label or other.rect is None:
                    continue
                if other.rect.area >= node.rect.area * 0.9:
                    continue
                if not _is_ancestor(nodes_by_idx, node.index, other.index):
                    continue
                if not node.rect.contains(other.rect):
                    continue
                if other.label == node.label or other.label in node.label:
                    descendants.append({
                        "node_index": other.index,
                        "role": other.role,
                        "label": other.label,
                        "identifier": other.identifier,
                        "rect": other.rect.as_dict(),
                        "area_ratio": round(other.rect.area / viewport_area, 4),
                    })
            if descendants:
                container_shadowing.append({
                    "container_node_index": node.index,
                    "container_role": node.role,
                    "container_label": node.label,
                    "container_rect": node.rect.as_dict(),
                    "container_area_ratio": round(area_ratio, 4),
                    "overlapping_descendants": descendants[:8],
                    "advisory_only": True,
                    "note": (
                        "Container-shadowing risk signal only (merged accessibility cards can be intentional); "
                        "verify before disambiguating with unique id or relational selector."
                    ),
                })

    return {
        "ok": True,
        "input_format": input_format,
        "input_quality": input_quality,
        "truncated": truncated,
        "viewport": viewport.as_dict() if viewport else None,
        "node_count": len(nodes),
        "visible_node_count": len(visible_nodes),
        "summary": {
            "duplicate_label_count": len(duplicate_labels),
            "container_shadowing_count": len(container_shadowing),
            "ambiguous_locator_count": len(ambiguous_locators),
        },
        "duplicate_labels": duplicate_labels,
        "container_shadowing": container_shadowing,
        "ambiguous_locators": ambiguous_locators,
    }


def analyze_snapshot_file(path: Path, *, shadow_area_ratio: float = 0.35) -> dict[str, Any]:
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise ValueError(f"snapshot file not found: {resolved}")
    raw = resolved.read_text(encoding="utf-8", errors="replace")
    result = analyze_ui_snapshot(raw_text=raw, shadow_area_ratio=shadow_area_ratio)
    result["source_path"] = str(resolved)
    return result
