"""Cross-platform project operations (info, size, bin, jlink, flash, set-sdk, build, clean)."""

import codecs
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from mcx_cli.project import (
    PROJECT_META_FILENAME,
    ProjectMeta,
    clean_project_build_dirs,
    resolve_sdk_paths,
    update_build_scripts_sdk,
    update_ide_configs_sdk,
    write_project_meta,
)
from mcx_cli.toolchain import build_tool_env, resolve_jlink
from mcx_cli.utils import IS_WINDOWS, is_wsl, wsl_to_win_path


def _build_tool_env(armgcc_dir: Optional[Path]) -> Dict[str, str]:
    return build_tool_env(armgcc_dir=armgcc_dir)


def _effective_build_config(meta: ProjectMeta, build_config: Optional[str] = None) -> str:
    cfg = (build_config or meta.default_build_config or "debug").strip()
    return cfg or "debug"


def _default_elf_path(meta: ProjectMeta, build_config: Optional[str] = None) -> Path:
    if meta.export_type == "standalone":
        return meta.root / meta.elf_name
    cfg = _effective_build_config(meta, build_config)
    return meta.root / f"build_{cfg}" / meta.elf_name


def _default_bin_path(meta: ProjectMeta, build_config: Optional[str] = None) -> Path:
    if meta.export_type == "standalone":
        return meta.root / meta.bin_name
    cfg = _effective_build_config(meta, build_config)
    return meta.root / f"build_{cfg}" / meta.bin_name


def find_elf(
    meta: ProjectMeta,
    explicit_elf: Optional[str] = None,
    build_config: Optional[str] = None,
) -> Path:
    """Locate the target ELF binary inside the exported project."""
    if explicit_elf:
        cand = Path(explicit_elf).expanduser()
        if cand.is_file():
            return cand.resolve()
        rel_cand = meta.root / explicit_elf
        if rel_cand.is_file():
            return rel_cand.resolve()
        raise FileNotFoundError(f"指定的 ELF 文件不存在: {explicit_elf}")

    if build_config is not None and build_config.strip():
        cfg = build_config.strip()
        if meta.export_type == "standalone":
            sta_elf = _default_elf_path(meta, cfg)
            if meta.elf_name and sta_elf.is_file():
                return sta_elf
            sta_matches = sorted(meta.root.glob("*.elf"), key=lambda p: p.stat().st_mtime, reverse=True)
            if sta_matches:
                return sta_matches[0]
            raise FileNotFoundError(f"未找到 ELF 文件，请先执行 mcx-cli build {cfg} 编译。")

        cfg_dirs = [meta.root / f"build_{cfg}", meta.root / cfg]
        for cdir in cfg_dirs:
            if not cdir.is_dir():
                continue
            if meta.elf_name and (cdir / meta.elf_name).is_file():
                return cdir / meta.elf_name
            matches = sorted(cdir.glob("*.elf"), key=lambda p: p.stat().st_mtime, reverse=True)
            if matches:
                return matches[0]
        raise FileNotFoundError(
            f"未找到配置 '{cfg}' 的 ELF 文件 (预期目录: build_{cfg})，请先执行 mcx-cli build {cfg}。"
        )

    default_elf = _default_elf_path(meta)
    if meta.export_type == "standalone" and meta.elf_name and default_elf.is_file():
        return default_elf

    search_dirs: List[Path] = []
    seen_dirs = set()

    def _add_dir(d: Path) -> None:
        if d not in seen_dirs and d.is_dir():
            seen_dirs.add(d)
            search_dirs.append(d)

    eff_cfg = _effective_build_config(meta)
    _add_dir(meta.root / f"build_{eff_cfg}")
    _add_dir(meta.root / eff_cfg)
    if meta.root.is_dir():
        for entry in sorted(meta.root.iterdir()):
            if entry.is_dir() and entry.name.startswith("build_"):
                _add_dir(entry)
    for fallback_name in ("build_debug", "debug", "build_release", "release", "build"):
        _add_dir(meta.root / fallback_name)
    _add_dir(meta.root)

    candidates: List[Path] = []
    seen = set()
    for sdir in search_dirs:
        for match in sdir.glob("*.elf"):
            if match.is_file() and match not in seen:
                seen.add(match)
                candidates.append(match)
    if not candidates:
        for match in meta.root.rglob("*.elf"):
            if match.is_file() and match not in seen:
                seen.add(match)
                candidates.append(match)

    if not candidates:
        raise FileNotFoundError("未找到 ELF 文件，请先执行 mcx-cli build 编译。")

    named = [p for p in candidates if meta.elf_name and p.name == meta.elf_name]
    pool = named if named else candidates
    pool.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    chosen = pool[0]

    if len(pool) > 1 and default_elf.is_file() and chosen.resolve() != default_elf.resolve():
        try:
            rel_chosen = chosen.relative_to(meta.root)
        except ValueError:
            rel_chosen = chosen
        print(
            f"[提示] 检测到多个构建配置产物，已自动选用最新编译的 {rel_chosen} "
            "(可通过 -c/--config 或 --elf 指定)。",
            file=sys.stderr,
        )
    return chosen


