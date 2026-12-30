#!/usr/bin/env python3
"""mcx-cli: Interactive NXP MCUXpresso SDK project browser, exporter, and project command router."""

import argparse
import curses
import locale
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Optional, Tuple

from mcx_cli.config import load_config as _load_config, save_config as _save_config
from mcx_cli.config_tui import cmd_config
from mcx_cli.exporter import (
    detect_artifact_names,
    detect_board_device_id,
    enhance_standalone_scripts,
    execute_export,
    format_export_command,
    get_west_version,
    init_git_repo,
    run_west_api,
    write_build_scripts_for_repo_or_freestanding,
    write_default_gitignore,
    write_help_md,
    write_help_script,
    write_vscode_compat_files,
)
from mcx_cli.mem_tui import cmd_mem
from mcx_cli.models import (
    CONFIG_DIR,
    CONFIG_FILE,
    DEFAULT_EXAMPLE_DETAIL_LINES,
    DEFAULT_JOBS,
    DEFAULT_SDK_PATH,
    DEFAULT_THEME,
    EXPORT_TYPE_SUFFIX,
    FALLBACK_CACHE_DIR,
    INDEX_FILENAME,
    INDEX_SCHEMA_VERSION,
    MAX_EXAMPLE_DETAIL_LINES,
    MIN_EXAMPLE_DETAIL_LINES,
    SDKS_ROOT_PATH,
    THEME_DESCRIPTIONS,
    THEME_PRESETS,
    VALID_COLOR_KEYS,
    VALID_COLOR_NAMES,
    VALID_THEMES,
    AppConfig,
    ExampleInfo,
    ExportPlan,
    SdkInfo,
    default_export_dir,
)
from mcx_cli.ops import (
    cmd_bin,
    cmd_build,
    cmd_clean,
    cmd_flash,
    cmd_info,
    cmd_jlink,
    cmd_set_sdk,
    cmd_size,
)
from mcx_cli.project import ProjectMeta, load_project_meta, migrate_project_dir, write_project_meta
from mcx_cli.sdk_index import (
    _existing_db_path,
    build_sdk_sqlite_index,
    discover_build_configs,
    discover_sdks,
    filter_items,
    fuzzy_score,
    list_boards_in_sdk,
    parse_mcux_version,
    scan_examples_for_board,
)
from mcx_cli.toolchain import (
    build_tool_env,
    detect_armgcc_dir,
    detect_preferred_ruby_bin,
    find_jlink_executable,
    resolve_jlink,
)
from mcx_cli.utils import IS_WINDOWS, is_wsl, normalize_user_path, wsl_to_win_path
from mcx_cli.wizard_tui import (
    _enable_win_ansi,
    format_theme_preview,
    init_colors,
    resolve_theme_spec,
    run_tui_wizard,
    tui_select_theme,
)


def load_config(config_file: Optional[Path] = None) -> AppConfig:
    return _load_config(config_file if config_file is not None else CONFIG_FILE)


def save_config(cfg: AppConfig, config_file: Optional[Path] = None) -> Path:
    return _save_config(cfg, config_file if config_file is not None else CONFIG_FILE)

def _split_path_inputs(text: str) -> List[str]:
    return [part.strip() for part in re.split(r"[,;]+", text) if part.strip()]


def _print_config_summary(cfg: AppConfig, sdks: List[SdkInfo]) -> None:
    status = "已加载" if CONFIG_FILE.is_file() else "未初始化 (使用内置默认)"
    print("=" * 72)
    print(f"MCX-CLI 配置状态 ({status})")
    print(f"  配置文件 : {CONFIG_FILE}")
    print(f"  默认 -j  : -j{cfg.default_jobs}")
    print(f"  TUI 主题 : {cfg.theme}{' (含自定义 colors)' if cfg.colors else ''}")
    print(f"  例程简介 : 底部预留 {cfg.example_detail_lines} 行")
    print(f"  J-Link   : {cfg.jlink_path if cfg.jlink_path else '未配置 (优先使用系统 PATH 中的 JLink)'}")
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


