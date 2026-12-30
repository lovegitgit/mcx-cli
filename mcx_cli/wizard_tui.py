"""Interactive Curses TUI wizard and theme preview components for mcx-cli."""

import ctypes
import curses
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from mcx_cli.models import (
    DEFAULT_EXAMPLE_DETAIL_LINES,
    DEFAULT_JOBS,
    DEFAULT_THEME,
    THEME_DESCRIPTIONS,
    THEME_PRESETS,
    VALID_COLOR_NAMES,
    VALID_THEMES,
    ExampleInfo,
    ExportPlan,
    SdkInfo,
    default_export_dir,
)
from mcx_cli.sdk_index import (
    _existing_db_path,
    _query_examples_from_sqlite,
    _sdk_cache_fingerprint,
    _sdk_index_db_path,
    build_sdk_sqlite_index,
    discover_build_configs,
    filter_items,
)
from mcx_cli.toolchain import build_tool_env, detect_armgcc_dir, detect_preferred_ruby_bin
from mcx_cli.tui_base import (
    clear_screen,
    pad_to_width,
    safe_addstr,
    str_display_width,
    wrap_paragraph_lines as _wrap_paragraph_lines,
    wrap_single_line as _wrap_single_line,
    wrap_text_to_width as _wrap_text_to_width,
)
from mcx_cli.utils import IS_WINDOWS

_SELECTED_ATTR: int = 0


def _parse_bool_flag(raw: object, default: bool) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        s = raw.strip().lower()
        if s in ("true", "1", "yes", "on"):
            return True
        if s in ("false", "0", "no", "off"):
            return False
    return default


def resolve_theme_spec(
    theme: str = DEFAULT_THEME,
    custom_colors: Optional[Dict[str, str]] = None,
) -> Dict[str, object]:
    """Merge a built-in theme preset with optional custom color overrides."""
    theme_key = theme.strip().lower() if isinstance(theme, str) else DEFAULT_THEME
    if theme_key not in THEME_PRESETS:
        theme_key = DEFAULT_THEME
    spec: Dict[str, object] = dict(THEME_PRESETS[theme_key])

    if custom_colors:
        for key in ("title", "selected_fg", "selected_bg", "accent", "hint", "error"):
            val = custom_colors.get(key)
            if isinstance(val, str):
                cname = val.strip().lower()
                if cname in VALID_COLOR_NAMES:
                    spec[key] = cname
        if "selected_bold" in custom_colors:
            spec["selected_bold"] = _parse_bool_flag(custom_colors["selected_bold"], bool(spec["selected_bold"]))
        if "selected_reverse" in custom_colors:
            spec["selected_reverse"] = _parse_bool_flag(custom_colors["selected_reverse"], bool(spec["selected_reverse"]))
    return spec


def selected_attr() -> int:
    if _SELECTED_ATTR:
        return _SELECTED_ATTR
    return curses.A_REVERSE | curses.A_BOLD


def init_colors(
    theme: str = DEFAULT_THEME,
    custom_colors: Optional[Dict[str, str]] = None,
) -> None:
    global _SELECTED_ATTR
    if not curses.has_colors():
        _SELECTED_ATTR = curses.A_REVERSE | curses.A_BOLD
        return

    spec = resolve_theme_spec(theme, custom_colors)
    curses.start_color()
    curses.use_default_colors()
    color_map = {
        "default": -1,
        "black": curses.COLOR_BLACK,
        "red": curses.COLOR_RED,
        "green": curses.COLOR_GREEN,
        "yellow": curses.COLOR_YELLOW,
        "blue": curses.COLOR_BLUE,
        "magenta": curses.COLOR_MAGENTA,
        "cyan": curses.COLOR_CYAN,
        "white": curses.COLOR_WHITE,
    }
    curses.init_pair(1, color_map[str(spec["title"])], -1)
    curses.init_pair(2, color_map[str(spec["selected_fg"])], color_map[str(spec["selected_bg"])])
    curses.init_pair(3, color_map[str(spec["accent"])], -1)
    curses.init_pair(4, color_map[str(spec["hint"])], -1)
    curses.init_pair(5, color_map[str(spec["error"])], -1)

    attr = (curses.color_pair(2) | curses.A_REVERSE) if spec["selected_reverse"] else curses.color_pair(2)
    if spec["selected_bold"]:
        attr |= curses.A_BOLD
    _SELECTED_ATTR = attr



def _enable_win_ansi() -> None:
    """Best-effort enable ANSI escape processing on Windows consoles."""
    if not IS_WINDOWS or not sys.stdout.isatty():
        return
    try:

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass


def _ansi_style(
    fg: str = "default",
    bg: str = "default",
    bold: bool = False,
    reverse: bool = False,
) -> str:
    fg_map = {
        "black": "30",
        "red": "31",
        "green": "32",
        "yellow": "33",
        "blue": "34",
        "magenta": "35",
        "cyan": "36",
        "white": "37",
    }
    bg_map = {
        "black": "40",
        "red": "41",
        "green": "42",
        "yellow": "43",
        "blue": "44",
        "magenta": "45",
        "cyan": "46",
        "white": "47",
    }
    codes: List[str] = []
    if bold:
        codes.append("1")
    if reverse:
        codes.append("7")
    if fg in fg_map:
        codes.append(fg_map[fg])
    if bg in bg_map:
        codes.append(bg_map[bg])
    return f"\x1b[{';'.join(codes)}m" if codes else ""


def format_theme_preview(
    theme: str,
    custom_colors: Optional[Dict[str, str]] = None,
) -> str:
    """Return a multi-line ANSI-colored preview showing text, selection, and warning styles."""
    spec = resolve_theme_spec(theme, custom_colors)
    reset = "\x1b[0m"

    def _paint(text: str, style: str) -> str:
        return f"{style}{text}{reset}" if style else text

    title_s = _ansi_style(fg=str(spec["title"]), bold=True)
    hint_s = _ansi_style(fg=str(spec["hint"]))
    sel_s = _ansi_style(
        fg=str(spec["selected_fg"]),
        bg=str(spec["selected_bg"]),
        bold=bool(spec["selected_bold"]),
        reverse=bool(spec["selected_reverse"]),
    )
    accent_s = _ansi_style(fg=str(spec["accent"]))
    err_s = _ansi_style(fg=str(spec["error"]), bold=True)

    lines = [
        "     " + _paint("MCX-CLI — Step 1/6: 标题示例 (Title)", title_s),
        "     " + _paint("操作提示: [↑/↓] 移动  [Enter] 确认  [ESC] 返回 (Hint)", hint_s),
        "      1. frdmkw43_hello_world_sta        (普通文本 / 未选中待选项)",
        "     " + _paint(" 2. kw47loc_wireless_uart_sta      (当前选中高亮项)         ", sel_s),
        "     " + _paint("当前路径: D:\\work\\kw47loc_wireless_uart_sta (强调文本)", accent_s),
        "     " + _paint("[警告/错误] 未检测到有效 Board 示例文本 (Warning/Error)", err_s),
    ]
    return "\n".join(lines)


