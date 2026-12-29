"""Memory layout checker and interactive curses editor for GNU ld linker scripts."""

import curses
import sys
import unicodedata
from pathlib import Path
from typing import List, Optional

from mcx_cli.linker import (
    HardwareConstraints,
    LinkerDocument,
    MemoryRegion,
    ValidationIssue,
    can_delete_region,
    discover_linker_files,
    find_enclosing_block,
    format_size_human,
    load_hardware_constraints,
    parse_linker_file,
    parse_size_or_addr,
    save_linker_file,
    validate_layout,
)
from mcx_cli.mem_web import (
    run_mem_web,
    start_mem_web_daemon,
    status_mem_web_daemon,
    stop_mem_web_daemon,
)
from mcx_cli.project import ProjectMeta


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


def _format_region_row(
    idx: int,
    reg: MemoryRegion,
    doc: LinkerDocument,
    hw: HardwareConstraints,
    status_map: dict,
) -> str:
    blk = find_enclosing_block(reg, hw.blocks) if reg.length >= 0 else None
    blk_name = blk.name if blk else ("-" if reg.length < 0 else "OUTSIDE")
    ref_mark = "yes" if reg.name in doc.referenced_regions else "no"
    st = status_map.get(reg.name)
    if reg.length == 0 and not st:
        st_text = "0 B (off)"
    else:
        st_text = f"{'ERR' if st[0] == 'error' else 'WARN'}:{st[1]}" if st else "OK"
    if reg.length < 0:
        len_str = reg.length_expr or "sym"
        end_str = "-"
    else:
        len_str = f"0x{reg.length:08X}"
        end_str = f"0x{reg.end:08X}"
    return (
        f" {idx:>2}  {reg.name:<19} {reg.attr:<4} 0x{reg.origin:08X}  "
        f"{len_str:<10}  {end_str:<10}  {blk_name:<13} {ref_mark:<3} {st_text}"
    )


def print_memory_report(
    doc: LinkerDocument,
    hw: HardwareConstraints,
    issues: List[ValidationIssue],
) -> int:
    """Print non-interactive Flash/RAM memory layout summary and validation report."""
    ro_tag = f" [只读: {doc.readonly_reason}]" if doc.is_readonly else " [可编辑]"
    print("=" * 84)
    print(f"MCX-CLI Memory Layout — {hw.device_name}{ro_tag}")
    print(f"  链接脚本 : {doc.path}")
    if hw.source:
        print(f"  硬件约束 : {hw.source}")
    if hw.flash_sector_size > 0:
        print(f"  Flash扇区: {format_size_human(hw.flash_sector_size)} ({hw.flash_sector_size} B)")
    if doc.has_preprocessor:
        print("  脚本类型 : 含 C 预处理指令 (#if/#define)")
    print("-" * 84)

    if hw.blocks:
        print("物理内存块概览:")
        for line in _block_usage_lines(doc, hw):
            print(line)
        print("-" * 84)

    status_map = _region_status_map(issues)
    print("  #  Region              Attr Origin      Length      End         Block         Ref Status")
    for i, reg in enumerate(doc.regions, 1):
        print(_format_region_row(i, reg, doc, hw, status_map))

    if doc.symbols:
        sym_parts = [f"{name} = 0x{sym.value:X} ({format_size_human(sym.value)})" for name, sym in doc.symbols.items()]
        print("-" * 84)
        print("Symbols: " + "  |  ".join(sym_parts))

    print("-" * 84)
    errors = [i for i in issues if i.severity == "error"]
    warnings = [i for i in issues if i.severity == "warning"]
    if not issues:
        print("校验结果: [OK] 无越界、无踩踏，所有分区合法。")
    else:
        for iss in errors:
            print(f"[错误/{iss.code}] {iss.message}")
        for iss in warnings:
            print(f"[警告/{iss.code}] {iss.message}")
    print("=" * 84)
    return 1 if errors else 0