def run_init(
    sdk_dirs: Optional[List[str]] = None,
    default_sdk: Optional[str] = None,
    jobs: Optional[int] = None,
    theme: Optional[str] = None,
    example_detail_lines: Optional[int] = None,
    jlink_path: Optional[str] = None,
    show_only: bool = False,
) -> int:
    cur_cfg = load_config()
    if show_only:
        sdks = discover_sdks(cur_cfg)
        _print_config_summary(cur_cfg, sdks)
        return 0

    def _dedup_paths(raw_list: List[str]) -> Tuple[List[Path], List[Path]]:
        valid: List[Path] = []
        missing: List[Path] = []
        seen = set()
        for raw in raw_list:
            p = normalize_user_path(raw)
            key = str(p)
            if key in seen:
                continue
            seen.add(key)
            if p.is_dir():
                valid.append(p)
            else:
                missing.append(p)
        return valid, missing

    has_explicit_option = any(
        opt is not None for opt in (default_sdk, jobs, theme, example_detail_lines, jlink_path)
    )

    # Non-interactive path via `mcx-cli init <dir1> ...` OR option-only `mcx-cli init --theme/-j/...`
    if sdk_dirs or has_explicit_option:
        if sdk_dirs:
            raw_items: List[str] = []
            for item in sdk_dirs:
                raw_items.extend(_split_path_inputs(item))
            valid_paths, missing_paths = _dedup_paths(raw_items)
            for mp in missing_paths:
                print(f"[警告] 目录不存在，已跳过: {mp}")
            if not valid_paths:
                print("[错误] 提供的 SDK 目录均不存在，未写入配置。")
                return 1
        else:
            valid_paths = list(cur_cfg.sdk_search_paths)

        if default_sdk is not None:
            if default_sdk.strip().lower() in ("", "clear", "none"):
                chosen_default: Optional[Path] = None
            else:
                chosen_default = normalize_user_path(default_sdk)
                if not chosen_default.is_dir():
                    print(f"[错误] 指定的默认 SDK 目录不存在: {chosen_default}")
                    return 1
                if all(str(p) != str(chosen_default) for p in valid_paths):
                    valid_paths.append(chosen_default)
        else:
            chosen_default = None if sdk_dirs else cur_cfg.default_sdk

        chosen_jobs = jobs if jobs is not None else cur_cfg.default_jobs
        chosen_theme = theme if theme in VALID_THEMES else cur_cfg.theme
        chosen_detail_lines = (
            example_detail_lines
            if example_detail_lines is not None
            else cur_cfg.example_detail_lines
        )
        if jlink_path is not None:
            chosen_jlink = (
                None
                if jlink_path.strip().lower() in ("", "clear", "none")
                else normalize_user_path(jlink_path)
            )
        else:
            chosen_jlink = cur_cfg.jlink_path
        temp_cfg = AppConfig(
            sdk_search_paths=valid_paths,
            default_sdk=chosen_default,
            default_jobs=max(1, chosen_jobs),
            theme=chosen_theme,
            colors=dict(cur_cfg.colors),
            example_detail_lines=chosen_detail_lines,
            jlink_path=chosen_jlink,
            from_file=True,
        )
        sdks = discover_sdks(temp_cfg)
        if chosen_default is None and sdk_dirs:
            def_item = next((s for s in sdks if s.is_default), None) or next((s for s in sdks if not s.is_legacy), None)
            if def_item is not None:
                temp_cfg.default_sdk = def_item.path
        save_config(temp_cfg)
        print(f"[完成] 已保存配置到 {CONFIG_FILE}")
        _print_config_summary(temp_cfg, sdks)
        return 0

    # Interactive mode (`mcx-cli init`)
    print("=" * 72)
    print("MCX-CLI 初始化向导 (配置将保存到 ~/.mcx-cli/config.json)")
    print("=" * 72)
    print("当前搜索目录:")
    for p in cur_cfg.sdk_search_paths:
        print(f"  - {p} [{'存在' if p.is_dir() else '不存在'}]")

    valid_paths: List[Path] = []
    while True:
        print("\n请输入 SDK 安装根目录或存放多个 SDK 的父目录（支持 /mnt/d/... 或 D:\\...）：")
        print("  - 可用逗号/分号分隔多个路径，也可逐行输入（空行结束）")
        print("  - 直接按 [Enter] 保留上方当前搜索目录")

        entered: List[str] = []
        while True:
            try:
                line = input("SDK 路径 > ").strip()
            except EOFError:
                line = ""
            if not line:
                break
            entered.extend(_split_path_inputs(line))

        if not entered:
            valid_paths = [p for p in cur_cfg.sdk_search_paths if p.is_dir()]
            if not valid_paths:
                print("[提示] 当前默认目录在磁盘上均不存在，请手动输入有效的 SDK 目录。")
                continue
            break

        valid_paths, missing_paths = _dedup_paths(entered)
        for mp in missing_paths:
            print(f"[警告] 目录不存在，已跳过: {mp}")
        if not valid_paths:
            print("[错误] 未匹配到任何存在的目录，请重新输入。")
            continue

        probe_cfg = AppConfig(sdk_search_paths=valid_paths, default_sdk=cur_cfg.default_sdk, default_jobs=cur_cfg.default_jobs)
        probe_sdks = discover_sdks(probe_cfg)
        if not probe_sdks:
            print("[警告] 在以下目录（深度<=2）中未识别到任何 MCUXpresso SDK:")
            for vp in valid_paths:
                print(f"  - {vp}")
            try:
                ans = input("输入 [r] 重新输入路径，或 [s] 仍然保存这些路径 [R/s] > ").strip().lower()
            except EOFError:
                ans = "r"
            if ans == "s":
                break
            continue
        break

    if jlink_path is not None:
        init_jlink = (
            None
            if jlink_path.strip().lower() in ("", "clear", "none")
            else normalize_user_path(jlink_path)
        )
    else:
        init_jlink = cur_cfg.jlink_path

    temp_cfg = AppConfig(
        sdk_search_paths=valid_paths,
        default_sdk=normalize_user_path(default_sdk) if default_sdk else cur_cfg.default_sdk,
        default_jobs=jobs if jobs is not None else cur_cfg.default_jobs,
        theme=theme if theme in VALID_THEMES else cur_cfg.theme,
        colors=dict(cur_cfg.colors),
        example_detail_lines=(
            example_detail_lines
            if example_detail_lines is not None
            else cur_cfg.example_detail_lines
        ),
        jlink_path=init_jlink,
        from_file=True,
    )
    sdks = discover_sdks(temp_cfg)

    print(f"\n扫描完成，共发现 {len(sdks)} 个 SDK:")
    for i, s in enumerate(sdks, 1):
        mark = " [CURRENT DEFAULT]" if s.is_default else ""
        print(f"  {i}. {s.name}{mark} | {s.version} | boards={s.board_count} | {s.path}")

    usable_sdks = [s for s in sdks if not s.is_legacy]
    if default_sdk:
        temp_cfg.default_sdk = normalize_user_path(default_sdk)
    elif len(usable_sdks) == 1:
        temp_cfg.default_sdk = usable_sdks[0].path
    elif len(usable_sdks) > 1:
        print("\n请选择默认 SDK（直接按 [Enter] 使用第 1 个）:")
        for i, s in enumerate(usable_sdks, 1):
            print(f"  {i}. {s.name} ({s.version}) - {s.path}")
        while True:
            try:
                pick = input(f"默认 SDK 编号 [1-{len(usable_sdks)}, 默认 1] > ").strip()
            except EOFError:
                pick = ""
            if not pick:
                temp_cfg.default_sdk = usable_sdks[0].path
                break
            if pick.isdigit() and 1 <= int(pick) <= len(usable_sdks):
                temp_cfg.default_sdk = usable_sdks[int(pick) - 1].path
                break
            print(f"[错误] 请输入 1 到 {len(usable_sdks)} 之间的编号。")

    if jobs is None:
        while True:
            try:
                j_in = input(f"\n默认并行编译/导出线程数 -j [默认 {temp_cfg.default_jobs}] > ").strip()
            except EOFError:
                j_in = ""
            if not j_in:
                break
            if j_in.isdigit() and int(j_in) >= 1:
                temp_cfg.default_jobs = int(j_in)
                break
            print("[错误] 请输入 >= 1 的整数。")

    if example_detail_lines is None:
        while True:
            try:
                d_in = input(
                    f"\n选择 Example 时底部预留简介行数 "
                    f"[{MIN_EXAMPLE_DETAIL_LINES}-{MAX_EXAMPLE_DETAIL_LINES}, 默认 {temp_cfg.example_detail_lines}] > "
                ).strip()
            except EOFError:
                d_in = ""
            if not d_in:
                break
            if d_in.isdigit() and MIN_EXAMPLE_DETAIL_LINES <= int(d_in) <= MAX_EXAMPLE_DETAIL_LINES:
                temp_cfg.example_detail_lines = int(d_in)
                break
            print(f"[错误] 请输入 {MIN_EXAMPLE_DETAIL_LINES} 到 {MAX_EXAMPLE_DETAIL_LINES} 之间的整数。")

    if jlink_path is None:
        cur_jl = str(temp_cfg.jlink_path) if temp_cfg.jlink_path else "未配置"
        try:
            jl_in = input(
                f"\nJ-Link 可执行文件或安装目录路径 [当前: {cur_jl}，直接 Enter 保留，输入 clear 清除] > "
            ).strip()
        except EOFError:
            jl_in = ""
        if jl_in.lower() in ("clear", "none"):
            temp_cfg.jlink_path = None
        elif jl_in:
            temp_cfg.jlink_path = normalize_user_path(jl_in)

    if theme is None:
        if sys.stdin.isatty() and sys.stdout.isatty():
            os.environ.setdefault("ESCDELAY", "25")
            picked_theme = curses.wrapper(tui_select_theme, temp_cfg.theme)
            if picked_theme is not None:
                temp_cfg.theme = picked_theme
            print(f"\n[已选主题] {temp_cfg.theme}")
        else:
            _enable_win_ansi()
            print(f"\n请选择默认 TUI 配色主题（直接按 [Enter] 保留当前 '{temp_cfg.theme}'）:")
            for i, t_name in enumerate(VALID_THEMES, 1):
                cur_tag = " [当前]" if t_name == temp_cfg.theme else ""
                print(f"  {i}. {t_name}{cur_tag} — {THEME_DESCRIPTIONS.get(t_name, '')}")
            print(f"\n当前主题预览 ({temp_cfg.theme}):")
            print(format_theme_preview(temp_cfg.theme))
            while True:
                try:
                    t_pick = input(
                        f"\nTUI 主题编号或名称 [1-{len(VALID_THEMES)}, 默认 {temp_cfg.theme}] > "
                    ).strip().lower()
                except EOFError:
                    t_pick = ""
                if not t_pick:
                    break
                if t_pick.isdigit() and 1 <= int(t_pick) <= len(VALID_THEMES):
                    temp_cfg.theme = VALID_THEMES[int(t_pick) - 1]
                    print(f"\n已切换主题预览 ({temp_cfg.theme}):")
                    print(format_theme_preview(temp_cfg.theme))
                    break
                if t_pick in VALID_THEMES:
                    temp_cfg.theme = t_pick
                    print(f"\n已切换主题预览 ({temp_cfg.theme}):")
                    print(format_theme_preview(temp_cfg.theme))
                    break
                print(f"[错误] 请输入 1 到 {len(VALID_THEMES)} 之间的编号，或输入 {' / '.join(VALID_THEMES)}。")

    sdks = discover_sdks(temp_cfg)
    save_config(temp_cfg)
    print(f"\n[完成] 配置已保存至: {CONFIG_FILE}")
    _print_config_summary(temp_cfg, sdks)
    print("后续可直接运行以下命令启动交互式工程导出:")
    print("  mcx-cli")
    return 0