def tui_select_theme(stdscr, current_theme: str = DEFAULT_THEME) -> Optional[str]:
    """Interactive TUI theme picker with live single-template color preview."""
    curses.curs_set(0)
    idx = VALID_THEMES.index(current_theme) if current_theme in VALID_THEMES else 0

    while True:
        active_theme = VALID_THEMES[idx]
        init_colors(theme=active_theme)
        clear_screen(stdscr)
        max_y, max_x = stdscr.getmaxyx()

        safe_addstr(stdscr, 0, 1, "MCX-CLI — 选择默认 TUI 配色主题 (实时预览)", curses.A_BOLD | curses.color_pair(1))
        safe_addstr(
            stdscr,
            1,
            1,
            "操作: [↑/↓] 或 [1-4] 切换主题实时变色  [Enter] 确认保存  [ESC / q] 保持原配置",
            curses.color_pair(4),
        )
        safe_addstr(stdscr, 2, 1, "-" * max(10, max_x - 3))

        for i, t_name in enumerate(VALID_THEMES):
            y = 3 + i
            cur_tag = " [当前]" if t_name == current_theme else ""
            line = f"  {i + 1}. {t_name:<8}{cur_tag} — {THEME_DESCRIPTIONS.get(t_name, '')}"
            if i == idx:
                safe_addstr(stdscr, y, 1, pad_to_width(line, max(10, max_x - 3)), selected_attr())
            else:
                safe_addstr(stdscr, y, 1, line)

        sep_y = 3 + len(VALID_THEMES) + 1
        safe_addstr(stdscr, sep_y, 1, "-" * max(10, max_x - 3))
        preview_y = sep_y + 1
        safe_addstr(
            stdscr,
            preview_y,
            1,
            f"实时效果预览 — 当前主题: {active_theme}",
            curses.A_BOLD | curses.color_pair(1),
        )

        preview_rows = [
            ("  MCX-CLI — Step 1/6: 标题示例 (Title)", curses.A_BOLD | curses.color_pair(1), False),
            ("  操作提示: [↑/↓] 移动  [Enter] 确认  [ESC] 返回 (Hint)", curses.color_pair(4), False),
            ("   1. frdmkw43_hello_world_sta        (普通文本 / 未选中待选项)", 0, False),
            ("   2. kw47loc_wireless_uart_sta      (当前选中高亮项)", selected_attr(), True),
            ("  当前路径: D:\\work\\kw47loc_wireless_uart_sta (强调文本)", curses.color_pair(3), False),
            ("  [警告/错误] 未检测到有效 Board 示例文本 (Warning/Error)", curses.color_pair(5) | curses.A_BOLD, False),
        ]
        for offset, (p_text, p_attr, full_bar) in enumerate(preview_rows, start=1):
            row_y = preview_y + offset
            if row_y >= max_y - 1:
                break
            rendered = pad_to_width(p_text, max(10, max_x - 3)) if full_bar else p_text
            safe_addstr(stdscr, row_y, 1, rendered, p_attr)

        stdscr.refresh()
        key = stdscr.get_wch()
        if key in (curses.KEY_UP, "k", "K"):
            idx = (idx - 1) % len(VALID_THEMES)
        elif key in (curses.KEY_DOWN, "j", "J"):
            idx = (idx + 1) % len(VALID_THEMES)
        elif isinstance(key, str) and key in "1234":
            num = int(key) - 1
            if num < len(VALID_THEMES):
                idx = num
        elif key in ("\n", "\r", curses.KEY_ENTER):
            return active_theme
        elif key in ("\x1b", "q", "Q"):
            return None


def tui_select_sdk(stdscr, sdks: List[SdkInfo], init_idx: int = 0) -> Tuple[str, Optional[SdkInfo], int]:
    curses.curs_set(0)
    idx = min(max(0, init_idx), len(sdks) - 1)
    notice = ""

    while True:
        clear_screen(stdscr)
        max_y, max_x = stdscr.getmaxyx()

        safe_addstr(stdscr, 0, 1, "MCX-CLI — Step 1/6: 选择 NXP MCUXpresso SDK", curses.A_BOLD | curses.color_pair(1))
        safe_addstr(stdscr, 1, 1, "操作: [↑/↓] 移动  [1-9] 快捷序号  [Enter] 确认  [q / ESC] 退出", curses.color_pair(4))
        safe_addstr(stdscr, 2, 1, "-" * max(10, max_x - 3))

        list_top = 3
        list_height = max(3, max_y - list_top - 4)
        scroll = 0
        if idx >= scroll + list_height:
            scroll = idx - list_height + 1

        for row in range(list_height):
            item_idx = scroll + row
            if item_idx >= len(sdks):
                break
            sdk = sdks[item_idx]
            tag = "[默认] " if sdk.is_default else ""
            if sdk.is_legacy:
                extra = f"{sdk.version}"
            else:
                db_hit = " | 已索引" if _existing_db_path(sdk) else ""
                extra = f"{sdk.version} | {sdk.board_count} boards{db_hit}"
            line = f" {item_idx + 1:>2}. {tag}{sdk.name:<28} ({extra})  {sdk.path}"
            y = list_top + row
            if item_idx == idx:
                safe_addstr(stdscr, y, 1, pad_to_width(line, max(10, max_x - 3)), selected_attr())
            else:
                attr = curses.color_pair(5) if sdk.is_legacy else 0
                safe_addstr(stdscr, y, 1, line, attr)

        if notice:
            safe_addstr(stdscr, max_y - 3, 1, notice, curses.color_pair(5) | curses.A_BOLD)
        else:
            sel = sdks[idx]
            safe_addstr(stdscr, max_y - 3, 1, f"当前路径: {sel.path}", curses.color_pair(3))
        safe_addstr(stdscr, max_y - 2, 1, f"共发现 {len(sdks)} 个 SDK 目录", curses.A_DIM)
        stdscr.refresh()

        key = stdscr.get_wch()
        notice = ""
        if key in (curses.KEY_UP, "k"):
            idx = (idx - 1) % len(sdks)
        elif key in (curses.KEY_DOWN, "j"):
            idx = (idx + 1) % len(sdks)
        elif key == curses.KEY_HOME:
            idx = 0
        elif key == curses.KEY_END:
            idx = len(sdks) - 1
        elif key in ("\n", "\r", curses.KEY_ENTER):
            chosen = sdks[idx]
            if chosen.is_legacy:
                notice = f"'{chosen.name}' 为旧版 SDK 2.x（无 mcuxsdk/west），暂不支持导出，请重选其他 SDK。"
                continue
            if chosen.board_count == 0:
                notice = f"'{chosen.name}' 下未检测到任何有效 Board，请重选。"
                continue
            return "next", chosen, idx
        elif isinstance(key, str) and key in "123456789":
            num = int(key) - 1
            if num < len(sdks):
                idx = num
                chosen = sdks[idx]
                if chosen.is_legacy:
                    notice = f"'{chosen.name}' 为旧版 SDK 2.x（无 mcuxsdk/west），暂不支持导出，请重选。"
                    continue
                if chosen.board_count == 0:
                    notice = f"'{chosen.name}' 下未检测到任何有效 Board，请重选。"
                    continue
                return "next", chosen, idx
        elif key in ("q", "Q", "\x1b"):
            return "quit", None, idx