def _prompt_text(stdscr, title: str, label: str, initial: str = "") -> Optional[str]:
    """Edit input inline in the bottom 2 footer rows while keeping the region table visible."""
    buf = initial
    pos = len(buf)
    prefix = f"  [{title}] {label}: "
    curses.curs_set(1)
    while True:
        max_y, max_x = stdscr.getmaxyx()
        input_y = max(0, max_y - 2)
        hint_y = max(0, max_y - 1)
        row_w = max(10, max_x - 3)

        _safe_add(stdscr, input_y, 1, _fit_width(prefix + buf, row_w, pad=True), curses.A_BOLD | curses.color_pair(3))
        hint_text = "  支持 0x.../十进制/K/M | [←/→] 移光标 [Home/End] 首尾 [Ctrl+U] 清空 [Enter] 确认 [ESC] 取消"
        _safe_add(stdscr, hint_y, 1, _fit_width(hint_text, row_w, pad=True), curses.color_pair(4))
        cur_x = 1 + sum(_char_w(c) for c in (prefix + buf[:pos]))
        try:
            stdscr.move(input_y, min(max_x - 2, cur_x))
        except curses.error:
            pass
        stdscr.refresh()
        key = stdscr.get_wch()
        if key == "\x1b":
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


def _edit_region_flow(stdscr, reg: MemoryRegion) -> bool:
    orig_hint = f" (原:{reg.origin_expr})" if reg.origin_expr else ""
    orig_in = _prompt_text(
        stdscr,
        f"编辑 {reg.name}{orig_hint}",
        "ORIGIN",
        f"0x{reg.origin:08X}",
    )
    if orig_in is None:
        return False
    try:
        new_orig = parse_size_or_addr(orig_in)
    except ValueError as exc:
        _show_message(stdscr, "输入无效", [str(exc)], is_error=True)
        return False

    cur_len = reg.length if reg.length >= 0 else 0
    len_hint = f" (原:{reg.length_expr})" if reg.length_expr else ""
    len_in = _prompt_text(
        stdscr,
        f"编辑 {reg.name}{len_hint}",
        f"LENGTH (当前 {format_size_human(reg.length)})",
        f"0x{cur_len:08X}",
    )
    if len_in is None:
        return False
    try:
        new_len = parse_size_or_addr(len_in)
    except ValueError as exc:
        _show_message(stdscr, "输入无效", [str(exc)], is_error=True)
        return False

    attr_in = _prompt_text(stdscr, f"编辑 {reg.name}", "Attr (RX/RW/R/RWX)", reg.attr or "RX")
    if attr_in is None:
        return False
    new_attr = attr_in.upper() or reg.attr

    reg.origin = new_orig
    reg.length = new_len
    reg.attr = new_attr
    reg.editable = True
    reg.modified = True
    return True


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

    attr_in = _prompt_text(stdscr, f"新增 {name_in} 2/4", "属性 (RX/RW/R)", "RW")
    if attr_in is None:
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

    return MemoryRegion(name=name_in, attr=attr_in.upper() or "RW", origin=origin, length=length, modified=True)


def _init_mem_colors() -> None:
    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(1, curses.COLOR_CYAN, -1)
    curses.init_pair(2, curses.COLOR_WHITE, curses.COLOR_BLUE)
    curses.init_pair(3, curses.COLOR_GREEN, -1)
    curses.init_pair(4, curses.COLOR_YELLOW, -1)
    curses.init_pair(5, curses.COLOR_RED, -1)