def run_wizard(
    force_refresh: bool = False,
    initial_jobs: Optional[int] = None,
    cfg: Optional[AppConfig] = None,
    theme: Optional[str] = None,
) -> int:
    os.environ.setdefault("ESCDELAY", "25")
    locale.setlocale(locale.LC_ALL, "")

    cfg = cfg or load_config()
    sdks = discover_sdks(cfg)
    if not sdks:
        searched = ", ".join(str(p) for p in cfg.sdk_search_paths)
        print(f"[提示] 未在以下目录找到任何 SDK: {searched}")
        if sys.stdin.isatty():
            try:
                ans = input("是否立即运行 mcx-cli init 指定 SDK 安装路径? [Y/n] > ").strip().lower()
            except EOFError:
                ans = "n"
            if ans in ("", "y", "yes"):
                rc = run_init()
                if rc != 0:
                    return rc
                cfg = load_config()
                sdks = discover_sdks(cfg)
        if not sdks:
            print("请先运行以下命令配置 SDK 路径:")
            print("  mcx-cli init")
            return 1

    eff_jobs = initial_jobs if initial_jobs is not None else cfg.default_jobs
    eff_theme = theme if theme in VALID_THEMES else cfg.theme
    plan = curses.wrapper(
        run_tui_wizard,
        sdks,
        force_refresh,
        eff_jobs,
        eff_theme,
        cfg.colors,
        cfg.example_detail_lines,
    )
    if plan is None:
        print("已退出 mcx-cli。")
        return 0

    return _execute_export_with_summary(plan, cfg)

