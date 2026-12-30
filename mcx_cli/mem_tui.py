"""Memory layout checker and terminal cell-grid interactive editor for GNU ld linker scripts."""

import copy
import curses
import os
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from mcx_cli.linker import (
    HardwareConstraints,
    LinkerDocument,
    MemoryRegion,
    ValidationIssue,
    can_delete_region,
    discover_linker_files,
    find_enclosing_block,
    format_region_ld_line,
    format_size_human,
    load_hardware_constraints,
    mark_initial_chip_bounds,
    parse_linker_file,
    parse_size_or_addr,
    save_linker_file,
    validate_layout,
    validate_region_attr,
)
from mcx_cli.project import ProjectMeta
from mcx_cli.utils import IS_WINDOWS

EDIT_COLS = ("attr", "origin", "length", "end")
_ATTR_CYCLE = ("RX", "RW", "R", "RWX")

# Table columns: (key, header_label, width, trailing_spaces, editable)
_TABLE_COLUMNS: Tuple[Tuple[str, str, int, int, bool], ...] = (
    ("idx", "#", 2, 2, False),
    ("name", "Region", 19, 1, False),
    ("attr", "Attr", 4, 1, True),
    ("origin", "Origin", 10, 2, True),
    ("length", "Length", 10, 2, True),
    ("end", "End", 10, 2, True),
    ("size", "Size", 9, 1, False),
    ("block", "Block", 13, 1, False),
    ("ref", "Ref", 3, 1, False),
    ("status", "Status", 0, 0, False),
)


def _compute_table_layout() -> Tuple[Dict[str, Tuple[int, int]], str]:
    specs: Dict[str, Tuple[int, int]] = {}
    hdr_parts: List[str] = [" "]
    x = 2  # leading 1 space after left border x=1
    for key, label, width, gap, editable in _TABLE_COLUMNS:
        if editable:
            specs[key] = (x, width)
        hdr_cell = f"{label:>{width}}" if key == "idx" else (f"{label:<{width}}" if width > 0 else label)
        hdr_parts.append(hdr_cell + (" " * gap))
        x += width + gap
    return specs, "".join(hdr_parts)


_CELL_SPECS, _TABLE_HEADER = _compute_table_layout()


def _char_w(ch: str) -> int:
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _fit_width(text: str, max_width: int, pad: bool = False) -> str:
    if max_width <= 0:
        return ""
    out: List[str] = []
    w = 0
    for ch in text.replace("\n", " ").replace("\r", ""):
        cw = _char_w(ch)
        if w + cw > max_width:
            if max_width >= 3:
                while out and w + 3 > max_width:
                    w -= _char_w(out.pop())
                out.append("...")
                w += 3
            break
        out.append(ch)
        w += cw
    s = "".join(out)
    return s + (" " * max(0, max_width - w)) if pad else s


def _safe_add(stdscr, y: int, x: int, text: str, attr: int = 0) -> None:
    max_y, max_x = stdscr.getmaxyx()
    if y < 0 or y >= max_y or x < 0 or x >= max_x:
        return
    avail = max_x - x - 1
    if avail <= 0:
        return
    try:
        stdscr.addstr(y, x, _fit_width(text, avail), attr)
    except curses.error:
        pass


def _block_usage_lines(doc: LinkerDocument, hw: HardwareConstraints, bar_width: int = 28) -> List[str]:
    lines: List[str] = []
    for blk in hw.blocks:
        used = sum(
            min(r.end, blk.end) - max(r.origin, blk.addr)
            for r in doc.regions
            if r.length > 0 and max(r.origin, blk.addr) < min(r.end, blk.end)
        )
        pct = min(100.0, (used * 100.0 / blk.size)) if blk.size > 0 else 0.0
        filled = int(round(pct * bar_width / 100.0))
        bar = "#" * filled + "-" * max(0, bar_width - filled)
        lines.append(
            f"  {blk.name:<14} 0x{blk.addr:08X}..0x{blk.end:08X} ({format_size_human(blk.size):>7}) "
            f"[{bar}] {pct:5.1f}% ({format_size_human(used)})"
        )
    return lines


def _region_status_map(issues: List[ValidationIssue]) -> dict:
    statuses = {}
    for iss in issues:
        for rname in iss.regions:
            prev = statuses.get(rname)
            if prev is None or (prev[0] != "error" and iss.severity == "error"):
                statuses[rname] = (iss.severity, iss.code)
    return statuses


def _format_region_cells(
    idx: int,
    reg: MemoryRegion,
    doc: LinkerDocument,
    hw: HardwareConstraints,
    status_map: dict,
) -> Dict[str, str]:
    blk = find_enclosing_block(reg, hw.blocks) if reg.length >= 0 else None
    blk_name = blk.name if blk else ("-" if reg.length < 0 else "OUTSIDE")
    ref_mark = "yes" if reg.name in doc.referenced_regions else "no"
    st = status_map.get(reg.name)
    if reg.length == 0 and not st:
        st_text = "disabled"
    else:
        st_text = f"{'ERR' if st[0] == 'error' else 'WARN'}:{st[1]}" if st else "OK"
    if reg.length < 0:
        len_str = _fit_width(reg.length_expr or "sym", 10, pad=True)
        end_str = f"{'-':<10}"
        size_str = f"{'sym':<9}"
    else:
        len_str = f"0x{reg.length:08X}"
        end_str = f"0x{reg.end:08X}"
        size_str = "0 B (off)" if reg.length == 0 else format_size_human(reg.length)

    return {
        "prefix": f" {idx:>2}  {_fit_width(reg.name, 19, pad=True)} ",
        "attr": f"{(reg.attr or 'RX'):<4}",
        "origin": f"0x{reg.origin:08X}",
        "length": len_str,
        "end": end_str,
        "size": f"{size_str:<9}",
        "block": f"{_fit_width(blk_name, 13, pad=True)}",
        "ref": f"{ref_mark:<3}",
        "status": st_text,
    }


