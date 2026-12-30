"""Interactive Vim-style Curses TUI editor for ~/.mcx-cli/config.json."""

import curses
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from mcx_cli.config import load_config, save_config
from mcx_cli.models import (
    CONFIG_FILE,
    DEFAULT_EXAMPLE_DETAIL_LINES,
    DEFAULT_JOBS,
    DEFAULT_THEME,
    MAX_EXAMPLE_DETAIL_LINES,
    MIN_EXAMPLE_DETAIL_LINES,
    VALID_COLOR_KEYS,
    VALID_COLOR_NAMES,
    VALID_THEMES,
    AppConfig,
)
from mcx_cli.sdk_index import discover_sdks
from mcx_cli.toolchain import is_valid_jlink_executable
from mcx_cli.tui_base import char_display_width, clear_screen, fit_width, safe_addstr
from mcx_cli.utils import IS_WINDOWS, normalize_user_path
from mcx_cli.wizard_tui import init_colors, selected_attr

_BOOL_COLOR_KEYS = frozenset(("selected_bold", "selected_reverse"))
_DEFAULT_CHOICE_TOKEN = "(default)"
_BOOL_CHOICES: Tuple[str, ...] = (_DEFAULT_CHOICE_TOKEN, "true", "false")
_COLOR_CHOICES: Tuple[str, ...] = (_DEFAULT_CHOICE_TOKEN, *VALID_COLOR_NAMES)

# Table columns: (header_label, width, gap)
_KEY_COL_W = 24
_VAL_COL_W = 46
_TABLE_HEADER = f" {'#':>2}  {'Key':<{_KEY_COL_W}} {'Value':<{_VAL_COL_W}} Status"
_VAL_CELL_X = 2 + 2 + 2 + _KEY_COL_W + 1  # border(1) + lead(1) + #(2) + gap(2) + Key(24) + gap(1) = 31


@dataclass
class ConfigRow:
    """Flattened editable row representing one setting in AppConfig."""

    key: str
    label: str
    kind: str  # int | choice | opt_path | path_item | color_choice
    value: str
    status: str = "OK"
    status_level: str = "ok"  # ok | warn | error | info
    list_index: Optional[int] = None
    color_key: Optional[str] = None


@dataclass
class _ConfigSnapshot:
    sdk_search_paths: List[Path]
    default_sdk: Optional[Path]
    default_jobs: int
    theme: str
    colors: Dict[str, str]
    example_detail_lines: int
    jlink_path: Optional[Path]
    sel_row: int


def _clone_config(cfg: AppConfig) -> AppConfig:
    return AppConfig(
        sdk_search_paths=list(cfg.sdk_search_paths),
        default_sdk=cfg.default_sdk,
        default_jobs=cfg.default_jobs,
        theme=cfg.theme,
        colors=dict(cfg.colors),
        example_detail_lines=cfg.example_detail_lines,
        jlink_path=cfg.jlink_path,
        from_file=cfg.from_file,
    )


def _snapshot_config(cfg: AppConfig, sel_row: int) -> _ConfigSnapshot:
    return _ConfigSnapshot(
        sdk_search_paths=list(cfg.sdk_search_paths),
        default_sdk=cfg.default_sdk,
        default_jobs=cfg.default_jobs,
        theme=cfg.theme,
        colors=dict(cfg.colors),
        example_detail_lines=cfg.example_detail_lines,
        jlink_path=cfg.jlink_path,
        sel_row=sel_row,
    )


def _restore_config(cfg: AppConfig, snap: _ConfigSnapshot) -> int:
    cfg.sdk_search_paths = list(snap.sdk_search_paths)
    cfg.default_sdk = snap.default_sdk
    cfg.default_jobs = snap.default_jobs
    cfg.theme = snap.theme
    cfg.colors = dict(snap.colors)
    cfg.example_detail_lines = snap.example_detail_lines
    cfg.jlink_path = snap.jlink_path
    return snap.sel_row


def _config_state_key(cfg: AppConfig) -> tuple:
    return (
        tuple(str(p) for p in cfg.sdk_search_paths),
        str(cfg.default_sdk) if cfg.default_sdk else None,
        cfg.default_jobs,
        cfg.theme,
        tuple(sorted(cfg.colors.items())),
        cfg.example_detail_lines,
        str(cfg.jlink_path) if cfg.jlink_path else None,
    )


def _check_jlink_path_valid(path: Path) -> bool:
    if path.is_dir():
        return any(
            is_valid_jlink_executable(path / name)
            for name in ("JLink.exe", "JLinkExe")
        )
    return is_valid_jlink_executable(path)