def _execute_export_with_summary(plan: ExportPlan, cfg: AppConfig) -> int:
    one_click_cmd = format_export_command(plan)
    print("\n>>> 一键导出指令:")
    print(f"  {one_click_cmd}\n")

    ok = execute_export(plan, jlink_path=cfg.jlink_path)
    if not ok:
        return 1

    cd_prefix = f'cd /d "{plan.out_dir}"' if IS_WINDOWS else f'cd "{plan.out_dir}"'
    help_cmd = f"{cd_prefix} && mcx-cli info"
    print("\n" + "=" * 72)
    print("导出成功！")
    print(f"  工程目录 : {plan.out_dir}")
    print(f"  工程配置 : {plan.out_dir / '.mcx-project.json'}")
    print(f"  帮助文档 : {plan.out_dir / 'help.md'}")
    if IS_WINDOWS and (
        shutil.which("arm-none-eabi-objcopy") is None
        or shutil.which("arm-none-eabi-size") is None
    ):
        detected_tc = detect_armgcc_dir()
        if detected_tc:
            tc_win = wsl_to_win_path(detected_tc, "\\")
            print("\n[提示] 当前终端 PATH 未包含 toolchain bin，如需手动转 .bin 或查看大小可临时设置:")
            if not os.environ.get("ARMGCC_DIR", "").strip():
                print(f'  PowerShell: $env:ARMGCC_DIR = "{tc_win}"; $env:PATH = "{tc_win}\\bin;$env:PATH"')
                print(f'  CMD       : set "ARMGCC_DIR={tc_win}" && set "PATH={tc_win}\\bin;%PATH%"')
            else:
                print(f'  PowerShell: $env:PATH = "{tc_win}\\bin;$env:PATH"')
                print(f'  CMD       : set "PATH={tc_win}\\bin;%PATH%"')
            print("  (也可直接运行 mcx-cli bin / mcx-cli size，命令会自动探测并临时注入)")
    print(f"\n快捷进入并查看编译/烧录说明:")
    print(f"  {help_cmd}")
    print("\n一键导出指令 (可直接复制复现):")
    print(f"  {one_click_cmd}")
    print("=" * 72)
    return 0


def run_export(
    board: str,
    example: str,
    sdk_arg: Optional[str] = None,
    core_id: Optional[str] = None,
    export_type: str = "standalone",
    build_config: Optional[str] = None,
    out_dir_arg: Optional[str] = None,
    jobs: Optional[int] = None,
    refresh: bool = False,
    force: bool = False,
    cfg: Optional[AppConfig] = None,
) -> int:
    """Non-interactive one-click export matching TUI selections."""
    cfg = cfg or load_config()
    eff_jobs = jobs if jobs is not None else cfg.default_jobs
    if eff_jobs < 1:
        print(f"[错误] 无效的并行线程数: {eff_jobs} (必须 >= 1)")
        return 1

    sdks = discover_sdks(cfg)
    chosen_sdk: Optional[SdkInfo] = None

    def _res_key(p: Path) -> str:
        try:
            return str(p.resolve())
        except OSError:
            return str(p)

    if sdk_arg:
        norm_sdk = normalize_user_path(sdk_arg)
        norm_key = _res_key(norm_sdk)
        chosen_sdk = (
            next((s for s in sdks if _res_key(s.path) == norm_key), None)
            or next((s for s in sdks if s.name == sdk_arg), None)
            or next((s for s in sdks if s.name.lower() == sdk_arg.lower()), None)
        )
        if chosen_sdk is None and norm_sdk.is_dir():
            direct_sdks = discover_sdks(AppConfig(sdk_search_paths=[norm_sdk], default_sdk=norm_sdk))
            if direct_sdks:
                chosen_sdk = direct_sdks[0]
        if chosen_sdk is None:
            print(f"[错误] 未找到匹配的 SDK: {sdk_arg}")
            return 1
    else:
        if not sdks:
            print("[错误] 未发现任何可用 SDK，请先运行 mcx-cli init 或通过 --sdk 指定路径。")
            return 1
        chosen_sdk = next((s for s in sdks if s.is_default), None) or sdks[0]

    chosen_board = (
        next((b for b in chosen_sdk.boards if b == board), None)
        or next((b for b in chosen_sdk.boards if b.lower() == board.lower()), None)
    )
    if chosen_board is None:
        print(f"[错误] SDK {chosen_sdk.name} 不支持 Board '{board}'。")
        return 1

    ex_list = scan_examples_for_board(chosen_sdk, chosen_board, force_refresh=refresh)
    candidates = [e for e in ex_list if not core_id or e.core_id.lower() == core_id.lower()]

    matches = (
        [e for e in candidates if e.rel_path == example]
        or [e for e in candidates if e.rel_path.lower() == example.lower()]
        or [e for e in candidates if e.name == example]
        or [e for e in candidates if e.name.lower() == example.lower()]
    )
    if not matches:
        core_hint = f" (core={core_id})" if core_id else ""
        print(f"[错误] 在 {chosen_sdk.name} ({chosen_board}) 中未找到 Example '{example}'{core_hint}。")
        return 1
    if len(matches) > 1:
        print(f"[错误] 匹配到多个 Example，请通过 --core 或完整路径精确指定:")
        for m in matches:
            print(f"  - {m.name} | core={m.core_id or 'single-core'} | {m.rel_path}")
        return 1

    chosen_ex = matches[0]
    avail_configs = discover_build_configs(chosen_sdk, chosen_board, chosen_ex)
    if build_config and build_config.strip():
        req_cfg = build_config.strip()
        matched_cfg = next((c for c in avail_configs if c == req_cfg), None) or next(
            (c for c in avail_configs if c.lower() == req_cfg.lower()), None
        )
        if matched_cfg is None:
            print(
                f"[错误] 例程 '{chosen_ex.name}' ({chosen_board}) 不支持构建配置 '{req_cfg}' "
                f"(可用配置: {', '.join(avail_configs)})。"
            )
            return 1
        eff_config = matched_cfg
    else:
        eff_config = "debug" if "debug" in avail_configs else avail_configs[0]
    out_dir = (
        normalize_user_path(out_dir_arg).resolve()
        if out_dir_arg
        else default_export_dir(chosen_board, chosen_ex, export_type).resolve()
    )
    if out_dir.exists():
        if not out_dir.is_dir():
            print(f"[错误] '{out_dir}' 已存在且不是目录，请修改 --out 路径。")
            return 1
        if any(out_dir.iterdir()) and not force:
            print(f"[错误] 目标目录已存在且非空: {out_dir}")
            print("       请更换 --out 路径，或添加 --force 覆盖/复用该目录。")
            return 1

    plan = ExportPlan(
        sdk=chosen_sdk,
        board=chosen_board,
        example=chosen_ex,
        export_type=export_type,
        out_dir=out_dir,
        jobs=eff_jobs,
        build_config=eff_config,
    )
    return _execute_export_with_summary(plan, cfg)


