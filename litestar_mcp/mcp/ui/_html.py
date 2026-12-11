"""Self-contained, XSS-safe SEP-1865 MCP Apps HTML renderer for `UISurface`."""

import html
import math
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from litestar_mcp.core.serialization import encode_json

if TYPE_CHECKING:
    from litestar_mcp.mcp.ui.builder import (
        Button,
        CallMcpToolAction,
        Chart,
        EventAction,
        Input,
        Table,
        Text,
        UIComponent,
        UISurface,
    )

__all__ = ("render_mcp_app_html",)

_CHART_PALETTE: tuple[str, ...] = ("#2563eb", "#0f766e", "#d97706", "#dc2626", "#7c3aed", "#0284c7")
_FULL_CIRCLE_FRACTION: float = 0.9999
_HALF_CIRCLE_FRACTION: float = 0.5

_EMBEDDED_CSS = """
:root {
  color-scheme: light dark;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  --a2ui-bg: #ffffff;
  --a2ui-surface: #f8fafc;
  --a2ui-border: #e2e8f0;
  --a2ui-text: #0f172a;
  --a2ui-muted: #475569;
  --a2ui-primary: #2563eb;
  --a2ui-primary-fg: #ffffff;
  --a2ui-danger: #dc2626;
}
@media (prefers-color-scheme: dark) {
  :root {
    --a2ui-bg: #0f172a;
    --a2ui-surface: #1e293b;
    --a2ui-border: #334155;
    --a2ui-text: #f8fafc;
    --a2ui-muted: #94a3b8;
  }
}
* { box-sizing: border-box; }
body {
  margin: 0;
  padding: 16px;
  background: var(--a2ui-bg);
  color: var(--a2ui-text);
  line-height: 1.5;
}
.a2ui-surface { max-width: 960px; margin: 0 auto; }
.a2ui-card {
  background: var(--a2ui-surface);
  border: 1px solid var(--a2ui-border);
  border-radius: 12px;
  padding: 16px;
}
.a2ui-card-title { margin: 0 0 4px 0; font-size: 1.15rem; font-weight: 600; }
.a2ui-card-subtitle { margin: 0 0 12px 0; color: var(--a2ui-muted); font-size: 0.9rem; }
.a2ui-card-body { display: flex; flex-direction: column; gap: 12px; }
.a2ui-column { display: flex; flex-direction: column; }
.a2ui-row { display: flex; flex-direction: row; flex-wrap: wrap; }
.a2ui-text { margin: 0; }
.a2ui-text-h1 { font-size: 1.5rem; font-weight: 700; }
.a2ui-text-h2 { font-size: 1.25rem; font-weight: 600; }
.a2ui-text-h3 { font-size: 1.05rem; font-weight: 600; }
.a2ui-text-caption { font-size: 0.85rem; color: var(--a2ui-muted); }
.a2ui-text-code {
  display: inline-block;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 0.875rem;
  background: var(--a2ui-border);
  padding: 2px 6px;
  border-radius: 4px;
}
.a2ui-button {
  appearance: none;
  border: 1px solid transparent;
  border-radius: 8px;
  padding: 8px 14px;
  font-size: 0.9rem;
  font-weight: 600;
  cursor: pointer;
}
.a2ui-button:disabled { opacity: 0.55; cursor: not-allowed; }
.a2ui-button-primary { background: var(--a2ui-primary); color: var(--a2ui-primary-fg); }
.a2ui-button-secondary { background: transparent; border-color: var(--a2ui-border); color: var(--a2ui-text); }
.a2ui-button-danger { background: var(--a2ui-danger); color: var(--a2ui-primary-fg); }
.a2ui-form { display: flex; flex-direction: column; gap: 12px; }
.a2ui-form-title { margin: 0; font-size: 1rem; font-weight: 600; }
.a2ui-field { display: flex; flex-direction: column; gap: 4px; }
.a2ui-label { font-size: 0.875rem; font-weight: 500; }
.a2ui-input {
  width: 100%;
  padding: 8px 10px;
  border-radius: 6px;
  border: 1px solid var(--a2ui-border);
  background: var(--a2ui-bg);
  color: var(--a2ui-text);
  font-size: 0.9rem;
}
.a2ui-checkbox { width: 16px; height: 16px; }
.a2ui-table-wrap { overflow-x: auto; }
.a2ui-table { width: 100%; border-collapse: collapse; font-size: 0.9rem; }
.a2ui-table caption { text-align: left; font-weight: 600; margin-bottom: 8px; }
.a2ui-table th, .a2ui-table td {
  text-align: left;
  padding: 8px 10px;
  border-bottom: 1px solid var(--a2ui-border);
}
.a2ui-chart { margin: 0; display: flex; flex-direction: column; gap: 8px; }
.a2ui-chart-title { font-weight: 600; font-size: 0.95rem; }
.a2ui-chart-svg { width: 100%; max-width: 480px; height: auto; display: block; }
"""