def build_config_rows(cfg: AppConfig, check_fs: bool = True) -> List[ConfigRow]:
    """Flatten AppConfig into ordered editable rows for display and editing."""
    rows: List[ConfigRow] = []

    if 1 <= cfg.default_jobs <= 64:
        jobs_st, jobs_lvl = "OK", "ok"
    elif cfg.default_jobs < 1:
        jobs_st, jobs_lvl = "ERR:INVALID", "error"
    else:
        jobs_st, jobs_lvl = "WARN:HIGH", "warn"
    rows.append(
        ConfigRow(
            key="default_jobs",
            label="default_jobs",
            kind="int",
            value=str(cfg.default_jobs),
            status=jobs_st,
            status_level=jobs_lvl,
        )
    )

    theme_ok = cfg.theme in VALID_THEMES
    rows.append(
        ConfigRow(
            key="theme",
            label="theme",
            kind="choice",
            value=cfg.theme,
            status="OK" if theme_ok else "ERR:INVALID",
            status_level="ok" if theme_ok else "error",
        )
    )

    detail_ok = MIN_EXAMPLE_DETAIL_LINES <= cfg.example_detail_lines <= MAX_EXAMPLE_DETAIL_LINES
    rows.append(
        ConfigRow(
            key="example_detail_lines",
            label="example_detail_lines",
            kind="int",
            value=str(cfg.example_detail_lines),
            status="OK" if detail_ok else "ERR:RANGE",
            status_level="ok" if detail_ok else "error",
        )
    )

    if cfg.default_sdk is None:
        def_val, def_st, def_lvl = "(auto)", "auto", "info"
    elif not check_fs:
        def_val, def_st, def_lvl = str(cfg.default_sdk), "-", "info"
    elif cfg.default_sdk.is_dir():
        def_val, def_st, def_lvl = str(cfg.default_sdk), "OK", "ok"
    else:
        def_val, def_st, def_lvl = str(cfg.default_sdk), "WARN:MISSING", "warn"
    rows.append(
        ConfigRow(
            key="default_sdk",
            label="default_sdk",
            kind="opt_path",
            value=def_val,
            status=def_st,
            status_level=def_lvl,
        )
    )

    if cfg.jlink_path is None:
        jl_val, jl_st, jl_lvl = "(auto)", "auto", "info"
    elif not check_fs:
        jl_val, jl_st, jl_lvl = str(cfg.jlink_path), "-", "info"
    elif _check_jlink_path_valid(cfg.jlink_path):
        jl_val, jl_st, jl_lvl = str(cfg.jlink_path), "OK", "ok"
    else:
        jl_val, jl_st, jl_lvl = str(cfg.jlink_path), "WARN:INVALID", "warn"
    rows.append(
        ConfigRow(
            key="jlink_path",
            label="jlink_path",
            kind="opt_path",
            value=jl_val,
            status=jl_st,
            status_level=jl_lvl,
        )
    )

    for idx, spath in enumerate(cfg.sdk_search_paths):
        if not check_fs:
            p_st, p_lvl = "-", "info"
        elif spath.is_dir():
            p_st, p_lvl = "OK", "ok"
        else:
            p_st, p_lvl = "WARN:MISSING", "warn"
        rows.append(
            ConfigRow(
                key=f"sdk_search_paths[{idx}]",
                label=f"sdk_search_paths[{idx}]",
                kind="path_item",
                value=str(spath),
                status=p_st,
                status_level=p_lvl,
                list_index=idx,
            )
        )

    for ck in VALID_COLOR_KEYS:
        override = cfg.colors.get(ck)
        if override is None:
            c_val, c_st, c_lvl = _DEFAULT_CHOICE_TOKEN, "theme-default", "info"
        else:
            c_val = override
            valid_pool = ("true", "false") if ck in _BOOL_COLOR_KEYS else VALID_COLOR_NAMES
            if override in valid_pool:
                c_st, c_lvl = "OK", "ok"
            else:
                c_st, c_lvl = "ERR:INVALID", "error"
        rows.append(
            ConfigRow(
                key=f"colors.{ck}",
                label=f"colors.{ck}",
                kind="color_choice",
                value=c_val,
                status=c_st,
                status_level=c_lvl,
                color_key=ck,
            )
        )

    return rows


def validate_config(cfg: AppConfig) -> List[Tuple[str, str, str]]:
    """Validate AppConfig, returning list of (severity, field, message)."""
    issues: List[Tuple[str, str, str]] = []

    if cfg.default_jobs < 1:
        issues.append(("error", "default_jobs", f"default_jobs={cfg.default_jobs} 必须 >= 1"))
    elif cfg.default_jobs > 64:
        issues.append(("warning", "default_jobs", f"default_jobs={cfg.default_jobs} 较高，建议 1~64"))

    if cfg.theme not in VALID_THEMES:
        issues.append(
            ("error", "theme", f"theme='{cfg.theme}' 无效，可选: {', '.join(VALID_THEMES)}")
        )

    if not (MIN_EXAMPLE_DETAIL_LINES <= cfg.example_detail_lines <= MAX_EXAMPLE_DETAIL_LINES):
        issues.append(
            (
                "error",
                "example_detail_lines",
                f"example_detail_lines={cfg.example_detail_lines} 须在 "
                f"{MIN_EXAMPLE_DETAIL_LINES}~{MAX_EXAMPLE_DETAIL_LINES} 之间",
            )
        )

    if not cfg.sdk_search_paths:
        issues.append(("error", "sdk_search_paths", "sdk_search_paths 不能为空，至少保留 1 个目录"))
    else:
        for idx, p in enumerate(cfg.sdk_search_paths):
            if not p.is_dir():
                issues.append(("warning", f"sdk_search_paths[{idx}]", f"搜索目录不存在: {p}"))

    if cfg.default_sdk is not None and not cfg.default_sdk.is_dir():
        issues.append(("warning", "default_sdk", f"默认 SDK 目录不存在: {cfg.default_sdk}"))

    if cfg.jlink_path is not None and not _check_jlink_path_valid(cfg.jlink_path):
        issues.append(
            (
                "warning",
                "jlink_path",
                f"jlink_path 未指向有效的 JLink.exe/JLinkExe 或其目录: {cfg.jlink_path}",
            )
        )

    for ck, val in cfg.colors.items():
        if ck not in VALID_COLOR_KEYS:
            issues.append(("error", f"colors.{ck}", f"未知颜色配置项: {ck}"))
            continue
        valid_pool = ("true", "false") if ck in _BOOL_COLOR_KEYS else VALID_COLOR_NAMES
        if val not in valid_pool:
            issues.append(
                ("error", f"colors.{ck}", f"colors.{ck}='{val}' 无效，可选: {', '.join(valid_pool)}")
            )

    return issues