def run_self_check(jobs: Optional[int] = None, cfg: Optional[AppConfig] = None) -> int:
    cfg = cfg or load_config()
    eff_jobs = jobs if jobs is not None else cfg.default_jobs
    env = build_tool_env(eff_jobs)
    cfg_status = str(CONFIG_FILE) if cfg.from_file else f"{CONFIG_FILE} (未初始化，使用默认路径)"
    armgcc_val = env.get("ARMGCC_DIR")
    cmake_bin = shutil.which("cmake", path=env["PATH"])
    ninja_bin = shutil.which("ninja", path=env["PATH"])
    ruby_bin = shutil.which("ruby", path=env["PATH"])
    jlink_exe, _, _ = resolve_jlink(cfg.jlink_path)
    west_ver = get_west_version()

    print(f"Config   : {cfg_status}")
    print(f"Theme    : {cfg.theme}{' (custom colors)' if cfg.colors else ''}")
    print(f"SDK paths: {', '.join(str(p) for p in cfg.sdk_search_paths)}")
    print(f"CPU cores: {os.cpu_count()} | CMAKE_BUILD_PARALLEL_LEVEL={env['CMAKE_BUILD_PARALLEL_LEVEL']}")
    print(f"ARMGCC_DIR: {armgcc_val or 'NOT FOUND'}")
    if IS_WINDOWS and not armgcc_val:
        print("  [提示] MCUXpresso Installer 不会自动配置 ARMGCC_DIR，请手动设置为 Arm GNU Toolchain 解压路径。")
    print(f"cmake: {cmake_bin or 'NOT FOUND'}")
    print(f"ninja: {ninja_bin or 'NOT FOUND'}")
    print(f"ruby : {ruby_bin or 'NOT FOUND (optional unless exporting standalone)'}")
    print(f"jlink: {jlink_exe or 'NOT FOUND (optional unless running mcx-cli flash)'}")
    print(f"west : {west_ver or 'NOT FOUND'}")

    sdks = discover_sdks(cfg)
    print(f"Discovered {len(sdks)} SDKs:")
    for i, s in enumerate(sdks, 1):
        db = _existing_db_path(s)
        print(f"  {i}. {'[DEFAULT] ' if s.is_default else ''}{s.name} | {s.version} | boards={s.board_count} | sqlite={db if db else 'not-yet'}")

    bench_sdk = next((s for s in sdks if s.is_default and not s.is_legacy and s.boards), None) or next(
        (s for s in sdks if not s.is_legacy and s.boards), None
    )
    if bench_sdk:
        t0 = time.monotonic()
        exs1 = scan_examples_for_board(bench_sdk, bench_sdk.boards[0])
        t1 = time.monotonic()
        exs2 = scan_examples_for_board(bench_sdk, bench_sdk.boards[0])
        t2 = time.monotonic()
        print(
            f"SQLite index check ({bench_sdk.name}, board={bench_sdk.boards[0]}): "
            f"first={len(exs1)} in {(t1 - t0)*1000:.1f} ms, "
            f"cached={len(exs2)} in {(t2 - t1)*1000:.2f} ms, db={_existing_db_path(bench_sdk)}"
        )

    missing_core: List[str] = []
    if not armgcc_val:
        missing_core.append("ARMGCC_DIR")
    if not cmake_bin:
        missing_core.append("cmake")
    if not ninja_bin:
        missing_core.append("ninja")
    if not west_ver:
        missing_core.append("west")
    if missing_core:
        print(f"[自检未通过] 缺少核心编译依赖: {', '.join(missing_core)}", file=sys.stderr)
        return 1
    return 0