def _format_region_row(
    idx: int,
    reg: MemoryRegion,
    doc: LinkerDocument,
    hw: HardwareConstraints,
    status_map: dict,
) -> str:
    c = _format_region_cells(idx, reg, doc, hw, status_map)
    return (
        f"{c['prefix']}{c['attr']} {c['origin']}  {c['length']}  "
        f"{c['end']}  {c['size']} {c['block']} {c['ref']} {c['status']}"
    )


def print_memory_report(
    doc: LinkerDocument,
    hw: HardwareConstraints,
    issues: List[ValidationIssue],
) -> int:
    """Print non-interactive Flash/RAM memory layout summary and validation report."""
    ro_tag = f" [只读: {doc.readonly_reason}]" if doc.is_readonly else " [可编辑]"
    print("=" * 98)
    print(f"MCX-CLI Memory Layout — {hw.device_name}{ro_tag}")
    print(f"  链接脚本 : {doc.path}")
    if hw.source:
        print(f"  硬件约束 : {hw.source}")
    if hw.flash_sector_size > 0:
        print(f"  Flash扇区: {format_size_human(hw.flash_sector_size)} ({hw.flash_sector_size} B)")
    if doc.has_preprocessor:
        print("  脚本类型 : 含 C 预处理指令 (#if/#define)")
    print("-" * 98)

    if hw.blocks:
        print("物理内存块概览:")
        for line in _block_usage_lines(doc, hw):
            print(line)
        print("-" * 98)

    status_map = _region_status_map(issues)
    print(_TABLE_HEADER)
    for i, reg in enumerate(doc.regions, 1):
        print(_format_region_row(i, reg, doc, hw, status_map))

    if doc.symbols:
        sym_parts = [f"{name} = 0x{sym.value:X} ({format_size_human(sym.value)})" for name, sym in doc.symbols.items()]
        print("-" * 98)
        print("Symbols: " + "  |  ".join(sym_parts))

    print("-" * 98)
    errors = [i for i in issues if i.severity == "error"]
    warnings = [i for i in issues if i.severity == "warning"]
    if not issues:
        print("校验结果: [OK] 无越界、无踩踏，所有分区合法。")
    else:
        for iss in errors:
            print(f"[错误/{iss.code}] {iss.message}")
        for iss in warnings:
            print(f"[警告/{iss.code}] {iss.message}")
    print("=" * 98)
    return 1 if errors else 0


def apply_cell_edit(reg: MemoryRegion, field: str, raw_text: str) -> Tuple[bool, str]:
    """
    Apply a single edited cell value to reg.
    - origin: updates ORIGIN and preserves LENGTH (forward-computes End = Origin + Length).
    - length: updates LENGTH and forward-computes End = Origin + Length.
    - end   : validates End >= Origin and back-computes LENGTH = End - Origin.
    - attr  : updates region attribute string (e.g. RX / RW / R / RWX).
    """
    val = raw_text.strip()
    if not val:
        return False, "输入为空，未修改"

    if field == "attr":
        ok_attr, attr_res = validate_region_attr(val)
        if not ok_attr:
            return False, attr_res
        if attr_res == (reg.attr or "RX").upper():
            return False, ""
        reg.attr = attr_res
        reg.editable = True
        reg.modified = True
        return True, f"{reg.name}.Attr -> {attr_res}"

    try:
        parsed = parse_size_or_addr(val)
    except ValueError as exc:
        return False, str(exc)

    if field == "origin":
        if reg.length >= 0 and parsed == reg.origin:
            return False, ""
        reg.origin = parsed
        if reg.length < 0:
            reg.length = 0
        reg.editable = True
        reg.modified = True
        return (
            True,
            f"{reg.name}: ORIGIN=0x{reg.origin:08X} -> End=0x{reg.end:08X} ({format_size_human(reg.length)})",
        )

    if field == "length":
        if reg.length >= 0 and parsed == reg.length:
            return False, ""
        reg.length = parsed
        reg.editable = True
        reg.modified = True
        return (
            True,
            f"{reg.name}: LENGTH=0x{reg.length:08X} ({format_size_human(reg.length)}) -> End=0x{reg.end:08X}",
        )

    if field == "end":
        if parsed < reg.origin:
            return False, f"End (0x{parsed:08X}) 不能小于 ORIGIN (0x{reg.origin:08X})"
        new_len = parsed - reg.origin
        if reg.length >= 0 and new_len == reg.length:
            return False, ""
        reg.length = new_len
        reg.editable = True
        reg.modified = True
        return (
            True,
            f"{reg.name}: End=0x{parsed:08X} -> 反推 LENGTH=0x{reg.length:08X} ({format_size_human(reg.length)})",
        )

    return False, f"未知字段: {field}"