def _load_jlink_sn(meta: ProjectMeta, explicit_sn: Optional[str], reset_sn: bool) -> Tuple[str, bool, bool]:
    sn_file = meta.root / ".jlink_sn"
    if reset_sn:
        sn_file.unlink(missing_ok=True)
    if explicit_sn is not None and explicit_sn.strip():
        return explicit_sn.strip(), True, False
    if not reset_sn:
        env_sn = os.environ.get("JLINK_SN", "").strip()
        if env_sn:
            return env_sn, False, False
        if sn_file.is_file():
            try:
                saved = re.sub(r"\s+", "", sn_file.read_text(encoding="utf-8", errors="ignore"))
                if saved:
                    return saved, False, True
            except OSError:
                pass
    return "", False, False


def _save_jlink_sn(meta: ProjectMeta, sn: str) -> None:
    if not sn:
        return
    sn_file = meta.root / ".jlink_sn"
    prev = ""
    if sn_file.is_file():
        try:
            prev = re.sub(r"\s+", "", sn_file.read_text(encoding="utf-8", errors="ignore"))
        except OSError:
            pass
    if prev != sn:
        sn_file.write_text(f"{sn}\n", encoding="utf-8")
        print(f">>> 已保存 J-Link 序列号到 {sn_file}: {sn} (下次将自动使用 -SelectEmuBySN {sn})")


def generate_jlink_script(meta: ProjectMeta, elf_path: Path, is_win_exe: bool) -> Tuple[Path, str]:
    """Generate flash.jlink for the resolved ELF and return (script_path, command_file_arg)."""
    script_path = meta.root / "flash.jlink"
    load_target = wsl_to_win_path(elf_path, "\\") if is_win_exe else str(elf_path)
    cmd_arg = wsl_to_win_path(script_path, "\\") if is_win_exe else str(script_path)
    newline = "\r\n" if is_win_exe else "\n"
    lines = [
        "r",
        "h",
        f'loadfile "{load_target}"',
        "r",
        "g",
        "q",
    ]
    with script_path.open("w", encoding="utf-8", newline=newline) as f:
        f.write("\n".join(lines) + "\n")
    return script_path, cmd_arg


def _build_jlink_args(meta: ProjectMeta, sn: str, script_arg: str) -> List[str]:
    args = [
        "-device",
        meta.jlink_device,
        "-if",
        meta.jlink_interface or "SWD",
        "-speed",
        str(meta.jlink_speed or 4000),
        "-autoconnect",
        "1",
    ]
    if sn:
        args.extend(["-SelectEmuBySN", sn, "-NoGui", "1"])
    args.extend(["-ExitOnError", "1", "-CommandFile", script_arg])
    return args


def _format_cmd_display(cmd_head: str, args: List[str], is_win_exe: bool) -> str:
    if IS_WINDOWS:
        formatted = []
        for a in args:
            formatted.append(f'"{a}"' if (" " in a or "\\" in a) else a)
        return f"{cmd_head} {' '.join(formatted)}"
    return f"{cmd_head} {' '.join(shlex.quote(a) for a in args)}"


def _require_tool(tool_name: str, env: Dict[str, str]) -> str:
    exe = f"{tool_name}.exe" if IS_WINDOWS else tool_name
    found = shutil.which(exe, path=env["PATH"]) or shutil.which(tool_name, path=env["PATH"])
    if not found:
        hint = " 请确认 %ARMGCC_DIR%\\bin 或 mcx-cli 环境已正确安装。"
        raise FileNotFoundError(f"未找到命令: {exe}。{hint}")
    return found