def _locate_setup_env_script() -> Optional[Path]:
    """Locate bundled setup_env.sh (wheel package) or repo scripts/setup_env.sh."""
    pkg_dir = Path(__file__).resolve().parent
    candidates = [
        pkg_dir / "scripts" / "setup_env.sh",
        pkg_dir.parent / "scripts" / "setup_env.sh",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def run_setup_env(extra_args: List[str]) -> int:
    """Invoke the bundled Linux/WSL2 toolchain setup script with pass-through arguments."""
    script_path = _locate_setup_env_script()
    if script_path is None:
        print("[错误] 未找到内置的 setup_env.sh 部署脚本。", file=sys.stderr)
        return 1

    if "--print-path" in extra_args:
        print(script_path)
        return 0

    if IS_WINDOWS:
        print("[提示] setup_env.sh 仅用于 Linux / WSL2 环境部署；Windows 请使用 NXP MCUXpresso Installer。")
        print(f"       脚本路径: {script_path}")
        return 1

    bash_bin = shutil.which("bash")
    cmd = [bash_bin, str(script_path), *extra_args] if bash_bin else ["/usr/bin/env", "bash", str(script_path), *extra_args]
    return subprocess.run(cmd).returncode


def main() -> int:
    if len(sys.argv) >= 2 and sys.argv[1] == "setup-env":
        return run_setup_env(sys.argv[2:])

    parser = argparse.ArgumentParser(
        prog="mcx-cli",
        description="NXP MCUXpresso SDK interactive example exporter for WSL2/Linux.",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="强制重建 SDK SQLite 索引缓存",
    )
    parser.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=None,
        help=f"默认并行编译/导出线程数 -j (未指定时读取 ~/.mcx-cli/config.json 或默认 {DEFAULT_JOBS})",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="检查环境工具版本、SDK 列表及 SQLite 索引耗时（不进入交互界面）",
    )
    parser.add_argument(
        "--theme",
        choices=VALID_THEMES,
        default=None,
        help=f"临时指定 TUI 配色主题 (可选: {', '.join(VALID_THEMES)}，默认读取配置或 {DEFAULT_THEME})",
    )

    subparsers = parser.add_subparsers(dest="command")
    init_parser = subparsers.add_parser(
        "init",
        help="初始化/修改 SDK 搜索路径与默认参数并保存到 ~/.mcx-cli/config.json",
    )
    init_parser.add_argument(
        "sdk_dirs",
        nargs="*",
        help="可选：直接指定一个或多个 SDK 目录 (支持 Linux /mnt/... 或 Windows D:\\... 路径)",
    )
    init_parser.add_argument(
        "--default-sdk",
        default=None,
        help="可选：指定默认 SDK 目录路径",
    )
    init_parser.add_argument(
        "-j",
        "--jobs",
        dest="init_jobs",
        type=int,
        default=None,
        help=f"设置写入配置的默认并行线程数 -j (默认: {DEFAULT_JOBS})",
    )
    init_parser.add_argument(
        "--show",
        action="store_true",
        help="查看当前 ~/.mcx-cli/config.json 配置及扫描结果",
    )
    init_parser.add_argument(
        "--theme",
        choices=VALID_THEMES,
        default=None,
        help=f"设置写入配置的默认 TUI 配色主题 (可选: {', '.join(VALID_THEMES)})",
    )
    init_parser.add_argument(
        "--example-detail-lines",
        type=int,
        default=None,
        help=(
            f"设置选择 Example 时底部预留的简介行数 "
            f"({MIN_EXAMPLE_DETAIL_LINES}~{MAX_EXAMPLE_DETAIL_LINES}, 默认: {DEFAULT_EXAMPLE_DETAIL_LINES})"
        ),
    )
    init_parser.add_argument(
        "--jlink-path",
        default=None,
        help='设置写入配置的 J-Link 可执行文件或安装目录路径 (输入 "" 或 clear 可清除)',
    )
    config_parser = subparsers.add_parser(
        "config",
        help="使用内置 Vim 风格 TUI 编辑 ~/.mcx-cli/config.json 配置",
    )
    config_parser.add_argument(
        "--show",
        action="store_true",
        help="非交互查看当前配置与扫描到的 SDK 列表",
    )
    config_parser.add_argument(
        "--path",
        action="store_true",
        help="打印 ~/.mcx-cli/config.json 配置文件路径",
    )
    subparsers.add_parser(
        "setup-env",
        add_help=False,
        help="运行内置 Linux/WSL2 一键工具链部署脚本 (支持 --dry-run / --help / --print-path 等)",
    )
    export_parser = subparsers.add_parser(
        "export",
        help="非交互一键导出指定 SDK / Board / Example 工程",
    )
    export_parser.add_argument(
        "--sdk",
        default=None,
        help="SDK 路径或目录名 (默认使用 config.json 中的 default_sdk)",
    )
    export_parser.add_argument(
        "-b",
        "--board",
        required=True,
        help="目标 Board 名称",
    )
    export_parser.add_argument(
        "-e",
        "--example",
        required=True,
        help="Example 相对路径 (如 examples/demo_apps/hello_world) 或名称",
    )
    export_parser.add_argument(
        "--core",
        default=None,
        help="可选：多核芯片的 core_id (如 cm33_core0)",
    )
    export_parser.add_argument(
        "-t",
        "--type",
        dest="export_type",
        choices=("repo", "freestanding", "standalone"),
        default="standalone",
        help="导出工程类型 (默认: standalone)",
    )
    export_parser.add_argument(
        "--config",
        default=None,
        help="可选：编译配置名称 (如 debug / release / flexspi_nor_debug，默认优先 debug)",
    )
    export_parser.add_argument(
        "-o",
        "--out",
        default=None,
        help="可选：导出目标目录 (默认: <当前目录>/<board>_<example>_<rp|fs|sta>)",
    )
    export_parser.add_argument(
        "-j",
        "--jobs",
        dest="export_jobs",
        type=int,
        default=None,
        help=f"编译/导出并行线程数 -j (默认读取 config.json 或 {DEFAULT_JOBS})",
    )
    export_parser.add_argument(
        "--refresh",
        action="store_true",
        help="强制重建 SDK SQLite 索引缓存",
    )
    export_parser.add_argument(
        "--force",
        action="store_true",
        help="允许覆盖/复用已存在的非空目标目录",
    )

    subparsers.add_parser(
        "info",
        help="查看当前导出工程全量帮助、编译与 J-Link 烧录指令（仅导出工程目录内可用）",
    )
    size_parser = subparsers.add_parser(
        "size",
        help="查看当前导出工程 ELF 的 Flash / RAM 占用（仅导出工程目录内可用）",
    )
    size_parser.add_argument(
        "-c",
        "--config",
        dest="op_config",
        default=None,
        help="可选：指定构建配置名称 (如 debug / release / flexspi_nor_debug)",
    )
    size_parser.add_argument(
        "--elf",
        default=None,
        help="可选：手动指定 ELF 文件路径",
    )
    bin_parser = subparsers.add_parser(
        "bin",
        help="将当前导出工程 ELF 转换为 BIN 文件（仅导出工程目录内可用）",
    )
    bin_parser.add_argument(
        "-c",
        "--config",
        dest="op_config",
        default=None,
        help="可选：指定构建配置名称 (如 debug / release / flexspi_nor_debug)",
    )
    bin_parser.add_argument(
        "--elf",
        default=None,
        help="可选：手动指定 ELF 文件路径",
    )
    jlink_parser = subparsers.add_parser(
        "jlink",
        help="生成/更新 flash.jlink 并打印 J-Link 调用指令（仅导出工程目录内可用）",
    )
    jlink_parser.add_argument(
        "-c",
        "--config",
        dest="op_config",
        default=None,
        help="可选：指定构建配置名称 (如 debug / release / flexspi_nor_debug)",
    )
    jlink_parser.add_argument(
        "--sn",
        default=None,
        help="指定 J-Link 序列号并保存到 .jlink_sn",
    )
    jlink_parser.add_argument(
        "--reset-sn",
        action="store_true",
        help="清除已绑定的 .jlink_sn",
    )
    jlink_parser.add_argument(
        "--elf",
        default=None,
        help="可选：手动指定 ELF 文件路径",
    )
    flash_parser = subparsers.add_parser(
        "flash",
        help="使用 J-Link 烧录当前导出工程 ELF（支持 S/N 自动绑定与回退）",
    )
    flash_parser.add_argument(
        "-c",
        "--config",
        dest="op_config",
        default=None,
        help="可选：指定构建配置名称 (如 debug / release / flexspi_nor_debug)",
    )
    flash_parser.add_argument(
        "--sn",
        default=None,
        help="指定 J-Link 序列号",
    )
    flash_parser.add_argument(
        "--reset-sn",
        action="store_true",
        help="清除已绑定的 .jlink_sn",
    )
    flash_parser.add_argument(
        "--elf",
        default=None,
        help="可选：手动指定 ELF 文件路径",
    )
    set_sdk_parser = subparsers.add_parser(
        "set-sdk",
        help="更换 repo / freestanding 导出工程绑定的 SDK 路径",
    )
    set_sdk_parser.add_argument(
        "sdk_path",
        help="新的 SDK 根目录或 mcuxsdk 目录路径",
    )
    build_parser = subparsers.add_parser(
        "build",
        help="编译当前工程（已有 build.ninja 时自动增量 ninja，加 -r/--reconfigure 强制重配 CMake）",
    )
    build_parser.add_argument(
        "build_type",
        nargs="?",
        default=None,
        help="编译配置名称 (如 debug / release / all / flexspi_nor_debug，默认使用导出配置)",
    )
    build_parser.add_argument(
        "-j",
        "--jobs",
        dest="build_jobs",
        type=int,
        default=None,
        help="可选：覆盖并行编译线程数 -j",
    )
    build_parser.add_argument(
        "-r",
        "--reconfigure",
        action="store_true",
        help="强制重新运行构建脚本 / CMake configure（跳过已有 build.ninja 的快速增量编译）",
    )
    subparsers.add_parser(
        "clean",
        help="清理当前导出工程的构建产物（仅导出工程目录内可用）",
    )
    mem_parser = subparsers.add_parser(
        "mem",
        help="查看/编辑当前导出工程的 Flash/RAM 内存布局 (.ld)，支持终端交互式表格编辑与校验",
    )
    mem_parser.add_argument(
        "ld_path",
        nargs="?",
        default=None,
        help="可选：手动指定 .ld 链接脚本路径（默认自动推导当前生效 .ld）",
    )
    mem_parser.add_argument(
        "--check",
        dest="mem_check",
        action="store_true",
        help="非交互输出当前 Flash/RAM 分区布局与合法性校验报告",
    )
    mem_parser.add_argument(
        "-f",
        "--file",
        dest="mem_file",
        default=None,
        help="可选：同位置参数，显式指定要查看或编辑的 .ld 文件路径",
    )
    migrate_parser = subparsers.add_parser(
        "migrate",
        help="为旧版 mcx-cli 导出的工程生成 .mcx-project.json，兼容新版所有工程子命令",
    )
    migrate_parser.add_argument(
        "project_dir",
        nargs="?",
        default=None,
        help="可选：要迁移的旧工程目录（默认当前目录）",
    )
    migrate_parser.add_argument(
        "--sdk",
        default=None,
        help="可选：手动指定当前机器的 SDK 根目录或 mcuxsdk 目录",
    )
    migrate_parser.add_argument(
        "--force",
        action="store_true",
        help="若已存在 .mcx-project.json，强制重新识别并覆写",
    )
    migrate_parser.add_argument(
        "--clean-legacy",
        action="store_true",
        help="迁移后顺便删除旧版 help.sh / help.bat 脚本",
    )

    args = parser.parse_args()

    if args.command == "migrate":
        cfg = load_config()
        target_dir = normalize_user_path(args.project_dir) if args.project_dir else Path.cwd()
        sdk_ovr = normalize_user_path(args.sdk) if args.sdk else None
        try:
            meta, created, removed = migrate_project_dir(
                target_dir,
                sdk_override=sdk_ovr,
                force=args.force,
                clean_legacy=args.clean_legacy,
                default_jobs=cfg.default_jobs,
            )
        except (FileNotFoundError, ValueError) as exc:
            print(f"[错误] {exc}", file=sys.stderr)
            return 1

        if not created:
            print(f"[提示] 工程已存在 {meta.root / '.mcx-project.json'}（如需重新生成请加 --force）。")
            return 0

        print(f">>> 已生成工程元数据: {meta.root / '.mcx-project.json'}")
        print(f"    SDK        : {meta.sdk_name or '-'} ({meta.sdk_version or '-'})")
        print(f"    SDK 路径   : {meta.sdk_path or '-'}")
        print(f"    Board/Core : {meta.board or '-'}{' / ' + meta.core_id if meta.core_id else ''}")
        print(f"    Example    : {meta.example_name or '-'} ({meta.example_rel_path or '-'})")
        print(f"    导出模式   : {meta.export_type} | 默认配置: {meta.default_build_config}")
        print(f"    ELF / JLink: {meta.elf_name or '-'} | {meta.jlink_device or '-'}")
        if removed:
            print(f">>> 已清理旧版脚本: {', '.join(p.name for p in removed)}")
        print("\n现在可直接在工程目录运行:")
        print("  mcx-cli info  |  mcx-cli mem  |  mcx-cli build  |  mcx-cli flash")
        return 0

    if args.command in ("info", "size", "bin", "jlink", "flash", "set-sdk", "build", "clean", "mem"):
        try:
            meta = load_project_meta()
        except (FileNotFoundError, ValueError) as exc:
            print(f"[错误] {exc}", file=sys.stderr)
            return 1
        cfg = load_config()
        if args.command == "info":
            return cmd_info(meta, config_jlink_path=cfg.jlink_path, armgcc_dir=detect_armgcc_dir())
        if args.command == "size":
            return cmd_size(
                meta,
                armgcc_dir=detect_armgcc_dir(),
                elf_arg=args.elf,
                build_config=args.op_config,
            )
        if args.command == "bin":
            return cmd_bin(
                meta,
                armgcc_dir=detect_armgcc_dir(),
                elf_arg=args.elf,
                build_config=args.op_config,
            )
        if args.command == "jlink":
            return cmd_jlink(
                meta,
                config_jlink_path=cfg.jlink_path,
                sn=args.sn,
                reset_sn=args.reset_sn,
                elf_arg=args.elf,
                build_config=args.op_config,
            )
        if args.command == "flash":
            return cmd_flash(
                meta,
                config_jlink_path=cfg.jlink_path,
                sn=args.sn,
                reset_sn=args.reset_sn,
                elf_arg=args.elf,
                build_config=args.op_config,
            )
        if args.command == "set-sdk":
            return cmd_set_sdk(meta, args.sdk_path, normalize_user_path)
        if args.command == "build":
            eff_build_jobs = args.build_jobs if args.build_jobs is not None else args.jobs
            return cmd_build(
                meta,
                build_type=args.build_type,
                jobs=eff_build_jobs,
                reconfigure=args.reconfigure,
                armgcc_dir=detect_armgcc_dir(),
            )
        if args.command == "mem":
            return cmd_mem(
                meta,
                check_only=args.mem_check,
                explicit_ld=args.mem_file or args.ld_path,
            )
        return cmd_clean(meta)

    if args.command == "init":
        init_jobs = args.init_jobs if args.init_jobs is not None else args.jobs
        if init_jobs is not None and init_jobs < 1:
            print(f"[错误] 无效的并行线程数: {init_jobs} (必须 >= 1)")
            return 1
        if args.example_detail_lines is not None and not (
            MIN_EXAMPLE_DETAIL_LINES <= args.example_detail_lines <= MAX_EXAMPLE_DETAIL_LINES
        ):
            print(
                f"[错误] 无效的 example 简介行数: {args.example_detail_lines} "
                f"(必须在 {MIN_EXAMPLE_DETAIL_LINES}~{MAX_EXAMPLE_DETAIL_LINES} 之间)"
            )
            return 1
        return run_init(
            sdk_dirs=args.sdk_dirs,
            default_sdk=args.default_sdk,
            jobs=init_jobs,
            theme=args.theme,
            example_detail_lines=args.example_detail_lines,
            jlink_path=args.jlink_path,
            show_only=args.show,
        )

    if args.command == "config":
        return cmd_config(config_file=CONFIG_FILE, show_only=args.show, path_only=args.path)

    if args.command == "export":
        export_jobs = args.export_jobs if args.export_jobs is not None else args.jobs
        return run_export(
            board=args.board,
            example=args.example,
            sdk_arg=args.sdk,
            core_id=args.core,
            export_type=args.export_type,
            build_config=args.config,
            out_dir_arg=args.out,
            jobs=export_jobs,
            refresh=args.refresh,
            force=args.force,
        )

    cfg = load_config()
    eff_jobs = args.jobs if args.jobs is not None else cfg.default_jobs
    if eff_jobs < 1:
        print(f"[错误] 无效的并行线程数: {eff_jobs} (必须 >= 1)")
        return 1

    if args.check:
        return run_self_check(jobs=eff_jobs, cfg=cfg)
    return run_wizard(force_refresh=args.refresh, initial_jobs=eff_jobs, cfg=cfg, theme=args.theme)


if __name__ == "__main__":
    sys.exit(main())
