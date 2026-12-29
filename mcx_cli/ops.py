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
    resolve_sdk_paths,
    update_build_scripts_sdk,
    write_project_meta,
)
from mcx_cli.utils import IS_WINDOWS, is_wsl, wsl_to_win_path


def _build_tool_env(armgcc_dir: Optional[Path]) -> Dict[str, str]:
    env = os.environ.copy()
    prepend: List[str] = []
    append: List[str] = []
    if armgcc_dir is not None:
        env["ARMGCC_DIR"] = str(armgcc_dir)
        if str(armgcc_dir) not in ("/usr", "/"):
            prepend.append(str(armgcc_dir / "bin"))
    if IS_WINDOWS:
        ninja_dir = Path.home() / ".mcuxpressotools" / "ninja"
        if ninja_dir.is_dir():
            append.append(str(ninja_dir))
    else:
        for extra in (Path.home() / ".pyenv" / "shims", Path.home() / ".local" / "bin"):
            if extra.is_dir():
                append.append(str(extra))
    old_parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    merged: List[str] = []
    for p in prepend + old_parts + append:
        if p not in merged:
            merged.append(p)
    env["PATH"] = os.pathsep.join(merged)
    return env


def _default_elf_path(meta: ProjectMeta) -> Path:
    if meta.export_type == "standalone":
        return meta.root / meta.elf_name
    return meta.root / "build_debug" / meta.elf_name


def _default_bin_path(meta: ProjectMeta) -> Path:
    if meta.export_type == "standalone":
        return meta.root / meta.bin_name
    return meta.root / "build_debug" / meta.bin_name


def find_elf(meta: ProjectMeta, explicit_elf: Optional[str] = None) -> Path:
    """Locate the target ELF binary inside the exported project."""
    if explicit_elf:
        cand = Path(explicit_elf).expanduser()
        if cand.is_file():
            return cand.resolve()
        rel_cand = meta.root / explicit_elf
        if rel_cand.is_file():
            return rel_cand.resolve()
        raise FileNotFoundError(f"指定的 ELF 文件不存在: {explicit_elf}")

    default_elf = _default_elf_path(meta)
    if meta.elf_name and default_elf.is_file():
        return default_elf

    candidates: List[Path] = []
    seen = set()
    search_dirs = [
        meta.root / "build_debug",
        meta.root / "debug",
        meta.root / "build_release",
        meta.root / "release",
        meta.root / "build",
        meta.root,
    ]
    for sdir in search_dirs:
        if not sdir.is_dir():
            continue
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
        build_hint = "build_debug.bat" if IS_WINDOWS else "./build_debug.sh"
        raise FileNotFoundError(f"未找到 ELF 文件，请先执行 {build_hint} 编译。")

    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0]


def _display_jlink_path(p: Path, is_win_exe: bool) -> str:
    if is_win_exe:
        return wsl_to_win_path(p, "\\")
    return str(p)