def apply_config_edit(cfg: AppConfig, row: ConfigRow, raw_text: str) -> Tuple[bool, str]:
    """Validate and apply an edited value for the given ConfigRow to cfg."""
    val = raw_text.strip()

    if row.key == "default_jobs":
        if not val:
            return False, "default_jobs 不能为空"
        try:
            parsed = int(val)
        except ValueError:
            return False, f"无效整数: {val}"
        if parsed < 1 or parsed > 64:
            return False, "default_jobs 必须在 1 到 64 之间"
        if parsed == cfg.default_jobs:
            return False, ""
        cfg.default_jobs = parsed
        return True, f"default_jobs -> {parsed}"

    if row.key == "theme":
        norm = val.lower()
        if norm not in VALID_THEMES:
            return False, f"无效主题 '{val}'，可选: {', '.join(VALID_THEMES)}"
        if norm == cfg.theme:
            return False, ""
        cfg.theme = norm
        return True, f"theme -> {norm}"

    if row.key == "example_detail_lines":
        if not val:
            return False, "example_detail_lines 不能为空"
        try:
            parsed = int(val)
        except ValueError:
            return False, f"无效整数: {val}"
        if not (MIN_EXAMPLE_DETAIL_LINES <= parsed <= MAX_EXAMPLE_DETAIL_LINES):
            return False, (
                f"example_detail_lines 必须在 {MIN_EXAMPLE_DETAIL_LINES} 到 "
                f"{MAX_EXAMPLE_DETAIL_LINES} 之间"
            )
        if parsed == cfg.example_detail_lines:
            return False, ""
        cfg.example_detail_lines = parsed
        return True, f"example_detail_lines -> {parsed}"

    if row.key == "default_sdk":
        if val.lower() in ("", "clear", "none", "(auto)"):
            if cfg.default_sdk is None:
                return False, ""
            cfg.default_sdk = None
            return True, "default_sdk -> (auto)"
        norm_p = normalize_user_path(val)
        if cfg.default_sdk is not None and str(cfg.default_sdk) == str(norm_p):
            return False, ""
        cfg.default_sdk = norm_p
        return True, f"default_sdk -> {norm_p}"

    if row.key == "jlink_path":
        if val.lower() in ("", "clear", "none", "(auto)"):
            if cfg.jlink_path is None:
                return False, ""
            cfg.jlink_path = None
            return True, "jlink_path -> (auto)"
        norm_p = normalize_user_path(val)
        if cfg.jlink_path is not None and str(cfg.jlink_path) == str(norm_p):
            return False, ""
        cfg.jlink_path = norm_p
        return True, f"jlink_path -> {norm_p}"

    if row.kind == "path_item" and row.list_index is not None:
        idx = row.list_index
        if idx < 0 or idx >= len(cfg.sdk_search_paths):
            return False, "搜索路径索引越界"
        if not val:
            return False, "SDK 搜索路径不能为空（如需移除请按 d）"
        norm_p = normalize_user_path(val)
        norm_str = str(norm_p)
        if str(cfg.sdk_search_paths[idx]) == norm_str:
            return False, ""
        # Deduplicate if identical path already exists at another slot
        dup_other = any(i != idx and str(p) == norm_str for i, p in enumerate(cfg.sdk_search_paths))
        if dup_other:
            cfg.sdk_search_paths.pop(idx)
            return True, f"路径与现有项重复，已合并去重: {norm_p}"
        cfg.sdk_search_paths[idx] = norm_p
        return True, f"sdk_search_paths[{idx}] -> {norm_p}"

    if row.kind == "color_choice" and row.color_key is not None:
        ck = row.color_key
        low = val.lower()
        if low in ("", _DEFAULT_CHOICE_TOKEN, "clear", "none"):
            if ck not in cfg.colors:
                return False, ""
            cfg.colors.pop(ck, None)
            return True, f"colors.{ck} -> (default)"
        valid_pool = ("true", "false") if ck in _BOOL_COLOR_KEYS else VALID_COLOR_NAMES
        if low not in valid_pool:
            return False, f"colors.{ck} 无效值 '{val}'，可选: {', '.join(valid_pool)}"
        if cfg.colors.get(ck) == low:
            return False, ""
        cfg.colors[ck] = low
        return True, f"colors.{ck} -> {low}"

    return False, f"未知配置项: {row.key}"