def _cell_initial_text(reg: MemoryRegion, field: str) -> str:
    if field == "attr":
        return reg.attr or "RX"
    if field == "origin":
        return f"0x{reg.origin:08X}"
    if field == "length":
        return f"0x{max(0, reg.length):08X}"
    if field == "end":
        base_end = reg.end if reg.length >= 0 else reg.origin
        return f"0x{base_end:08X}"
    return ""


def _edit_cell_inline(
    stdscr,
    row_y: int,
    cell_x: int,
    cell_w: int,
    initial: str,
    field: str,
    hint_y: int,
) -> Optional[str]:
    """
    Edit a cell directly in-place on the grid.
    Press ESC or Enter to exit edit mode and commit; press Ctrl+C to discard.
    """
    buf = initial
    pos = len(buf)
    curses.curs_set(1)
    while True:
        max_y, max_x = stdscr.getmaxyx()
        if cell_x + 6 >= max_x:
            edit_y = max(0, hint_y - 1)
            prefix = f"  [编辑 {field}] "
            draw_x = 1 + len(prefix)
            vis_w = max(8, max_x - draw_x - 2)
            _safe_add(stdscr, edit_y, 1, prefix, curses.A_BOLD | curses.color_pair(3))
        else:
            edit_y = row_y
            draw_x = cell_x
            vis_w = min(max(cell_w, 12), max(6, max_x - draw_x - 1))

        scroll = max(0, pos - vis_w + 1)
        shown = buf[scroll : scroll + vis_w]
        padded = shown + (" " * max(0, vis_w - len(shown)))
        _safe_add(stdscr, edit_y, draw_x, padded, curses.color_pair(6) | curses.A_BOLD)

        if field == "attr":
            hint = "  -- INSERT (Attr) -- [↑/↓/Space] 切换 RX/RW/R/RWX | [ESC/Enter] 完成并生成LD | [Ctrl+C] 放弃"
        elif field == "end":
            hint = "  -- INSERT (End) -- 输入结束地址将反推 LENGTH (支持 0x.../64K) | [ESC/Enter] 生成LD | [Ctrl+C] 放弃"
        else:
            hint = "  -- INSERT -- 支持 0x.../十进制/64K/1M | [←/→/Home/End/Ctrl+U] | [ESC/Enter] 完成并生成LD | [Ctrl+C] 放弃"
        _safe_add(stdscr, hint_y, 1, _fit_width(hint, max(10, max_x - 3), pad=True), curses.color_pair(4))

        cur_x = min(max_x - 2, draw_x + (pos - scroll))
        try:
            stdscr.move(edit_y, cur_x)
        except curses.error:
            pass
        stdscr.refresh()

        try:
            key = stdscr.get_wch()
        except KeyboardInterrupt:
            curses.curs_set(0)
            return None

        if key == "\x03":
            curses.curs_set(0)
            return None
        if key in ("\x1b", "\n", "\r", curses.KEY_ENTER):
            curses.curs_set(0)
            return buf.strip()
        if field == "attr" and key in (curses.KEY_UP, curses.KEY_DOWN, " "):
            delta = -1 if key == curses.KEY_UP else 1
            cur = buf.strip().upper()
            if cur in _ATTR_CYCLE:
                buf = _ATTR_CYCLE[(_ATTR_CYCLE.index(cur) + delta) % len(_ATTR_CYCLE)]
            else:
                buf = _ATTR_CYCLE[0 if delta > 0 else -1]
            pos = len(buf)
        elif key == curses.KEY_LEFT:
            pos = max(0, pos - 1)
        elif key == curses.KEY_RIGHT:
            pos = min(len(buf), pos + 1)
        elif key in (curses.KEY_HOME, "\x01"):
            pos = 0
        elif key in (curses.KEY_END, "\x05"):
            pos = len(buf)
        elif key == "\x15":
            buf = ""
            pos = 0
        elif key in (curses.KEY_BACKSPACE, "\b", "\x7f"):
            if pos > 0:
                buf = buf[: pos - 1] + buf[pos:]
                pos -= 1
        elif key == curses.KEY_DC:
            if pos < len(buf):
                buf = buf[:pos] + buf[pos + 1 :]
        elif isinstance(key, str) and key.isprintable():
            buf = buf[:pos] + key + buf[pos:]
            pos += len(key)