def _available_build_targets(meta: ProjectMeta, win: bool) -> List[str]:
    """Return available build_<target>.sh/.bat names ordered cleanly."""
    ext = ".bat" if win else ".sh"
    targets: List[str] = []
    seen = set()
    for t in ("debug", "release", "all"):
        if (meta.root / f"build_{t}{ext}").is_file():
            targets.append(t)
            seen.add(t)
    for p in sorted(meta.root.glob(f"build_*{ext}")):
        name = p.stem[len("build_") :]
        if name and name not in seen:
            targets.append(name)
            seen.add(name)
    return targets


def cmd_info(
    meta: ProjectMeta,
    config_jlink_path: Optional[Path] = None,
    armgcc_dir: Optional[Path] = None,
) -> int:
    """Display full live project info, build methods, and J-Link commands."""
    win = IS_WINDOWS
    wsl = is_wsl()
    _, jlink_disp, is_win_exe = resolve_jlink(config_jlink_path)
    avail_targets = _available_build_targets(meta, win)
    build_usage = "|".join(avail_targets) if avail_targets else "debug|release"

    rel_elf = _default_elf_path(meta)
    rel_bin = _default_bin_path(meta)

    sdk_disp = wsl_to_win_path(Path(meta.sdk_path), "\\") if win and meta.sdk_path else meta.sdk_path
    root_disp = wsl_to_win_path(meta.root, "\\") if win else str(meta.root)
    elf_disp = wsl_to_win_path(rel_elf, "\\") if win else str(rel_elf)
    bin_disp = wsl_to_win_path(rel_bin, "\\") if win else str(rel_bin)
    core_note = f" (core_id={meta.core_id})" if meta.core_id else ""

    lines = [
        "=" * 72,
        f"  MCX-CLI 工程使用说明 ({meta.example_name})",
        "=" * 72,
        "  快捷子命令 (在导出工程目录内运行):",
        "    mcx-cli info                                # 显示本说明",
        "    mcx-cli size  [-c <cfg>] [--elf <path>]     # 查看当前编译产物 Flash / RAM 占用",
        "    mcx-cli bin   [-c <cfg>] [--elf <path>]     # 将当前 ELF 转换为 BIN 文件",
    ]
    if meta.jlink_device:
        lines.extend(
            [
                "    mcx-cli jlink [-c <cfg>] [--sn <SN>|--reset-sn] # 生成 flash.jlink 并显示调用命令",
                "    mcx-cli flash [-c <cfg>] [--sn <SN>|--reset-sn] # 烧录当前 ELF (首次成功后保存 S/N)",
            ]
        )
    if meta.export_type != "standalone":
        lines.append("    mcx-cli set-sdk <SDK_PATH>         # 更换工程绑定的 SDK 路径")
    lines.extend(
        [
            f"    mcx-cli build [{build_usage}] [-j N] [-r|--reconfigure] # 智能编译 (改 .ld 后加 -r 生效)",
            "    mcx-cli mem [--check]              # 终端交互编辑 .ld (hjkl/方向键, i+ESC, u/U, :w/:wq/:x/:q/:q!)",
            "    mcx-cli clean                      # 清理构建产物",
            "",
            "[1] 工程信息:",
            f"  元数据     : {meta.root / PROJECT_META_FILENAME}",
            f"  SDK        : {meta.sdk_name} ({meta.sdk_version})",
            f"  SDK 路径   : {sdk_disp}",
            f"  Board      : {meta.board}{core_note}",
            f"  Example    : {meta.example_name} ({meta.example_rel_path})",
            f"  导出模式   : {meta.export_type}",
            f"  默认配置   : {meta.default_build_config or 'debug'}",
            f"  工程目录   : {root_disp}",
            f"  预期 ELF   : {elf_disp}",
            f"  预期 BIN   : {bin_disp}",
            "",
            "[2] 编译方法:",
        ]
    )
    ext = ".bat" if win else ".sh"
    prefix = "" if win else "./"
    targets_to_show = avail_targets or ["debug"]
    target_desc = {
        "debug": f"编译 Debug (默认 -j{meta.default_jobs})",
        "release": "编译 Release",
        "all": "编译全部目标",
    }
    for t in targets_to_show:
        script_call = f"{prefix}build_{t}{ext}"
        desc = target_desc.get(t, f"编译 {t}")
        lines.append(f"  {script_call:<26} # {desc}")
        if t == "debug":
            lines.append(f"  {prefix}build_debug{ext} -j 12".ljust(28) + "# 临时覆盖并行线程数")
    lines.append(f"  {prefix}clean{ext}".ljust(28) + "# 清理构建产物")
    lines.append("  也可直接运行: mcx-cli build / mcx-cli clean")
    if armgcc_dir:
        tc_disp = wsl_to_win_path(armgcc_dir, "\\") if win else str(armgcc_dir)
        lines.append(f"  探测工具链 : {tc_disp}")

    lines.append("")
    if meta.jlink_device:
        script_target = meta.root / "flash.jlink"
        script_arg = wsl_to_win_path(script_target, "\\") if is_win_exe else str(script_target)
        args = _build_jlink_args(meta, "", script_arg)
        env_tag = "WSL2 -> Windows JLink.exe" if (wsl and is_win_exe) else ("Windows" if win else "Linux")
        lines.extend(
            [
                f"[3] J-Link 烧录 ({env_tag} | 设备: {meta.jlink_device}):",
                f"  {_format_cmd_display(jlink_disp, args, is_win_exe)}",
                "  一键烧录: mcx-cli flash (生成脚本: mcx-cli jlink)",
            ]
        )
    else:
        lines.append("[3] 未确认 J-Link 目标设备，已停用 jlink / flash 子命令。")

    if meta.notes:
        lines.append("")
        lines.append("[4] 补充说明与文档:")
        for note in meta.notes:
            lines.append(f"  {note}")
    lines.append("=" * 72)
    print("\n".join(lines))
    return 0