def tui_show_index_progress(stdscr, sdk: SdkInfo, board: str, force_refresh: bool) -> List[ExampleInfo]:
    """Build or load SQLite index inside the same curses screen without flickering."""
    assert sdk.mcuxsdk_dir is not None
    cache_fp = _sdk_cache_fingerprint(sdk.mcuxsdk_dir)
    if not force_refresh:
        existing = _existing_db_path(sdk)
        if existing:
            cached = _query_examples_from_sqlite(existing, board, cache_fp)
            if cached is not None:
                return cached

    curses.curs_set(0)
    last_draw = [0.0]

    def draw_progress(done: int, total: int, hits: int) -> None:
        now = time.monotonic()
        if done < total and (now - last_draw[0]) < 0.06:
            return
        last_draw[0] = now

        clear_screen(stdscr)
        max_y, max_x = stdscr.getmaxyx()
        safe_addstr(stdscr, 0, 1, "MCX-CLI — 正在构建 SDK SQLite 索引（首次扫描后全板卡秒开）", curses.A_BOLD | curses.color_pair(1))
        safe_addstr(stdscr, 1, 1, f"SDK: {sdk.name} ({sdk.version}) | 目标索引文件: {_sdk_index_db_path(sdk)}", curses.color_pair(3))
        safe_addstr(stdscr, 2, 1, "-" * max(10, max_x - 3))

        pct = (done * 100 // total) if total > 0 else 0
        bar_w = max(20, min(50, max_x - 20))
        filled = (done * bar_w // total) if total > 0 else 0
        bar = "#" * filled + "-" * (bar_w - filled)
        safe_addstr(stdscr, 5, 2, f"扫描进度: [{bar}] {pct:>3}%  ({done}/{total} 个 example.yml)", curses.A_BOLD)
        safe_addstr(stdscr, 7, 2, f"已解析例程条目数: {hits} 条（涵盖当前 SDK 全部支持的 Board）", curses.color_pair(4))
        stdscr.refresh()

    draw_progress(0, 1, 0)
    db_path = build_sdk_sqlite_index(sdk, progress_cb=draw_progress)
    loaded = _query_examples_from_sqlite(db_path, board, cache_fp)
    return loaded if loaded is not None else []


def tui_fuzzy_select(
    stdscr,
    title: str,
    subtitle: str,
    items: list,
    label_fn,
    search_text_fn,
    detail_fn=None,
    allow_refresh: bool = False,
    detail_lines: int = 1,
    preview_fn=None,
) -> Tuple[str, Optional[object]]:
    curses.curs_set(1)
    query = ""
    filtered = list(items)
    idx = 0
    scroll = 0
    notice = ""

    while True:
        clear_screen(stdscr)
        max_y, max_x = stdscr.getmaxyx()

        safe_addstr(stdscr, 0, 1, title, curses.A_BOLD | curses.color_pair(1))
        safe_addstr(stdscr, 1, 1, subtitle, curses.color_pair(3))
        hints = "操作: 直接输入关键字过滤(忽略大小写) | [↑/↓] 选择 | [Enter] 确认 | [Ctrl+U] 清空 | [ESC] 返回上一步"
        if preview_fn is not None:
            hints += " | [→] 完整简介"
        if allow_refresh:
            hints += " | [Ctrl+R] 重建索引"
        safe_addstr(stdscr, 2, 1, hints, curses.color_pair(4))
        safe_addstr(stdscr, 3, 1, f"搜索 > {query}", curses.A_BOLD)
        safe_addstr(stdscr, 4, 1, "-" * max(10, max_x - 3))

        list_top = 5
        eff_detail_lines = min(detail_lines, max(1, max_y - list_top - 5)) if detail_lines > 1 else 1
        footer_lines = (eff_detail_lines + 2) if eff_detail_lines > 1 else 4
        list_height = max(3, max_y - list_top - footer_lines)

        if not filtered:
            safe_addstr(
                stdscr,
                list_top + 1,
                2,
                f"无匹配结果 (关键字: '{query}')",
                curses.color_pair(5) | curses.A_BOLD,
            )
            safe_addstr(
                stdscr,
                list_top + 3,
                2,
                "提示: 按 [Backspace] 修改关键字，[Ctrl+U] 清空搜索，或按 [ESC] 返回上一步重选。",
                curses.color_pair(4),
            )
        else:
            if idx >= len(filtered):
                idx = len(filtered) - 1
            if idx < 0:
                idx = 0
            if idx < scroll:
                scroll = idx
            elif idx >= scroll + list_height:
                scroll = idx - list_height + 1

            for row in range(list_height):
                item_idx = scroll + row
                if item_idx >= len(filtered):
                    break
                line = " " + label_fn(filtered[item_idx])
                y = list_top + row
                if item_idx == idx:
                    safe_addstr(
                        stdscr,
                        y,
                        1,
                        pad_to_width(line, max(10, max_x - 3)),
                        selected_attr(),
                    )
                else:
                    safe_addstr(stdscr, y, 1, line)

        if eff_detail_lines <= 1:
            status_y = max_y - 3
            if notice:
                safe_addstr(stdscr, status_y, 1, notice, curses.color_pair(5) | curses.A_BOLD)
            elif filtered and detail_fn:
                detail_val = detail_fn(filtered[idx])
                status_text = (
                    str(detail_val[0])
                    if isinstance(detail_val, (list, tuple)) and detail_val
                    else str(detail_val or "")
                )
                safe_addstr(stdscr, status_y, 1, status_text, curses.color_pair(3))

            safe_addstr(
                stdscr,
                max_y - 2,
                1,
                f"匹配: {len(filtered)} / {len(items)}   (↑/↓/PgUp/PgDn 翻页, Enter 选中)",
                curses.A_DIM,
            )
        else:
            sep_y = max_y - eff_detail_lines - 2
            meta_y = max_y - eff_detail_lines - 1
            detail_start_y = max_y - eff_detail_lines
            avail_w = max(10, max_x - 3)

            safe_addstr(stdscr, sep_y, 1, "-" * avail_w, curses.A_DIM)
            if notice:
                safe_addstr(stdscr, meta_y, 1, notice, curses.color_pair(5) | curses.A_BOLD)
            else:
                safe_addstr(
                    stdscr,
                    meta_y,
                    1,
                    f"匹配: {len(filtered)} / {len(items)}   (↑/↓/PgUp/PgDn 翻页, Enter 选中)",
                    curses.A_DIM,
                )

            if filtered and detail_fn:
                detail_val = detail_fn(filtered[idx])
                rendered_lines: List[Tuple[str, int]] = []
                if isinstance(detail_val, (list, tuple)):
                    items_list = [str(x) for x in detail_val if str(x)]
                    if items_list:
                        prefix_items = items_list[:-1][: max(0, eff_detail_lines - 1)]
                        for p_idx, line_text in enumerate(prefix_items):
                            attr = curses.color_pair(3) if p_idx == 0 else 0
                            rendered_lines.append((line_text, attr))
                        rem_budget = eff_detail_lines - len(rendered_lines)
                        if rem_budget > 0:
                            last_attr = curses.color_pair(3) if not rendered_lines else 0
                            for wrapped in _wrap_text_to_width(items_list[-1], avail_w, rem_budget):
                                rendered_lines.append((wrapped, last_attr))
                else:
                    for wrapped in _wrap_text_to_width(str(detail_val), avail_w, eff_detail_lines):
                        rendered_lines.append((wrapped, curses.color_pair(3)))

                for i, (line_text, attr) in enumerate(rendered_lines[:eff_detail_lines]):
                    safe_addstr(stdscr, detail_start_y + i, 1, line_text, attr)

        cursor_x = min(max_x - 2, 1 + str_display_width(f"搜索 > {query}"))
        try:
            stdscr.move(3, cursor_x)
        except curses.error:
            pass
        stdscr.refresh()

        key = stdscr.get_wch()
        notice = ""

        if key == curses.KEY_UP:
            if filtered:
                idx = (idx - 1) % len(filtered)
        elif key == curses.KEY_DOWN:
            if filtered:
                idx = (idx + 1) % len(filtered)
        elif key == curses.KEY_PPAGE:
            if filtered:
                idx = max(0, idx - list_height)
        elif key == curses.KEY_NPAGE:
            if filtered:
                idx = min(len(filtered) - 1, idx + list_height)
        elif key == curses.KEY_HOME:
            idx = 0
        elif key == curses.KEY_END:
            if filtered:
                idx = len(filtered) - 1
        elif key in ("\n", "\r", curses.KEY_ENTER):
            if not filtered:
                notice = "当前无匹配项，无法确认！请修改搜索条件，或按 ESC 返回上一步。"
                continue
            return "next", filtered[idx]
        elif key == curses.KEY_RIGHT and preview_fn and filtered:
            res = preview_fn(stdscr, filtered[idx])
            curses.curs_set(1)
            if res == "select":
                return "next", filtered[idx]
        elif key == "\x1b":
            return "back", None
        elif key == "\x15":
            query = ""
            filtered = list(items)
            idx = 0
            scroll = 0
        elif key == "\x12" and allow_refresh:
            return "refresh", None
        elif key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
            if query:
                query = query[:-1]
                filtered = filter_items(items, query, search_text_fn)
                idx = 0
                scroll = 0
        elif isinstance(key, str) and key.isprintable() and key not in ("\t",):
            query += key
            filtered = filter_items(items, query, search_text_fn)
            idx = 0
            scroll = 0


def tui_empty_examples_prompt(stdscr, sdk: SdkInfo, board: str) -> str:
    curses.curs_set(0)
    while True:
        clear_screen(stdscr)
        max_y, max_x = stdscr.getmaxyx()
        safe_addstr(stdscr, 0, 1, "MCX-CLI — Step 3/6: 未找到匹配例程", curses.A_BOLD | curses.color_pair(5))
        safe_addstr(stdscr, 2, 2, f"SDK {sdk.name} 中未检测到支持 '{board}' 的 armgcc 例程。", curses.color_pair(4))
        safe_addstr(stdscr, 4, 2, "按 [r] 重建 SQLite 索引 | 按 [ESC / Enter] 返回重选 | 按 [q] 退出")
        stdscr.refresh()
        key = stdscr.get_wch()
        if key in ("r", "R"):
            return "refresh"
        if key in ("\x1b", "\n", "\r", curses.KEY_ENTER):
            return "back"
        if key in ("q", "Q"):
            return "quit"


def _build_example_detail_lines(
    sdk: SdkInfo,
    board: str,
    ex: ExampleInfo,
    max_width: int,
) -> List[Tuple[str, str]]:
    """Build wrapped metadata, brief, and optional readme lines for an example."""
    lines: List[Tuple[str, str]] = []
    meta_rows = [
        f"例程名称 : {ex.name}",
        f"目标板卡 : {board} ({ex.core_id or 'single-core'})",
        f"例程分类 : {ex.category or '-'}",
        f"构建类型 : {'sysbuild (多核/复合工程)' if ex.has_sysbuild else '单工程'}",
        f"相对路径 : {ex.rel_path}",
    ]
    for row in meta_rows:
        for wrapped in _wrap_single_line(row, max_width):
            lines.append((wrapped, "meta"))

    lines.append(("", "body"))
    lines.append(("[Brief]", "section"))
    if ex.brief and ex.brief.strip():
        for wrapped in _wrap_paragraph_lines(ex.brief.strip(), max_width):
            lines.append((wrapped, "body"))
    else:
        lines.append(("(example.yml 未提供 brief 说明)", "dim"))

    readme_path: Optional[Path] = None
    if sdk.mcuxsdk_dir is not None:
        ex_dir = sdk.mcuxsdk_dir / ex.rel_path
        for fname in ("readme.md", "README.md", "readme.txt", "README.txt"):
            cand = ex_dir / fname
            if cand.is_file():
                readme_path = cand
                break

    lines.append(("", "body"))
    if readme_path is not None:
        lines.append((f"[Readme ({readme_path.name})]", "section"))
        try:
            with readme_path.open("r", encoding="utf-8", errors="ignore") as f:
                readme_text = f.read(65536)
                truncated = bool(f.read(1))
        except OSError as exc:
            lines.append((f"(读取 {readme_path.name} 失败: {exc})", "dim"))
        else:
            if readme_text.strip():
                for wrapped in _wrap_paragraph_lines(readme_text, max_width):
                    lines.append((wrapped, "body"))
                if truncated:
                    lines.append(("", "body"))
                    lines.append(("... (文件内容超过 64 KB，已截断显示)", "dim"))
            else:
                lines.append(("(readme 文件为空)", "dim"))
    else:
        lines.append(("[Readme]", "section"))
        lines.append(("(该例程目录下未找到 readme.md / readme.txt)", "dim"))

    return lines


def tui_show_example_detail(stdscr, sdk: SdkInfo, board: str, ex: ExampleInfo) -> str:
    """Display full scrollable metadata, brief, and readme for the selected example."""
    curses.curs_set(0)
    scroll = 0
    cached_w = -1
    lines: List[Tuple[str, str]] = []
    style_map = {
        "section": curses.A_BOLD | curses.color_pair(1),
        "meta": curses.color_pair(3),
        "body": 0,
        "dim": curses.A_DIM,
    }

    while True:
        clear_screen(stdscr)
        max_y, max_x = stdscr.getmaxyx()
        avail_w = max(10, max_x - 3)
        if avail_w != cached_w:
            lines = _build_example_detail_lines(sdk, board, ex, avail_w)
            cached_w = avail_w

        safe_addstr(stdscr, 0, 1, "MCX-CLI — Example 完整简介", curses.A_BOLD | curses.color_pair(1))
        safe_addstr(stdscr, 1, 1, f"SDK: {sdk.name} ({sdk.version}) | Board: {board} | {ex.name}", curses.color_pair(3))
        safe_addstr(
            stdscr,
            2,
            1,
            "操作: [↑/↓/PgUp/PgDn/Home/End] 滚动 | [← / ESC / q] 返回列表 | [Enter] 直接选中",
            curses.color_pair(4),
        )
        safe_addstr(stdscr, 3, 1, "-" * avail_w, curses.A_DIM)

        body_top = 4
        body_height = max(3, max_y - body_top - 2)
        max_scroll = max(0, len(lines) - body_height)
        scroll = min(max(0, scroll), max_scroll)

        for row in range(body_height):
            line_idx = scroll + row
            if line_idx >= len(lines):
                break
            text, tag = lines[line_idx]
            if text:
                safe_addstr(stdscr, body_top + row, 1, text, style_map.get(tag, 0))

        start_line = (scroll + 1) if lines else 0
        end_line = min(len(lines), scroll + body_height)
        safe_addstr(
            stdscr,
            max_y - 2,
            1,
            f"行 {start_line}-{end_line} / {len(lines)}   (← / ESC 返回搜索列表, Enter 直接选中)",
            curses.A_DIM,
        )
        stdscr.refresh()

        key = stdscr.get_wch()
        if key in (curses.KEY_UP, "k", "K"):
            scroll = max(0, scroll - 1)
        elif key in (curses.KEY_DOWN, "j", "J"):
            scroll = min(max_scroll, scroll + 1)
        elif key == curses.KEY_PPAGE:
            scroll = max(0, scroll - body_height)
        elif key == curses.KEY_NPAGE:
            scroll = min(max_scroll, scroll + body_height)
        elif key == curses.KEY_HOME:
            scroll = 0
        elif key == curses.KEY_END:
            scroll = max_scroll
        elif key in (curses.KEY_LEFT, "\x1b", "q", "Q"):
            return "back"
        elif key in ("\n", "\r", curses.KEY_ENTER):
            return "select"


def tui_select_export_type(stdscr, sdk: SdkInfo, board: str, ex: ExampleInfo, init_type: Optional[str] = None) -> Tuple[str, Optional[str]]:
    curses.curs_set(0)
    options = [
        (
            "repo",
            "repo         (仓库引用工程) — 零拷贝 SDK，仅在目标目录生成构建/清理脚本并直接引用原 SDK",
        ),
        (
            "freestanding",
            "freestanding (独立应用工程) — 调用 west export_app 拷贝应用代码并引用原 SDK 库/驱动",
        ),
        (
            "standalone",
            "standalone   (完全独立工程) — 调用 west build -t standalone_project 脱离 SDK 独立编译",
        ),
    ]
    idx = 0
    if init_type:
        for i, (k, _) in enumerate(options):
            if k == init_type:
                idx = i
                break

    has_ruby = detect_preferred_ruby_bin() is not None

    while True:
        clear_screen(stdscr)
        max_y, max_x = stdscr.getmaxyx()
        safe_addstr(stdscr, 0, 1, "MCX-CLI — Step 4/6: 选择导出工程类型", curses.A_BOLD | curses.color_pair(1))
        core_disp = f" ({ex.core_id})" if ex.core_id else ""
        safe_addstr(
            stdscr,
            1,
            1,
            f"SDK: {sdk.name} ({sdk.version}) | Board: {board} | Example: {ex.name}{core_disp}",
            curses.color_pair(3),
        )
        safe_addstr(stdscr, 2, 1, "操作: [↑/↓] 选择  [1-3] 快捷选择  [Enter] 确认  [ESC] 返回重选 Example", curses.color_pair(4))
        safe_addstr(stdscr, 3, 1, "-" * max(10, max_x - 3))

        for i, (_, desc) in enumerate(options):
            y = 5 + i * 2
            line = f"  {i + 1}. {desc}"
            if i == idx:
                safe_addstr(stdscr, y, 1, pad_to_width(line, max(10, max_x - 3)), selected_attr())
            else:
                safe_addstr(stdscr, y, 1, line)

        if idx == 2 and not has_ruby:
            safe_addstr(
                stdscr,
                12,
                1,
                "注意: 当前未检测到 Ruby 3.x，standalone 模式可能失败。",
                curses.color_pair(5),
            )
        stdscr.refresh()

        key = stdscr.get_wch()
        if key in (curses.KEY_UP, "k"):
            idx = (idx - 1) % len(options)
        elif key in (curses.KEY_DOWN, "j"):
            idx = (idx + 1) % len(options)
        elif key in ("\n", "\r", curses.KEY_ENTER):
            return "next", options[idx][0]
        elif isinstance(key, str) and key in ("1", "2", "3"):
            return "next", options[int(key) - 1][0]
        elif key == "\x1b":
            return "back", None
        elif key in ("q", "Q"):
            return "quit", None


def tui_input_output_dir(
    stdscr,
    sdk: SdkInfo,
    board: str,
    ex: ExampleInfo,
    export_type: str,
    initial_dir: Path,
) -> Tuple[str, Optional[Path]]:
    """In-TUI directory editor with non-empty directory conflict prompt (zero shell jump)."""
    curses.curs_set(1)
    default_dir = default_export_dir(board, ex, export_type)
    text = str(initial_dir)
    cursor = len(text)
    notice = ""
    confirm_overwrite_target: Optional[Path] = None

    while True:
        clear_screen(stdscr)
        max_y, max_x = stdscr.getmaxyx()

        safe_addstr(stdscr, 0, 1, "MCX-CLI — Step 5/6: 选择导出目标目录", curses.A_BOLD | curses.color_pair(1))
        safe_addstr(
            stdscr,
            1,
            1,
            f"SDK: {sdk.name} ({sdk.version}) | Board: {board} | Example: {ex.name} | 类型: {export_type}",
            curses.color_pair(3),
        )
        safe_addstr(stdscr, 2, 1, "-" * max(10, max_x - 3))
        safe_addstr(stdscr, 4, 1, f"默认路径: {default_dir}", curses.A_DIM)
        safe_addstr(
            stdscr,
            5,
            1,
            "操作: 直接编辑路径 | [Ctrl+U] 清空 | [Ctrl+D] 恢复默认 | [Enter] 确认 | [ESC] 返回上一步",
            curses.color_pair(4),
        )

        prompt_prefix = "导出目录 > "
        safe_addstr(stdscr, 7, 1, prompt_prefix + text, curses.A_BOLD)

        if confirm_overwrite_target is not None:
            safe_addstr(
                stdscr,
                9,
                1,
                f"[警告] 目录已存在且非空: {confirm_overwrite_target}",
                curses.color_pair(5) | curses.A_BOLD,
            )
            safe_addstr(
                stdscr,
                10,
                1,
                "请选择: [o] 覆盖/复用该目录继续  |  [r / Enter] 修改路径  |  [ESC] 返回上一步",
                curses.color_pair(4) | curses.A_BOLD,
            )
        elif notice:
            safe_addstr(stdscr, 9, 1, notice, curses.color_pair(5) | curses.A_BOLD)

        cur_x = min(max_x - 2, 1 + str_display_width(prompt_prefix + text[:cursor]))
        try:
            stdscr.move(7, cur_x)
        except curses.error:
            pass
        stdscr.refresh()

        key = stdscr.get_wch()

        if confirm_overwrite_target is not None:
            if key in ("o", "O"):
                return "next", confirm_overwrite_target
            if key == "\x1b":
                return "back", None
            confirm_overwrite_target = None
            notice = ""
            if key in ("r", "R", "\n", "\r", curses.KEY_ENTER):
                continue

        notice = ""
        if key == "\x1b":
            return "back", None
        elif key in ("\n", "\r", curses.KEY_ENTER):
            raw = text.strip()
            target = default_dir if raw == "" else Path(raw).expanduser()
            if not target.is_absolute():
                target = (Path.cwd() / target).resolve()
            else:
                target = target.resolve()

            if target.exists():
                if not target.is_dir():
                    notice = f"[错误] '{target}' 已存在且不是目录，请修改路径。"
                    continue
                if any(target.iterdir()):
                    confirm_overwrite_target = target
                    continue
            return "next", target
        elif key == curses.KEY_LEFT:
            cursor = max(0, cursor - 1)
        elif key == curses.KEY_RIGHT:
            cursor = min(len(text), cursor + 1)
        elif key == curses.KEY_HOME:
            cursor = 0
        elif key == curses.KEY_END:
            cursor = len(text)
        elif key == "\x15":  # Ctrl+U
            text = ""
            cursor = 0
        elif key == "\x04":  # Ctrl+D restore default
            text = str(default_dir)
            cursor = len(text)
        elif key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
            if cursor > 0:
                text = text[: cursor - 1] + text[cursor:]
                cursor -= 1
        elif key == curses.KEY_DC:
            if cursor < len(text):
                text = text[:cursor] + text[cursor + 1 :]
        elif isinstance(key, str) and key.isprintable() and key not in ("\t",):
            text = text[:cursor] + key + text[cursor:]
            cursor += len(key)


def tui_select_jobs(stdscr, current_jobs: int) -> Optional[int]:
    """Allow user to choose parallel -j job count from presets or custom input."""
    nproc = os.cpu_count() or 8
    raw_presets = [
        (DEFAULT_JOBS, f"-j{DEFAULT_JOBS:<2d}  推荐默认 (WSL2 掩盖跨盘 I/O)"),
        (nproc, f"-j{nproc:<2d}  本机 CPU 核数 (nproc)"),
        (nproc * 2, f"-j{nproc * 2:<2d}  2x CPU 核数 (高并发)"),
        (4, "-j4   低负载 / 省内存"),
    ]
    options: List[Tuple[Optional[int], str]] = []
    seen_vals = set()
    for val, desc in raw_presets:
        if val >= 1 and val not in seen_vals:
            seen_vals.add(val)
            options.append((val, desc))
    options.append((None, "自定义输入线程数 (1~64)"))

    idx = len(options) - 1
    for i, (val, _) in enumerate(options):
        if val == current_jobs:
            idx = i
            break

    custom_mode = False
    custom_buf = str(current_jobs)
    err_msg = ""

    while True:
        clear_screen(stdscr)
        max_y, max_x = stdscr.getmaxyx()
        safe_addstr(stdscr, 0, 1, "MCX-CLI — 修改编译与导出并行度 (-j)", curses.A_BOLD | curses.color_pair(1))
        safe_addstr(
            stdscr,
            1,
            1,
            f"当前并行度: -j{current_jobs} | 本机 CPU: {nproc} 核",
            curses.color_pair(3),
        )
        if custom_mode:
            safe_addstr(stdscr, 2, 1, "操作: 输入数字 (1~64)  [Backspace] 删除  [Enter] 确认  [ESC] 返回预设列表", curses.color_pair(4))
        else:
            safe_addstr(stdscr, 2, 1, "操作: [↑/↓] 选择  [Enter] 确认  [ESC / q] 取消返回", curses.color_pair(4))
        safe_addstr(stdscr, 3, 1, "-" * max(10, max_x - 3))

        for i, (_, desc) in enumerate(options):
            y = 5 + i * 2
            if y >= max_y - 4:
                break
            line = f"  {i + 1}. {desc}"
            if i == idx:
                safe_addstr(stdscr, y, 1, pad_to_width(line, max(10, max_x - 3)), selected_attr())
            else:
                safe_addstr(stdscr, y, 1, line)

        input_y = min(max_y - 3, 5 + len(options) * 2 + 1)
        if custom_mode:
            curses.curs_set(1)
            prompt = f"  请输入线程数 (1~64): {custom_buf}"
            safe_addstr(stdscr, input_y, 1, prompt, curses.A_BOLD | curses.color_pair(3))
            if err_msg:
                safe_addstr(stdscr, input_y + 1, 1, f"  [错误] {err_msg}", curses.color_pair(5))
            try:
                stdscr.move(input_y, min(max_x - 2, 1 + str_display_width(prompt)))
            except curses.error:
                pass
        else:
            curses.curs_set(0)

        stdscr.refresh()
        key = stdscr.get_wch()

        if custom_mode:
            if key == "\x1b":
                custom_mode = False
                err_msg = ""
                curses.curs_set(0)
            elif key in ("\n", "\r", curses.KEY_ENTER):
                if custom_buf.isdigit() and 1 <= int(custom_buf) <= 64:
                    curses.curs_set(0)
                    return int(custom_buf)
                err_msg = "请输入 1 到 64 之间的整数。"
            elif key in (curses.KEY_BACKSPACE, "\b", "\x7f"):
                custom_buf = custom_buf[:-1]
                err_msg = ""
            elif isinstance(key, str) and key.isdigit() and len(custom_buf) < 2:
                custom_buf += key
                err_msg = ""
            continue

        if key == curses.KEY_UP:
            idx = (idx - 1) % len(options)
        elif key == curses.KEY_DOWN:
            idx = (idx + 1) % len(options)
        elif key in ("\n", "\r", curses.KEY_ENTER):
            chosen_val = options[idx][0]
            if chosen_val is None:
                custom_mode = True
                custom_buf = str(current_jobs)
                err_msg = ""
            else:
                return chosen_val
        elif key in ("\x1b", "q", "Q"):
            return None


def tui_select_build_config(stdscr, avail_configs: List[str], current_config: str) -> Optional[str]:
    """Allow user to pick --config target discovered from SDK YAML metadata."""
    options = avail_configs or ["debug", "release"]
    idx = options.index(current_config) if current_config in options else 0

    while True:
        clear_screen(stdscr)
        max_y, max_x = stdscr.getmaxyx()
        safe_addstr(stdscr, 0, 1, "MCX-CLI — 选择编译配置 (--config)", curses.A_BOLD | curses.color_pair(1))
        safe_addstr(stdscr, 1, 1, f"当前配置: {current_config} | SDK 可选项共 {len(options)} 个", curses.color_pair(3))
        safe_addstr(stdscr, 2, 1, "操作: [↑/↓] 选择  [Enter] 确认  [ESC / q] 取消返回", curses.color_pair(4))
        safe_addstr(stdscr, 3, 1, "-" * max(10, max_x - 3))

        view_h = max(4, max_y - 6)
        start = max(0, min(idx - view_h // 2, max(0, len(options) - view_h)))
        for row_i, opt in enumerate(options[start : start + view_h]):
            y = 5 + row_i
            real_i = start + row_i
            tags: List[str] = []
            if opt == "debug":
                tags.append("默认")
            if opt == current_config:
                tags.append("当前")
            tag_str = f"  ({' / '.join(tags)})" if tags else ""
            line = f"  {real_i + 1}. {opt}{tag_str}"
            if real_i == idx:
                safe_addstr(stdscr, y, 1, pad_to_width(line, max(10, max_x - 3)), selected_attr())
            else:
                safe_addstr(stdscr, y, 1, line)

        stdscr.refresh()
        key = stdscr.get_wch()
        if key == curses.KEY_UP:
            idx = (idx - 1) % len(options)
        elif key == curses.KEY_DOWN:
            idx = (idx + 1) % len(options)
        elif key in ("\n", "\r", curses.KEY_ENTER):
            return options[idx]
        elif key in ("\x1b", "q", "Q"):
            return None


def tui_confirm_summary(
    stdscr,
    sdk: SdkInfo,
    board: str,
    ex: ExampleInfo,
    export_type: str,
    out_dir: Path,
    jobs: int = DEFAULT_JOBS,
    build_config: str = "debug",
    avail_configs: Optional[List[str]] = None,
) -> str:
    """In-TUI final confirmation panel (Step 6/6)."""
    curses.curs_set(0)
    armgcc = detect_armgcc_dir()
    ruby_bin = detect_preferred_ruby_bin()
    ninja_bin = shutil.which("ninja", path=build_tool_env(jobs)["PATH"])
    nproc = os.cpu_count() or 8
    cfg_list = avail_configs or ["debug", "release"]

    menu_actions = [
        ("export", "确认导出到目标目录并生成工程元数据与 help.md  [Enter / y]"),
        ("set_jobs", f"修改编译并行度 -j (当前 -j{jobs})      [j]"),
        ("set_config", f"选择编译配置 --config (当前 {build_config})  [c]"),
        ("back_dir", "返回修改导出目标目录                [d]"),
        ("back_type", "返回重选导出类型                    [t]"),
        ("back_example", "返回重选 Example                    [e]"),
        ("restart", "从头重选 SDK                        [r]"),
        ("quit", "取消退出                            [q / ESC]"),
    ]
    sel_idx = 0

    while True:
        clear_screen(stdscr)
        max_y, max_x = stdscr.getmaxyx()

        safe_addstr(stdscr, 0, 1, "MCX-CLI — Step 6/6: 最终导出信息确认", curses.A_BOLD | curses.color_pair(1))
        safe_addstr(stdscr, 1, 1, "-" * max(10, max_x - 3))

        single_note = " (单板 SDK 自动选中)" if sdk.board_count == 1 else ""
        info_lines = [
            f"  SDK 名称       : {sdk.name} ({sdk.version})",
            f"  SDK 路径       : {sdk.path}",
            f"  目标 Board     : {board}{single_note}",
            f"  Example 名称   : {ex.name}",
            f"  Example 路径   : {ex.rel_path}",
            f"  Core ID        : {ex.core_id or 'single-core'}",
            f"  导出类型       : {export_type}",
            f"  编译配置       : {build_config} (可选: {', '.join(cfg_list)})",
            f"  导出目标目录   : {out_dir}",
            f"  ARMGCC 工具链  : {armgcc if armgcc else '未检测到'}",
            f"  并行线程 (-j)  : -j{jobs} (本机 CPU {nproc} 核) | Ninja={ninja_bin or 'N/A'} | Ruby={ruby_bin or 'N/A'}",
        ]
        if ex.brief:
            info_lines.append(f"  简介           : {ex.brief}")

        y = 2
        for line in info_lines:
            if y >= max_y - len(menu_actions) - 3:
                break
            safe_addstr(stdscr, y, 1, line, curses.color_pair(3) if "导出目标目录" in line else 0)
            y += 1

        safe_addstr(stdscr, y, 1, "-" * max(10, max_x - 3))
        y += 1
        safe_addstr(stdscr, y, 1, "请选择操作 ([↑/↓] + [Enter]，或直接按快捷键 y/j/c/d/t/e/r/q):", curses.color_pair(4))
        y += 1

        for i, (_, label) in enumerate(menu_actions):
            if y + i >= max_y - 1:
                break
            line = f"  {label}"
            if i == sel_idx:
                safe_addstr(stdscr, y + i, 1, pad_to_width(line, max(10, max_x - 3)), selected_attr())
            else:
                safe_addstr(stdscr, y + i, 1, line)

        stdscr.refresh()
        key = stdscr.get_wch()
        if key == curses.KEY_UP:
            sel_idx = (sel_idx - 1) % len(menu_actions)
        elif key == curses.KEY_DOWN:
            sel_idx = (sel_idx + 1) % len(menu_actions)
        elif key in ("\n", "\r", curses.KEY_ENTER):
            return menu_actions[sel_idx][0]
        elif key in ("y", "Y"):
            return "export"
        elif key in ("j", "J"):
            return "set_jobs"
        elif key in ("c", "C"):
            return "set_config"
        elif key in ("d", "D"):
            return "back_dir"
        elif key in ("t", "T"):
            return "back_type"
        elif key in ("e", "E"):
            return "back_example"
        elif key in ("r", "R"):
            return "restart"
        elif key in ("q", "Q", "\x1b"):
            return "quit"


def run_tui_wizard(
    stdscr,
    sdks: List[SdkInfo],
    initial_refresh: bool = False,
    initial_jobs: int = DEFAULT_JOBS,
    theme: str = DEFAULT_THEME,
    custom_colors: Optional[Dict[str, str]] = None,
    example_detail_lines: int = DEFAULT_EXAMPLE_DETAIL_LINES,
) -> Optional[ExportPlan]:
    init_colors(theme=theme, custom_colors=custom_colors)
    step = 1
    sdk_idx = 0
    chosen_sdk: Optional[SdkInfo] = None
    chosen_board: Optional[str] = None
    chosen_example: Optional[ExampleInfo] = None
    chosen_type: Optional[str] = None
    chosen_dir: Optional[Path] = None
    chosen_jobs = max(1, initial_jobs)
    avail_configs: List[str] = ["debug", "release"]
    chosen_config = "debug"
    need_refresh = initial_refresh

    while True:
        if step == 1:
            action, res_sdk, sdk_idx = tui_select_sdk(stdscr, sdks, sdk_idx)
            if action == "quit" or res_sdk is None:
                return None
            chosen_sdk = res_sdk
            chosen_board = None
            chosen_example = None
            if len(chosen_sdk.boards) == 1:
                chosen_board = chosen_sdk.boards[0]
                step = 3
            else:
                step = 2

        elif step == 2:
            assert chosen_sdk is not None
            action, res_board = tui_fuzzy_select(
                stdscr,
                "MCX-CLI — Step 2/6: 选择 Board (模糊搜索)",
                f"SDK: {chosen_sdk.name} ({chosen_sdk.version}) | 支持 {len(chosen_sdk.boards)} 个 Board",
                chosen_sdk.boards,
                lambda b: b,
                lambda b: b,
                lambda b: f"选中 Board: {b}",
                allow_refresh=False,
            )
            if action == "back":
                step = 1
                continue
            if action == "quit" or res_board is None:
                return None
            chosen_board = str(res_board)
            chosen_example = None
            step = 3

        elif step == 3:
            assert chosen_sdk is not None and chosen_board is not None
            ex_list = tui_show_index_progress(stdscr, chosen_sdk, chosen_board, need_refresh)
            need_refresh = False

            if not ex_list:
                act = tui_empty_examples_prompt(stdscr, chosen_sdk, chosen_board)
                if act == "refresh":
                    need_refresh = True
                    continue
                if act == "quit":
                    return None
                step = 1 if len(chosen_sdk.boards) == 1 else 2
                continue

            single_note = " (单板 SDK 已自动选中)" if len(chosen_sdk.boards) == 1 else ""
            action, res_ex = tui_fuzzy_select(
                stdscr,
                "MCX-CLI — Step 3/6: 选择 Example (模糊搜索)",
                f"SDK: {chosen_sdk.name} ({chosen_sdk.version}) | Board: {chosen_board}{single_note}",
                ex_list,
                lambda e: f"{e.name:<36} [{e.core_id or 'single-core':<10}]  {e.rel_path}",
                lambda e: f"{e.name} {e.core_id} {e.category} {e.rel_path}",
                lambda e: [
                    f"分类: {e.category or '-'} | 核: {e.core_id or 'single-core'}{' | sysbuild' if e.has_sysbuild else ''} | 路径: {e.rel_path}",
                    f"简介: {' '.join(e.brief.split())}" if e.brief and e.brief.strip() else "简介: (example.yml 未提供 brief 说明)",
                ],
                allow_refresh=True,
                detail_lines=example_detail_lines,
                preview_fn=lambda scr, e: tui_show_example_detail(scr, chosen_sdk, chosen_board, e),
            )
            if action == "refresh":
                need_refresh = True
                continue
            if action == "back":
                step = 1 if len(chosen_sdk.boards) == 1 else 2
                continue
            if action == "quit" or res_ex is None:
                return None
            chosen_example = res_ex
            avail_configs = discover_build_configs(chosen_sdk, chosen_board, chosen_example)
            chosen_config = "debug" if "debug" in avail_configs else avail_configs[0]
            chosen_dir = None
            step = 4

        elif step == 4:
            assert chosen_sdk is not None and chosen_board is not None and chosen_example is not None
            action, res_type = tui_select_export_type(
                stdscr,
                chosen_sdk,
                chosen_board,
                chosen_example,
                chosen_type,
            )
            if action == "back":
                step = 3
                continue
            if action == "quit" or res_type is None:
                return None
            if (
                chosen_type is not None
                and res_type != chosen_type
                and chosen_dir == default_export_dir(chosen_board, chosen_example, chosen_type)
            ):
                chosen_dir = None
            chosen_type = res_type
            step = 5

        elif step == 5:
            assert chosen_sdk is not None and chosen_board is not None and chosen_example is not None and chosen_type is not None
            init_dir = chosen_dir if chosen_dir is not None else default_export_dir(chosen_board, chosen_example, chosen_type)
            action, res_dir = tui_input_output_dir(
                stdscr,
                chosen_sdk,
                chosen_board,
                chosen_example,
                chosen_type,
                init_dir,
            )
            if action == "back":
                step = 4
                continue
            if res_dir is None:
                return None
            chosen_dir = res_dir
            step = 6

        elif step == 6:
            assert (
                chosen_sdk is not None
                and chosen_board is not None
                and chosen_example is not None
                and chosen_type is not None
                and chosen_dir is not None
            )
            decision = tui_confirm_summary(
                stdscr,
                chosen_sdk,
                chosen_board,
                chosen_example,
                chosen_type,
                chosen_dir,
                chosen_jobs,
                build_config=chosen_config,
                avail_configs=avail_configs,
            )
            if decision == "export":
                return ExportPlan(
                    sdk=chosen_sdk,
                    board=chosen_board,
                    example=chosen_example,
                    export_type=chosen_type,
                    out_dir=chosen_dir,
                    jobs=chosen_jobs,
                    build_config=chosen_config,
                )
            if decision == "set_jobs":
                new_jobs = tui_select_jobs(stdscr, chosen_jobs)
                if new_jobs is not None:
                    chosen_jobs = new_jobs
            elif decision == "set_config":
                new_cfg = tui_select_build_config(stdscr, avail_configs, chosen_config)
                if new_cfg is not None:
                    chosen_config = new_cfg
            elif decision == "back_dir":
                step = 5
            elif decision == "back_type":
                step = 4
            elif decision == "back_example":
                step = 3
            elif decision == "restart":
                step = 1
            else:
                return None