def _prompt_line(
    stdscr,
    prefix: str,
    initial: str = "",
    hint_text: str = "  支持 0x.../十进制/K/M | [←/→] 移光标 [Home/End] 首尾 [Ctrl+U] 清空 [Enter] 确认 [ESC] 取消",
    color_pair_id: int = 3,
) -> Optional[str]:
    """Edit single-line input inline in the bottom 2 footer rows."""
    buf = initial
    pos = len(buf)
    curses.curs_set(1)
    while True:
        max_y, max_x = stdscr.getmaxyx()
        input_y = max(0, max_y - 2)
        hint_y = max(0, max_y - 1)
        row_w = max(10, max_x - 3)

        _safe_add(
            stdscr,
            input_y,
            1,
            _fit_width(prefix + buf, row_w, pad=True),
            curses.A_BOLD | curses.color_pair(color_pair_id),
        )
        _safe_add(stdscr, hint_y, 1, _fit_width(hint_text, row_w, pad=True), curses.color_pair(4))
        cur_x = 1 + sum(_char_w(c) for c in (prefix + buf[:pos]))
        try:
            stdscr.move(input_y, min(max_x - 2, cur_x))
        except curses.error:
            pass
        stdscr.refresh()
        try:
            key = stdscr.get_wch()
        except KeyboardInterrupt:
            curses.curs_set(0)
            return None
        if key in ("\x1b", "\x03"):
            curses.curs_set(0)
            return None
        if key in ("\n", "\r", curses.KEY_ENTER):
            curses.curs_set(0)
            return buf.strip()
        if key == curses.KEY_LEFT:
            pos = max(0, pos - 1)
        elif key == curses.KEY_RIGHT:
            pos = min(len(buf), pos + 1)
        elif key in (curses.KEY_HOME, "\x01"):
            pos = 0
        elif key in (curses.KEY_END, "\x05"):
            pos = len(buf)
        elif key == "\x15":
            buf = ""
            pos = 0
        elif key in (curses.KEY_BACKSPACE, "\b", "\x7f"):
            if pos > 0:
                buf = buf[: pos - 1] + buf[pos:]
                pos -= 1
        elif key == curses.KEY_DC:
            if pos < len(buf):
                buf = buf[:pos] + buf[pos + 1 :]
        elif isinstance(key, str) and key.isprintable():
            buf = buf[:pos] + key + buf[pos:]
            pos += len(key)


def _prompt_text(stdscr, title: str, label: str, initial: str = "") -> Optional[str]:
    """Edit auxiliary input (add region, confirm, symbols) inline in the bottom footer rows."""
    return _prompt_line(stdscr, f"  [{title}] {label}: ", initial=initial)


def _prompt_ex_command(stdscr) -> Optional[str]:
    """Prompt Vim Ex command (:w, :wq, :x, :q, :q!, :e!)."""
    return _prompt_line(
        stdscr,
        " :",
        initial="",
        hint_text="  命令: :w 保存 | :wq/:x 保存退出 | :q 退出 | :q! 强退 | :e! 重载 | [ESC] 取消",
        color_pair_id=4,
    )


def parse_ex_command(cmd_line: str) -> Tuple[str, str]:
    """Parse Vim Ex commands (:w, :wq, :x, :q, :q!, :e!)."""
    s = cmd_line.strip().lstrip(":").strip()
    if not s:
        return ("noop", "")
    if s == "w":
        return ("write", "")
    if s == "q":
        return ("quit", "")
    if s == "wq":
        return ("write_quit", "")
    if s == "x":
        return ("write_quit_if_dirty", "")
    if s == "q!":
        return ("quit_force", "")
    if s == "e!":
        return ("reload", "")
    return ("error", f"未知命令 :{s}（支持 :w / :wq / :x / :q / :q! / :e!）")


@dataclass
class _EditSnapshot:
    regions: List[MemoryRegion]
    sel_row: int
    sel_col: int
    dirty: bool


def _snapshot_doc(doc: LinkerDocument, sel_row: int, sel_col: int, dirty: bool) -> _EditSnapshot:
    return _EditSnapshot(
        regions=[copy.copy(r) for r in doc.regions],
        sel_row=sel_row,
        sel_col=sel_col,
        dirty=dirty,
    )


def _restore_snapshot(doc: LinkerDocument, snap: _EditSnapshot) -> Tuple[int, int, bool]:
    doc.regions = [copy.copy(r) for r in snap.regions]
    return snap.sel_row, snap.sel_col, snap.dirty


def _is_dirty_vs_saved(doc: LinkerDocument, saved_snap: _EditSnapshot) -> bool:
    cur_regs = [(r.name, r.attr, r.origin, r.length, r.modified, r.mem_line_idx) for r in doc.regions]
    sav_regs = [(r.name, r.attr, r.origin, r.length, r.modified, r.mem_line_idx) for r in saved_snap.regions]
    return cur_regs != sav_regs


def _show_message(stdscr, title: str, lines: List[str], is_error: bool = False) -> None:
    curses.curs_set(0)
    stdscr.erase()
    max_y, max_x = stdscr.getmaxyx()
    color = curses.color_pair(5) if is_error else curses.color_pair(3)
    _safe_add(stdscr, 0, 1, title, curses.A_BOLD | color)
    _safe_add(stdscr, 1, 1, "-" * max(10, max_x - 3))
    for i, ln in enumerate(lines[: max(1, max_y - 5)]):
        _safe_add(stdscr, 3 + i, 2, ln)
    _safe_add(stdscr, max_y - 2, 2, "按任意键继续...", curses.color_pair(4))
    stdscr.refresh()
    stdscr.get_wch()