def cmd_size(
    meta: ProjectMeta,
    armgcc_dir: Optional[Path] = None,
    elf_arg: Optional[str] = None,
    build_config: Optional[str] = None,
) -> int:
    """Display Flash/RAM usage summary and section details for the project ELF."""
    env = _build_tool_env(armgcc_dir)
    try:
        elf = find_elf(meta, elf_arg, build_config=build_config)
        size_bin = _require_tool("arm-none-eabi-size", env)
    except FileNotFoundError as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1

    print(f">>> ELF: {elf}")
    print("--- Summary (Flash ≈ text + data, RAM ≈ data + bss) ---")
    r1 = subprocess.run([size_bin, "-B", str(elf)], env=env)
    if r1.returncode != 0:
        return r1.returncode
    print("--- Sections (-A -x) ---")
    r2 = subprocess.run([size_bin, "-A", "-x", str(elf)], env=env)
    return r2.returncode


def cmd_bin(
    meta: ProjectMeta,
    armgcc_dir: Optional[Path] = None,
    elf_arg: Optional[str] = None,
    build_config: Optional[str] = None,
) -> int:
    """Convert the project ELF binary into a raw .bin image."""
    env = _build_tool_env(armgcc_dir)
    try:
        elf = find_elf(meta, elf_arg, build_config=build_config)
        objcopy_bin = _require_tool("arm-none-eabi-objcopy", env)
    except FileNotFoundError as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1

    if meta.bin_name and meta.elf_name and elf.name == meta.elf_name:
        out_bin = elf.parent / meta.bin_name
    else:
        out_bin = elf.with_suffix(".bin")
    res = subprocess.run([objcopy_bin, "-O", "binary", str(elf), str(out_bin)], env=env)
    if res.returncode != 0:
        return res.returncode
    size_bytes = out_bin.stat().st_size
    print(f">>> 已生成 BIN: {out_bin} ({size_bytes} bytes)")
    return 0