def resolve_jlink(config_jlink_path: Optional[Path]) -> Tuple[Optional[str], str, bool]:
    """
    Resolve J-Link Commander executable.
    Returns (exec_path_or_none, display_cmd, is_win_exe).
    """
    wsl = is_wsl()
    win = IS_WINDOWS
    default_win = win or wsl
    short_cmd = "JLink.exe" if default_win else "JLinkExe"

    env_jlink = os.environ.get("JLINK_EXE", "").strip()
    if env_jlink:
        cand = Path(env_jlink).expanduser()
        is_win_exe = win or str(cand).lower().endswith(".exe")
        if cand.is_dir():
            cand = cand / ("JLink.exe" if is_win_exe else "JLinkExe")
        disp = f'"{_display_jlink_path(cand, is_win_exe)}"'
        return str(cand), disp, is_win_exe

    in_path = shutil.which(short_cmd)
    if in_path:
        is_win_exe = win or in_path.lower().endswith(".exe")
        return in_path, short_cmd, is_win_exe

    if wsl:
        alt_linux = shutil.which("JLinkExe")
        if alt_linux and config_jlink_path is None:
            return alt_linux, "JLinkExe", False

    if config_jlink_path is not None:
        cfg_is_win = win or str(config_jlink_path).lower().endswith(".exe") or (
            wsl and config_jlink_path.is_dir() and (config_jlink_path / "JLink.exe").is_file()
        )
        cfg_short = "JLink.exe" if cfg_is_win else "JLinkExe"
        cand = (config_jlink_path / cfg_short) if config_jlink_path.is_dir() else config_jlink_path
        if cand.is_file():
            disp = f'"{_display_jlink_path(cand, cfg_is_win)}"'
            return str(cand), disp, cfg_is_win

    if default_win:
        segger_roots: List[Path] = []
        if win:
            for env_var in ("ProgramFiles", "ProgramFiles(x86)"):
                val = os.environ.get(env_var, "").strip()
                if val:
                    segger_roots.append(Path(val) / "SEGGER")
        else:
            segger_roots.extend(
                [
                    Path("/mnt/c/Program Files/SEGGER"),
                    Path("/mnt/c/Program Files (x86)/SEGGER"),
                ]
            )
        for sroot in segger_roots:
            if not sroot.is_dir():
                continue
            for jdir in sorted(sroot.glob("JLink*"), reverse=True):
                cand = jdir / "JLink.exe"
                if cand.is_file():
                    disp = f'"{_display_jlink_path(cand, True)}"'
                    return str(cand), disp, True

    return None, short_cmd, default_win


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
        args.extend(["-SelectEmuBySN", sn])
    args.extend(["-NoGui", "1", "-ExitOnError", "1", "-CommandFile", script_arg])
    return args