def add_sdk_search_path(cfg: AppConfig, raw_text: str) -> Tuple[bool, str]:
    """Append a normalized SDK search path to cfg.sdk_search_paths if non-empty and unique."""
    val = raw_text.strip()
    if not val:
        return False, "输入为空，未新增"
    norm_p = normalize_user_path(val)
    norm_str = str(norm_p)
    if any(str(p) == norm_str for p in cfg.sdk_search_paths):
        return False, f"目录已存在: {norm_p}"
    cfg.sdk_search_paths.append(norm_p)
    return True, f"已新增 SDK 搜索路径: {norm_p}"


def delete_or_clear_row(cfg: AppConfig, row: ConfigRow) -> Tuple[bool, str]:
    """Delete an SDK search path entry or clear an optional field/color override."""
    if row.kind == "path_item" and row.list_index is not None:
        if len(cfg.sdk_search_paths) <= 1:
            return False, "至少保留 1 个 SDK 搜索目录"
        removed = cfg.sdk_search_paths.pop(row.list_index)
        return True, f"已移除 sdk_search_paths[{row.list_index}]: {removed}"

    if row.key == "default_sdk":
        if cfg.default_sdk is None:
            return False, "default_sdk 已是自动模式"
        cfg.default_sdk = None
        return True, "已清除 default_sdk（恢复自动选择）"

    if row.key == "jlink_path":
        if cfg.jlink_path is None:
            return False, "jlink_path 已是自动探测"
        cfg.jlink_path = None
        return True, "已清除 jlink_path（恢复自动探测）"

    if row.kind == "color_choice" and row.color_key is not None:
        ck = row.color_key
        if ck not in cfg.colors:
            return False, f"colors.{ck} 当前未设置自定义覆盖"
        cfg.colors.pop(ck, None)
        return True, f"已清除 colors.{ck} 自定义覆盖"

    return False, "必填项不可删除，请按 i 修改"


def parse_config_ex_command(cmd_text: str) -> Tuple[str, str]:
    """Parse Vim Ex commands (:w, :wq, :x, :q, :q!, :e!)."""
    s = cmd_text.strip().lstrip(":").strip()
    if not s:
        return ("noop", "")
    if s == "w":
        return ("save", "")
    if s in ("wq", "x"):
        return ("save_quit", "")
    if s == "q":
        return ("quit", "")
    if s == "q!":
        return ("quit_force", "")
    if s == "e!":
        return ("reload", "")
    return ("error", f"未知命令 :{s}（支持 :w / :wq / :x / :q / :q! / :e!）")


def format_config_json_preview(cfg: AppConfig, row: ConfigRow) -> str:
    """Return a single-line JSON fragment previewing the selected row."""
    if row.key == "default_jobs":
        return f'"default_jobs": {cfg.default_jobs}'
    if row.key == "theme":
        return f'"theme": {json.dumps(cfg.theme)}'
    if row.key == "example_detail_lines":
        return f'"example_detail_lines": {cfg.example_detail_lines}'
    if row.key == "default_sdk":
        val = str(cfg.default_sdk) if cfg.default_sdk else None
        return f'"default_sdk": {json.dumps(val, ensure_ascii=False)}'
    if row.key == "jlink_path":
        val = str(cfg.jlink_path) if cfg.jlink_path else None
        return f'"jlink_path": {json.dumps(val, ensure_ascii=False)}'
    if row.kind == "path_item":
        paths = [str(p) for p in cfg.sdk_search_paths]
        return f'"sdk_search_paths": {json.dumps(paths, ensure_ascii=False)}'
    if row.kind == "color_choice" and row.color_key is not None:
        ck = row.color_key
        if ck in cfg.colors:
            return f'"colors": {{ "{ck}": {json.dumps(cfg.colors[ck])} }}'
        return f'"colors.{ck}": (继承主题 {cfg.theme} 默认)'
    return "{}"


def _init_config_colors(cfg: AppConfig) -> None:
    init_colors(theme=cfg.theme, custom_colors=cfg.colors)
    if curses.has_colors():
        curses.init_pair(6, curses.COLOR_BLACK, curses.COLOR_YELLOW)


def _row_choices(row: ConfigRow) -> Optional[Tuple[str, ...]]:
    if row.key == "theme":
        return VALID_THEMES
    if row.kind == "color_choice" and row.color_key is not None:
        return _BOOL_CHOICES if row.color_key in _BOOL_COLOR_KEYS else _COLOR_CHOICES
    return None