def cmd_jlink(
    meta: ProjectMeta,
    config_jlink_path: Optional[Path] = None,
    sn: Optional[str] = None,
    reset_sn: bool = False,
    elf_arg: Optional[str] = None,
    build_config: Optional[str] = None,
) -> int:
    """Generate/update flash.jlink and display the J-Link Commander invocation."""
    if not meta.jlink_device:
        print("[错误] 当前工程未确认 J-Link 目标设备，无法生成 flash.jlink。", file=sys.stderr)
        return 1

    try:
        elf = find_elf(meta, elf_arg, build_config=build_config)
    except FileNotFoundError as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1

    sn_val, explicit_sn, _ = _load_jlink_sn(meta, sn, reset_sn)
    _, jlink_disp, is_win_exe = resolve_jlink(config_jlink_path)
    script_path, script_arg = generate_jlink_script(meta, elf, is_win_exe)
    if explicit_sn and sn_val:
        _save_jlink_sn(meta, sn_val)

    args = _build_jlink_args(meta, sn_val, script_arg)
    print(f">>> 已生成 J-Link 烧录脚本: {script_path}")
    if sn_val:
        print(f">>> 已绑定 J-Link S/N: {sn_val} (配置文件: {meta.root / '.jlink_sn'})")
    if is_wsl() and is_win_exe:
        print(">>> 运行环境: WSL2 (跨系统调用 Windows JLink.exe)")
    elif IS_WINDOWS:
        print(">>> 运行环境: Windows (JLink.exe)")
    else:
        print(">>> 运行环境: Linux (JLinkExe)")
    print(f"--- 脚本内容 ({script_path}) ---")
    print(script_path.read_text(encoding="utf-8", errors="ignore").rstrip())
    print("--- 调用指令 ---")
    print(_format_cmd_display(jlink_disp, args, is_win_exe))
    print("")
    print("提示: 可直接运行 mcx-cli flash 一键烧录 (可用 --sn <SN> 指定或 --reset-sn 清除绑定)。")
    return 0