def _format_cmd_display(cmd_head: str, args: List[str], is_win_exe: bool) -> str:
    if is_win_exe:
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

    rel_elf = (
        meta.root / meta.elf_name
        if meta.export_type == "standalone"
        else meta.root / "build_debug" / meta.elf_name
    )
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
        "    mcx-cli info                       # 显示本说明",
        "    mcx-cli size [--elf <path>]        # 查看当前编译产物 Flash / RAM 占用",
        "    mcx-cli bin  [--elf <path>]        # 将当前 ELF 转换为 BIN 文件",
    ]
    if meta.jlink_device:
        lines.extend(
            [
                "    mcx-cli jlink [--sn <SN>|--reset-sn] # 生成 flash.jlink 并显示调用命令",
                "    mcx-cli flash [--sn <SN>|--reset-sn] # 烧录当前 ELF (首次成功后保存 S/N)",
            ]
        )
    if meta.export_type != "standalone":
        lines.append("    mcx-cli set-sdk <SDK_PATH>         # 更换工程绑定的 SDK 路径")
    lines.extend(
        [
            f"    mcx-cli build [{build_usage}] [-j N] [--reconfigure] # 智能编译 (已有 build.ninja 直接调 ninja)",
            "    mcx-cli mem [start|stop|status]    # 后台启动/停止/查看 Flash/RAM Web 编辑器 (127.0.0.1:9000)",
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
) -> int:
    """Display Flash/RAM usage summary and section details for the project ELF."""
    env = _build_tool_env(armgcc_dir)
    try:
        elf = find_elf(meta, elf_arg)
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
) -> int:
    """Convert the project ELF binary into a raw .bin image."""
    env = _build_tool_env(armgcc_dir)
    try:
        elf = find_elf(meta, elf_arg)
        objcopy_bin = _require_tool("arm-none-eabi-objcopy", env)
    except FileNotFoundError as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1

    default_elf = _default_elf_path(meta)
    out_bin = (
        _default_bin_path(meta)
        if (meta.bin_name and elf.resolve() == default_elf.resolve())
        else elf.with_suffix(".bin")
    )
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
) -> int:
    """Generate/update flash.jlink and display the J-Link Commander invocation."""
    if not meta.jlink_device:
        print("[错误] 当前工程未确认 J-Link 目标设备，无法生成 flash.jlink。", file=sys.stderr)
        return 1

    try:
        elf = find_elf(meta, elf_arg)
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
            log_path.unlink(missing_ok=True)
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
) -> int:
    """Flash the target ELF using J-Link Commander with live output and S/N persistence."""
    if not meta.jlink_device:
        print("[错误] 当前工程未确认 J-Link 目标设备，无法执行烧录。", file=sys.stderr)
        return 1

    try:
        elf = find_elf(meta, elf_arg)
    except FileNotFoundError as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1

    sn_val, _, sn_from_file = _load_jlink_sn(meta, sn, reset_sn)
    exe_path, jlink_disp, is_win_exe = resolve_jlink(config_jlink_path)
    _, script_arg = generate_jlink_script(meta, elf, is_win_exe)
    args = _build_jlink_args(meta, sn_val, script_arg)

    if not exe_path:
        short_cmd = "JLink.exe" if is_win_exe else "JLinkExe"
        print(f"[错误] 未找到可用的 {short_cmd}。", file=sys.stderr)
        print("  可通过以下任一方式配置后重试:", file=sys.stderr)
        print('    1) mcx-cli init --jlink-path "<JLink 路径>"', file=sys.stderr)
        print('    2) JLINK_EXE="<JLink 路径>" mcx-cli flash', file=sys.stderr)
        print(f"    3) 手动运行: {_format_cmd_display(jlink_disp, args, is_win_exe)}", file=sys.stderr)
        return 1

    exe_cand = Path(exe_path)
    if not exe_cand.exists() and shutil.which(exe_path) is None:
        print(f"[错误] 配置的 J-Link 路径不存在: {exe_path}", file=sys.stderr)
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
    """Remove generated build and build_* directories directly under project_root."""
    removed: List[str] = []
    candidates = [p for p in sorted(project_root.iterdir()) if p.is_dir() and (p.name == "build" or p.name.startswith("build_"))]
    for dpath in candidates:
        shutil.rmtree(dpath, ignore_errors=True)
        removed.append(dpath.name)
    return removed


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
    cleaned = _clean_build_dirs(meta.root)

    print(f">>> 已更新 {meta_path}:")
    print(f"    SDK_ROOT={new_root}")
    print(f"    SDK_DIR={new_mcux}")
    if updated_scripts:
        print(">>> 已同步构建脚本:")
        for sp in updated_scripts:
            print(f"    - {sp}")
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

    if not reconfigure and eff_type != "all":
        ninja_dir = meta.root if meta.export_type == "standalone" else (meta.root / f"build_{eff_type}")
        if (ninja_dir / "build.ninja").is_file():
            cache_mismatch = False
            if meta.export_type == "standalone" and build_type is not None:
                cached_type = _read_cmake_build_type(ninja_dir)
                if cached_type and cached_type.lower() != eff_type.lower():
                    cache_mismatch = True
            if not cache_mismatch:
                env = _build_tool_env(armgcc_dir)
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
    return subprocess.run(cmd, cwd=str(meta.root)).returncode


def cmd_clean(meta: ProjectMeta) -> int:
    """Clean build artifacts via clean script or remove standard build directories."""
    win = IS_WINDOWS
    script_path = meta.root / ("clean.bat" if win else "clean.sh")
    if script_path.is_file():
        cmd = (
            ["cmd", "/c", str(script_path)]
            if win
            else [shutil.which("bash") or "bash", str(script_path)]
        )
        return subprocess.run(cmd, cwd=str(meta.root)).returncode

    removed: List[str] = []
    for dname in ("build_debug", "build_release", "build"):
        dpath = meta.root / dname
        if dpath.exists():
            shutil.rmtree(dpath, ignore_errors=True)
            removed.append(dname)
    if removed:
        print(f">>> Cleaned build directories: {', '.join(removed)}")
    else:
        print(">>> No build directories to clean.")
    return 0