def _run_mem_tui(
    stdscr,
    meta: ProjectMeta,
    hw: HardwareConstraints,
    candidates: List[Path],
    initial_ld: Optional[Path],
) -> int:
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

    doc = parse_linker_file(current_ld, meta.root)
    dirty = False
    sel = 0
    banner_msg = ""
    banner_err = False

    while True:
        issues = validate_layout(doc, hw)
        errors = [i for i in issues if i.severity == "error"]
        warnings = [i for i in issues if i.severity == "warning"]
        status_map = _region_status_map(issues)

        stdscr.erase()
        max_y, max_x = stdscr.getmaxyx()
        ro_label = f"[只读: {doc.readonly_reason}]" if doc.is_readonly else "[可编辑]"
        dirty_label = " *未保存*" if dirty else ""
        _safe_add(
            stdscr,
            0,
            1,
            f"MCX-CLI Memory Layout — {hw.device_name} ({meta.export_type}) {ro_label}{dirty_label}",
            curses.A_BOLD | curses.color_pair(1),
        )
        _safe_add(stdscr, 1, 1, f"  脚本: {doc.path}")

        y = 2
        for bline in _block_usage_lines(doc, hw, bar_width=24):
            if y >= max_y - 10:
                break
            _safe_add(stdscr, y, 0, bline, curses.color_pair(3))
            y += 1

        _safe_add(stdscr, y, 1, "-" * max(10, max_x - 3))
        y += 1
        _safe_add(
            stdscr,
            y,
            1,
            " #  Region              Attr Origin      Length      End         Block         Ref Status",
            curses.A_BOLD,
        )
        y += 1

        reserved_bottom = 4 if doc.symbols else 3
        list_h = max(3, max_y - y - reserved_bottom)
        if doc.regions:
            sel = max(0, min(sel, len(doc.regions) - 1))
        else:
            sel = 0
        start = max(0, min(sel - list_h // 2, max(0, len(doc.regions) - list_h)))

        for r_i, reg in enumerate(doc.regions[start : start + list_h]):
            real_i = start + r_i
            row_txt = _format_region_row(real_i + 1, reg, doc, hw, status_map)
            if real_i == sel:
                attr = curses.color_pair(2) | curses.A_BOLD
                _safe_add(stdscr, y + r_i, 1, _fit_width(row_txt, max(10, max_x - 3), pad=True), attr)
            else:
                st = status_map.get(reg.name)
                attr = curses.color_pair(5) if (st and st[0] == "error") else (curses.color_pair(4) if st else 0)
                _safe_add(stdscr, y + r_i, 1, row_txt, attr)

        foot_y = max_y - reserved_bottom
        if doc.symbols:
            sym_txt = "  Symbols: " + " | ".join(
                f"{n}=0x{s.value:X} ({format_size_human(s.value)})" for n, s in doc.symbols.items()
            )
            _safe_add(stdscr, foot_y, 1, sym_txt)
            foot_y += 1

        _safe_add(stdscr, foot_y, 1, "-" * max(10, max_x - 3))
        if banner_msg:
            _safe_add(stdscr, foot_y + 1, 1, f"  {banner_msg}", curses.color_pair(5 if banner_err else 3))
        elif errors:
            _safe_add(
                stdscr,
                foot_y + 1,
                1,
                f"  [禁止保存] {len(errors)} 个错误: {errors[0].message}",
                curses.color_pair(5) | curses.A_BOLD,
            )
        elif warnings:
            _safe_add(stdscr, foot_y + 1, 1, f"  [警告] {warnings[0].message}", curses.color_pair(4))
        else:
            _safe_add(stdscr, foot_y + 1, 1, "  [OK] 无越界、无踩踏，所有分区合法", curses.color_pair(3))

        if doc.is_readonly:
            hint = "操作: [↑/↓] 浏览  [f] 切换 .ld  [c] 详情  [q/ESC] 退出"
        else:
            hint = "操作: [↑/↓] 选区 [Enter] 编辑 [a] 新增 [d] 删除 [h/k] Heap/Stack [f] 换文件 [s] 保存 [q] 退出"
        _safe_add(stdscr, foot_y + 2, 1, hint, curses.color_pair(4))
        stdscr.refresh()

        key = stdscr.get_wch()
        banner_msg = ""
        banner_err = False

        if key == curses.KEY_UP and doc.regions:
            sel = (sel - 1) % len(doc.regions)
        elif key == curses.KEY_DOWN and doc.regions:
            sel = (sel + 1) % len(doc.regions)
        elif key in ("c", "C"):
            all_msgs = [f"[{i.severity.upper()}] {i.message}" for i in issues] or ["当前无错误或警告。"]
            _show_message(stdscr, "校验详情", all_msgs, is_error=bool(errors))
        elif key in ("f", "F") and len(candidates) > 1:
            if dirty:
                ans = _prompt_text(stdscr, "切换前确认", "当前有未保存修改，确认切换? (y/n)", "n")
                if not ans or ans.lower() != "y":
                    continue
            chosen = _select_linker_dialog(stdscr, candidates, meta.root)
            if chosen is not None:
                doc = parse_linker_file(chosen, meta.root)
                dirty = False
                sel = 0
        elif key in ("\n", "\r", curses.KEY_ENTER) and not doc.is_readonly and doc.regions:
            if _edit_region_flow(stdscr, doc.regions[sel]):
                dirty = True
        elif key in ("a", "A") and not doc.is_readonly:
            new_reg = _add_region_flow(stdscr, doc)
            if new_reg is not None:
                doc.regions.append(new_reg)
                sel = len(doc.regions) - 1
                dirty = True
        elif key in ("d", "D") and not doc.is_readonly and doc.regions:
            target = doc.regions[sel]
            ok, reason = can_delete_region(doc, target.name)
            if not ok:
                _show_message(stdscr, "删除拦截", [reason], is_error=True)
            else:
                doc.regions.pop(sel)
                sel = max(0, min(sel, len(doc.regions) - 1))
                dirty = True
                banner_msg = f"已删除未引用分区 {target.name}（尚未写入文件，按 [s] 保存）"
        elif key in ("h", "H", "k", "K") and not doc.is_readonly:
            sym_name = "HEAP_SIZE" if key in ("h", "H") else "STACK_SIZE"
            sym = doc.symbols.get(sym_name)
            if sym is None:
                banner_msg = f"当前 .ld 未定义 {sym_name}"
                banner_err = True
            else:
                val_in = _prompt_text(stdscr, f"修改 {sym_name}", sym_name, f"0x{sym.value:X}")
                if val_in is not None:
                    try:
                        sym.value = parse_size_or_addr(val_in)
                        sym.edited = True
                        dirty = True
                    except ValueError as exc:
                        _show_message(stdscr, "数值无效", [str(exc)], is_error=True)
        elif key in ("s", "S") and not doc.is_readonly:
            try:
                bak = save_linker_file(doc, meta.root, hw)
                dirty = False
                banner_msg = f"保存成功！原文件已备份为 {bak.name}"
            except (PermissionError, ValueError) as exc:
                _show_message(stdscr, "禁止保存", str(exc).splitlines(), is_error=True)
        elif key in ("q", "Q", "\x1b"):
            if dirty and not doc.is_readonly:
                ans = _prompt_text(stdscr, "未保存修改", "退出前是否保存? y=保存退出 / n=放弃修改 / c=取消", "c")
                if ans is None or ans.lower() == "c":
                    continue
                if ans.lower() == "y":
                    try:
                        save_linker_file(doc, meta.root, hw)
                    except (PermissionError, ValueError) as exc:
                        _show_message(stdscr, "禁止保存", str(exc).splitlines(), is_error=True)
                        continue
            return 0


def cmd_mem(
    meta: Optional[ProjectMeta],
    action: str = "start",
    check_only: bool = False,
    explicit_ld: Optional[str] = None,
    use_tui: bool = False,
    port: Optional[int] = None,
    open_browser: bool = False,
    foreground: bool = False,
    stop_all: bool = False,
    serve_internal: bool = False,
    ready_file: Optional[str] = None,
) -> int:
    """View, validate, or interactively edit project Flash/RAM linker layout."""
    if action == "status":
        return status_mem_web_daemon(meta)
    if action == "stop":
        return stop_mem_web_daemon(meta, port=port, stop_all=stop_all)
    if meta is None:
        print("[错误] 当前目录不是 mcx-cli 导出的工程目录（未找到 .mcx-project.json）。", file=sys.stderr)
        return 1

    try:
        candidates, active_ld = discover_linker_files(meta, explicit_ld=explicit_ld)
    except FileNotFoundError as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1

    if not candidates:
        print(
            "[错误] 当前工程目录内未找到可分析的 .ld 链接脚本（repo/freestanding 工程请先运行 mcx-cli build 生成 build_debug/linker.ld）。",
            file=sys.stderr,
        )
        return 1

    hw = load_hardware_constraints(meta)
    if check_only:
        chosen = active_ld or candidates[0]
        doc = parse_linker_file(chosen, meta.root)
        issues = validate_layout(doc, hw)
        return print_memory_report(doc, hw, issues)

    if use_tui:
        if not sys.stdin.isatty():
            chosen = active_ld or candidates[0]
            doc = parse_linker_file(chosen, meta.root)
            issues = validate_layout(doc, hw)
            return print_memory_report(doc, hw, issues)
        return curses.wrapper(_run_mem_tui, meta, hw, candidates, active_ld)

    if serve_internal or foreground:
        return run_mem_web(
            meta,
            hw,
            candidates,
            active_ld,
            port=port,
            open_browser=open_browser,
            ready_file=Path(ready_file) if ready_file else None,
        )

    return start_mem_web_daemon(
        meta,
        hw,
        candidates,
        active_ld,
        port=port,
        explicit_ld=explicit_ld,
        open_browser=open_browser,
    )