def _run_jlink_capture(
    exe_path: str,
    args: List[str],
    work_dir: Path,
    is_win_exe: bool,
) -> Tuple[int, str]:
    r"""Run J-Link preserving live TTY progress (\r) while capturing output for S/N parsing."""
    if Path(exe_path).name.lower() in ("jlink.exe", "jlinkexe"):
        log_path = work_dir / f".mcx_jlink_{os.getpid()}.log"
        log_arg = wsl_to_win_path(log_path, "\\") if is_win_exe else str(log_path)
        log_text = ""
        try:
            res = subprocess.run([exe_path, "-Log", log_arg, *args])
            if log_path.is_file():
                log_text = log_path.read_text(encoding="utf-8", errors="replace")
        finally:
            try:
                log_path.unlink(missing_ok=True)
            except OSError:
                pass
        return res.returncode, log_text

    proc = subprocess.Popen(
        [exe_path, *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,
    )
    chunks: List[str] = []
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    while True:
        raw = os.read(fd, 256)
        if not raw:
            break
        piece = decoder.decode(raw)
        if piece:
            sys.stdout.write(piece)
            sys.stdout.flush()
            chunks.append(piece)
    tail = decoder.decode(b"", final=True)
    if tail:
        sys.stdout.write(tail)
        sys.stdout.flush()
        chunks.append(tail)
    proc.stdout.close()
    rc = proc.wait()
    return rc, "".join(chunks)


def cmd_flash(
    meta: ProjectMeta,
    config_jlink_path: Optional[Path] = None,
    sn: Optional[str] = None,
    reset_sn: bool = False,
    elf_arg: Optional[str] = None,
    build_config: Optional[str] = None,
) -> int:
    """Flash the target ELF using J-Link Commander with live output and S/N persistence."""
    if not meta.jlink_device:
        print("[错误] 当前工程未确认 J-Link 目标设备，无法执行烧录。", file=sys.stderr)
        return 1

    try:
        elf = find_elf(meta, elf_arg, build_config=build_config)
    except FileNotFoundError as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1

    sn_val, _, sn_from_file = _load_jlink_sn(meta, sn, reset_sn)
    exe_path, jlink_disp, is_win_exe = resolve_jlink(config_jlink_path)
    _, script_arg = generate_jlink_script(meta, elf, is_win_exe)
    args = _build_jlink_args(meta, sn_val, script_arg)

    if not exe_path:
        env_jlink = os.environ.get("JLINK_EXE", "").strip()
        if env_jlink:
            print(f"[错误] JLINK_EXE 指向的 J-Link 可执行文件无效或不存在: {env_jlink}", file=sys.stderr)
        elif config_jlink_path is not None:
            print(f"[错误] 配置的 jlink_path 无效或不存在: {config_jlink_path}", file=sys.stderr)
        short_cmd = "JLink.exe" if is_win_exe else "JLinkExe"
        print(f"[错误] 未找到可用的 {short_cmd}。", file=sys.stderr)
        print("  可通过以下任一方式配置后重试:", file=sys.stderr)
        print('    1) mcx-cli init --jlink-path "<JLink 路径>"', file=sys.stderr)
        print('    2) JLINK_EXE="<JLink 路径>" mcx-cli flash', file=sys.stderr)
        print(f"    3) 手动运行: {_format_cmd_display(jlink_disp, args, is_win_exe)}", file=sys.stderr)
        return 1

    if sn_val:
        print(f">>> 使用 {exe_path} 烧录 {meta.jlink_device} (S/N: {sn_val}) ...")
    else:
        print(f">>> 使用 {exe_path} 烧录 {meta.jlink_device} ...")

    rc, output = _run_jlink_capture(exe_path, args, meta.root, is_win_exe)
    connected = bool(
        re.search(r"Connecting to J-Link via USB\.\.\.O\.K\.|Firmware:", output, re.IGNORECASE)
    )
    if rc != 0 and sn_from_file and not connected:
        print(
            f"[警告] 未找到已绑定的 J-Link (S/N: {sn_val})，回退为自动选择新的 J-Link 重试烧录...",
            file=sys.stderr,
        )
        sn_val = ""
        retry_args = _build_jlink_args(meta, "", script_arg)
        rc, output = _run_jlink_capture(exe_path, retry_args, meta.root, is_win_exe)

    if rc == 0:
        sn_matches = re.findall(r"(?:S/N|Serial [Nn]umber)\s*:\s*([0-9]+)", output)
        final_sn = sn_matches[-1] if sn_matches else sn_val
        if final_sn:
            _save_jlink_sn(meta, final_sn)
    return rc


def _clean_build_dirs(project_root: Path) -> List[str]:
    return clean_project_build_dirs(project_root)


def cmd_set_sdk(
    meta: ProjectMeta,
    sdk_path_str: str,
    normalize_path_fn: Callable[[str], Path],
) -> int:
    """Update the bound SDK path for repo / freestanding exports."""
    if meta.export_type == "standalone":
        print("[提示] standalone 独立工程不依赖外部 SDK，无需修改 SDK 路径。")
        return 0

    try:
        raw_path = normalize_path_fn(sdk_path_str)
        new_root, new_mcux = resolve_sdk_paths(raw_path)
    except (FileNotFoundError, ValueError) as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1

    win_mcux = wsl_to_win_path(new_mcux, "\\")
    meta.sdk_path = str(new_root)
    meta.sdk_mcuxsdk_dir = str(new_mcux)
    meta_path = write_project_meta(meta.root, meta)
    updated_scripts = update_build_scripts_sdk(meta.root, new_root, new_mcux, win_mcux)
    updated_ide = update_ide_configs_sdk(meta.root, meta, new_root, new_mcux)
    cleaned = _clean_build_dirs(meta.root)

    print(f">>> 已更新 {meta_path}:")
    print(f"    SDK_ROOT={new_root}")
    print(f"    SDK_DIR={new_mcux}")
    if updated_scripts:
        print(">>> 已同步构建脚本:")
        for sp in updated_scripts:
            print(f"    - {sp}")
    if updated_ide:
        print(">>> 已同步 VS Code / CMakePresets 配置:")
        for ip in updated_ide:
            print(f"    - {ip}")
    if cleaned:
        print(f">>> 已自动清理旧 SDK 构建缓存: {', '.join(cleaned)}")
    print("[提示] 现在可直接运行 mcx-cli build 重新编译。")
    return 0


def _read_cmake_build_type(cmake_dir: Path) -> str:
    cache_file = cmake_dir / "CMakeCache.txt"
    if not cache_file.is_file():
        return ""
    try:
        text = cache_file.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""
    m = re.search(r"(?m)^CMAKE_BUILD_TYPE:[^=]*=(.*)$", text)
    return m.group(1).strip() if m else ""


def cmd_build(
    meta: ProjectMeta,
    build_type: Optional[str] = None,
    jobs: Optional[int] = None,
    reconfigure: bool = False,
    armgcc_dir: Optional[Path] = None,
) -> int:
    """Build the project via fast incremental ninja when available, or full build script."""
    if jobs is not None and jobs < 1:
        print(f"[错误] 无效的并行线程数: {jobs} (必须 >= 1)", file=sys.stderr)
        return 1

    win = IS_WINDOWS
    eff_jobs = jobs if jobs is not None else max(1, meta.default_jobs)
    avail = _available_build_targets(meta, win)
    if build_type is None:
        default_cfg = (meta.default_build_config or "").strip()
        if default_cfg and default_cfg in avail:
            eff_type = default_cfg
        elif avail:
            eff_type = avail[0]
        else:
            eff_type = default_cfg or "debug"
    else:
        eff_type = build_type

    env = _build_tool_env(armgcc_dir)
    if not reconfigure and eff_type != "all":
        ninja_dir = meta.root if meta.export_type == "standalone" else (meta.root / f"build_{eff_type}")
        if (ninja_dir / "build.ninja").is_file():
            cache_mismatch = False
            if meta.export_type == "standalone":
                cached_type = _read_cmake_build_type(ninja_dir)
                if cached_type and cached_type.lower() != eff_type.lower():
                    cache_mismatch = True
            if not cache_mismatch:
                ninja_bin = shutil.which("ninja.exe" if win else "ninja", path=env["PATH"]) or shutil.which(
                    "ninja", path=env["PATH"]
                )
                if ninja_bin:
                    rel_disp = "." if ninja_dir == meta.root else f"build_{eff_type}"
                    print(
                        f">>> Fast incremental build via ninja (-C {rel_disp}, -j{eff_jobs}) "
                        "... (use --reconfigure for full CMake)"
                    )
                    ninja_cmd = (
                        [ninja_bin, "-j", str(eff_jobs)]
                        if ninja_dir == meta.root
                        else [ninja_bin, "-C", str(ninja_dir), "-j", str(eff_jobs)]
                    )
                    return subprocess.run(ninja_cmd, cwd=str(meta.root), env=env).returncode

    script_name = f"build_{eff_type}.bat" if win else f"build_{eff_type}.sh"
    script_path = meta.root / script_name
    if not script_path.is_file():
        print(f"[错误] 未找到构建脚本: {script_path}", file=sys.stderr)
        if meta.export_type == "standalone" and eff_type != meta.default_build_config:
            print(
                f"[提示] 当前 standalone 工程以 --config {meta.default_build_config} 导出，未生成 {script_name}。",
                file=sys.stderr,
            )
        if avail:
            print(
                f"[提示] 当前工程可用构建配置: {', '.join(avail)} (例如: mcx-cli build {avail[0]})",
                file=sys.stderr,
            )
        return 1

    if win:
        cmd: List[str] = ["cmd", "/c", str(script_path)]
    else:
        bash_bin = shutil.which("bash") or "bash"
        cmd = [bash_bin, str(script_path)]
    if jobs is not None:
        cmd.extend(["-j", str(jobs)])
    return subprocess.run(cmd, cwd=str(meta.root), env=env).returncode


def cmd_clean(meta: ProjectMeta) -> int:
    """Clean build artifacts via clean script and remove all build / build_* directories."""
    win = IS_WINDOWS
    script_path = meta.root / ("clean.bat" if win else "clean.sh")
    if script_path.is_file():
        cmd = (
            ["cmd", "/c", str(script_path)]
            if win
            else [shutil.which("bash") or "bash", str(script_path)]
        )
        rc = subprocess.run(cmd, cwd=str(meta.root)).returncode
        # Sweep any custom build_<config> directories left behind by older clean scripts
        extra_removed = _clean_build_dirs(meta.root)
        if extra_removed:
            print(f">>> Cleaned additional build directories: {', '.join(extra_removed)}")
        return rc

    removed = _clean_build_dirs(meta.root)
    if meta.export_type == "standalone":
        sta_dirs = ("CMakeFiles", "debug", "release")
        sta_files = (
            "CMakeCache.txt",
            "cmake_install.cmake",
            "build.ninja",
            "rules.ninja",
            ".ninja_deps",
            ".ninja_log",
            "Makefile",
            "build_log.txt",
            "output.map",
        )
        for dname in sta_dirs:
            dp = meta.root / dname
            if dp.is_dir():
                shutil.rmtree(dp, ignore_errors=True)
                removed.append(dname)
        for fname in sta_files:
            fp = meta.root / fname
            if fp.is_file():
                fp.unlink(missing_ok=True)
                removed.append(fname)

    if removed:
        print(f">>> Cleaned build artifacts: {', '.join(removed)}")
    else:
        print(">>> No build directories to clean.")
    return 0