def _prompt_line(
    stdscr,
    prefix: str,
    initial: str = "",
    hint_text: str = "  [←/→] 移光标 [Home/End] 首尾 [Ctrl+U] 清空 [Enter] 确认 [ESC] 取消",
    color_pair_id: int = 3,
) -> Optional[str]:
    buf = initial
    pos = len(buf)
    curses.curs_set(1)
    while True:
        max_y, max_x = stdscr.getmaxyx()
        input_y = max(0, max_y - 2)
        hint_y = max(0, max_y - 1)
        row_w = max(10, max_x - 3)

        safe_addstr(stdscr, input_y, 1, fit_width(prefix + buf, row_w, pad=True), curses.A_BOLD | curses.color_pair(color_pair_id))
        safe_addstr(stdscr, hint_y, 1, fit_width(hint_text, row_w, pad=True), curses.color_pair(4))
        cur_x = 1 + sum(char_display_width(c) for c in (prefix + buf[:pos]))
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


def _edit_text_inline(
    stdscr,
    row_y: int,
    row: ConfigRow,
    initial: str,
    hint_y: int,
) -> Optional[str]:
    buf = initial
    pos = len(buf)
    curses.curs_set(1)
    while True:
        max_y, max_x = stdscr.getmaxyx()
        if _VAL_CELL_X + 10 >= max_x:
            edit_y = max(0, hint_y - 1)
            prefix = f"  [{row.label}] "
            draw_x = 1 + sum(char_display_width(c) for c in prefix)
            vis_w = max(8, max_x - draw_x - 2)
            safe_addstr(stdscr, edit_y, 1, prefix, curses.A_BOLD | curses.color_pair(3))
        else:
            edit_y = row_y
            draw_x = _VAL_CELL_X
            vis_w = min(_VAL_COL_W, max(8, max_x - draw_x - 2))

        scroll = max(0, pos - vis_w + 1)
        shown = buf[scroll : scroll + vis_w]
        padded = shown + (" " * max(0, vis_w - sum(char_display_width(c) for c in shown)))
        safe_addstr(stdscr, edit_y, draw_x, padded, curses.color_pair(6) | curses.A_BOLD)

        hint = (
            "  -- INSERT -- [←/→/Home/End/Ctrl+U] 编辑 | [Enter/ESC] 确认修改 | [Ctrl+C] 放弃"
        )
        safe_addstr(stdscr, hint_y, 1, fit_width(hint, max(10, max_x - 3), pad=True), curses.color_pair(4))

        cur_x = min(max_x - 2, draw_x + sum(char_display_width(c) for c in buf[scroll:pos]))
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