_RUNTIME_SCRIPT = """
(function () {
  var surfaceEl = document.getElementById("a2ui-surface-root");
  var dataScript = document.getElementById("a2ui-initial-data");
  var surfaceId = surfaceEl ? (surfaceEl.getAttribute("data-surface-id") || "") : "";
  var dataModel = {};
  if (dataScript && dataScript.textContent) {
    try {
      var parsed = JSON.parse(dataScript.textContent);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        dataModel = parsed;
      }
    } catch (_err) {
      dataModel = {};
    }
  }
  var rpcSeq = 0;
  var pendingTargets = {};

  function resolvePointer(root, pointer) {
    if (root == null || typeof pointer !== "string") {
      return undefined;
    }
    if (pointer === "") {
      return root;
    }
    if (!pointer.startsWith("/")) {
      return undefined;
    }
    var parts = pointer.slice(1).split("/");
    var cur = root;
    for (var i = 0; i < parts.length; i += 1) {
      var part = parts[i].replace(/~1/g, "/").replace(/~0/g, "~");
      if (cur == null) {
        return undefined;
      }
      if (Array.isArray(cur)) {
        if (!/^(0|[1-9][0-9]*)$/.test(part)) {
          return undefined;
        }
        var idx = Number(part);
        if (idx >= cur.length) {
          return undefined;
        }
        cur = cur[idx];
      } else if (typeof cur === "object") {
        if (!Object.prototype.hasOwnProperty.call(cur, part)) {
          return undefined;
        }
        cur = cur[part];
      } else {
        return undefined;
      }
    }
    return cur;
  }

  function isForbiddenPointerKey(key) {
    return key === "__proto__" || key === "constructor" || key === "prototype";
  }

  function setAtPointer(root, pointer, value) {
    if (!root || typeof root !== "object") {
      return root;
    }
    if (!pointer || pointer === "/") {
      if (value && typeof value === "object" && !Array.isArray(value)) {
        return value;
      }
      return root;
    }
    if (!pointer.startsWith("/")) {
      return root;
    }
    var parts = pointer.slice(1).split("/");
    var decoded = [];
    for (var p = 0; p < parts.length; p += 1) {
      var seg = parts[p].replace(/~1/g, "/").replace(/~0/g, "~");
      if (isForbiddenPointerKey(seg)) {
        return root;
      }
      decoded.push(seg);
    }
    var cur = root;
    for (var i = 0; i < decoded.length - 1; i += 1) {
      var key = decoded[i];
      if (!Object.prototype.hasOwnProperty.call(cur, key) || !cur[key] || typeof cur[key] !== "object") {
        cur[key] = {};
      }
      cur = cur[key];
    }
    var lastKey = decoded[decoded.length - 1];
    cur[lastKey] = value;
    return root;
  }

  function resolveBindings(value) {
    if (Array.isArray(value)) {
      return value.map(resolveBindings);
    }
    if (value && typeof value === "object") {
      if (typeof value["@path"] === "string" && Object.keys(value).length === 1) {
        return resolvePointer(dataModel, value["@path"]);
      }
      var out = {};
      var keys = Object.keys(value);
      for (var i = 0; i < keys.length; i += 1) {
        out[keys[i]] = resolveBindings(value[keys[i]]);
      }
      return out;
    }
    return value;
  }

  function renderTableBody(tableEl, rows) {
    var tbody = tableEl.querySelector("tbody");
    if (!tbody) {
      return;
    }
    var colsRaw = tableEl.getAttribute("data-a2ui-columns") || "[]";
    var cols = [];
    try {
      cols = JSON.parse(colsRaw);
    } catch (_err) {
      cols = [];
    }
    var nextBody = document.createElement("tbody");
    if (Array.isArray(rows)) {
      for (var r = 0; r < rows.length; r += 1) {
        var row = rows[r];
        if (!row || typeof row !== "object") {
          continue;
        }
        var tr = document.createElement("tr");
        for (var c = 0; c < cols.length; c += 1) {
          var td = document.createElement("td");
          var cellVal = row[cols[c].key];
          td.textContent = cellVal == null ? "" : String(cellVal);
          tr.appendChild(td);
        }
        nextBody.appendChild(tr);
      }
    }
    tableEl.replaceChild(nextBody, tbody);
  }

  function syncDomFromData() {
    var boundEls = document.querySelectorAll("[data-a2ui-path]");
    for (var i = 0; i < boundEls.length; i += 1) {
      var el = boundEls[i];
      var pointer = el.getAttribute("data-a2ui-path");
      if (!pointer) {
        continue;
      }
      var val = resolvePointer(dataModel, pointer);
      var tag = el.tagName.toLowerCase();
      if (tag === "table") {
        renderTableBody(el, val);
      } else if (tag === "input") {
        if (el.type === "checkbox") {
          el.checked = Boolean(val);
        } else {
          el.value = val == null ? "" : String(val);
        }
      } else if (tag === "textarea" || tag === "select") {
        el.value = val == null ? "" : String(val);
      } else if (tag !== "svg") {
        el.textContent = val == null ? "" : String(val);
      }
    }
    var disabledEls = document.querySelectorAll("[data-a2ui-disabled-path]");
    for (var j = 0; j < disabledEls.length; j += 1) {
      var btn = disabledEls[j];
      var dPath = btn.getAttribute("data-a2ui-disabled-path");
      if (dPath) {
        btn.disabled = Boolean(resolvePointer(dataModel, dPath));
      }
    }
  }

  function applyDataModel(path, value) {
    dataModel = setAtPointer(dataModel, path || "/", value);
    syncDomFromData();
  }

  function handleA2uiMessages(messages) {
    if (!Array.isArray(messages)) {
      return;
    }
    for (var i = 0; i < messages.length; i += 1) {
      var entry = messages[i];
      if (!entry || typeof entry !== "object") {
        continue;
      }
      if (entry.updateDataModel && typeof entry.updateDataModel === "object") {
        applyDataModel(entry.updateDataModel.path || "/", entry.updateDataModel.value);
      }
    }
  }

  function postToolCall(name, args, targetDataPath) {
    rpcSeq += 1;
    if (targetDataPath) {
      pendingTargets[String(rpcSeq)] = targetDataPath;
    }
    if (window.parent && typeof window.parent.postMessage === "function") {
      window.parent.postMessage(
        {
          jsonrpc: "2.0",
          id: rpcSeq,
          method: "tools/call",
          params: {
            name: name,
            arguments: args || {}
          }
        },
        "*"
      );
    }
  }

  function parseJsonAttr(el, attrName) {
    var raw = el.getAttribute(attrName);
    if (!raw) {
      return {};
    }
    try {
      var parsed = JSON.parse(raw);
      return parsed && typeof parsed === "object" ? parsed : {};
    } catch (_err) {
      return {};
    }
  }

  function dispatchActionElement(el, extraFields) {
    var actionKind = el.getAttribute("data-a2ui-action");
    if (actionKind === "callMcpTool") {
      var toolName = el.getAttribute("data-mcp-tool") || "";
      var targetDataPath = el.getAttribute("data-a2ui-target-path") || "";
      var baseArgs = resolveBindings(parseJsonAttr(el, "data-mcp-args"));
      var mergedArgs = Object.assign({}, baseArgs, extraFields || {});
      if (toolName) {
        postToolCall(toolName, mergedArgs, targetDataPath);
      }
    } else if (actionKind === "event") {
      var eventName = el.getAttribute("data-a2ui-event") || "";
      var eventCtx = resolveBindings(parseJsonAttr(el, "data-a2ui-context"));
      var mergedCtx = Object.assign({}, eventCtx, extraFields || {});
      if (eventName) {
        postToolCall("a2ui_action", {
          name: eventName,
          surfaceId: surfaceId,
          sourceComponentId: el.id || undefined,
          context: mergedCtx
        });
      }
    }
  }

  document.addEventListener("click", function (event) {
    var target = event.target;
    while (target && target !== document) {
      if (target.tagName && target.tagName.toLowerCase() === "button" && target.getAttribute("data-a2ui-action")) {
        dispatchActionElement(target, null);
        return;
      }
      target = target.parentElement;
    }
  });

  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (!form || !form.tagName || form.tagName.toLowerCase() !== "form") {
      return;
    }
    event.preventDefault();
    var values = {};
    var controls = form.querySelectorAll("input, textarea, select");
    for (var i = 0; i < controls.length; i += 1) {
      var control = controls[i];
      var fieldName = control.getAttribute("name");
      if (!fieldName) {
        continue;
      }
      if (control.type === "checkbox") {
        values[fieldName] = Boolean(control.checked);
      } else if (control.type === "number") {
        values[fieldName] = control.value === "" ? null : Number(control.value);
      } else {
        values[fieldName] = control.value;
      }
    }
    dispatchActionElement(form, values);
  });

  window.addEventListener("message", function (event) {
    if (event.source !== window.parent) {
      return;
    }
    var msg = event && event.data;
    if (!msg || typeof msg !== "object") {
      return;
    }
    if (msg.method === "ui/notifications/tool-result" && msg.params && typeof msg.params === "object") {
      if (msg.params.structuredContent && typeof msg.params.structuredContent === "object") {
        applyDataModel("/", msg.params.structuredContent);
      }
      var meta = msg.params._meta;
      var a2uiMeta = meta && typeof meta === "object" ? meta["org.a2ui/ui"] : null;
      if (a2uiMeta && Array.isArray(a2uiMeta.messages)) {
        handleA2uiMessages(a2uiMeta.messages);
      }
      return;
    }
    if (Object.prototype.hasOwnProperty.call(msg, "id") && msg.id != null) {
      var reqKey = String(msg.id);
      if (msg.error !== undefined) {
        delete pendingTargets[reqKey];
        return;
      }
      if (msg.result !== undefined) {
        if (Object.prototype.hasOwnProperty.call(pendingTargets, reqKey)) {
          var targetPath = pendingTargets[reqKey];
          delete pendingTargets[reqKey];
          var targetVal =
            msg.result &&
            typeof msg.result === "object" &&
            msg.result.structuredContent !== undefined &&
            msg.result.structuredContent !== null
              ? msg.result.structuredContent
              : msg.result;
          applyDataModel(targetPath, targetVal);
        }
        var resMeta = msg.result && typeof msg.result === "object" ? msg.result._meta : null;
        var resA2uiMeta = resMeta && typeof resMeta === "object" ? resMeta["org.a2ui/ui"] : null;
        if (resA2uiMeta && Array.isArray(resA2uiMeta.messages)) {
          handleA2uiMessages(resA2uiMeta.messages);
        }
        return;
      }
    }
    if (msg.updateDataModel && typeof msg.updateDataModel === "object") {
      applyDataModel(msg.updateDataModel.path || "/", msg.updateDataModel.value);
      return;
    }
    if (Array.isArray(msg)) {
      handleA2uiMessages(msg);
    }
  });

  syncDomFromData();
})();
"""