def _select_linker_dialog(
    stdscr,
    candidates: List[Path],
    project_root: Path,
) -> Optional[Path]:
    idx = 0
    curses.curs_set(0)
    while True:
        stdscr.erase()
        max_y, max_x = stdscr.getmaxyx()
        _safe_add(stdscr, 0, 1, "MCX-CLI — 选择要查看/编辑的链接脚本 (.ld)", curses.A_BOLD | curses.color_pair(1))
        _safe_add(stdscr, 1, 1, "操作: [↑/↓] 选择  [Enter] 打开  [q/ESC] 退出", curses.color_pair(4))
        _safe_add(stdscr, 2, 1, "-" * max(10, max_x - 3))
        view_h = max(4, max_y - 5)
        start = max(0, min(idx - view_h // 2, max(0, len(candidates) - view_h)))
        for r_i, p in enumerate(candidates[start : start + view_h]):
            real_i = start + r_i
            resolved_p = p.resolve()
            if resolved_p.is_relative_to(project_root.resolve()):
                disp = str(resolved_p.relative_to(project_root.resolve()))
                tag = "[本地]"
            else:
                disp = str(resolved_p)
                tag = "[SDK 只读]"
            line = f"  {real_i + 1}. {tag:<10} {disp}"
            attr = (curses.color_pair(2) | curses.A_BOLD) if real_i == idx else 0
            _safe_add(stdscr, 4 + r_i, 1, _fit_width(line, max(10, max_x - 3), pad=real_i == idx), attr)
        stdscr.refresh()
        key = stdscr.get_wch()
        if key == curses.KEY_UP:
            idx = (idx - 1) % len(candidates)
        elif key == curses.KEY_DOWN:
            idx = (idx + 1) % len(candidates)
        elif key in ("\n", "\r", curses.KEY_ENTER):
            return candidates[idx]
        elif key in ("\x1b", "q", "Q"):
            return None


def _prompt_choice(
    stdscr,
    title: str,
    label: str,
    options: Tuple[str, ...],
    default: str,
) -> Optional[str]:
    """Select an option inline in the bottom footer rows using arrow keys or Space."""
    idx = options.index(default) if default in options else 0
    curses.curs_set(0)
    prefix = f"  [{title}] {label}: "
    while True:
        max_y, max_x = stdscr.getmaxyx()
        input_y = max(0, max_y - 2)
        hint_y = max(0, max_y - 1)
        row_w = max(10, max_x - 3)

        _safe_add(stdscr, input_y, 1, " " * row_w)
        _safe_add(stdscr, input_y, 1, prefix, curses.A_BOLD | curses.color_pair(3))
        cur_x = 1 + sum(_char_w(c) for c in prefix)
        for i, opt in enumerate(options):
            token = f"[{opt}]" if i == idx else f" {opt} "
            attr = (curses.color_pair(2) | curses.A_BOLD) if i == idx else 0
            _safe_add(stdscr, input_y, cur_x, token, attr)
            cur_x += len(token) + 1
        _safe_add(
            stdscr,
            hint_y,
            1,
            _fit_width("  [↑/↓/←/→/Space] 切换选项  [Enter] 确认  [ESC] 取消", row_w, pad=True),
            curses.color_pair(4),
        )
        stdscr.refresh()
        try:
            key = stdscr.get_wch()
        except KeyboardInterrupt:
            return None
        if key in ("\x1b", "\x03"):
            return None
        if key in ("\n", "\r", curses.KEY_ENTER):
            return options[idx]
        if key in (curses.KEY_UP, curses.KEY_LEFT, "k", "h"):
            idx = (idx - 1) % len(options)
        elif key in (curses.KEY_DOWN, curses.KEY_RIGHT, " ", "j", "l"):
            idx = (idx + 1) % len(options)


def _add_region_flow(stdscr, doc: LinkerDocument) -> Optional[MemoryRegion]:
    name_in = _prompt_text(stdscr, "新增 1/4", "名称", "m_custom")
    if not name_in:
        return None
    if not name_in.replace("_", "").isalnum() or name_in[0].isdigit():
        _show_message(stdscr, "名称无效", ["分区名称须为合法标识符（字母或下划线开头）。"], is_error=True)
        return None
    if any(r.name == name_in for r in doc.regions):
        _show_message(stdscr, "名称重复", [f"分区 '{name_in}' 已存在。"], is_error=True)
        return None

    attr_res = _prompt_choice(stdscr, f"新增 {name_in} 2/4", "属性", _ATTR_CYCLE, default="RW")
    if attr_res is None:
        return None
    orig_in = _prompt_text(stdscr, f"新增 {name_in} 3/4", "ORIGIN", "0x20030000")
    if orig_in is None:
        return None
    len_in = _prompt_text(stdscr, f"新增 {name_in} 4/4", "LENGTH", "0x1000")
    if len_in is None:
        return None
    try:
        origin = parse_size_or_addr(orig_in)
        length = parse_size_or_addr(len_in)
    except ValueError as exc:
        _show_message(stdscr, "数值无效", [str(exc)], is_error=True)
        return None

    return MemoryRegion(name=name_in, attr=attr_res, origin=origin, length=length, modified=True)


def _init_mem_colors() -> None:
    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(1, curses.COLOR_CYAN, -1)
    curses.init_pair(2, curses.COLOR_WHITE, curses.COLOR_BLUE)
    curses.init_pair(3, curses.COLOR_GREEN, -1)
    curses.init_pair(4, curses.COLOR_YELLOW, -1)
    curses.init_pair(5, curses.COLOR_RED, -1)
    curses.init_pair(6, curses.COLOR_BLACK, curses.COLOR_YELLOW)


def _save_with_feedback(
    stdscr,
    doc: LinkerDocument,
    project_root: Path,
    hw: HardwareConstraints,
) -> Tuple[bool, str]:
    try:
        saved_path = save_linker_file(doc, project_root, hw)
        return True, f"已保存 {saved_path}，已清理旧 .elf，直接运行 mcx-cli build 即可重新链接生效"
    except (PermissionError, ValueError) as exc:
        _show_message(stdscr, "禁止保存", str(exc).splitlines(), is_error=True)
        return False, "配置不合理或只读，未保存"


def _run_mem_tui(
    stdscr,
    meta: ProjectMeta,
    hw: HardwareConstraints,
    candidates: List[Path],
    initial_ld: Optional[Path],
    exit_notes: Optional[List[str]] = None,
) -> int:
    if not IS_WINDOWS:
        curses.set_escdelay(25)
    _init_mem_colors()
    curses.curs_set(0)

    current_ld = initial_ld
    if current_ld is None:
        if len(candidates) == 1:
            current_ld = candidates[0]
        else:
            current_ld = _select_linker_dialog(stdscr, candidates, meta.root)
            if current_ld is None:
                return 0

    doc = parse_linker_file(current_ld, meta.root, build_config=meta.default_build_config)
    mark_initial_chip_bounds(doc, hw)
    sel_row = 0
    sel_col = 2  # Default to Length column
    saved_snap = _snapshot_doc(doc, sel_row, sel_col, False)
    dirty = False
    undo_stack: List[_EditSnapshot] = []
    redo_stack: List[_EditSnapshot] = []
    banner_msg = ""
    banner_err = False

    def _push_undo() -> None:
        undo_stack.append(_snapshot_doc(doc, sel_row, sel_col, dirty))
        redo_stack.clear()

    while True:
        issues = validate_layout(doc, hw)
        errors = [i for i in issues if i.severity == "error"]
        warnings = [i for i in issues if i.severity == "warning"]
        status_map = _region_status_map(issues)

        stdscr.erase()
        max_y, max_x = stdscr.getmaxyx()
        ro_label = f"[只读: {doc.readonly_reason}]" if doc.is_readonly else "[NORMAL]"
        dirty_label = " [+] *未保存*" if dirty else ""
        undo_info = f"  undo:{len(undo_stack)}/redo:{len(redo_stack)}" if (undo_stack or redo_stack) else ""
        _safe_add(
            stdscr,
            0,
            1,
            f"MCX-CLI Memory Layout — {hw.device_name} ({meta.export_type}) {ro_label}{dirty_label}{undo_info}",
            curses.A_BOLD | curses.color_pair(1),
        )
        _safe_add(stdscr, 1, 1, f"  脚本: {doc.path}")

        y = 2
        for bline in _block_usage_lines(doc, hw, bar_width=24):
            if y >= max_y - 12:
                break
            _safe_add(stdscr, y, 0, bline, curses.color_pair(3))
            y += 1

        _safe_add(stdscr, y, 1, "-" * max(10, max_x - 3))
        y += 1
        _safe_add(stdscr, y, 1, _TABLE_HEADER, curses.A_BOLD)
        y += 1

        reserved_bottom = 5 if doc.symbols else 4
        list_h = max(3, max_y - y - reserved_bottom)
        if doc.regions:
            sel_row = max(0, min(sel_row, len(doc.regions) - 1))
        else:
            sel_row = 0
        start = max(0, min(sel_row - list_h // 2, max(0, len(doc.regions) - list_h)))

        sel_screen_y = y
        for r_i, reg in enumerate(doc.regions[start : start + list_h]):
            real_i = start + r_i
            row_y = y + r_i
            row_txt = _format_region_row(real_i + 1, reg, doc, hw, status_map)
            st = status_map.get(reg.name)

            if real_i == sel_row:
                sel_screen_y = row_y
                row_attr = curses.A_BOLD | (curses.color_pair(5) if (st and st[0] == "error") else 0)
                _safe_add(stdscr, row_y, 1, _fit_width(row_txt, max(10, max_x - 3), pad=True), row_attr)

                active_field = EDIT_COLS[sel_col]
                cell_x, cell_w = _CELL_SPECS[active_field]
                cells = _format_region_cells(real_i + 1, reg, doc, hw, status_map)
                cell_text = _fit_width(cells[active_field], cell_w, pad=True)
                _safe_add(stdscr, row_y, cell_x, cell_text, curses.color_pair(2) | curses.A_BOLD)
            else:
                attr = curses.color_pair(5) if (st and st[0] == "error") else (curses.color_pair(4) if st else 0)
                _safe_add(stdscr, row_y, 1, row_txt, attr)

        foot_y = max_y - reserved_bottom
        if doc.symbols:
            sym_txt = "  Symbols: " + " | ".join(
                f"{n}=0x{s.value:X} ({format_size_human(s.value)})" for n, s in doc.symbols.items()
            )
            _safe_add(stdscr, foot_y, 1, sym_txt)
            foot_y += 1

        _safe_add(stdscr, foot_y, 1, "-" * max(10, max_x - 3))
        if doc.regions:
            cur_reg = doc.regions[sel_row]
            ld_line = format_region_ld_line(cur_reg).strip()
            mod_tag = " [*已修改*]" if cur_reg.modified else ""
            _safe_add(stdscr, foot_y + 1, 1, f"  LD > {ld_line}{mod_tag}", curses.color_pair(1) | curses.A_BOLD)
        else:
            _safe_add(stdscr, foot_y + 1, 1, "  LD > (无 MEMORY 分区)", curses.color_pair(4))

        if banner_msg:
            _safe_add(stdscr, foot_y + 2, 1, f"  {banner_msg}", curses.color_pair(5 if banner_err else 3))
        elif errors:
            _safe_add(
                stdscr,
                foot_y + 2,
                1,
                f"  [禁止保存] {len(errors)} 个错误: {errors[0].message}",
                curses.color_pair(5) | curses.A_BOLD,
            )
        elif warnings:
            _safe_add(stdscr, foot_y + 2, 1, f"  [警告] {warnings[0].message}", curses.color_pair(4))
        else:
            _safe_add(stdscr, foot_y + 2, 1, "  [OK] 无越界、无踩踏，所有分区合法", curses.color_pair(3))

        hint_y = foot_y + 3
        if doc.is_readonly:
            hint = "  操作: [↑↓←→|hjkl]浏览 [f]换.ld [?]详情  命令: [:q]退出"
        else:
            hint = "  操作: [↑↓←→|hjkl]选格 [i]改值(ESC生成LD) [u]撤销 [U]一键还原 [a]增 [d]删  命令: [:w] [:wq/:x] [:q/:q!] [?]帮助"
        _safe_add(stdscr, hint_y, 1, hint, curses.color_pair(4))
        stdscr.refresh()

        try:
            key = stdscr.get_wch()
        except KeyboardInterrupt:
            key = ":"

        banner_msg = ""
        banner_err = False

        if key in (curses.KEY_UP, "k") and doc.regions:
            sel_row = (sel_row - 1) % len(doc.regions)
        elif key in (curses.KEY_DOWN, "j") and doc.regions:
            sel_row = (sel_row + 1) % len(doc.regions)
        elif key in (curses.KEY_LEFT, curses.KEY_BTAB, "h"):
            sel_col = (sel_col - 1) % len(EDIT_COLS)
        elif key in (curses.KEY_RIGHT, "\t", "l"):
            sel_col = (sel_col + 1) % len(EDIT_COLS)
        elif key == "?":
            help_lines = [
                "=== 校验结果 ===",
                *([f"[{i.severity.upper()}] {i.message}" for i in issues] or ["当前无错误或警告。"]),
                "",
                "=== Vim 操作说明 ===",
                "↑/↓/←/→ / hjkl / Tab : 移动单元格焦点",
                "i / Enter            : 编辑当前格 (ESC 或 Enter 确认并生成 LD)",
                "u / Ctrl+R           : 单步撤销 / 重做",
                "U                    : 一键还原全部未保存修改 (误按可再按 u 救回)",
                "a / d                : 新增分区 / 删除未引用分区",
                "f                    : 切换 .ld 文件",
                ":w                   : 校验通过后写入 .ld 并留在编辑器",
                ":wq / :x             : 校验通过后保存并退出（:x 无改动时不重写文件）",
                ":q / :q!             : 退出 (有未保存改动时 :q 拦截，:q! 强制退出)",
                ":e!                  : 从磁盘重新加载并一键还原",
            ]
            _show_message(stdscr, "校验详情与快捷键", help_lines, is_error=bool(errors))
        elif key in ("f", "F") and len(candidates) > 1:
            if dirty:
                ans = _prompt_text(stdscr, "切换前确认", "当前有未保存修改，确认放弃并切换? (y/n)", "n")
                if not ans or ans.lower() != "y":
                    continue
            chosen = _select_linker_dialog(stdscr, candidates, meta.root)
            if chosen is not None:
                doc = parse_linker_file(chosen, meta.root, build_config=meta.default_build_config)
                mark_initial_chip_bounds(doc, hw)
                sel_row = 0
                saved_snap = _snapshot_doc(doc, sel_row, sel_col, False)
                dirty = False
                undo_stack.clear()
                redo_stack.clear()
        elif key == "u":
            if doc.is_readonly:
                continue
            if not undo_stack:
                banner_msg = "已在最早更改处（无可撤销步骤）"
                banner_err = True
            else:
                redo_stack.append(_snapshot_doc(doc, sel_row, sel_col, dirty))
                snap = undo_stack.pop()
                sel_row, sel_col, _ = _restore_snapshot(doc, snap)
                dirty = _is_dirty_vs_saved(doc, saved_snap)
                banner_msg = f"已撤销（可继续 u 回退，剩余 {len(undo_stack)} 步；Ctrl+R 重做）"
        elif key == "U":
            if doc.is_readonly:
                continue
            if not dirty:
                banner_msg = "当前已是最新已保存状态，无需还原"
            else:
                _push_undo()
                sel_row, sel_col, _ = _restore_snapshot(doc, saved_snap)
                dirty = False
                banner_msg = "已一键还原全部未保存修改（误按可按 u 恢复）"
        elif key == "\x12":
            if doc.is_readonly:
                continue
            if not redo_stack:
                banner_msg = "已在最新更改处（无可重做步骤）"
                banner_err = True
            else:
                undo_stack.append(_snapshot_doc(doc, sel_row, sel_col, dirty))
                snap = redo_stack.pop()
                sel_row, sel_col, _ = _restore_snapshot(doc, snap)
                dirty = _is_dirty_vs_saved(doc, saved_snap)
                banner_msg = f"已重做（剩余 {len(redo_stack)} 步可重做）"
        elif key in ("i", "I", "\n", "\r", curses.KEY_ENTER) and doc.regions:
            if doc.is_readonly:
                banner_msg = f"只读保护: {doc.readonly_reason}"
                banner_err = True
                continue
            target_reg = doc.regions[sel_row]
            field = EDIT_COLS[sel_col]
            cell_x, cell_w = _CELL_SPECS[field]
            init_val = _cell_initial_text(target_reg, field)
            pre_snap = _snapshot_doc(doc, sel_row, sel_col, dirty)
            raw_val = _edit_cell_inline(stdscr, sel_screen_y, cell_x, cell_w, init_val, field, hint_y)
            if raw_val is None:
                banner_msg = "已放弃本次单元格编辑"
                continue
            changed, msg = apply_cell_edit(target_reg, field, raw_val)
            if changed:
                undo_stack.append(pre_snap)
                redo_stack.clear()
                dirty = _is_dirty_vs_saved(doc, saved_snap)
                banner_msg = msg
            elif msg:
                banner_msg = msg
                banner_err = True
        elif key in ("a", "A") and not doc.is_readonly:
            new_reg = _add_region_flow(stdscr, doc)
            if new_reg is not None:
                _push_undo()
                doc.regions.append(new_reg)
                sel_row = len(doc.regions) - 1
                dirty = _is_dirty_vs_saved(doc, saved_snap)
                banner_msg = f"已添加分区 {new_reg.name}（[u]撤销 [U]还原 [:w/:wq]保存）"
        elif key in ("d", "D") and not doc.is_readonly and doc.regions:
            target = doc.regions[sel_row]
            ok, reason = can_delete_region(doc, target.name)
            if not ok:
                _show_message(stdscr, "删除拦截", [reason], is_error=True)
            else:
                _push_undo()
                doc.regions.pop(sel_row)
                sel_row = max(0, min(sel_row, len(doc.regions) - 1))
                dirty = _is_dirty_vs_saved(doc, saved_snap)
                banner_msg = f"已删除未引用分区 {target.name}（[u]撤销 [U]还原 [:w/:wq]保存）"
        elif key == ":":
            raw_cmd = _prompt_ex_command(stdscr)
            if raw_cmd is None:
                continue
            action, arg = parse_ex_command(raw_cmd)
            if action == "noop":
                continue
            if action == "error":
                banner_msg = arg
                banner_err = True
            elif action == "write":
                if doc.is_readonly:
                    banner_msg = f"只读保护: {doc.readonly_reason}"
                    banner_err = True
                    continue
                ok, msg = _save_with_feedback(stdscr, doc, meta.root, hw)
                banner_msg = msg
                banner_err = not ok
                if ok:
                    saved_snap = _snapshot_doc(doc, sel_row, sel_col, False)
                    dirty = False
            elif action in ("write_quit", "write_quit_if_dirty"):
                if doc.is_readonly:
                    return 0
                if action == "write_quit_if_dirty" and not dirty:
                    return 0
                ok, msg = _save_with_feedback(stdscr, doc, meta.root, hw)
                if ok:
                    if exit_notes is not None:
                        exit_notes.append(f">>> {msg}")
                    return 0
                banner_msg = msg
                banner_err = True
            elif action == "quit":
                if dirty and not doc.is_readonly:
                    banner_msg = "有未保存修改（用 :wq/:x 保存退出，或 :q! 放弃修改退出）"
                    banner_err = True
                    continue
                return 0
            elif action == "quit_force":
                return 0
            elif action == "reload":
                doc = parse_linker_file(doc.path, meta.root, build_config=meta.default_build_config)
                mark_initial_chip_bounds(doc, hw)
                sel_row = 0
                saved_snap = _snapshot_doc(doc, sel_row, sel_col, False)
                dirty = False
                undo_stack.clear()
                redo_stack.clear()
                banner_msg = "已从磁盘重载并一键还原"


def cmd_mem(
    meta: ProjectMeta,
    check_only: bool = False,
    explicit_ld: Optional[str] = None,
) -> int:
    """View, validate, or interactively edit project Flash/RAM linker layout."""
    if meta.export_type == "repo":
        print(
            "[不支持] repo (rp) 模式工程直接引用公共 SDK 目录中的链接脚本与 CMakeLists.txt，"
            "不支持通过 mcx-cli mem 修改；请改用 freestanding (fs) 或 standalone (sta) 工程。",
            file=sys.stderr,
        )
        return 1

    try:
        candidates, active_ld = discover_linker_files(meta, explicit_ld=explicit_ld)
    except FileNotFoundError as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1

    if not candidates:
        print(
            "[错误] 当前工程目录内未找到可分析的 .ld 链接脚本（freestanding 工程请确保 linker_files/*.ld 存在或先运行 mcx-cli build）。",
            file=sys.stderr,
        )
        return 1

    hw = load_hardware_constraints(meta)
    if check_only or not sys.stdin.isatty():
        chosen = active_ld or candidates[0]
        doc = parse_linker_file(chosen, meta.root, build_config=meta.default_build_config)
        mark_initial_chip_bounds(doc, hw)
        issues = validate_layout(doc, hw)
        return print_memory_report(doc, hw, issues)

    if "ESCDELAY" not in os.environ:
        os.environ["ESCDELAY"] = "25"
    exit_notes: List[str] = []
    rc = curses.wrapper(_run_mem_tui, meta, hw, candidates, active_ld, exit_notes)
    for note in exit_notes:
        print(note)
    return rc