def _select_choice_inline(
    stdscr,
    label: str,
    options: Tuple[str, ...],
    current: str,
) -> Optional[str]:
    idx = options.index(current) if current in options else 0
    curses.curs_set(0)
    prefix = f"  [{label}] 选择: "
    while True:
        max_y, max_x = stdscr.getmaxyx()
        input_y = max(0, max_y - 2)
        hint_y = max(0, max_y - 1)
        row_w = max(10, max_x - 3)

        safe_addstr(stdscr, input_y, 1, " " * row_w)
        safe_addstr(stdscr, input_y, 1, prefix, curses.A_BOLD | curses.color_pair(3))
        cur_x = 1 + sum(char_display_width(c) for c in prefix)
        for i, opt in enumerate(options):
            token = f"[{opt}]" if i == idx else f" {opt} "
            if cur_x + len(token) >= max_x - 2:
                break
            attr = selected_attr() if i == idx else 0
            safe_addstr(stdscr, input_y, cur_x, token, attr)
            cur_x += len(token) + 1
        safe_addstr(
            stdscr,
            hint_y,
            1,
            fit_width("  [←/→/↑/↓/Space] 切换选项  [Enter] 确认  [ESC] 取消", row_w, pad=True),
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


def _show_message(stdscr, title: str, lines: List[str], is_error: bool = False) -> None:
    curses.curs_set(0)
    clear_screen(stdscr)
    max_y, max_x = stdscr.getmaxyx()
    color = curses.color_pair(5) if is_error else curses.color_pair(3)
    safe_addstr(stdscr, 0, 1, title, curses.A_BOLD | color)
    safe_addstr(stdscr, 1, 1, "-" * max(10, max_x - 3))
    for i, ln in enumerate(lines[: max(1, max_y - 5)]):
        safe_addstr(stdscr, 3 + i, 2, ln)
    safe_addstr(stdscr, max_y - 2, 2, "按任意键继续...", curses.color_pair(4))
    stdscr.refresh()
    stdscr.get_wch()


def _save_config_with_feedback(
    stdscr,
    cfg: AppConfig,
    config_file: Path,
) -> Tuple[bool, str]:
    issues = validate_config(cfg)
    errors = [iss for iss in issues if iss[0] == "error"]
    if errors:
        _show_message(
            stdscr,
            "禁止保存",
            ["存在非法配置项，请修正后再保存：", *(f"- {msg}" for _, _, msg in errors)],
            is_error=True,
        )
        return False, errors[0][2]

    try:
        saved = save_config(cfg, config_file=config_file)
    except OSError as exc:
        _show_message(stdscr, "写入失败", [str(exc)], is_error=True)
        return False, f"写入失败: {exc}"

    cfg.from_file = True
    return True, f"已保存配置到 {saved}"


def _run_config_tui(
    stdscr,
    cfg: AppConfig,
    config_file: Path,
    exit_notes: Optional[List[str]] = None,
) -> int:
    if not IS_WINDOWS:
        curses.set_escdelay(25)
    _init_config_colors(cfg)
    curses.curs_set(0)

    sel_row = 0
    rows = build_config_rows(cfg, check_fs=False)
    saved_snap = _snapshot_config(cfg, sel_row)
    saved_key = _config_state_key(cfg)
    dirty = False
    undo_stack: List[_ConfigSnapshot] = []
    redo_stack: List[_ConfigSnapshot] = []
    banner_msg = ""
    banner_err = False

    def _push_undo() -> None:
        undo_stack.append(_snapshot_config(cfg, sel_row))
        redo_stack.clear()

    while True:
        clear_screen(stdscr)
        max_y, max_x = stdscr.getmaxyx()
        dirty_label = " [+] *未保存*" if dirty else ""
        undo_info = f"  undo:{len(undo_stack)}/redo:{len(redo_stack)}" if (undo_stack or redo_stack) else ""
        safe_addstr(
            stdscr,
            0,
            1,
            f"MCX-CLI Config Editor [NORMAL]{dirty_label}{undo_info}",
            curses.A_BOLD | curses.color_pair(1),
        )
        safe_addstr(
            stdscr,
            1,
            1,
            f"  配置: {config_file}  |  搜索路径: {len(cfg.sdk_search_paths)} 项  |  当前主题: {cfg.theme}",
            curses.color_pair(3),
        )
        safe_addstr(stdscr, 2, 1, "-" * max(10, max_x - 3))
        safe_addstr(stdscr, 3, 1, _TABLE_HEADER, curses.A_BOLD)

        body_top = 4
        reserved_bottom = 4
        list_h = max(3, max_y - body_top - reserved_bottom)
        if rows:
            sel_row = max(0, min(sel_row, len(rows) - 1))
        else:
            sel_row = 0
        start = max(0, min(sel_row - list_h // 2, max(0, len(rows) - list_h)))

        sel_screen_y = body_top
        for r_i, row in enumerate(rows[start : start + list_h]):
            real_i = start + r_i
            row_y = body_top + r_i
            marker = ">" if real_i == sel_row else " "
            prefix = f"{marker}{real_i + 1:>2}  {fit_width(row.label, _KEY_COL_W, pad=True)} "
            val_cell = fit_width(row.value, _VAL_COL_W, pad=True)
            row_txt = f"{prefix}{val_cell} {row.status}"

            if real_i == sel_row:
                sel_screen_y = row_y
                sel_row_attr = (
                    (curses.color_pair(5) | curses.A_REVERSE | curses.A_BOLD)
                    if row.status_level == "error"
                    else selected_attr()
                )
                safe_addstr(stdscr, row_y, 1, fit_width(row_txt, max(10, max_x - 3), pad=True), sel_row_attr)
            else:
                if row.status_level == "error":
                    attr = curses.color_pair(5)
                elif row.status_level == "warn":
                    attr = curses.color_pair(4)
                else:
                    attr = 0
                safe_addstr(stdscr, row_y, 1, row_txt, attr)

        foot_y = max_y - reserved_bottom
        safe_addstr(stdscr, foot_y, 1, "-" * max(10, max_x - 3))
        if rows:
            preview = format_config_json_preview(cfg, rows[sel_row])
            safe_addstr(stdscr, foot_y + 1, 1, f"  JSON > {preview}", curses.color_pair(1) | curses.A_BOLD)
        else:
            safe_addstr(stdscr, foot_y + 1, 1, "  JSON > {}", curses.color_pair(4))

        if banner_msg:
            safe_addstr(stdscr, foot_y + 2, 1, f"  {banner_msg}", curses.color_pair(5 if banner_err else 3))
        elif dirty:
            safe_addstr(
                stdscr,
                foot_y + 2,
                1,
                "  [未保存] 修改暂存于内存，执行 :w / :wq / :x 时校验并保存",
                curses.color_pair(4),
            )
        else:
            safe_addstr(
                stdscr,
                foot_y + 2,
                1,
                "  [就绪] 按 i 编辑，执行 :w / :wq / :x 校验并保存，:q 退出",
                curses.color_pair(3),
            )

        hint_y = foot_y + 3
        hint = (
            "  [j/k/↑/↓] 移动 [i/Enter] 编辑 [a] 新增SDK路径 [d] 删除/清除 "
            "[u/Ctrl+R] 撤销/重做 [U] 还原 [:w/:wq/:x/:q/:q!] [?] 帮助"
        )
        safe_addstr(stdscr, hint_y, 1, hint, curses.color_pair(4))
        stdscr.refresh()

        try:
            key = stdscr.get_wch()
        except KeyboardInterrupt:
            key = ":"

        banner_msg = ""
        banner_err = False

        if key in (curses.KEY_UP, "k") and rows:
            sel_row = (sel_row - 1) % len(rows)
        elif key in (curses.KEY_DOWN, "j") and rows:
            sel_row = (sel_row + 1) % len(rows)
        elif key == curses.KEY_PPAGE and rows:
            sel_row = max(0, sel_row - list_h)
        elif key == curses.KEY_NPAGE and rows:
            sel_row = min(len(rows) - 1, sel_row + list_h)
        elif key == curses.KEY_HOME and rows:
            sel_row = 0
        elif key == curses.KEY_END and rows:
            sel_row = len(rows) - 1
        elif key == "?":
            issues = validate_config(cfg)
            has_err = any(sev == "error" for sev, _, _ in issues)
            rows = build_config_rows(cfg, check_fs=True)
            help_lines = [
                "=== 配置校验结果 ===",
                *([f"[{sev.upper()}] {msg}" for sev, _, msg in issues] or ["当前无错误或警告。"]),
                "",
                "=== Vim 操作说明 ===",
                "j / k / ↑ / ↓ / PgUp / PgDn : 上下移动选中行",
                "i / Enter                   : 编辑当前配置项（theme/colors 支持左右切换，路径支持手输）",
                "a                           : 新增 SDK 搜索路径 (sdk_search_paths)",
                "d                           : 删除当前 SDK 搜索路径，或清除 default_sdk / jlink_path / colors 覆盖",
                "u / Ctrl+R                  : 单步撤销 / 重做",
                "U                           : 一键还原全部未保存修改（误按可按 u 恢复）",
                ":w / :wq / :x               : 校验后写入 ~/.mcx-cli/config.json（并支持保留/退出）",
                ":q / :q! / :e!              : 退出 / 强退 / 从磁盘重载",
            ]
            _show_message(stdscr, "MCX-CLI Config 帮助与校验详情", help_lines, is_error=has_err)
        elif key == "u":
            if not undo_stack:
                banner_msg = "已在最早更改处（无可撤销步骤）"
                banner_err = True
            else:
                redo_stack.append(_snapshot_config(cfg, sel_row))
                snap = undo_stack.pop()
                sel_row = _restore_config(cfg, snap)
                dirty = _config_state_key(cfg) != saved_key
                rows = build_config_rows(cfg, check_fs=False)
                _init_config_colors(cfg)
                banner_msg = f"已撤销（剩余 {len(undo_stack)} 步；Ctrl+R 重做）"
        elif key == "U":
            if not dirty:
                banner_msg = "当前已是最新已保存状态，无需还原"
            else:
                _push_undo()
                sel_row = _restore_config(cfg, saved_snap)
                dirty = False
                rows = build_config_rows(cfg, check_fs=False)
                _init_config_colors(cfg)
                banner_msg = "已一键还原全部未保存修改（误按可按 u 恢复）"
        elif key == "\x12":
            if not redo_stack:
                banner_msg = "已在最新更改处（无可重做步骤）"
                banner_err = True
            else:
                undo_stack.append(_snapshot_config(cfg, sel_row))
                snap = redo_stack.pop()
                sel_row = _restore_config(cfg, snap)
                dirty = _config_state_key(cfg) != saved_key
                rows = build_config_rows(cfg, check_fs=False)
                _init_config_colors(cfg)
                banner_msg = f"已重做（剩余 {len(redo_stack)} 步）"
        elif key in ("i", "I", "\n", "\r", curses.KEY_ENTER) and rows:
            target_row = rows[sel_row]
            pre_snap = _snapshot_config(cfg, sel_row)
            choices = _row_choices(target_row)
            if choices is not None:
                chosen = _select_choice_inline(stdscr, target_row.label, choices, target_row.value)
                if chosen is None:
                    banner_msg = "已放弃本次修改"
                    continue
                raw_val = chosen
            else:
                init_val = "" if (target_row.kind == "opt_path" and target_row.value == "(auto)") else target_row.value
                raw_opt = _edit_text_inline(stdscr, sel_screen_y, target_row, init_val, hint_y)
                if raw_opt is None:
                    banner_msg = "已放弃本次修改"
                    continue
                raw_val = raw_opt
            changed, msg = apply_config_edit(cfg, target_row, raw_val)
            if changed:
                undo_stack.append(pre_snap)
                redo_stack.clear()
                dirty = _config_state_key(cfg) != saved_key
                rows = build_config_rows(cfg, check_fs=False)
                _init_config_colors(cfg)
                banner_msg = msg
            elif msg:
                banner_msg = msg
                banner_err = True
        elif key in ("a", "A"):
            new_path_str = _prompt_line(
                stdscr,
                "  [新增 SDK 搜索路径] > ",
                initial="",
                hint_text="  支持 /mnt/d/... 或 D:\\... | [Enter] 确认新增 [ESC] 取消",
            )
            if new_path_str is None:
                continue
            pre_snap = _snapshot_config(cfg, sel_row)
            changed, msg = add_sdk_search_path(cfg, new_path_str)
            if changed:
                undo_stack.append(pre_snap)
                redo_stack.clear()
                dirty = _config_state_key(cfg) != saved_key
                rows = build_config_rows(cfg, check_fs=False)
                last_path_idx = max(
                    (i for i, r in enumerate(rows) if r.kind == "path_item"),
                    default=sel_row,
                )
                sel_row = last_path_idx
                banner_msg = msg
            else:
                banner_msg = msg
                banner_err = True
        elif key in ("d", "D") and rows:
            target_row = rows[sel_row]
            pre_snap = _snapshot_config(cfg, sel_row)
            changed, msg = delete_or_clear_row(cfg, target_row)
            if changed:
                undo_stack.append(pre_snap)
                redo_stack.clear()
                dirty = _config_state_key(cfg) != saved_key
                rows = build_config_rows(cfg, check_fs=False)
                _init_config_colors(cfg)
                banner_msg = msg
            else:
                banner_msg = msg
                banner_err = True
        elif key == ":":
            raw_cmd = _prompt_line(
                stdscr,
                " :",
                initial="",
                hint_text="  命令: :w 保存 | :wq/:x 保存退出 | :q 退出 | :q! 强退 | :e! 重载 | [ESC] 取消",
                color_pair_id=4,
            )
            if raw_cmd is None:
                continue
            is_x_cmd = raw_cmd.strip().lstrip(":").strip() == "x"
            action, arg = parse_config_ex_command(raw_cmd)
            if action == "noop":
                continue
            if action == "error":
                banner_msg = arg
                banner_err = True
            elif action == "save":
                ok, msg = _save_config_with_feedback(stdscr, cfg, config_file)
                banner_msg = msg
                banner_err = not ok
                if ok:
                    saved_snap = _snapshot_config(cfg, sel_row)
                    saved_key = _config_state_key(cfg)
                    dirty = False
                    rows = build_config_rows(cfg, check_fs=True)
            elif action == "save_quit":
                if is_x_cmd and not dirty and config_file.is_file():
                    return 0
                ok, msg = _save_config_with_feedback(stdscr, cfg, config_file)
                if ok:
                    if exit_notes is not None:
                        exit_notes.append(f">>> {msg}")
                    return 0
                banner_msg = msg
                banner_err = True
            elif action == "quit":
                if dirty:
                    banner_msg = "有未保存修改（用 :wq/:x 保存退出，或 :q! 放弃修改退出）"
                    banner_err = True
                    continue
                return 0
            elif action == "quit_force":
                return 0
            elif action == "reload":
                cfg = load_config(config_file=config_file)
                sel_row = 0
                saved_snap = _snapshot_config(cfg, sel_row)
                saved_key = _config_state_key(cfg)
                dirty = False
                rows = build_config_rows(cfg, check_fs=False)
                undo_stack.clear()
                redo_stack.clear()
                _init_config_colors(cfg)
                banner_msg = "已从磁盘重载配置文件"


def _print_config_text_summary(cfg: AppConfig, config_file: Path) -> None:
    sdks = discover_sdks(cfg)
    status = "已加载" if cfg.from_file and config_file.is_file() else "未初始化 (使用内置默认)"
    print("=" * 72)
    print(f"MCX-CLI 配置状态 ({status})")
    print(f"  配置文件 : {config_file}")
    print(f"  默认 -j  : -j{cfg.default_jobs}")
    print(f"  TUI 主题 : {cfg.theme}{' (含自定义 colors)' if cfg.colors else ''}")
    print(f"  例程简介 : 底部预留 {cfg.example_detail_lines} 行")
    print(f"  J-Link   : {cfg.jlink_path if cfg.jlink_path else '未配置 (自动探测)'}")
    print(f"  默认 SDK : {cfg.default_sdk if cfg.default_sdk else '未指定 (自动选择首个可用 SDK)'}")
    print("  搜索路径 :")
    for p in cfg.sdk_search_paths:
        tag = "存在" if p.is_dir() else "不存在"
        print(f"    - {p} [{tag}]")
    print(f"  已发现 SDK ({len(sdks)}):")
    if not sdks:
        print("    (无)")
    else:
        for i, s in enumerate(sdks, 1):
            mark = " [DEFAULT]" if s.is_default else ""
            print(f"    {i}. {s.name}{mark} | {s.version} | boards={s.board_count} | {s.path}")
    print("=" * 72)


def cmd_config(
    config_file: Optional[Path] = None,
    show_only: bool = False,
    path_only: bool = False,
) -> int:
    """View or interactively edit ~/.mcx-cli/config.json in a Vim-style TUI."""
    target_file = config_file if config_file is not None else CONFIG_FILE
    if path_only:
        print(target_file)
        return 0

    cfg = _clone_config(load_config(config_file=target_file))
    if show_only or not sys.stdin.isatty():
        _print_config_text_summary(cfg, target_file)
        return 0

    if "ESCDELAY" not in os.environ:
        os.environ["ESCDELAY"] = "25"
    exit_notes: List[str] = []
    rc = curses.wrapper(_run_config_tui, cfg, target_file, exit_notes)
    for note in exit_notes:
        print(note)
    return rc
