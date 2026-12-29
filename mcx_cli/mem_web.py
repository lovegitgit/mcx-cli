"""Local Web GUI server and click-to-edit HTML UI for Flash/RAM linker layout."""

import copy
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, List, Optional, Tuple

DEFAULT_MEM_WEB_PORT = 9000
MAX_PORT_SCAN = 50
MEM_STATE_DIR = Path.home() / ".mcx-cli"
MEM_REGISTRY_FILE = MEM_STATE_DIR / "mem_servers.json"
MEM_LOG_FILE = MEM_STATE_DIR / "mem_server.log"


class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True

from mcx_cli.linker import (
    HardwareConstraints,
    LinkerDocument,
    MemoryRegion,
    ValidationIssue,
    can_delete_region,
    find_enclosing_block,
    find_preprocessed_linker_map,
    format_size_human,
    parse_linker_file,
    parse_size_or_addr,
    save_linker_file,
    validate_layout,
)
from mcx_cli.project import ProjectMeta
from mcx_cli.utils import IS_WINDOWS, is_wsl

_HTML_PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>MCX-CLI Memory Layout Editor</title>
<style>
  :root {
    --bg: #f6f8fb;
    --surface: #ffffff;
    --surface-2: #eef2f7;
    --border: #d5dce6;
    --text: #18202c;
    --muted: #5b6778;
    --brand: #1f5eff;
    --brand-text: #ffffff;
    --ok: #137333;
    --ok-bg: #e8f5ec;
    --warn: #9a5b00;
    --warn-bg: #fff5df;
    --err: #c5221f;
    --err-bg: #fdeaea;
    --row-sel: #edf3ff;
    --scrollbar-track: #eef2f7;
    --scrollbar-thumb: #9aa7b8;

    @media (prefers-color-scheme: dark) {
      --bg: #0f141c;
      --surface: #171e29;
      --surface-2: #1f2735;
      --border: #2c3648;
      --text: #e7ecf4;
      --muted: #98a6ba;
      --brand: #4f8dff;
      --brand-text: #081224;
      --ok: #6dd58c;
      --ok-bg: #132d1c;
      --warn: #f6c453;
      --warn-bg: #2f2511;
      --err: #f28b82;
      --err-bg: #35191a;
      --row-sel: #1c2940;
      --scrollbar-track: #171e29;
      --scrollbar-thumb: #556378;
    }

    @supports (color: light-dark(white, black)) {
      --bg: light-dark(#f6f8fb, #0f141c);
      --surface: light-dark(#ffffff, #171e29);
      --surface-2: light-dark(#eef2f7, #1f2735);
      --border: light-dark(#d5dce6, #2c3648);
      --text: light-dark(#18202c, #e7ecf4);
      --muted: light-dark(#5b6778, #98a6ba);
      --brand: light-dark(#1f5eff, #4f8dff);
      --brand-text: light-dark(#ffffff, #081224);
      --scrollbar-track: light-dark(#eef2f7, #171e29);
      --scrollbar-thumb: light-dark(#9aa7b8, #556378);
    }

    color-scheme: light dark;
    accent-color: var(--brand);
    scrollbar-color: var(--scrollbar-thumb) var(--scrollbar-track);
  }

  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: system-ui, -apple-system, "Segoe UI", Roboto, "Noto Sans SC", sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.45;
  }
  .mono {
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace;
    font-variant-numeric: tabular-nums;
  }
  .app {
    max-width: 1320px;
    margin: 0 auto;
    padding: 16px 20px 28px;
    display: grid;
    gap: 14px;
  }
  .card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 14px 16px;
  }
  .toolbar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }
  .title-wrap { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
  .title-wrap h1 { margin: 0; font-size: 18px; font-weight: 700; }
  .badge {
    display: inline-flex;
    align-items: center;
    padding: 2px 9px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 600;
    border: 1px solid var(--border);
    background: var(--surface-2);
  }
  .badge.ok { color: var(--ok); background: var(--ok-bg); border-color: transparent; }
  .badge.warn { color: var(--warn); background: var(--warn-bg); border-color: transparent; }
  .badge.err { color: var(--err); background: var(--err-bg); border-color: transparent; }

  .actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
  select, input, button {
    font: inherit;
    color: inherit;
    border-radius: 7px;
    border: 1px solid var(--border);
    background: var(--surface);
  }
  select, input { padding: 5px 8px; font-size: 13px; }
  input:focus, select:focus, button:focus-visible {
    outline: 2px solid var(--brand);
    outline-offset: 1px;
  }
  button {
    padding: 6px 13px;
    font-size: 13px;
    font-weight: 600;
    cursor: pointer;
    background: var(--surface-2);
  }
  button.primary {
    background: var(--brand);
    color: var(--brand-text);
    border-color: transparent;
  }
  button.danger {
    color: var(--err);
    background: transparent;
  }
  button:disabled {
    opacity: 0.48;
    cursor: not-allowed;
  }

  .meta-line {
    margin-top: 6px;
    color: var(--muted);
    font-size: 12.5px;
    display: flex;
    flex-wrap: wrap;
    gap: 14px;
  }

  .blocks-grid { display: grid; gap: 10px; }
  .block-row { display: grid; gap: 5px; }
  .block-head {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    font-size: 12.5px;
    gap: 8px;
  }
  .mem-track {
    position: relative;
    height: 26px;
    border-radius: 7px;
    background: var(--surface-2);
    border: 1px solid var(--border);
    overflow: hidden;
  }
  .mem-seg {
    position: absolute;
    inset-block: 0;
    border-inline-end: 1px solid rgba(255,255,255,0.35);
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 0 4px;
    font-size: 11px;
    font-weight: 600;
    color: #fff;
    overflow: hidden;
    white-space: nowrap;
    text-overflow: ellipsis;
    cursor: pointer;
  }
  .mem-seg.conflict {
    background: var(--err) !important;
    outline: 2px solid #fff;
    outline-offset: -2px;
  }

  .table-wrapper {
    overflow-x: auto;
    max-inline-size: 100%;
    container-type: inline-size;
    border: 1px solid var(--border);
    border-radius: 8px;
  }
  table {
    width: 100%;
    border-collapse: separate;
    border-spacing: 0;
    font-size: 13px;
  }
  thead th {
    position: sticky;
    inset-block-start: 0;
    z-index: 2;
    background: var(--surface-2);
    color: var(--muted);
    text-align: left;
    font-weight: 600;
    padding: 8px 10px;
    border-bottom: 1px solid var(--border);
    white-space: nowrap;
  }
  tbody td, tbody th {
    padding: 6px 8px;
    border-bottom: 1px solid var(--border);
    vertical-align: middle;
    white-space: nowrap;
  }
  tbody tr:last-child td, tbody tr:last-child th { border-bottom: 0; }
  tbody tr.selected { background: var(--row-sel); }
  tbody tr.err-row { background: var(--err-bg); }
  tbody th {
    position: sticky;
    inset-inline-start: 0;
    z-index: 1;
    background: var(--surface);
    text-align: left;
    font-weight: 600;
  }
  tbody tr.selected th { background: var(--row-sel); }
  tbody tr.err-row th { background: var(--err-bg); }

  .cell-input {
    width: 118px;
    padding: 4px 7px;
  }
  .cell-input.end-input { width: 118px; }
  .cell-select { padding: 4px 6px; }
  .cell-input:disabled, .cell-select:disabled {
    background: var(--surface-2);
    color: var(--muted);
  }
  .sym-tag {
    display: block;
    font-size: 11px;
    color: var(--muted);
    margin-top: 2px;
  }

  .symbols-bar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 16px;
    font-size: 13px;
  }
  .sym-item { display: flex; align-items: center; gap: 8px; }
  .sym-item input { width: 110px; }

  .issues-list { display: grid; gap: 6px; margin: 0; padding: 0; list-style: none; }
  .issue-item {
    padding: 7px 10px;
    border-radius: 7px;
    font-size: 13px;
    display: flex;
    align-items: center;
    gap: 8px;
  }
  .issue-item.error { background: var(--err-bg); color: var(--err); }
  .issue-item.warning { background: var(--warn-bg); color: var(--warn); }
  .issue-item.ok { background: var(--ok-bg); color: var(--ok); }

  dialog {
    border: 1px solid var(--border);
    border-radius: 12px;
    background: var(--surface);
    color: var(--text);
    padding: 18px 20px;
    max-width: min(440px, 92vw);
    width: 100%;
  }
  dialog:modal { overscroll-behavior: contain; }
  dialog::backdrop {
    background: rgba(10, 15, 25, 0.52);
    overflow: hidden;
    overscroll-behavior: contain;
  }
  dialog h2 { margin: 0 0 12px; font-size: 16px; }
  .form-grid { display: grid; gap: 10px; }
  .form-grid label { display: grid; gap: 4px; font-size: 13px; }
  .dialog-actions {
    margin-top: 14px;
    display: flex;
    justify-content: flex-end;
    gap: 8px;
  }

  @container (width < 720px) {
    .cell-input { width: 102px; }
  }
</style>
</head>
<body>
<div class="app">
  <div class="card">
    <div class="toolbar">
      <div class="title-wrap">
        <h1>MCX-CLI Memory Layout</h1>
        <span id="device-badge" class="badge mono">-</span>
        <span id="mode-badge" class="badge">-</span>
        <span id="ro-badge" class="badge">-</span>
        <span id="dirty-badge" class="badge warn" hidden>未保存修改</span>
      </div>
      <div class="actions">
        <select id="file-select" aria-label="选择链接脚本文件"></select>
        <button type="button" id="add-btn">+ 新增分区</button>
        <button type="button" id="reload-btn">重新加载</button>
        <button type="button" id="save-btn" class="primary">保存 .ld</button>
      </div>
    </div>
    <div class="meta-line">
      <span>当前文件: <span id="active-path" class="mono">-</span></span>
      <span id="sector-info"></span>
      <span id="save-msg"></span>
    </div>
  </div>

  <div class="card">
    <div id="blocks-grid" class="blocks-grid"></div>
  </div>

  <div class="card">
    <div tabindex="0" role="region" aria-label="Linker MEMORY regions table" class="table-wrapper">
      <table>
        <thead>
          <tr>
            <th>#</th>
            <th>Region</th>
            <th>Attr</th>
            <th>ORIGIN (点击即改)</th>
            <th>LENGTH (0x / K / M)</th>
            <th>End (反算 LENGTH)</th>
            <th>Size</th>
            <th>Block</th>
            <th>Ref</th>
            <th>Status / 操作</th>
          </tr>
        </thead>
        <tbody id="regions-body"></tbody>
      </table>
    </div>
  </div>

  <div id="symbols-card" class="card" hidden>
    <div id="symbols-bar" class="symbols-bar"></div>
  </div>

  <div class="card">
    <ul id="issues-list" class="issues-list"></ul>
  </div>
</div>

<dialog id="add-dialog" closedby="any" aria-labelledby="add-dialog-title">
  <h2 id="add-dialog-title">新增 MEMORY 分区</h2>
  <form id="add-form" method="dialog" class="form-grid">
    <label>分区名称
      <input id="new-name" class="mono" value="m_custom" required autofocus>
    </label>
    <label>权限属性
      <select id="new-attr">
        <option value="RW">RW (RAM / Data)</option>
        <option value="RX">RX (Flash / Code)</option>
        <option value="R">R (Read-only)</option>
        <option value="RWX">RWX</option>
      </select>
    </label>
    <label>ORIGIN (如 0x20030000)
      <input id="new-origin" class="mono" value="0x20030000" required>
    </label>
    <label>LENGTH (如 0x1000 或 4K)
      <input id="new-length" class="mono" value="0x1000" required>
    </label>
    <div class="dialog-actions">
      <button type="submit" value="cancel">取消</button>
      <button type="submit" value="ok" class="primary">添加分区</button>
    </div>
  </form>
</dialog>

<script>
const PALETTE = ["#2563eb", "#0d9488", "#d97706", "#7c3aed", "#0284c7", "#059669", "#db2777", "#4f46e5"];
let state = null;
let dirty = false;
let selectedRegion = "";

const el = (id) => document.getElementById(id);

function setSaveMsg(text, isErr) {
  const node = el("save-msg");
  node.textContent = text || "";
  node.style.color = isErr ? "var(--err)" : "var(--ok)";
}

function renderTop(data) {
  el("device-badge").textContent = data.device_name || "-";
  el("mode-badge").textContent = data.export_type || "-";
  const roBadge = el("ro-badge");
  roBadge.textContent = data.is_readonly ? ("只读: " + data.readonly_reason) : "可编辑";
  roBadge.className = "badge " + (data.is_readonly ? "warn" : "ok");
  el("dirty-badge").hidden = !dirty;
  el("active-path").textContent = data.active_file || "-";
  el("sector-info").textContent = data.flash_sector_size ? ("Flash 扇区: " + data.flash_sector_human) : "";

  const sel = el("file-select");
  sel.textContent = "";
  for (const c of data.candidates) {
    const opt = document.createElement("option");
    opt.value = c.path;
    opt.textContent = (c.readonly ? "[只读] " : "[本地] ") + c.label;
    if (c.path === data.active_file) opt.selected = true;
    sel.appendChild(opt);
  }

  el("add-btn").disabled = data.is_readonly;
  el("save-btn").disabled = !data.can_save;
}

function renderBlocks(data) {
  const grid = el("blocks-grid");
  grid.textContent = "";
  if (!data.blocks.length) {
    const p = document.createElement("div");
    p.className = "meta-line";
    p.textContent = "未检测到芯片 chip.yml 物理内存块声明，当前仅展示逻辑分区并执行对齐/踩踏校验。";
    grid.appendChild(p);
    return;
  }
  for (const blk of data.blocks) {
    const row = document.createElement("div");
    row.className = "block-row";

    const head = document.createElement("div");
    head.className = "block-head";
    const left = document.createElement("span");
    left.className = "mono";
    left.textContent = `${blk.name} (${blk.mem_type}/${blk.access})  0x${blk.addr.toString(16).toUpperCase().padStart(8, "0")} .. 0x${blk.end.toString(16).toUpperCase().padStart(8, "0")}`;
    const right = document.createElement("span");
    right.className = "mono";
    right.textContent = `${blk.used_human} / ${blk.human_size} (${blk.used_pct.toFixed(1)}%)`;
    head.append(left, right);

    const track = document.createElement("div");
    track.className = "mem-track";
    blk.segments.forEach((seg, idx) => {
      const s = document.createElement("div");
      s.className = "mem-seg" + (seg.conflict ? " conflict" : "");
      s.style.left = seg.left_pct + "%";
      s.style.width = Math.max(0.6, seg.width_pct) + "%";
      s.style.background = PALETTE[idx % PALETTE.length];
      s.title = `${seg.name}: ${seg.origin_hex} (${seg.human_size})`;
      s.textContent = seg.width_pct >= 6 ? `${seg.name} (${seg.human_size})` : seg.name;
      s.addEventListener("click", () => focusRegionRow(seg.name));
      track.appendChild(s);
    });

    row.append(head, track);
    grid.appendChild(row);
  }
}

function focusRegionRow(name) {
  selectedRegion = name;
  const rows = el("regions-body").querySelectorAll("tr");
  for (const r of rows) {
    const match = r.dataset.region === name;
    r.classList.toggle("selected", match);
    if (match) {
      r.scrollIntoView({ block: "nearest" });
      const inp = r.querySelector("input[data-field='length']");
      if (inp && !inp.disabled) inp.focus();
    }
  }
}

function parseHexOrDecJs(s) {
  const t = String(s || "").trim();
  if (/^0x[0-9a-f]+$/i.test(t)) return parseInt(t, 16);
  if (/^\d+$/.test(t)) return parseInt(t, 10);
  const km = t.match(/^(\d+(?:\.\d+)?)\s*(k|kb|m|mb)$/i);
  if (km) {
    const mult = km[2].toLowerCase().startsWith("m") ? 1048576 : 1024;
    return Math.round(parseFloat(km[1]) * mult);
  }
  return null;
}

function renderTable(data) {
  const tbody = el("regions-body");
  tbody.textContent = "";
  const ro = data.is_readonly;
  const issueMap = {};
  for (const iss of data.issues) {
    for (const rn of (iss.regions || [])) {
      if (!issueMap[rn] || (issueMap[rn].severity !== "error" && iss.severity === "error")) {
        issueMap[rn] = iss;
      }
    }
  }

  data.regions.forEach((reg, idx) => {
    const tr = document.createElement("tr");
    tr.dataset.region = reg.name;
    const iss = issueMap[reg.name];
    if (iss && iss.severity === "error") tr.classList.add("err-row");
    if (reg.name === selectedRegion) tr.classList.add("selected");

    const tdIdx = document.createElement("td");
    tdIdx.className = "mono";
    tdIdx.textContent = String(idx + 1);

    const thName = document.createElement("th");
    thName.className = "mono";
    thName.textContent = reg.name;

    const tdAttr = document.createElement("td");
    const attrSel = document.createElement("select");
    attrSel.className = "cell-select mono";
    attrSel.disabled = ro;
    const attrOpts = ["RX", "RW", "R", "RWX"];
    if (!attrOpts.includes(reg.attr)) attrOpts.unshift(reg.attr);
    for (const a of attrOpts) {
      const opt = document.createElement("option");
      opt.value = a;
      opt.textContent = a;
      if (a === reg.attr) opt.selected = true;
      attrSel.appendChild(opt);
    }
    attrSel.addEventListener("change", () => {
      reg.attr = attrSel.value;
      reg.modified = true;
      dirty = true;
      runValidate();
    });
    tdAttr.appendChild(attrSel);

    const tdOrig = document.createElement("td");
    const origInp = document.createElement("input");
    origInp.className = "cell-input mono";
    origInp.dataset.field = "origin";
    origInp.value = reg.origin_input !== undefined ? reg.origin_input : reg.origin_hex;
    origInp.disabled = ro;
    origInp.addEventListener("input", () => {
      reg.origin_input = origInp.value;
      reg.modified = true;
      dirty = true;
    });
    origInp.addEventListener("keydown", (e) => {
      if (e.key === "Enter") origInp.blur();
    });
    origInp.addEventListener("change", () => runValidate());
    tdOrig.appendChild(origInp);
    if (reg.origin_expr && reg.origin_expr !== reg.origin_hex && !reg.modified) {
      const sub = document.createElement("span");
      sub.className = "sym-tag mono";
      sub.textContent = reg.origin_expr;
      tdOrig.appendChild(sub);
    }

    const tdLen = document.createElement("td");
    const lenInp = document.createElement("input");
    lenInp.className = "cell-input mono";
    lenInp.dataset.field = "length";
    lenInp.value = reg.length_input !== undefined ? reg.length_input : (reg.length >= 0 ? reg.length_hex : "0x00000000");
    lenInp.disabled = ro;
    lenInp.addEventListener("input", () => {
      reg.length_input = lenInp.value;
      reg.modified = true;
      dirty = true;
    });
    lenInp.addEventListener("keydown", (e) => {
      if (e.key === "Enter") lenInp.blur();
    });
    lenInp.addEventListener("change", () => runValidate());
    tdLen.appendChild(lenInp);
    if (reg.length_expr && reg.length_expr !== reg.length_hex && !reg.modified) {
      const sub = document.createElement("span");
      sub.className = "sym-tag mono";
      sub.textContent = reg.length_expr;
      tdLen.appendChild(sub);
    }

    const tdEnd = document.createElement("td");
    const endInp = document.createElement("input");
    endInp.className = "cell-input end-input mono";
    endInp.dataset.field = "end";
    endInp.value = reg.end_hex;
    endInp.disabled = ro;
    endInp.title = "直接输入结束地址 End，自动反算 LENGTH = End - ORIGIN";
    endInp.addEventListener("keydown", (e) => {
      if (e.key === "Enter") endInp.blur();
    });
    endInp.addEventListener("change", () => {
      const ov = parseHexOrDecJs(origInp.value);
      const ev = parseHexOrDecJs(endInp.value);
      if (ov !== null && ev !== null && ev >= ov) {
        const computed = "0x" + (ev - ov).toString(16).toUpperCase().padStart(8, "0");
        reg.length_input = computed;
        lenInp.value = computed;
        reg.modified = true;
        dirty = true;
        runValidate();
      } else {
        setSaveMsg("End 必须大于或等于 ORIGIN", true);
      }
    });
    tdEnd.appendChild(endInp);

    const tdSize = document.createElement("td");
    tdSize.className = "mono";
    tdSize.textContent = reg.length === 0 ? "0 B (off)" : reg.human_size;

    const tdBlk = document.createElement("td");
    tdBlk.className = "mono";
    tdBlk.textContent = reg.block_name;

    const tdRef = document.createElement("td");
    tdRef.textContent = reg.referenced ? "yes" : "no";

    const tdOps = document.createElement("td");
    const stSpan = document.createElement("span");
    stSpan.className = "badge " + (iss ? (iss.severity === "error" ? "err" : "warn") : "ok");
    stSpan.textContent = iss ? iss.code : "OK";
    tdOps.appendChild(stSpan);

    if (!ro) {
      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "danger";
      delBtn.style.marginLeft = "6px";
      delBtn.textContent = "删除";
      delBtn.disabled = reg.referenced;
      delBtn.title = reg.referenced ? `分区 ${reg.name} 仍在 SECTIONS 中引用，禁止删除` : `删除未引用分区 ${reg.name}`;
      delBtn.addEventListener("click", () => {
        state.regions = state.regions.filter((item) => item.name !== reg.name);
        dirty = true;
        runValidate();
      });
      tdOps.appendChild(delBtn);
    }

    tr.append(tdIdx, thName, tdAttr, tdOrig, tdLen, tdEnd, tdSize, tdBlk, tdRef, tdOps);
    tbody.appendChild(tr);
  });
}

function renderSymbols(data) {
  const card = el("symbols-card");
  const bar = el("symbols-bar");
  bar.textContent = "";
  if (!data.symbols.length) {
    card.hidden = true;
    return;
  }
  card.hidden = false;
  for (const sym of data.symbols) {
    const wrap = document.createElement("label");
    wrap.className = "sym-item mono";
    const cap = document.createElement("span");
    cap.textContent = sym.name + " =";
    const inp = document.createElement("input");
    inp.className = "mono";
    inp.dataset.sym = sym.name;
    inp.value = sym.input !== undefined ? sym.input : sym.hex;
    inp.disabled = data.is_readonly;
    inp.addEventListener("input", () => {
      sym.input = inp.value;
      sym.edited = true;
      dirty = true;
    });
    inp.addEventListener("keydown", (e) => {
      if (e.key === "Enter") inp.blur();
    });
    inp.addEventListener("change", () => runValidate());
    const hum = document.createElement("span");
    hum.style.color = "var(--muted)";
    hum.textContent = `(${sym.human})`;
    wrap.append(cap, inp, hum);
    bar.appendChild(wrap);
  }
}

function renderIssues(data) {
  const list = el("issues-list");
  list.textContent = "";
  if (!data.issues.length) {
    const li = document.createElement("li");
    li.className = "issue-item ok";
    li.textContent = "[OK] 无越界、无地址踩踏，所有分区合法，可安全保存。";
    list.appendChild(li);
    return;
  }
  for (const iss of data.issues) {
    const li = document.createElement("li");
    li.className = "issue-item " + iss.severity;
    li.textContent = `[${iss.severity === "error" ? "错误" : "警告"}/${iss.code}] ${iss.message}`;
    list.appendChild(li);
  }
}

function applyRenderedState(data, keepInputs = false) {
  if (keepInputs && state) {
    const prevRegs = new Map(state.regions.map((r) => [r.name, r]));
    for (const r of data.regions) {
      const old = prevRegs.get(r.name);
      if (old && old.modified) {
        r.origin_input = old.origin_input;
        r.length_input = old.length_input;
        r.modified = true;
      }
    }
    const prevSyms = new Map(state.symbols.map((s) => [s.name, s]));
    for (const s of data.symbols) {
      const old = prevSyms.get(s.name);
      if (old && old.edited) {
        s.input = old.input;
        s.edited = true;
      }
    }
  }
  state = data;
  renderTop(data);
  renderBlocks(data);
  renderTable(data);
  renderSymbols(data);
  renderIssues(data);
}

function buildMutationBody() {
  return {
    file: state.active_file,
    regions: state.regions.map((r) => ({
      name: r.name,
      attr: r.attr,
      origin: r.origin_input !== undefined ? r.origin_input : r.origin_hex,
      length: r.length_input !== undefined ? r.length_input : r.length_hex,
      modified: Boolean(r.modified),
    })),
    symbols: state.symbols.map((s) => ({
      name: s.name,
      value: s.input !== undefined ? s.input : s.hex,
      edited: Boolean(s.edited),
    })),
  };
}

async function loadState(filePath = null) {
  setSaveMsg("", false);
  const q = filePath ? ("?file=" + encodeURIComponent(filePath)) : "";
  const resp = await fetch("/api/state" + q);
  const data = await resp.json();
  dirty = false;
  applyRenderedState(data, false);
}

async function runValidate() {
  if (!state) return;
  const activeEl = document.activeElement;
  const focusRegion = activeEl && activeEl.closest && activeEl.closest("tr") ? activeEl.closest("tr").dataset.region : null;
  const focusField = activeEl && activeEl.dataset ? activeEl.dataset.field : null;
  const focusSym = activeEl && activeEl.dataset ? activeEl.dataset.sym : null;
  const selStart = activeEl && typeof activeEl.selectionStart === "number" ? activeEl.selectionStart : null;
  const selEnd = activeEl && typeof activeEl.selectionEnd === "number" ? activeEl.selectionEnd : null;

  const resp = await fetch("/api/validate", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(buildMutationBody()),
  });
  const data = await resp.json();
  applyRenderedState(data, true);

  let target = null;
  if (focusRegion && focusField) {
    target = el("regions-body").querySelector(`tr[data-region="${CSS.escape(focusRegion)}"] input[data-field="${CSS.escape(focusField)}"]`);
  } else if (focusSym) {
    target = el("symbols-bar").querySelector(`input[data-sym="${CSS.escape(focusSym)}"]`);
  }
  if (target) {
    target.focus();
    if (selStart !== null && selEnd !== null && typeof target.setSelectionRange === "function") {
      try {
        target.setSelectionRange(selStart, selEnd);
      } catch (_) {}
    }
  }
}

async function saveAll() {
  if (!state || !state.can_save) return;
  setSaveMsg("正在保存...", false);
  const resp = await fetch("/api/save", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(buildMutationBody()),
  });
  const res = await resp.json();
  if (!resp.ok || !res.ok) {
    setSaveMsg(res.error || "保存失败", true);
    if (res.state) applyRenderedState(res.state, true);
    return;
  }
  dirty = false;
  applyRenderedState(res.state, false);
  setSaveMsg(`保存成功！已备份原文件为 ${res.backup}`, false);
}

el("file-select").addEventListener("change", (e) => loadState(e.target.value));
el("reload-btn").addEventListener("click", () => loadState(state ? state.active_file : null));
el("save-btn").addEventListener("click", () => saveAll());

const addDlg = el("add-dialog");
if (!("closedBy" in HTMLDialogElement.prototype)) {
  const outside = (e, d) => {
    const r = d.getBoundingClientRect();
    return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
  };
  let pressedOutside = false;
  addDlg.addEventListener("pointerdown", (e) => { pressedOutside = outside(e, addDlg); });
  addDlg.addEventListener("pointerup", (e) => { if (pressedOutside && outside(e, addDlg)) addDlg.close(); });
}

el("add-btn").addEventListener("click", () => {
  addDlg.returnValue = "";
  el("new-name").value = "m_custom";
  addDlg.showModal();
});

addDlg.addEventListener("close", () => {
  const action = addDlg.returnValue;
  addDlg.returnValue = "";
  if (action !== "ok" || !state) return;
  const name = el("new-name").value.trim();
  if (!name || state.regions.some((r) => r.name === name)) {
    setSaveMsg("分区名称为空或重复，未添加", true);
    return;
  }
  state.regions.push({
    name,
    attr: el("new-attr").value,
    origin_input: el("new-origin").value.trim(),
    length_input: el("new-length").value.trim(),
    origin_hex: el("new-origin").value.trim(),
    length_hex: el("new-length").value.trim(),
    end_hex: "-",
    human_size: "-",
    modified: true,
    referenced: false,
    block_name: "-",
  });
  selectedRegion = name;
  dirty = true;
  runValidate();
});

loadState();
</script>
</body>
</html>
"""


def _clone_doc(doc: LinkerDocument) -> LinkerDocument:
    return LinkerDocument(
        path=doc.path,
        raw_text=doc.raw_text,
        is_readonly=doc.is_readonly,
        readonly_reason=doc.readonly_reason,
        has_preprocessor=doc.has_preprocessor,
        regions=[copy.copy(r) for r in doc.regions],
        symbols={k: copy.copy(v) for k, v in doc.symbols.items()},
        referenced_regions=set(doc.referenced_regions),
        memory_span=doc.memory_span,
        eval_symbols=dict(doc.eval_symbols),
        newline=doc.newline,
        has_bom=doc.has_bom,
    )


def _apply_client_edits(
    base_doc: LinkerDocument,
    payload_regions: List[dict],
    payload_symbols: List[dict],
) -> Tuple[LinkerDocument, List[ValidationIssue]]:
    doc = _clone_doc(base_doc)
    extra_issues: List[ValidationIssue] = []
    orig_map = {r.name: r for r in base_doc.regions}

    incoming_names = {str(item.get("name", "")).strip() for item in payload_regions if isinstance(item, dict)}
    for old_r in base_doc.regions:
        if old_r.name not in incoming_names:
            ok, reason = can_delete_region(base_doc, old_r.name)
            if not ok:
                extra_issues.append(ValidationIssue("error", "DELETE_PROTECTED", reason, [old_r.name]))

    new_regions: List[MemoryRegion] = []
    for item in payload_regions:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name", "")).strip()
        attr = str(item.get("attr", "RX")).strip().upper() or "RX"
        modified = bool(item.get("modified", False))
        orig_str = str(item.get("origin", "")).strip()
        len_str = str(item.get("length", "")).strip()

        if not name or not name.replace("_", "").isalnum() or name[0].isdigit():
            extra_issues.append(ValidationIssue("error", "INVALID_NAME", f"非法分区名称: {name!r}", [name]))
            continue

        orig_reg = orig_map.get(name)
        if not modified and orig_reg is not None and attr == orig_reg.attr:
            new_regions.append(copy.copy(orig_reg))
            continue

        try:
            origin_val = parse_size_or_addr(orig_str)
            len_val = parse_size_or_addr(len_str)
        except ValueError as exc:
            extra_issues.append(ValidationIssue("error", "PARSE_ERROR", f"{name}: {exc}", [name]))
            origin_val = orig_reg.origin if orig_reg else 0
            len_val = orig_reg.length if orig_reg else 0

        new_regions.append(
            MemoryRegion(
                name=name,
                attr=attr,
                origin=origin_val,
                length=len_val,
                origin_expr=orig_reg.origin_expr if orig_reg else "",
                length_expr=orig_reg.length_expr if orig_reg else "",
                editable=True,
                modified=True,
            )
        )
    doc.regions = new_regions

    for item in payload_symbols:
        if not isinstance(item, dict):
            continue
        sname = str(item.get("name", "")).strip()
        if sname not in doc.symbols or not bool(item.get("edited", False)):
            continue
        try:
            doc.symbols[sname].value = parse_size_or_addr(str(item.get("value", "")))
            doc.symbols[sname].edited = True
        except ValueError as exc:
            extra_issues.append(ValidationIssue("error", "PARSE_ERROR", f"{sname}: {exc}", []))

    return doc, extra_issues


def _build_state_payload(
    meta: ProjectMeta,
    hw: HardwareConstraints,
    candidates: List[Path],
    doc: LinkerDocument,
    extra_issues: Optional[List[ValidationIssue]] = None,
) -> Dict[str, object]:
    issues = list(extra_issues or []) + validate_layout(doc, hw)
    conflict_names = {rn for iss in issues if iss.severity == "error" for rn in iss.regions}
    has_error = any(iss.severity == "error" for iss in issues)

    blocks_out = []
    for blk in hw.blocks:
        used = 0
        segs = []
        for r in doc.regions:
            if r.length <= 0:
                continue
            ov_s = max(r.origin, blk.addr)
            ov_e = min(r.end, blk.end)
            if ov_s < ov_e:
                span = ov_e - ov_s
                used += span
                segs.append(
                    {
                        "name": r.name,
                        "origin_hex": f"0x{r.origin:08X}",
                        "human_size": format_size_human(r.length),
                        "left_pct": (ov_s - blk.addr) * 100.0 / blk.size,
                        "width_pct": span * 100.0 / blk.size,
                        "conflict": r.name in conflict_names,
                    }
                )
        blocks_out.append(
            {
                "id": blk.id,
                "name": blk.name,
                "addr": blk.addr,
                "size": blk.size,
                "end": blk.end,
                "mem_type": blk.mem_type,
                "access": blk.access,
                "human_size": format_size_human(blk.size),
                "used": used,
                "used_human": format_size_human(used),
                "used_pct": min(100.0, (used * 100.0 / blk.size)) if blk.size > 0 else 0.0,
                "segments": segs,
            }
        )

    cands_out = []
    root_resolved = meta.root.resolve()
    gen_to_src = find_preprocessed_linker_map(root_resolved)
    for p in candidates:
        if not p.is_file():
            continue
        rp = p.resolve()
        in_root = rp.is_relative_to(root_resolved)
        is_ro = (not in_root) or (rp in gen_to_src)
        label = str(rp.relative_to(root_resolved)) if in_root else str(rp)
        cands_out.append({"label": label, "path": str(rp), "readonly": is_ro})

    regions_out = []
    for r in doc.regions:
        blk = find_enclosing_block(r, hw.blocks) if r.length >= 0 else None
        blk_name = blk.name if blk else ("-" if r.length <= 0 else "OUTSIDE")
        regions_out.append(
            {
                "name": r.name,
                "attr": r.attr,
                "origin": r.origin,
                "origin_hex": f"0x{r.origin:08X}",
                "length": r.length,
                "length_hex": f"0x{r.length:08X}" if r.length >= 0 else "0x00000000",
                "end": r.end,
                "end_hex": f"0x{r.end:08X}" if r.length >= 0 else "-",
                "human_size": format_size_human(r.length),
                "origin_expr": r.origin_expr,
                "length_expr": r.length_expr,
                "modified": r.modified,
                "referenced": r.name in doc.referenced_regions,
                "block_name": blk_name,
            }
        )

    return {
        "device_name": hw.device_name,
        "export_type": meta.export_type,
        "flash_sector_size": hw.flash_sector_size,
        "flash_sector_human": format_size_human(hw.flash_sector_size),
        "active_file": str(doc.path),
        "is_readonly": doc.is_readonly,
        "readonly_reason": doc.readonly_reason,
        "candidates": cands_out,
        "blocks": blocks_out,
        "regions": regions_out,
        "symbols": [
            {
                "name": k,
                "value": s.value,
                "hex": f"0x{s.value:04X}",
                "human": format_size_human(s.value),
                "edited": s.edited,
            }
            for k, s in doc.symbols.items()
        ],
        "issues": [
            {
                "severity": i.severity,
                "code": i.code,
                "message": i.message,
                "regions": i.regions,
            }
            for i in issues
        ],
        "can_save": (not doc.is_readonly) and (not has_error),
    }


def _resolve_candidate(candidates: List[Path], file_arg: Optional[str], fallback: Path) -> Path:
    if not file_arg:
        return fallback
    req = Path(file_arg).resolve()
    for c in candidates:
        if c.resolve() == req:
            return c
    raise FileNotFoundError(f"请求的链接脚本不在当前工程候选列表内: {file_arg}")


def create_mem_server(
    meta: ProjectMeta,
    hw: HardwareConstraints,
    candidates: List[Path],
    active_ld: Optional[Path],
    port: Optional[int] = None,
) -> ThreadingHTTPServer:
    """Create the localhost HTTP server for interactive Web memory editing."""
    default_ld = active_ld or candidates[0]
    cand_map = {str(p.resolve()): p for p in candidates}
    if str(default_ld.resolve()) not in cand_map:
        candidates = [default_ld, *candidates]

    class MemHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def _send_json(self, code: int, payload: Dict[str, object]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> Dict[str, object]:
            clen = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(clen) if clen > 0 else b"{}"
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/":
                html_bytes = _HTML_PAGE.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html_bytes)))
                self.end_headers()
                self.wfile.write(html_bytes)
                return

            if parsed.path == "/api/state":
                qs = urllib.parse.parse_qs(parsed.query)
                req_file = qs.get("file", [None])[0]
                try:
                    target = _resolve_candidate(candidates, req_file, default_ld)
                    doc = parse_linker_file(target, meta.root)
                    self._send_json(HTTPStatus.OK, _build_state_payload(meta, hw, candidates, doc))
                except FileNotFoundError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": str(exc)})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path not in ("/api/validate", "/api/save"):
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})
                return

            try:
                body = self._read_json()
                target = _resolve_candidate(candidates, body.get("file"), default_ld)
            except (ValueError, FileNotFoundError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

            base_doc = parse_linker_file(target, meta.root)
            regs = body.get("regions") if isinstance(body.get("regions"), list) else []
            syms = body.get("symbols") if isinstance(body.get("symbols"), list) else []
            edited_doc, extra_issues = _apply_client_edits(base_doc, regs, syms)

            if parsed.path == "/api/validate":
                payload = _build_state_payload(meta, hw, candidates, edited_doc, extra_issues)
                self._send_json(HTTPStatus.OK, payload)
                return

            # /api/save
            if base_doc.is_readonly:
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "error": f"禁止修改只读文件: {base_doc.readonly_reason}"},
                )
                return

            if extra_issues:
                payload = _build_state_payload(meta, hw, candidates, edited_doc, extra_issues)
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "error": extra_issues[0].message, "state": payload},
                )
                return

            try:
                bak_path = save_linker_file(edited_doc, meta.root, hw)
            except PermissionError as exc:
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": str(exc)})
                return
            except ValueError as exc:
                payload = _build_state_payload(meta, hw, candidates, edited_doc)
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc), "state": payload})
                return

            fresh_doc = parse_linker_file(target, meta.root)
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "backup": bak_path.name,
                    "state": _build_state_payload(meta, hw, candidates, fresh_doc),
                },
            )

    if port is not None:
        return _ReusableThreadingHTTPServer(("127.0.0.1", port), MemHandler)

    last_exc: Optional[OSError] = None
    for candidate_port in range(DEFAULT_MEM_WEB_PORT, DEFAULT_MEM_WEB_PORT + MAX_PORT_SCAN + 1):
        try:
            return _ReusableThreadingHTTPServer(("127.0.0.1", candidate_port), MemHandler)
        except OSError as exc:
            last_exc = exc
    assert last_exc is not None
    raise last_exc


def _open_browser(url: str) -> None:
    if is_wsl() and not IS_WINDOWS:
        try:
            subprocess.Popen(
                ["cmd.exe", "/c", "start", "", url],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return
        except OSError:
            pass
    try:
        webbrowser.open(url)
    except Exception:
        pass


def run_mem_web(
    meta: ProjectMeta,
    hw: HardwareConstraints,
    candidates: List[Path],
    active_ld: Optional[Path],
    port: Optional[int] = None,
    open_browser: bool = False,
    ready_file: Optional[Path] = None,
) -> int:
    """Launch the local Memory Layout Web GUI and serve until Ctrl+C or SIGTERM."""
    def _write_ready(payload: Dict[str, object]) -> None:
        if ready_file is None:
            return
        tmp_ready = ready_file.with_suffix(".tmp")
        try:
            tmp_ready.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp_ready, ready_file)
        except OSError:
            pass

    if port is not None and not (0 <= port <= 65535):
        err_msg = f"无效端口: {port}（合法范围 0-65535）"
        print(f"[错误] {err_msg}", file=sys.stderr)
        _write_ready({"ok": False, "error": err_msg})
        return 1

    try:
        server = create_mem_server(meta, hw, candidates, active_ld, port=port)
    except OSError as exc:
        if port is not None:
            next_hint = port + 1 if port < 65535 else 9001
            err_msg = (
                f"无法监听 127.0.0.1:{port}（端口可能已被占用），"
                f"请通过 --port 指定其他端口，例如: mcx-cli mem start --port {next_hint}"
            )
        else:
            err_msg = (
                f"默认端口 {DEFAULT_MEM_WEB_PORT}-{DEFAULT_MEM_WEB_PORT + MAX_PORT_SCAN} "
                f"均无法监听（{exc}），请使用 --port 指定可用端口。"
            )
        print(f"[错误] {err_msg}", file=sys.stderr)
        _write_ready({"ok": False, "error": err_msg})
        return 1

    actual_port = server.server_address[1]
    url = f"http://127.0.0.1:{actual_port}/"
    shifted = port is None and actual_port != DEFAULT_MEM_WEB_PORT
    target_ld = (active_ld or candidates[0]).resolve()

    if threading.current_thread() is threading.main_thread():
        def _handle_sigterm(_signum: int, _frame: object) -> None:
            threading.Thread(target=server.shutdown, daemon=True).start()

        signal.signal(signal.SIGTERM, _handle_sigterm)

    _write_ready(
        {
            "ok": True,
            "pid": os.getpid(),
            "port": actual_port,
            "url": url,
            "shifted": shifted,
            "project_root": str(meta.root.resolve()),
            "device": hw.device_name,
            "active_ld": str(target_ld),
        }
    )

    if shifted:
        print(f"[提示] 默认端口 {DEFAULT_MEM_WEB_PORT} 已被占用，已自动切换至 127.0.0.1:{actual_port}")
    print(f">>> MCX-CLI Memory Layout Web GUI 已启动: {url}")
    print(f"    工程目录: {meta.root}")
    print(f"    目标设备: {hw.device_name}")
    print("    按 Ctrl+C 结束网页服务并返回终端。")
    sys.stdout.flush()
    if open_browser:
        _open_browser(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n>>> 已关闭 Memory Layout Web GUI。")
    finally:
        server.server_close()
    return 0


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if IS_WINDOWS:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok and code.value == 259)
        finally:
            kernel32.CloseHandle(handle)

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True

    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.exists():
        try:
            txt = stat_path.read_text(encoding="utf-8", errors="ignore")
            rparen = txt.rfind(")")
            if rparen >= 0:
                rest = txt[rparen + 1 :].lstrip()
                if rest.startswith("Z"):
                    return False
        except OSError:
            pass
    return True


def _stop_pid(pid: int, timeout_sec: float = 2.5) -> bool:
    if not _is_pid_alive(pid):
        return True
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        if not IS_WINDOWS:
            return not _is_pid_alive(pid)

    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if not _is_pid_alive(pid):
            return True
        time.sleep(0.05)

    if IS_WINDOWS:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    else:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass

    kill_deadline = time.monotonic() + 0.5
    while time.monotonic() < kill_deadline:
        if not _is_pid_alive(pid):
            return True
        time.sleep(0.05)
    return not _is_pid_alive(pid)


def _save_entries(entries: List[Dict[str, object]]) -> None:
    MEM_STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp_path = MEM_REGISTRY_FILE.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, MEM_REGISTRY_FILE)


def _load_live_entries() -> List[Dict[str, object]]:
    if not MEM_REGISTRY_FILE.exists():
        return []
    try:
        raw = json.loads(MEM_REGISTRY_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(raw, list):
        return []
    live: List[Dict[str, object]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            pid = int(item.get("pid", 0))
        except (TypeError, ValueError):
            continue
        if _is_pid_alive(pid):
            live.append(item)
    if len(live) != len(raw):
        try:
            _save_entries(live)
        except OSError:
            pass
    return live


def start_mem_web_daemon(
    meta: ProjectMeta,
    hw: HardwareConstraints,
    candidates: List[Path],
    active_ld: Optional[Path],
    port: Optional[int] = None,
    explicit_ld: Optional[str] = None,
    open_browser: bool = False,
) -> int:
    """Start the Web GUI server in the background and return immediately."""
    if port is not None and not (0 <= port <= 65535):
        print(f"[错误] 无效端口: {port}（合法范围 0-65535）", file=sys.stderr)
        return 1

    proj_root_str = str(meta.root.resolve())
    target_ld_str = str((active_ld or candidates[0]).resolve())

    entries = _load_live_entries()
    same_proj = [e for e in entries if e.get("project_root") == proj_root_str]
    if same_proj:
        cur = same_proj[0]
        diff_port = port is not None and port != 0 and cur.get("port") != port
        diff_ld = explicit_ld is not None and cur.get("active_ld") != target_ld_str
        if not diff_port and not diff_ld:
            url = str(cur.get("url") or f"http://127.0.0.1:{cur.get('port')}/")
            print(f">>> 当前工程的 Memory Layout Web GUI 已在运行: {url} (PID {cur.get('pid')})")
            print(f"    当前脚本: {cur.get('active_ld') or target_ld_str}")
            print("    停止命令: mcx-cli mem stop")
            if open_browser:
                _open_browser(url)
            return 0
        for old in same_proj:
            _stop_pid(int(old.get("pid", 0)))
        entries = [e for e in entries if e.get("project_root") != proj_root_str]
        _save_entries(entries)

    MEM_STATE_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        prefix="mem-ready-",
        suffix=".json",
        dir=str(MEM_STATE_DIR),
        delete=False,
    ) as tf:
        ready_path = Path(tf.name)
    ready_path.unlink(missing_ok=True)

    cmd: List[str] = [
        sys.executable,
        "-m",
        "mcx_cli",
        "mem",
        "--serve-internal",
        "--ready-file",
        str(ready_path),
    ]
    if explicit_ld:
        cmd.extend(["-f", target_ld_str])
    if port is not None:
        cmd.extend(["--port", str(port)])

    env = os.environ.copy()
    pkg_parent = str(Path(__file__).resolve().parent.parent)
    cur_pp = env.get("PYTHONPATH", "")
    if pkg_parent not in cur_pp.split(os.pathsep):
        env["PYTHONPATH"] = f"{pkg_parent}{os.pathsep}{cur_pp}" if cur_pp else pkg_parent

    popen_kwargs: Dict[str, object] = {}
    if IS_WINDOWS:
        popen_kwargs["creationflags"] = (
            subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    else:
        popen_kwargs["start_new_session"] = True

    proc: Optional[subprocess.Popen] = None
    try:
        with open(MEM_LOG_FILE, "a", encoding="utf-8") as log_fp:
            proc = subprocess.Popen(
                cmd,
                cwd=proj_root_str,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log_fp,
                stderr=log_fp,
                **popen_kwargs,  # type: ignore[arg-type]
            )

        ready: Optional[Dict[str, object]] = None
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            if ready_path.exists():
                try:
                    data = json.loads(ready_path.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        ready = data
                        break
                except (OSError, json.JSONDecodeError):
                    pass
            if proc.poll() is not None:
                break
            time.sleep(0.05)
    finally:
        ready_path.unlink(missing_ok=True)

    if not ready or not ready.get("ok"):
        if proc is not None and proc.poll() is None:
            _stop_pid(proc.pid)
        err = (ready or {}).get("error") if ready else None
        if not err:
            err = f"后台 Web 服务启动超时或异常退出，详情请查看日志: {MEM_LOG_FILE}"
        print(f"[错误] {err}", file=sys.stderr)
        return 1

    url = str(ready["url"])
    actual_port = int(ready["port"])  # type: ignore[arg-type]
    pid = int(ready["pid"])  # type: ignore[arg-type]
    entry: Dict[str, object] = {
        "pid": pid,
        "port": actual_port,
        "url": url,
        "project_root": proj_root_str,
        "device": hw.device_name,
        "active_ld": target_ld_str,
        "started_at": int(time.time()),
    }
    fresh_entries = [e for e in _load_live_entries() if e.get("pid") != pid]
    fresh_entries.append(entry)
    _save_entries(fresh_entries)

    if ready.get("shifted"):
        print(f"[提示] 默认端口 {DEFAULT_MEM_WEB_PORT} 已被占用，已自动切换至 127.0.0.1:{actual_port}")
    print(f">>> MCX-CLI Memory Layout Web GUI 已在后台启动: {url} (PID {pid})")
    print(f"    工程目录: {meta.root}")
    print(f"    目标设备: {hw.device_name}")
    print(f"    默认脚本: {target_ld_str}")
    print("    状态查看: mcx-cli mem status  |  停止服务: mcx-cli mem stop")
    if open_browser:
        _open_browser(url)
    return 0


def stop_mem_web_daemon(
    meta: Optional[ProjectMeta] = None,
    port: Optional[int] = None,
    stop_all: bool = False,
) -> int:
    """Stop one or all background Memory Layout Web GUI servers."""
    entries = _load_live_entries()
    if not entries:
        print("[提示] 当前没有运行中的 Memory Layout Web GUI 服务。")
        return 0

    if stop_all:
        targets = entries
    elif port is not None:
        targets = [e for e in entries if e.get("port") == port]
    elif meta is not None:
        proj_str = str(meta.root.resolve())
        targets = [e for e in entries if e.get("project_root") == proj_str]
    else:
        if len(entries) == 1:
            targets = entries
        else:
            print("[提示] 当前存在多个运行中的 Memory Layout Web GUI 服务，请指定 --port <N> 或 --all:")
            for e in entries:
                print(f"  - PID {e.get('pid')} | {e.get('url')} | {e.get('project_root')}")
            return 1

    if not targets:
        print("[错误] 未找到匹配的运行中 Memory Layout Web GUI 服务。", file=sys.stderr)
        for e in entries:
            print(f"  运行中: PID {e.get('pid')} | {e.get('url')} | {e.get('project_root')}", file=sys.stderr)
        return 1

    target_pids = {int(e.get("pid", 0)) for e in targets}
    failed = 0
    for e in targets:
        pid = int(e.get("pid", 0))
        url = e.get("url")
        if _stop_pid(pid):
            print(f">>> 已停止 Memory Layout Web GUI: {url} (PID {pid})")
        else:
            print(f"[错误] 无法停止 PID {pid} ({url})", file=sys.stderr)
            failed += 1

    remaining = [e for e in entries if int(e.get("pid", 0)) not in target_pids or _is_pid_alive(int(e.get("pid", 0)))]
    _save_entries(remaining)
    return 0 if failed == 0 else 1


def status_mem_web_daemon(meta: Optional[ProjectMeta] = None) -> int:
    """Print status of running background Memory Layout Web GUI servers."""
    entries = _load_live_entries()
    if not entries:
        print("当前没有运行中的 Memory Layout Web GUI 服务（可通过 mcx-cli mem start 启动）。")
        return 0

    cur_proj = str(meta.root.resolve()) if meta is not None else None
    print(f"运行中的 Memory Layout Web GUI 服务 ({len(entries)} 个):")
    for e in entries:
        mark = "[当前工程] " if (cur_proj and e.get("project_root") == cur_proj) else ""
        print(f"  - {mark}PID {e.get('pid')} | {e.get('url')} | {e.get('device') or '-'}")
        print(f"    工程: {e.get('project_root')}")
        print(f"    脚本: {e.get('active_ld') or '-'}")
    return 0