def _escape_html(value: "Any") -> "str":
    return html.escape(str(value), quote=True)


def _safe_script_json(value: "Any") -> "str":
    encoded = (
        encode_json(value)
        .decode("utf-8")
        .replace("</", "<\\/")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    return re.sub(r"<(?!\\/)", r"\\u003c", encoded)


def _resolve_json_pointer(data: "Mapping[str, Any] | None", pointer: "str") -> "Any":
    if data is None or not isinstance(pointer, str):
        return None
    if pointer == "":
        return data
    if not pointer.startswith("/"):
        return None
    parts = [segment.replace("~1", "/").replace("~0", "~") for segment in pointer[1:].split("/")]
    current: Any = data
    for part in parts:
        if isinstance(current, Mapping) and part in current:
            current = current[part]
            continue
        if (
            isinstance(current, (list, tuple))
            and part
            and (part == "0" or (not part.startswith("0") and part.isdigit()))
        ):
            idx = int(part)
            if 0 <= idx < len(current):
                current = current[idx]
                continue
        return None
    return current


def _to_number(value: "Any") -> "float":
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        numeric = float(value)
        if math.isfinite(numeric):
            return numeric
    return 0.0


def _series_color(color: "str | None", index: "int") -> "str":
    if isinstance(color, str) and color.strip():
        return _escape_html(color.strip())
    return _CHART_PALETTE[index % len(_CHART_PALETTE)]


def _css_align(align: "str") -> "str":
    mapping = {
        "start": "flex-start",
        "end": "flex-end",
        "center": "center",
        "stretch": "stretch",
    }
    return mapping.get(align, "stretch")


def _resolve_bound_text(value: "Any", data: "Mapping[str, Any] | None") -> "tuple[str, str]":
    from litestar_mcp.mcp.ui.builder import DataBinding

    if isinstance(value, DataBinding):
        resolved = _resolve_json_pointer(data, value.path)
        text = "" if resolved is None else _escape_html(resolved)
        return text, f' data-a2ui-path="{_escape_html(value.path)}"'
    if value is None:
        return "", ""
    return _escape_html(value), ""


def _serialize_action_payload(value: "Any") -> "Any":
    from litestar_mcp.mcp.ui.builder import DataBinding

    if isinstance(value, DataBinding):
        return value.to_a2ui_dict()
    if isinstance(value, Mapping):
        return {str(key): _serialize_action_payload(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_serialize_action_payload(item) for item in value]
    return value


def _render_action_attributes(action: "CallMcpToolAction | EventAction | None") -> "str":
    if action is None:
        return ""
    from litestar_mcp.mcp.ui.builder import CallMcpToolAction

    if isinstance(action, CallMcpToolAction):
        args_json = encode_json(_serialize_action_payload(action.arguments)).decode("utf-8")
        attrs = [
            'data-a2ui-action="callMcpTool"',
            f'data-mcp-tool="{_escape_html(action.name)}"',
            f'data-mcp-args="{_escape_html(args_json)}"',
        ]
        if action.target_data_path is not None:
            attrs.append(f'data-a2ui-target-path="{_escape_html(action.target_data_path)}"')
        return " " + " ".join(attrs)
    ctx_json = encode_json(_serialize_action_payload(action.context)).decode("utf-8")
    attrs = [
        'data-a2ui-action="event"',
        f'data-a2ui-event="{_escape_html(action.name)}"',
        f'data-a2ui-context="{_escape_html(ctx_json)}"',
    ]
    return " " + " ".join(attrs)


def _render_pie_chart_svg(
    chart: "Chart",
    rows: "list[Mapping[str, Any]]",
    labels: "list[str]",
) -> "list[str]":
    primary = chart.series[0]
    values = [max(0.0, _to_number(row.get(primary.value_key))) for row in rows]
    total = sum(values)
    cx, cy, radius = 130.0, 120.0, 80.0
    parts: list[str] = []
    if total <= 0.0:
        parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{radius:.1f}" fill="#e2e8f0" />')
        parts.append(
            f'<text x="{cx:.1f}" y="{cy + 4:.1f}" text-anchor="middle" fill="#64748b" font-size="12">'
            "No non-zero values</text>"
        )
    else:
        angle = -math.pi / 2.0
        for idx, (label, val) in enumerate(zip(labels, values, strict=True)):
            if val <= 0.0:
                continue
            fraction = val / total
            color = _CHART_PALETTE[idx % len(_CHART_PALETTE)]
            if fraction >= _FULL_CIRCLE_FRACTION:
                parts.append(
                    f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{radius:.1f}" fill="{color}">'
                    f"<title>{_escape_html(label)}: {val:g}</title></circle>"
                )
            else:
                next_angle = angle + fraction * 2.0 * math.pi
                x1 = cx + radius * math.cos(angle)
                y1 = cy + radius * math.sin(angle)
                x2 = cx + radius * math.cos(next_angle)
                y2 = cy + radius * math.sin(next_angle)
                large_arc = 1 if fraction > _HALF_CIRCLE_FRACTION else 0
                parts.append(
                    f'<path d="M {cx:.2f} {cy:.2f} L {x1:.2f} {y1:.2f} '
                    f'A {radius:.2f} {radius:.2f} 0 {large_arc} 1 {x2:.2f} {y2:.2f} Z" fill="{color}">'
                    f"<title>{_escape_html(label)}: {val:g}</title></path>"
                )
                angle = next_angle

    legend_step = min(22.0, 196.0 / max(len(labels), 1))
    for idx, (label, val) in enumerate(zip(labels, values, strict=True)):
        ly = 24.0 + idx * legend_step
        color = _CHART_PALETTE[idx % len(_CHART_PALETTE)]
        parts.append(f'<rect x="236" y="{ly:.1f}" width="10" height="10" rx="2" fill="{color}" />')
        parts.append(
            f'<text x="252" y="{ly + 9:.1f}" fill="#334155" font-size="11">{_escape_html(label)} ({val:g})</text>'
        )
    return parts


def _render_bar_chart_svg(
    chart: "Chart",
    rows: "list[Mapping[str, Any]]",
    labels: "list[str]",
    max_val: "float",
) -> "list[str]":
    left, right, top, bottom = 48.0, 456.0, 24.0, 196.0
    plot_w = right - left
    plot_h = bottom - top
    group_w = plot_w / len(rows)
    slot_w = group_w * 0.72
    bar_w = max(2.0, slot_w / len(chart.series))
    parts: list[str] = []
    for r_idx, (row, label) in enumerate(zip(rows, labels, strict=True)):
        group_x = left + r_idx * group_w + (group_w - slot_w) / 2.0
        for s_idx, series in enumerate(chart.series):
            val = max(0.0, _to_number(row.get(series.value_key)))
            bar_h = (val / max_val) * plot_h
            bx = group_x + s_idx * bar_w
            by = bottom - bar_h
            color = _series_color(series.color, s_idx)
            parts.append(
                f'<rect x="{bx:.1f}" y="{by:.1f}" width="{max(1.0, bar_w - 2.0):.1f}" '
                f'height="{bar_h:.1f}" rx="2" fill="{color}">'
                f"<title>{_escape_html(label)} ({_escape_html(series.label)}): {val:g}</title></rect>"
            )
        lx = left + (r_idx + 0.5) * group_w
        parts.append(
            f'<text x="{lx:.1f}" y="216" text-anchor="middle" fill="#475569" font-size="11">{_escape_html(label)}</text>'
        )
    return parts


def _render_line_chart_svg(
    chart: "Chart",
    rows: "list[Mapping[str, Any]]",
    labels: "list[str]",
    max_val: "float",
) -> "list[str]":
    left, right, top, bottom = 48.0, 456.0, 24.0, 196.0
    plot_w = right - left
    plot_h = bottom - top
    parts: list[str] = []
    for s_idx, series in enumerate(chart.series):
        color = _series_color(series.color, s_idx)
        coords: list[tuple[float, float, float, str]] = []
        for r_idx, (row, label) in enumerate(zip(rows, labels, strict=True)):
            val = max(0.0, _to_number(row.get(series.value_key)))
            px = left + plot_w / 2.0 if len(rows) == 1 else left + (r_idx / (len(rows) - 1)) * plot_w
            py = bottom - (val / max_val) * plot_h
            coords.append((px, py, val, label))
        points_str = " ".join(f"{px:.1f},{py:.1f}" for px, py, _, _ in coords)
        parts.append(f'<polyline fill="none" stroke="{color}" stroke-width="2.5" points="{points_str}" />')
        for px, py, val, label in coords:
            parts.append(
                f'<circle cx="{px:.1f}" cy="{py:.1f}" r="3.5" fill="{color}">'
                f"<title>{_escape_html(label)} ({_escape_html(series.label)}): {val:g}</title></circle>"
            )

    for r_idx, label in enumerate(labels):
        lx = left + plot_w / 2.0 if len(rows) == 1 else left + (r_idx / (len(rows) - 1)) * plot_w
        parts.append(
            f'<text x="{lx:.1f}" y="216" text-anchor="middle" fill="#475569" font-size="11">{_escape_html(label)}</text>'
        )
    return parts


def _render_chart_svg(chart: "Chart", data: "Mapping[str, Any] | None") -> "str":
    from litestar_mcp.mcp.ui.builder import DataBinding

    raw_data = _resolve_json_pointer(data, chart.data.path) if isinstance(chart.data, DataBinding) else chart.data
    rows: list[Mapping[str, Any]] = (
        [item for item in raw_data if isinstance(item, Mapping)] if isinstance(raw_data, list) else []
    )
    if isinstance(chart.title, DataBinding):
        resolved_title = _resolve_json_pointer(data, chart.title.path)
        aria_label = str(resolved_title) if resolved_title is not None else f"{chart.chart_type} chart"
    elif isinstance(chart.title, str) and chart.title:
        aria_label = chart.title
    else:
        aria_label = f"{chart.chart_type} chart"

    data_path_attr = f' data-a2ui-path="{_escape_html(chart.data.path)}"' if isinstance(chart.data, DataBinding) else ""
    header = (
        f'<svg role="img" aria-label="{_escape_html(aria_label)}" '
        f'viewBox="0 0 480 240" class="a2ui-chart-svg"{data_path_attr}>'
    )
    if not rows:
        return (
            f"{header}"
            '<rect x="1" y="1" width="478" height="238" rx="8" fill="#f8fafc" stroke="#e2e8f0" />'
            '<text x="240" y="124" text-anchor="middle" fill="#64748b" font-size="13">No data available</text>'
            "</svg>"
        )

    labels = ["" if row.get(chart.label_key) is None else str(row.get(chart.label_key)) for row in rows]
    if chart.chart_type == "pie":
        return f"{header}{''.join(_render_pie_chart_svg(chart, rows, labels))}</svg>"

    left, right, top, bottom = 48.0, 456.0, 24.0, 196.0
    plot_w = right - left
    plot_h = bottom - top
    parts: list[str] = [
        header,
        f'<line x1="{left:.1f}" y1="{bottom:.1f}" x2="{right:.1f}" y2="{bottom:.1f}" stroke="#cbd5e1" />',
        f'<line x1="{left:.1f}" y1="{top:.1f}" x2="{left:.1f}" y2="{bottom:.1f}" stroke="#cbd5e1" />',
    ]
    max_val = max((max(0.0, _to_number(row.get(s.value_key))) for row in rows for s in chart.series), default=0.0)
    if max_val <= 0.0:
        parts.append(
            f'<text x="{left + plot_w / 2.0:.1f}" y="{top + plot_h / 2.0:.1f}" '
            'text-anchor="middle" fill="#64748b" font-size="12">No non-zero values</text>'
        )
        group_w = plot_w / len(rows)
        for r_idx, label in enumerate(labels):
            lx = left + (r_idx + 0.5) * group_w
            parts.append(
                f'<text x="{lx:.1f}" y="216" text-anchor="middle" fill="#475569" font-size="11">'
                f"{_escape_html(label)}</text>"
            )
    elif chart.chart_type == "bar":
        parts.extend(_render_bar_chart_svg(chart, rows, labels, max_val))
    else:
        parts.extend(_render_line_chart_svg(chart, rows, labels, max_val))
    parts.append("</svg>")
    return "".join(parts)


def _render_input(component: "Input", data: "Mapping[str, Any] | None") -> "str":
    from litestar_mcp.mcp.ui.builder import DataBinding

    label_html, label_path_attr = _resolve_bound_text(component.label, data)
    comp_id = _escape_html(component.id)
    comp_name = _escape_html(component.name)
    required_attr = " required" if component.required else ""
    placeholder_attr = (
        f' placeholder="{_escape_html(component.placeholder)}"' if component.placeholder is not None else ""
    )

    if isinstance(component.value, DataBinding):
        resolved_value = _resolve_json_pointer(data, component.value.path)
        value_path_attr = f' data-a2ui-path="{_escape_html(component.value.path)}"'
    else:
        resolved_value = component.value
        value_path_attr = ""

    if component.input_type == "textarea":
        body = "" if resolved_value is None else _escape_html(resolved_value)
        control_html = (
            f'<textarea id="{comp_id}" name="{comp_name}" class="a2ui-input"'
            f"{required_attr}{placeholder_attr}{value_path_attr}>{body}</textarea>"
        )
    elif component.input_type == "select":
        selected_str = "" if resolved_value is None else str(resolved_value)
        option_tags = [
            f'<option value="{_escape_html(option)}"{" selected" if option == selected_str else ""}>'
            f"{_escape_html(option)}</option>"
            for option in component.options
        ]
        control_html = (
            f'<select id="{comp_id}" name="{comp_name}" class="a2ui-input"{required_attr}{value_path_attr}>'
            f"{''.join(option_tags)}</select>"
        )
    elif component.input_type == "checkbox":
        checked_attr = " checked" if bool(resolved_value) else ""
        control_html = (
            f'<input type="checkbox" id="{comp_id}" name="{comp_name}" class="a2ui-checkbox"'
            f"{checked_attr}{required_attr}{value_path_attr} />"
        )
    else:
        value_attr = f' value="{_escape_html(resolved_value)}"' if resolved_value is not None else ""
        control_html = (
            f'<input type="{_escape_html(component.input_type)}" id="{comp_id}" name="{comp_name}" '
            f'class="a2ui-input"{value_attr}{placeholder_attr}{required_attr}{value_path_attr} />'
        )

    return (
        f'<div class="a2ui-field">'
        f'<label class="a2ui-label" for="{comp_id}"{label_path_attr}>{label_html}</label>'
        f"{control_html}</div>"
    )


def _render_text(component: "Text", data: "Mapping[str, Any] | None") -> "str":
    tag_map = {
        "h1": "h1",
        "h2": "h2",
        "h3": "h3",
        "body": "p",
        "caption": "p",
        "code": "code",
    }
    tag = tag_map.get(component.variant, "p")
    text_html, path_attr = _resolve_bound_text(component.text, data)
    return (
        f'<{tag} id="{_escape_html(component.id)}" '
        f'class="a2ui-text a2ui-text-{_escape_html(component.variant)}"{path_attr}>{text_html}</{tag}>'
    )


def _render_button(component: "Button", data: "Mapping[str, Any] | None") -> "str":
    from litestar_mcp.mcp.ui.builder import DataBinding

    label_html, label_path_attr = _resolve_bound_text(component.label, data)
    if isinstance(component.disabled, DataBinding):
        is_disabled = bool(_resolve_json_pointer(data, component.disabled.path))
        disabled_path_attr = f' data-a2ui-disabled-path="{_escape_html(component.disabled.path)}"'
    else:
        is_disabled = bool(component.disabled)
        disabled_path_attr = ""
    disabled_attr = " disabled" if is_disabled else ""
    action_attrs = _render_action_attributes(component.action)
    return (
        f'<button type="button" id="{_escape_html(component.id)}" '
        f'class="a2ui-button a2ui-button-{_escape_html(component.variant)}"'
        f"{label_path_attr}{disabled_path_attr}{disabled_attr}{action_attrs}>{label_html}</button>"
    )


def _render_table(component: "Table", data: "Mapping[str, Any] | None") -> "str":
    from litestar_mcp.mcp.ui.builder import DataBinding

    if isinstance(component.rows, DataBinding):
        raw_rows = _resolve_json_pointer(data, component.rows.path)
        rows_path_attr = f' data-a2ui-path="{_escape_html(component.rows.path)}"'
    else:
        raw_rows = component.rows
        rows_path_attr = ""

    cols_json = encode_json([{"key": col.key, "label": col.label} for col in component.columns]).decode("utf-8")
    caption_html = ""
    if component.caption is not None:
        cap_text, cap_path_attr = _resolve_bound_text(component.caption, data)
        caption_html = f"<caption{cap_path_attr}>{cap_text}</caption>"

    headers_html = "".join(f'<th scope="col">{_escape_html(col.label)}</th>' for col in component.columns)
    body_rows: list[str] = []
    if isinstance(raw_rows, list):
        for row in raw_rows:
            if not isinstance(row, Mapping):
                continue
            cells = "".join(
                f"<td>{'' if row.get(col.key) is None else _escape_html(row.get(col.key))}</td>"
                for col in component.columns
            )
            body_rows.append(f"<tr>{cells}</tr>")

    return (
        f'<div class="a2ui-table-wrap">'
        f'<table id="{_escape_html(component.id)}" class="a2ui-table"{rows_path_attr} '
        f'data-a2ui-columns="{_escape_html(cols_json)}">'
        f"{caption_html}<thead><tr>{headers_html}</tr></thead>"
        f"<tbody>{''.join(body_rows)}</tbody>"
        f"</table></div>"
    )


def _render_component(component: "UIComponent", data: "Mapping[str, Any] | None") -> "str":
    from litestar_mcp.mcp.ui.builder import Button, Card, Chart, Column, Form, Input, Row, Table, Text

    node: Any = component
    rendered: str
    if isinstance(node, Card):
        title_html = ""
        if node.title is not None:
            t_text, t_path_attr = _resolve_bound_text(node.title, data)
            title_html = f'<h2 class="a2ui-card-title"{t_path_attr}>{t_text}</h2>'
        subtitle_html = ""
        if node.subtitle is not None:
            s_text, s_path_attr = _resolve_bound_text(node.subtitle, data)
            subtitle_html = f'<p class="a2ui-card-subtitle"{s_path_attr}>{s_text}</p>'
        children_html = "".join(_render_component(child, data) for child in node.children)
        rendered = (
            f'<section id="{_escape_html(node.id)}" class="a2ui-card">'
            f"{title_html}{subtitle_html}"
            f'<div class="a2ui-card-body">{children_html}</div>'
            "</section>"
        )
    elif isinstance(node, (Column, Row)):
        cls_name = "a2ui-column" if isinstance(node, Column) else "a2ui-row"
        children_html = "".join(_render_component(child, data) for child in node.children)
        rendered = (
            f'<div id="{_escape_html(node.id)}" class="{cls_name}" '
            f'style="gap:{int(node.gap)}px;align-items:{_escape_html(_css_align(node.align))}">'
            f"{children_html}</div>"
        )
    elif isinstance(node, Text):
        rendered = _render_text(node, data)
    elif isinstance(node, Button):
        rendered = _render_button(node, data)
    elif isinstance(node, Form):
        title_html = ""
        if node.title is not None:
            f_text, f_path_attr = _resolve_bound_text(node.title, data)
            title_html = f'<h3 class="a2ui-form-title"{f_path_attr}>{f_text}</h3>'
        fields_html = "".join(_render_input(field, data) for field in node.fields)
        action_attrs = _render_action_attributes(node.action)
        rendered = (
            f'<form id="{_escape_html(node.id)}" class="a2ui-form"{action_attrs}>'
            f"{title_html}{fields_html}"
            f'<button type="submit" class="a2ui-button a2ui-button-primary">{_escape_html(node.submit_label)}</button>'
            "</form>"
        )
    elif isinstance(node, Input):
        rendered = _render_input(node, data)
    elif isinstance(node, Table):
        rendered = _render_table(node, data)
    elif isinstance(node, Chart):
        title_html = ""
        if node.title is not None:
            c_text, c_path_attr = _resolve_bound_text(node.title, data)
            title_html = f'<figcaption class="a2ui-chart-title"{c_path_attr}>{c_text}</figcaption>'
        rendered = (
            f'<figure id="{_escape_html(node.id)}" class="a2ui-chart">'
            f"{title_html}{_render_chart_svg(node, data)}</figure>"
        )
    else:
        msg = f"Unsupported UI component type: {type(node).__name__}"
        raise TypeError(msg)
    return rendered


def render_mcp_app_html(surface: "UISurface", *, initial_data: "dict[str, Any] | None" = None) -> "str":
    """Render a `UISurface` into a self-contained, XSS-safe SEP-1865 MCP Apps HTML document.

    Args:
        surface: Declarative `UISurface` instance to render.
        initial_data: Optional initial data model overriding `surface.data_model`.

    Returns:
        Complete HTML5 document string formatted for `text/html;profile=mcp-app`.
    """
    effective_data: dict[str, Any] | None = initial_data if initial_data is not None else surface.data_model
    doc_title = _escape_html(surface.title or surface.surface_id)
    body_html = _render_component(surface.root, effective_data)
    safe_json = _safe_script_json(effective_data if effective_data is not None else {})

    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '  <meta charset="utf-8" />\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1" />\n'
        f"  <title>{doc_title}</title>\n"
        f"  <style>{_EMBEDDED_CSS}</style>\n"
        "</head>\n"
        "<body>\n"
        f'  <main id="a2ui-surface-root" class="a2ui-surface" data-surface-id="{_escape_html(surface.surface_id)}">'
        f"{body_html}</main>\n"
        f'  <script id="a2ui-initial-data" type="application/json">{safe_json}</script>\n'
        f"  <script>{_RUNTIME_SCRIPT}</script>\n"
        "</body>\n"
        "</html>\n"
    )
