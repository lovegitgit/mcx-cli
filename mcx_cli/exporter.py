"""Project export execution, dual-platform build script codegen, VS Code presets, and Git baseline."""

import csv
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from west.app.main import WestApp
from west.version import __version__ as WEST_VERSION

from mcx_cli.models import DEFAULT_JOBS, ExampleInfo, ExportPlan, SdkInfo
from mcx_cli.project import ProjectMeta, write_project_meta
from mcx_cli.toolchain import (
    build_tool_env,
    detect_armgcc_dir,
    find_jlink_executable,
    resolve_jlink,
)
from mcx_cli.utils import IS_WINDOWS, is_wsl, path_to_wsl_posix, wsl_to_win_path

def _write_crlf_text(path: Path, text: str) -> None:
    """Write UTF-8 text using Windows CRLF line endings."""
    normalized = text.replace("\r\n", "\n").replace("\n", "\r\n")
    path.write_bytes(normalized.encode("utf-8"))


def _win_bat_jobs_and_armgcc_header(default_jobs: int, parse_build_type: bool = False) -> str:
    """Return a safe Windows .bat header for -j parsing, ARMGCC_DIR detection, and PATH setup."""
    extra_case = (
        'set "BUILD_TYPE=%ARG%"\n'
        if parse_build_type
        else 'set "EXTRA_ARGS=%EXTRA_ARGS% %1"\n'
    )
    init_extra = 'set "BUILD_TYPE=debug"\n' if parse_build_type else 'set "EXTRA_ARGS="\n'
    return (
        "@echo off\n"
        "setlocal\n"
        f'set "JOBS=%MCX_CLI_JOBS%"\n'
        f'if "%JOBS%"=="" set "JOBS={default_jobs}"\n'
        + init_extra
        + ":parse_args\n"
        'if "%~1"=="" goto :args_done\n'
        'set "ARG=%~1"\n'
        'if /i "%ARG%"=="-j" (\n'
        '    if not "%~2"=="" (\n'
        '        set "JOBS=%~2"\n'
        "        shift\n"
        "        shift\n"
        "        goto :parse_args\n"
        "    )\n"
        ")\n"
        'if /i "%ARG:~0,2%"=="-j" (\n'
        '    set "JOBS=%ARG:~2%"\n'
        "    shift\n"
        "    goto :parse_args\n"
        ")\n"
        + extra_case
        + "shift\n"
        "goto :parse_args\n\n"
        ":args_done\n"
        'set "CMAKE_BUILD_PARALLEL_LEVEL=%JOBS%"\n'
        'if "%ARMGCC_DIR%"=="" (\n'
        '    for /d %%D in ("%USERPROFILE%\\.mcuxpressotools\\arm-gnu-toolchain-*") do (\n'
        '        if exist "%%~fD\\bin\\arm-none-eabi-gcc.exe" (\n'
        '            set "ARMGCC_DIR=%%~fD"\n'
        "            goto :armgcc_found\n"
        "        )\n"
        "    )\n"
        ")\n"
        ":armgcc_found\n"
        'if "%ARMGCC_DIR%"=="" (\n'
        '    echo [WARN] ARMGCC_DIR is not set and toolchain was not found in %%USERPROFILE%%\\.mcuxpressotools.\n'
        "    echo [WARN] MCUXpresso Installer does NOT configure ARMGCC_DIR automatically.\n"
        "    echo [WARN] Please set ARMGCC_DIR to your extracted Arm GNU Toolchain folder, e.g.:\n"
        '    echo        setx ARMGCC_DIR "C:\\Users\\^<user^>\\.mcuxpressotools\\arm-gnu-toolchain-14.2.rel1-mingw-w64-x86_64-arm-none-eabi"\n'
        ") else (\n"
        '    set "PATH=%ARMGCC_DIR%\\bin;%PATH%"\n'
        ")\n"
        'if exist "%USERPROFILE%\\.mcuxpressotools\\ninja\\ninja.exe" set "PATH=%USERPROFILE%\\.mcuxpressotools\\ninja;%PATH%"\n'
        'for /d %%D in ("%USERPROFILE%\\.mcuxpressotools\\cmake*") do (\n'
        '    if exist "%%~fD\\bin\\cmake.exe" set "PATH=%%~fD\\bin;%PATH%"\n'
        ")\n"
    )


_POSIX_ARMGCC_PROBE_BLOCK = (
    'if [ -z "${ARMGCC_DIR:-}" ]; then\n'
    '  for cand in /opt/arm-gnu-toolchain-* "$HOME"/toolchains/arm-gnu-toolchain-* '
    '"$HOME"/opt/arm-gnu-toolchain-* "$HOME"/.mcuxpressotools/arm-gnu-toolchain-*; do\n'
    '    if [ -x "$cand/bin/arm-none-eabi-gcc" ]; then\n'
    '      ARMGCC_DIR="$cand"\n'
    "      export ARMGCC_DIR\n"
    "    fi\n"
    "  done\n"
    "fi\n"
)


def _write_lf_script(path: Path, text: str) -> None:
    normalized = text.replace("\r\n", "\n")
    path.write_bytes(normalized.encode("utf-8"))
    if not IS_WINDOWS:
        path.chmod(0o755)


def write_build_scripts_for_repo_or_freestanding(
    out_dir: Path,
    sdk: SdkInfo,
    board: str,
    ex: ExampleInfo,
    export_type: str,
    jobs: int = DEFAULT_JOBS,
    build_config: str = "debug",
) -> None:
    """Generate both Windows (.bat, CRLF) and Linux/WSL2 (.sh, LF) scripts for cross-platform sharing."""
    assert sdk.mcuxsdk_dir is not None
    default_jobs = max(1, jobs)
    core_opt = f"-Dcore_id={ex.core_id} " if ex.core_id else ""
    extra_cmake = f"-- {core_opt}" if core_opt else ""

    # 1. Windows .bat scripts (CRLF)
    win_sdk_dir = wsl_to_win_path(sdk.mcuxsdk_dir, "\\")
    win_rel_path = ex.rel_path.replace("/", "\\")
    app_src_win = f"%SDK_DIR%\\{win_rel_path}" if export_type == "repo" else "%SCRIPT_DIR%"
    build_debug_bat = (
        _win_bat_jobs_and_armgcc_header(default_jobs, parse_build_type=True)
        + 'set "SCRIPT_DIR=%~dp0"\n'
        + 'if "%SCRIPT_DIR:~-1%"=="\\" set "SCRIPT_DIR=%SCRIPT_DIR:~0,-1%"\n'
        + f'set "SDK_DIR={win_sdk_dir}"\n'
        + f'set "BOARD={board}"\n'
        + f'set "BUILD_DIR=%SCRIPT_DIR%\\build_%BUILD_TYPE%"\n'
        + f'echo ^>^>^> Building {ex.name} ({export_type}) [%BUILD_TYPE%] using -j%JOBS% ...\n'
        + 'cd /d "%SDK_DIR%" || exit /b 1\n'
        + f'python -m west build -b "%BOARD%" "{app_src_win}" -d "%BUILD_DIR%" --toolchain armgcc --config "%BUILD_TYPE%" "-o=-j%JOBS%" {extra_cmake}\n'
        + "if errorlevel 1 exit /b %errorlevel%\n"
        + 'echo ^>^>^> Build finished: %BUILD_DIR%\n'
    )
    build_release_bat = (
        "@echo off\n"
        'call "%~dp0build_debug.bat" release %*\n'
    )
    clean_bat = (
        "@echo off\n"
        "setlocal\n"
        'set "SCRIPT_DIR=%~dp0"\n'
        'if exist "%SCRIPT_DIR%build" rmdir /s /q "%SCRIPT_DIR%build"\n'
        'for /d %%D in ("%SCRIPT_DIR%build_*") do rmdir /s /q "%%~fD"\n'
        "echo ^>^>^> Cleaned build directories.\n"
    )
    for fname, body in (
        ("build_debug.bat", build_debug_bat),
        ("build_release.bat", build_release_bat),
        ("clean.bat", clean_bat),
    ):
        _write_crlf_text(out_dir / fname, body)
    if build_config and build_config not in ("debug", "release"):
        custom_bat = f'@echo off\ncall "%~dp0build_debug.bat" {build_config} %*\n'
        _write_crlf_text(out_dir / f"build_{build_config}.bat", custom_bat)

    # 2. Linux / WSL2 .sh scripts (LF + executable)
    posix_sdk_root = path_to_wsl_posix(sdk.path)
    posix_sdk_dir = path_to_wsl_posix(sdk.mcuxsdk_dir)
    app_src = "${SDK_DIR}/" + ex.rel_path if export_type == "repo" else "${SCRIPT_DIR}"

    build_debug_sh = (
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n\n"
        'SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\n'
        f'SDK_ROOT="{posix_sdk_root}"\n'
        f'SDK_DIR="{posix_sdk_dir}"\n'
        f'BOARD="{board}"\n'
        f'CORE_ID="{ex.core_id}"\n'
        f'JOBS="${{MCX_CLI_JOBS:-{default_jobs}}}"\n'
        'BUILD_TYPE="debug"\n\n'
        "while [ $# -gt 0 ]; do\n"
        '  case "$1" in\n'
        "    -j)\n"
        "      if [ $# -ge 2 ]; then\n"
        '        JOBS="$2"\n'
        "        shift 2\n"
        "        continue\n"
        "      fi\n"
        "      ;;\n"
        "    -j*)\n"
        '      JOBS="${1#-j}"\n'
        "      shift\n"
        "      continue\n"
        "      ;;\n"
        "    *)\n"
        '      BUILD_TYPE="$1"\n'
        "      ;;\n"
        "  esac\n"
        "  shift\n"
        "done\n\n"
        'export CMAKE_BUILD_PARALLEL_LEVEL="$JOBS"\n\n'
        + _POSIX_ARMGCC_PROBE_BLOCK
        + '[ -d "$HOME/.local/bin" ] && export PATH="$HOME/.local/bin:$PATH"\n'
        '[ -d "$HOME/.pyenv/shims" ] && export PATH="$HOME/.pyenv/shims:$PATH"\n'
        '[ -n "${ARMGCC_DIR:-}" ] && export PATH="$ARMGCC_DIR/bin:$PATH"\n\n'
        'BUILD_DIR="$SCRIPT_DIR/build_${BUILD_TYPE}"\n\n'
        f'echo ">>> Building {ex.name} ({export_type}) [$BUILD_TYPE] using -j$JOBS ..."\n'
        'cd "$SDK_DIR"\n'
        f'west build -b "$BOARD" "{app_src}" -d "$BUILD_DIR" --toolchain armgcc --config "$BUILD_TYPE" -o="-j${{JOBS}}" {extra_cmake}\n'
        'echo ">>> Build finished: $BUILD_DIR"\n'
    )
    build_release_sh = (
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\n'
        'exec "$SCRIPT_DIR/build_debug.sh" release "$@"\n'
    )
    clean_sh = (
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\n'
        'rm -rf "$SCRIPT_DIR/build" "$SCRIPT_DIR"/build_*\n'
        'echo ">>> Cleaned build directories."\n'
    )
    for fname, body in (
        ("build_debug.sh", build_debug_sh),
        ("build_release.sh", build_release_sh),
        ("clean.sh", clean_sh),
    ):
        _write_lf_script(out_dir / fname, body)
    if build_config and build_config not in ("debug", "release"):
        custom_sh = (
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            'SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\n'
            f'exec "$SCRIPT_DIR/build_debug.sh" {shlex.quote(build_config)} "$@"\n'
        )
        _write_lf_script(out_dir / f"build_{build_config}.sh", custom_sh)


def enhance_standalone_scripts(out_dir: Path, jobs: int = DEFAULT_JOBS) -> None:
    """Enhance both Windows (.bat) and Linux/WSL2 (.sh) standalone build scripts with -j and ARMGCC_DIR."""
    default_jobs = max(1, jobs)

    # 1. Enhance or create Windows .bat scripts
    bat_header = _win_bat_jobs_and_armgcc_header(default_jobs, parse_build_type=False)
    for bat_path in sorted(out_dir.glob("build_*.bat")):
        if not bat_path.is_file():
            continue
        try:
            content = bat_path.read_text(encoding="utf-8", errors="ignore").replace("\r\n", "\n")
            if 'set "JOBS=' not in content and re.search(r"(?mi)(?:^|\s)ninja(?:\.exe)?\b", content):
                content = re.sub(r"(?i)^@echo\s+off\s*\n", "", content, count=1)
                content = re.sub(r"(?mi)(^|[ \t])ninja(?:\.exe)?\b(?!\s+-j)", r"\1ninja -j%JOBS%", content)
                _write_crlf_text(bat_path, bat_header + content)
        except OSError:
            pass

    if not any(out_dir.glob("build_*.bat")) and (out_dir / "CMakeLists.txt").is_file():
        fallback_bat = (
            bat_header
            + 'cd /d "%~dp0" || exit /b 1\n'
            + 'cmake -G "Ninja" -DCMAKE_BUILD_TYPE=debug -DCMAKE_TOOLCHAIN_FILE=cmake/toolchain/toolchain.cmake .\n'
            + "if errorlevel 1 exit /b %errorlevel%\n"
            + "ninja -j%JOBS% 2> build_log.txt\n"
        )
        _write_crlf_text(out_dir / "build_debug.bat", fallback_bat)

    # 2. Enhance or create Linux / WSL2 .sh scripts
    jobs_parse_block = (
        f'JOBS="${{MCX_CLI_JOBS:-{default_jobs}}}"\n'
        'while [ $# -gt 0 ]; do\n'
        '  case "$1" in\n'
        '    -j)\n'
        '      if [ $# -ge 2 ]; then\n'
        '        JOBS="$2"\n'
        '        shift 2\n'
        '        continue\n'
        '      fi\n'
        '      ;;\n'
        '    -j*)\n'
        '      JOBS="${1#-j}"\n'
        '      shift\n'
        '      continue\n'
        '      ;;\n'
        '  esac\n'
        '  shift\n'
        'done\n'
        'export CMAKE_BUILD_PARALLEL_LEVEL="$JOBS"\n'
    )
    for sh_path in sorted(out_dir.glob("build_*.sh")):
        if not sh_path.is_file():
            continue
        try:
            content = sh_path.read_text(encoding="utf-8", errors="ignore").replace("\r\n", "\n")
            if "JOBS=" not in content and "NPROC=" not in content and re.search(r"(?m)(?:^|\s)ninja\b", content):
                header_inject = (
                    "#!/bin/sh\n"
                    + jobs_parse_block
                    + _POSIX_ARMGCC_PROBE_BLOCK
                    + '[ -n "${ARMGCC_DIR:-}" ] && export PATH="$ARMGCC_DIR/bin:$PATH"\n'
                    '[ -d "$HOME/.local/bin" ] && export PATH="$HOME/.local/bin:$PATH"\n'
                )
                content = re.sub(r"^#!/bin/(ba)?sh\s*\n", header_inject, content, count=1)
                content = re.sub(r"(?m)(^|[ \t])ninja\b(?!\s+-j)", r'\1ninja -j"$JOBS"', content)
                _write_lf_script(sh_path, content)
        except OSError:
            pass

    if not any(out_dir.glob("build_*.sh")) and (out_dir / "CMakeLists.txt").is_file():
        script = (
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            'SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\n'
            + jobs_parse_block
            + _POSIX_ARMGCC_PROBE_BLOCK
            + '[ -n "${ARMGCC_DIR:-}" ] && export PATH="$ARMGCC_DIR/bin:$PATH"\n'
            '[ -d "$HOME/.local/bin" ] && export PATH="$HOME/.local/bin:$PATH"\n'
            'cd "$SCRIPT_DIR"\n'
            'cmake -G "Ninja" -DCMAKE_BUILD_TYPE=debug -DCMAKE_TOOLCHAIN_FILE=cmake/toolchain/toolchain.cmake .\n'
            'ninja -j"$JOBS" 2>&1 | tee build_log.txt\n'
        )
        _write_lf_script(out_dir / "build_debug.sh", script)


# ---------------------------------------------------------------------------
# MCUXpresso for VS Code compatibility metadata generation
# ---------------------------------------------------------------------------

def normalize_sdk_version_for_vscode(version: str) -> str:
    m = re.match(r"^v?(\d+)\.(\d+)\.(\d+)", version.strip())
    if m:
        return f"{int(m.group(1))}.{int(m.group(2))}.{int(m.group(3))}"
    return version.lstrip("v")


def detect_board_device_id(sdk: SdkInfo, board: str) -> str:
    if not sdk.mcuxsdk_dir:
        return board
    var_cmake = sdk.mcuxsdk_dir / "examples" / "_boards" / board / "variable.cmake"
    if var_cmake.is_file():
        try:
            text = var_cmake.read_text(encoding="utf-8", errors="ignore")
            m = re.search(r"mcux_set_variable\s*\(\s*device\s+([A-Za-z0-9_]+)\s*\)", text)
            if m:
                return m.group(1)
        except OSError:
            pass
    kconfig = sdk.mcuxsdk_dir / "examples" / "_boards" / board / "Kconfig"
    if kconfig.is_file():
        try:
            text = kconfig.read_text(encoding="utf-8", errors="ignore")
            m = re.search(r"MCUX_HW_DEVICE_([A-Za-z0-9_]+)", text)
            if m:
                return m.group(1)
        except OSError:
            pass
    return board


def _chip_config(sdk_dir: Path, board_dir: Path, device: str, core_id: str) -> str:
    """Read the selected device/core metadata through the board's SDK include."""
    try:
        variables = (board_dir / "variable.cmake").read_text(encoding="utf-8", errors="ignore")
        include = re.search(
            r"(?m)^\s*include\s*\(\s*\$\{SdkRootDirPath\}/devices/(\w[\w.]*)/"
            r"([\w.]+|\$\{soc_series\})/\$\{device\}/variable\.cmake",
            variables,
        )
        if not include or not re.fullmatch(r"\w*", core_id):
            return ""
        family, series = include.groups()
        if series == "${soc_series}":
            match = re.search(r"mcux_set_variable\s*\(\s*soc_series\s+([\w.]+)\s*\)", variables)
            if not match:
                return ""
            series = match.group(1)
        chip_dir = sdk_dir / "devices" / family / series / device
        return (chip_dir / core_id / "Kconfig.chip").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def _chip_default(chip: str, key: str) -> str:
    match = re.search(rf'(?m)^config {key}\s+string\s+default\s+"([\w.-]+)"', chip)
    return match.group(1) if match else ""


def _runner_device(board_dir: Path, device: str, core_id: str, chip: str) -> str:
    """Resolve the SDK runner's target without executing CMake."""
    try:
        runner = (board_dir / "board_runner.cmake").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""

    # SDK runners use flat if/elseif branches or a single unconditional device.
    active = True
    for line in runner.splitlines():
        line = line.partition("#")[0].strip()
        if re.match(r"(?:if|elseif|else)\s*\(", line):
            condition = re.fullmatch(r'(?:else)?if\s*\(\s*"?\$\{core_id\}"?\s+STREQUAL\s+"?(\w+)"?\s*\)', line)
            active = bool(condition and condition.group(1) == core_id)
        elif re.match(r"endif\s*\(", line):
            active = True
        elif active:
            match = re.match(r'board_runner_args\s*\(\s*jlink\s+"?--device=([^"\s)]+)', line)
            if not match:
                continue
            target = match.group(1)
            if re.fullmatch(r"[\w.-]+", target):
                return target
            template = re.fullmatch(
                r"\$\{CONFIG_MCUX_(TOOLCHAIN_JLINK_CPU_IDENTIFIER|HW_DEVICE_ID)\}(_\w+)?", target
            )
            if not template:
                return ""
            if template.group(1) == "TOOLCHAIN_JLINK_CPU_IDENTIFIER":
                device = _chip_default(chip, "MCUX_TOOLCHAIN_JLINK_CPU_IDENTIFIER") or device
            return device + (template.group(2) or "") if device else ""
    return ""


def _jlink_devices(out_dir: Path, executable: Path) -> set[str]:
    """Export the installed Commander's NXP device list without connecting to a target."""
    # Relative filenames also work with Windows Commander from a WSL workspace.
    try:
        with tempfile.TemporaryDirectory(dir=out_dir) as tmp:
            script = Path(tmp) / "list.jlink"
            script.write_text("ExpDevList devices.txt\nq\n", encoding="ascii")
            subprocess.run(
                [str(executable), "-NoGui", "1", "-AutoConnect", "0", "-CommandFile", script.name],
                cwd=tmp, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=5, check=True,
            )
            with (Path(tmp) / "devices.txt").open(encoding="utf-8", errors="replace") as stream:
                return {
                    row[1] for row in csv.reader(stream, skipinitialspace=True)
                    if len(row) >= 2 and row[0] in ("NXP", "Freescale")
                }
    except (OSError, subprocess.SubprocessError, csv.Error):
        return set()


def _jlink_core_suffix(core_id: str) -> str:
    core = re.fullmatch(r"cm(\d+)(?:_core(\d+))?", core_id)
    if not core:
        return ""
    suffix = f"_M{core.group(1)}"
    if core.group(2):
        suffix += f"_{core.group(2)}"
    return suffix


def _match_jlink_device(
    target: str, device: str, core_id: str, supported: set[str], index: Optional[Path],
) -> str:
    """Keep the SDK target unless the installed list gives an unambiguous alternative."""
    if not supported or target in supported:
        return target
    aliases = [name for name in supported if name.casefold() == target.casefold()]
    if len(aliases) == 1:
        return aliases[0]
    if not device:
        return target
    suffix = _jlink_core_suffix(core_id)
    if suffix and device + suffix in supported:
        return device + suffix

    # SEGGER uses lowercase xxx for package characters in some full part numbers.
    matches = [
        name for name in supported
        if name.startswith(device) and "xxx" in name
        and re.fullmatch(re.escape(name).replace("xxx", "[A-Za-z0-9]{3}"), target)
    ]
    if len(matches) == 1:
        return matches[0]

    # Short SDK identifiers may omit a variant that the board documentation specifies.
    if index and target == device:
        try:
            text = index.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return target
        parts = re.findall(r"(?m)^\s*-\s*PartNumber:\s*([A-Za-z0-9]+)\s*$", text)
        if len(parts) == 1:
            matches = [name for name in supported if name.startswith(device) and parts[0].startswith(name)]
            if len(matches) == 1:
                return matches[0]
    return target


@dataclass
class _FlashHelp:
    device: str
    url: str
    notes: List[str]
    executable: Optional[Path]


def _flash_help(
    out_dir: Path, sdk: SdkInfo, board: str, ex: ExampleInfo, jlink_path: Optional[Path],
) -> _FlashHelp:
    assert sdk.mcuxsdk_dir is not None
    root = sdk.mcuxsdk_dir
    board_dir = root / "examples" / "_boards" / board
    device = detect_board_device_id(sdk, board)
    if device == board:
        device = ""
    chip = _chip_config(root, board_dir, device, ex.core_id)
    core = ex.core_id or _chip_default(chip, "MCUX_HW_CORE_ID")
    target = _runner_device(board_dir, device, core, chip)
    # Some boards declare a single runner for a different core than the example.
    suffix = _jlink_core_suffix(core)
    if suffix and re.search(r"_M\d+(?:_\d+)?$", target) and not target.endswith(suffix):
        target = ""
    if not target:
        target = _chip_default(chip, "MCUX_TOOLCHAIN_JLINK_CPU_IDENTIFIER") or device

    docs = root / "docs" / "boards"
    index = next(docs.glob(f"*/{board}/index.rst"), None)
    url = "https://mcuxpresso.nxp.com/mcuxsdk/latest/boards/"
    if index:
        url += index.parent.relative_to(docs).as_posix() + "/"
    url += "index.html"

    executable = find_jlink_executable(jlink_path) if target else None
    supported = _jlink_devices(out_dir, executable) if executable else set()
    selected = _match_jlink_device(target, device, core, supported, index)
    notes = []
    if not selected:
        keywords = " ".join(word for word in (board, device, core) if word)
        notes.append(f"无法确认 J-Link Device，请在 NXP 文档中搜索 {keywords}。")
    elif not executable:
        notes.append(f"未找到 J-Link Commander，沿用 SDK 设备名 {selected}。")
    elif not supported:
        notes.append(f"未取得本机 J-Link 支持列表，沿用 SDK 设备名 {selected}。")
    elif selected not in supported:
        notes.append(f"本机 J-Link 列表未收录 {target}，保留 SDK 设备名。烧录前请核对目标。")
    elif target and selected != target:
        notes.append(f"SDK 设备名 {target}，本机 J-Link 匹配到 {selected}。")
    if supported and device and selected not in supported:
        candidates = sorted(name for name in supported if name.startswith(device))
        if candidates:
            notes.append("本机 J-Link 候选（仅供核对） " + ", ".join(candidates))

    # Match protocol names in example metadata, independently of the board and core.
    metadata = " ".join((ex.rel_path, ex.category, ex.name, ex.brief))
    ble = re.search(r"(?i)(?<![a-z0-9])(?:ble|bluetooth)(?![a-z0-9])", metadata)
    wifi = re.search(r"(?i)(?<![a-z0-9])(?:wi[- ]?fi|wlan)(?![a-z0-9])", metadata)
    if ble or wifi:
        notes.append("运行 BLE / Wi-Fi 应用前，请按开发板和 SDK 版本确认并烧录所需的无线固件。")
        guides = []
        if index and ble:
            topics = index.parent / "gettingStarted" / "topics"
            guides.extend(sorted(topics.glob("program_*firmware*.md")))
        example = root / ex.rel_path
        board_example = board_dir / ex.rel_path.removeprefix("examples/")
        for path in (
            board_example / "example_board_readme.md",
            board_example.parent / "example_board_readme.md",
            board_example.parent / "common" / "wifi_examples_readme.md",
            example / "readme.md",
            example.parent / "readme.md",
        ):
            if path.is_file():
                guides.append(path)
                break
        for guide in guides:
            notes.append("SDK 文档 " + (wsl_to_win_path(guide, "\\") if IS_WINDOWS else str(guide)))
    notes.append(f"NXP MCUXpresso SDK 文档（{board}） {url}")
    return _FlashHelp(selected, url, notes, executable)


def detect_win_mcuxpressotools() -> Tuple[str, str, str]:
    default_tc = "${userHome}/.mcuxpressotools/arm-gnu-toolchain-14.2.rel1-mingw-w64-x86_64-arm-none-eabi"
    default_venv = "${userHome}/.mcuxpressotools/.mcux-venv-3.12/Scripts"
    default_fixelf = "${userHome}/.mcuxpressotools/mcux-fixelf/mcux-fixelf.exe"

    tools_dirs: List[Path] = []
    if IS_WINDOWS:
        cand = Path.home() / ".mcuxpressotools"
        if cand.is_dir():
            tools_dirs.append(cand)
    else:
        users_root = Path("/mnt/c/Users")
        if not users_root.is_dir():
            return default_tc, default_venv, default_fixelf
        try:
            for u in users_root.iterdir():
                cand = u / ".mcuxpressotools"
                if cand.is_dir():
                    tools_dirs.append(cand)
        except OSError:
            return default_tc, default_venv, default_fixelf

    if not tools_dirs:
        return default_tc, default_venv, default_fixelf

    tdir = tools_dirs[0]
    tc_found = sorted(
        [
            p
            for p in tdir.glob("arm-gnu-toolchain-*")
            if (p / "bin" / "arm-none-eabi-gcc.exe").is_file()
        ],
        reverse=True,
    )
    venv_found = sorted(tdir.glob(".mcux-venv-*"), reverse=True)
    fixelf_found = sorted(
        [p for p in tdir.glob("mcux-fixelf*") if (p / "mcux-fixelf.exe").is_file()],
        reverse=True,
    )

    tc_str = wsl_to_win_path(tc_found[0], "/") if tc_found else default_tc
    venv_str = wsl_to_win_path(venv_found[0] / "Scripts", "/") if venv_found else default_venv
    fixelf_str = (
        wsl_to_win_path(fixelf_found[0] / "mcux-fixelf.exe", "/")
        if fixelf_found
        else default_fixelf
    )
    return tc_str, venv_str, fixelf_str


def write_vscode_compat_files(
    out_dir: Path,
    sdk: SdkInfo,
    board: str,
    ex: ExampleInfo,
    export_type: str,
) -> None:
    assert sdk.mcuxsdk_dir is not None
    vscode_dir = out_dir / ".vscode"
    vscode_dir.mkdir(parents=True, exist_ok=True)

    device_id = detect_board_device_id(sdk, board)
    sdk_ver = normalize_sdk_version_for_vscode(sdk.version)
    win_tc, win_venv, win_fixelf = detect_win_mcuxpressotools()
    win_sdk_root_bs = wsl_to_win_path(sdk.path, "\\")
    win_sdk_root_fs = wsl_to_win_path(sdk.path, "/")
    win_mcuxsdk_fs = wsl_to_win_path(sdk.mcuxsdk_dir, "/")
    win_ex_src_fs = wsl_to_win_path(sdk.mcuxsdk_dir / ex.rel_path, "/")

    mcux_tools_path = vscode_dir / "mcuxpresso-tools.json"
    if not mcux_tools_path.is_file():
        project_type = "cmake-repository" if export_type == "repo" else "cmake-freestanding"
        user_match = re.match(r"^[a-zA-Z]:/Users/[^/]+", win_tc)
        tc_for_tools = win_tc.replace(user_match.group(0), "${userHome}") if user_match else win_tc
        mcux_tools = {
            "version": "25.3",
            "toolchainPath": tc_for_tools,
            "linkedProjects": [],
            "trustZoneType": "none",
            "multicoreType": "none",
            "projectType": project_type,
            "projectName": out_dir.name,
            "sdk": {
                "version": sdk_ver,
                "path": win_sdk_root_bs,
                "boardId": board,
                "deviceId": device_id,
                "coreId": ex.core_id if ex.core_id else "cm33_core0",
            },
        }
        mcux_tools_path.write_text(json.dumps(mcux_tools, indent=2) + "\n", encoding="utf-8")

    settings_path = vscode_dir / "settings.json"
    if not settings_path.is_file():
        src_dir_setting = win_ex_src_fs if export_type == "repo" else "${workspaceFolder}"
        settings = {
            "cmake.configureOnOpen": False,
            "cmake.configureOnEdit": False,
            "C_Cpp.errorSquiggles": "disabled",
            "C_Cpp.files.exclude": {
                "**/.vscode": True,
                "**/__repo__": True,
            },
            "C_Cpp.exclusionPolicy": "checkFolders",
            "C_Cpp.default.configurationProvider": "ms-vscode.cmake-tools",
            "cmake.useCMakePresets": "always",
            "cmake.buildTask": True,
            "cmake.skipConfigureIfCachePresent": True,
            "cmake.sourceDirectory": src_dir_setting,
        }
        settings_path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")

    cpp_props_path = vscode_dir / "c_cpp_properties.json"
    if not cpp_props_path.is_file():
        cpp_props = {
            "version": 4,
            "configurations": [
                {
                    "name": "IntelliSense Configuration",
                    "compileCommands": [
                        "${workspaceFolder}/build_debug/compile_commands.json",
                        "${workspaceFolder}/debug/compile_commands.json",
                    ],
                    "intelliSenseMode": "gcc-arm",
                    "browse": {
                        "limitSymbolsToIncludedHeaders": True,
                    },
                }
            ],
        }
        cpp_props_path.write_text(json.dumps(cpp_props, indent=2) + "\n", encoding="utf-8")

    tasks_path = vscode_dir / "tasks.json"
    if not tasks_path.is_file():
        tasks = {
            "version": "2.0.0",
            "tasks": [
                {
                    "type": "cmake",
                    "label": "CMake: build",
                    "command": "build",
                    "preset": "debug",
                    "targets": ["all"],
                    "group": {"kind": "build", "isDefault": True},
                    "problemMatcher": ["$gcc"],
                    "detail": "CMake template build task",
                },
                {
                    "type": "cmake",
                    "label": "CMake: configure",
                    "command": "configure",
                    "preset": "debug",
                    "problemMatcher": ["$gcc"],
                    "detail": "CMake template configure task",
                },
            ],
        }
        tasks_path.write_text(json.dumps(tasks, indent=2) + "\n", encoding="utf-8")

    launch_path = vscode_dir / "launch.json"
    if not launch_path.is_file():
        launch = {
            "configurations": [
                {
                    "type": "mcuxpresso-debug",
                    "name": "Debug",
                    "request": "launch",
                    "cwd": "${workspaceFolder}",
                    "executable": {"elf": ""},
                    "stopAtSymbol": "main",
                    "isAttach": False,
                    "skipBuildBeforeDebug": False,
                    "gdbInitCommands": [
                        "set remotetimeout 600",
                        "set debug-file-directory",
                        "set non-stop off",
                    ],
                    "gdbServerConfigs": {
                        "linkserver": {"overrides": []},
                        "segger": {},
                        "pemicro": {},
                    },
                    "showDevDebugOutput": "none",
                }
            ]
        }
        launch_path.write_text(json.dumps(launch, indent=2) + "\n", encoding="utf-8")

    presets_path = out_dir / "CMakePresets.json"
    include_path = out_dir / "mcux_include.json"

    if not presets_path.is_file():
        cache_vars: Dict[str, str] = {
            "CMAKE_BUILD_TYPE": "debug",
            "CONFIG_TOOLCHAIN": "armgcc",
        }
        if export_type == "standalone":
            tc_file = "${fileDir}/cmake/toolchain/toolchain.cmake"
        else:
            tc_file = f"{win_mcuxsdk_fs}/cmake/toolchain/toolchain.cmake"
            cache_vars["board"] = board
            if ex.core_id:
                cache_vars["core_id"] = ex.core_id

        presets_data = {
            "version": 7,
            "cmakeMinimumRequired": {"major": 3},
            "configurePresets": [
                {
                    "name": "debug",
                    "generator": "Ninja",
                    "binaryDir": "${fileDir}/${presetName}",
                    "toolchainFile": tc_file,
                    "inherits": "debug-env",
                    "cacheVariables": cache_vars,
                }
            ],
            "buildPresets": [
                {
                    "name": "debug",
                    "displayName": "debug",
                    "configurePreset": "debug",
                }
            ],
            "include": ["mcux_include.json"],
        }
        presets_path.write_text(json.dumps(presets_data, indent=2) + "\n", encoding="utf-8")

    if not include_path.is_file():
        sdk_env_path = win_sdk_root_fs if export_type == "standalone" else win_mcuxsdk_fs
        include_data = {
            "version": 7,
            "cmakeMinimumRequired": {"major": 3},
            "configurePresets": [
                {
                    "name": "debug-env",
                    "displayName": "debug-env",
                    "hidden": True,
                    "environment": {
                        "ARMGCC_DIR": win_tc,
                        "SdkRootDirPath": sdk_env_path,
                        "MCUX_VENV_PATH": win_venv,
                        "PATH": "$env{MCUX_VENV_PATH}${pathListSep}$penv{PATH}",
                        "POSTPROCESS_UTILITY": win_fixelf,
                        "CMAKE_EXPORT_COMPILE_COMMANDS": "ON",
                    },
                    "cacheVariables": {},
                }
            ],
            "buildPresets": [],
        }
        include_path.write_text(json.dumps(include_data, indent=2) + "\n", encoding="utf-8")


def detect_artifact_names(
    out_dir: Path,
    ex: ExampleInfo,
    export_type: str,
    build_config: str = "debug",
) -> Dict[str, str]:
    """Resolve exact ELF/BIN/SREC filenames and artifact directories."""
    default_base = ex.name
    if ex.core_id and not default_base.endswith(f"_{ex.core_id}"):
        default_base = f"{default_base}_{ex.core_id}"
    elf_name = f"{default_base}.elf"
    bin_name = f"{default_base}.bin"
    srec_name = f"{default_base}.srec"

    if export_type == "standalone":
        linux_art_dir = out_dir
        cmake_file = out_dir / "CMakeLists.txt"
        if cmake_file.is_file():
            try:
                txt = cmake_file.read_text(encoding="utf-8", errors="ignore")
                m_elf = re.search(r"set\s*\(\s*MCUX_SDK_PROJECT_NAME\s+([^\s)]+\.elf)\s*\)", txt)
                if m_elf:
                    elf_name = m_elf.group(1)
                    stem = elf_name[:-4] if elf_name.endswith(".elf") else elf_name
                    bin_name = f"{stem}.bin"
                    srec_name = f"{stem}.srec"
                m_bin = re.search(r"-Obinary\b[^\n]*?/([^\s/\"']+\.bin)\b", txt)
                if m_bin:
                    bin_name = m_bin.group(1)
                m_srec = re.search(r"-Osrec\b[^\n]*?/([^\s/\"']+\.srec)\b", txt)
                if m_srec:
                    srec_name = m_srec.group(1)
            except OSError:
                pass
    else:
        cfg_name = (build_config or "debug").strip() or "debug"
        linux_art_dir = out_dir / f"build_{cfg_name}"

    win_art_dir = wsl_to_win_path(linux_art_dir, "\\")
    return {
        "elf_name": elf_name,
        "bin_name": bin_name,
        "srec_name": srec_name,
        "linux_art_dir": str(linux_art_dir),
        "win_art_dir": win_art_dir,
        "linux_elf": str(linux_art_dir / elf_name),
        "linux_bin": str(linux_art_dir / bin_name),
        "win_elf": f"{win_art_dir}\\{elf_name}",
        "win_bin": f"{win_art_dir}\\{bin_name}",
        "win_srec": f"{win_art_dir}\\{srec_name}",
    }


def write_help_md(
    out_dir: Path,
    sdk: SdkInfo,
    board: str,
    ex: ExampleInfo,
    export_type: str,
    jobs: int = DEFAULT_JOBS,
    jlink_path: Optional[Path] = None,
    flash: Optional[_FlashHelp] = None,
    build_config: str = "debug",
) -> None:
    """Generate help.md alongside .mcx-project.json with copy-ready fenced code blocks."""
    assert sdk.mcuxsdk_dir is not None
    flash = flash or _flash_help(out_dir, sdk, board, ex, jlink_path)
    device_id = flash.device
    eff_cfg = (build_config or "debug").strip() or "debug"
    art = detect_artifact_names(out_dir, ex, export_type, build_config=eff_cfg)
    flash_commands = "mcx-cli jlink\nmcx-cli flash\n" if device_id else ""
    mem_md = "mcx-cli mem\nmcx-cli mem --check\n" if export_type != "repo" else ""
    set_sdk_md = "mcx-cli set-sdk <SDK_PATH>\n" if export_type != "standalone" else ""
    default_jobs = max(1, jobs)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    core_disp = ex.core_id if ex.core_id else "single-core"
    core_flag = f" -- -Dcore_id={ex.core_id}" if ex.core_id else ""
    core_flag_gui = f" -Dcore_id={ex.core_id}" if ex.core_id else ""
    win_jlink = IS_WINDOWS or (is_wsl() and (not flash.executable or flash.executable.suffix.lower() == ".exe"))
    _, jlink_disp_cmd, _ = resolve_jlink(flash.executable or jlink_path)

    if IS_WINDOWS:
        win_sdk_path = wsl_to_win_path(sdk.path, "\\")
        win_mcuxsdk_dir = wsl_to_win_path(sdk.mcuxsdk_dir, "\\")
        win_out_dir = wsl_to_win_path(out_dir, "\\")
        win_rel_path = ex.rel_path.replace("/", "\\")
        win_hex = f"{art['win_art_dir']}\\{art['elf_name'][:-4]}.hex"
        detected_tc = detect_armgcc_dir()
        example_tc_win = (
            wsl_to_win_path(detected_tc, "\\")
            if detected_tc
            else "%USERPROFILE%\\.mcuxpressotools\\arm-gnu-toolchain-14.2.rel1-mingw-w64-x86_64-arm-none-eabi"
        )

        info_table = (
            "| 项目 | 值 |\n"
            "| :--- | :--- |\n"
            f"| **SDK** | `{sdk.name}` ({sdk.version}) |\n"
            f"| **SDK 路径** | `{win_sdk_path}` |\n"
            f"| **Board** | `{board}` (`{core_disp}`) |\n"
            f"| **Example** | `{ex.name}` (`{win_rel_path}`) |\n"
            f"| **导出模式** | `{export_type}` |\n"
            f"| **工程目录** | `{win_out_dir}` |\n"
            f"| **预期 ELF** | `{art['win_elf']}` |\n"
            f"| **预期 BIN** | `{art['win_bin']}` |\n"
            f"| **VS Code Preset 产物** | `{win_out_dir}\\debug\\` |\n"
            f"| **生成时间** | `{now_str}` |"
        )

        if export_type == "standalone":
            build_block = (
                "```bat\n"
                "build_debug.bat\n"
                "build_debug.bat -j 12\n"
                "build_release.bat\n"
                "clean.bat\n"
                "```"
            )
        else:
            app_arg = win_rel_path if export_type == "repo" else win_out_dir
            build_block = (
                "```bat\n"
                "build_debug.bat\n"
                "build_debug.bat -j 12\n"
                "build_release.bat\n"
                "clean.bat\n"
                "```\n\n"
                "手动在 SDK 目录调用 `west`：\n\n"
                "```bat\n"
                f'cd /d "{win_mcuxsdk_dir}" && python -m west build -p always -b {board} "{app_arg}" -d "{win_out_dir}\\build_debug" --toolchain armgcc --config debug -o=-j{default_jobs}{core_flag}\n'
                "```"
            )

        env_section = (
            "## 2. 编译与环境变量（Windows）\n\n"
            "> **重要提示**：MCUXpresso Installer **不会自动配置系统环境变量 `ARMGCC_DIR` 或 `PATH`**，也未做说明。"
            "命令行编译需设置 `ARMGCC_DIR`；如需手动使用 `arm-none-eabi-objcopy`（转 `.bin`）或 `arm-none-eabi-size`（查看 Flash/RAM 占用），还需将 `%ARMGCC_DIR%\\bin` 加入 `PATH`：\n\n"
            "```bat\n"
            f'setx ARMGCC_DIR "{example_tc_win}"\n'
            "```\n\n"
            "若尚未将 `%ARMGCC_DIR%\\bin` 加入系统 `Path`，可在当前终端临时注入（`mcx-cli bin` / `mcx-cli size` 在工具不在 `PATH` 时也会自动探测临时注入）：\n\n"
            "```powershell\n"
            f'$env:PATH = "{example_tc_win}\\bin;$env:PATH"\n'
            "```\n\n"
            "```bat\n"
            f'set "PATH={example_tc_win}\\bin;%PATH%"\n'
            "```\n\n"
            f"{build_block}\n"
        )

        tools_section = (
            "## 3. 工程快捷命令与 ELF / RAM 分析\n\n"
            "在导出工程目录内直接运行 `mcx-cli` 子命令：\n\n"
            "```bat\n"
            "mcx-cli info\n"
            "mcx-cli build\n"
            "mcx-cli clean\n"
            "mcx-cli bin\n"
            "mcx-cli size\n"
            f"{mem_md}"
            f"{flash_commands}"
            f"{set_sdk_md}"
            "```\n\n"
            "手动指令：\n\n"
            "```bat\n"
            f'arm-none-eabi-objcopy -O binary "{art["win_elf"]}" "{art["win_bin"]}"\n'
            f'arm-none-eabi-objcopy -O ihex   "{art["win_elf"]}" "{win_hex}"\n'
            f'arm-none-eabi-objcopy -O srec   "{art["win_elf"]}" "{art["win_srec"]}"\n'
            "\n"
            f'arm-none-eabi-size -B "{art["win_elf"]}"\n'
            f'arm-none-eabi-size -A -x "{art["win_elf"]}"\n'
            f'arm-none-eabi-nm --size-sort --reverse-sort -C "{art["win_elf"]}" | more\n'
            f'arm-none-eabi-objdump -h "{art["win_elf"]}"\n'
            "```\n"
        )
        west_flash_md = (
            ""
            if export_type == "standalone"
            else (
                "\n### 方式 B — Windows `west flash`\n\n"
                "```bat\n"
                f'cd /d "{win_mcuxsdk_dir}" && python -m west flash -d "{win_out_dir}\\build_debug"\n'
                "```\n"
            )
        )
        ide_section = (
            "## 5. Windows MCUXpresso for VS Code 与 GUI 工程\n\n"
            "- 已生成 `.vscode/` 与 `CMakePresets.json` / `mcux_include.json`，可直接用 Windows VS Code 打开（默认关闭 `cmake.configureOnOpen`）。\n"
            "- 如需导出 IAR / MCUXpresso IDE 工程：\n\n"
            "```bat\n"
            f'cd /d "{win_mcuxsdk_dir}" && python -m west build -b {board} {ex.rel_path} --toolchain iar -t guiproject{core_flag_gui} --pristine\n'
            "```\n"
        )
    else:
        linux_hex = f"{art['linux_art_dir']}/{art['elf_name'][:-4]}.hex"
        linux_srec = f"{art['linux_art_dir']}/{art['srec_name']}"
        win_out_dir = wsl_to_win_path(out_dir, "\\")

        info_table = (
            "| 项目 | 值 |\n"
            "| :--- | :--- |\n"
            f"| **SDK** | `{sdk.name}` ({sdk.version}) |\n"
            f"| **SDK 路径** | `{sdk.path}` |\n"
            f"| **Board** | `{board}` (`{core_disp}`) |\n"
            f"| **Example** | `{ex.name}` (`{ex.rel_path}`) |\n"
            f"| **导出模式** | `{export_type}` |\n"
            f"| **工程目录** | `{out_dir}` |\n"
            f"| **预期 ELF (WSL2)** | `{art['linux_elf']}` |\n"
            f"| **预期 ELF (Windows)** | `{art['win_elf']}` |\n"
            f"| **预期 BIN (WSL2)** | `{art['linux_bin']}` |\n"
            f"| **预期 BIN (Windows)** | `{art['win_bin']}` |\n"
            f"| **VS Code Preset 产物** | `{win_out_dir}\\debug\\` |\n"
            f"| **生成时间** | `{now_str}` |"
        )

        if export_type == "standalone":
            build_block = (
                "```bash\n"
                "./build_debug.sh\n"
                "./build_debug.sh -j 12\n"
                "./build_release.sh\n"
                "./clean.sh\n"
                "```"
            )
        else:
            app_arg = ex.rel_path if export_type == "repo" else str(out_dir)
            build_block = (
                "```bash\n"
                "./build_debug.sh\n"
                "./build_debug.sh -j 12\n"
                "./build_release.sh\n"
                "./clean.sh\n"
                "```\n\n"
                "手动在 SDK 目录调用 `west`：\n\n"
                "```bash\n"
                f'cd "{sdk.mcuxsdk_dir}" && west build -p always -b {board} {app_arg} -d "{out_dir}/build_debug" --toolchain armgcc --config debug -o="-j{default_jobs}"{core_flag}\n'
                "```"
            )

        env_section = (
            "## 2. 编译方法（WSL2 / Linux）\n\n"
            f"{build_block}\n\n"
            "环境变量提示（已写入 `~/.bashrc` 则无需重复执行）：\n\n"
            "```bash\n"
            'export ARMGCC_DIR="$HOME/opt/arm-gnu-toolchain-14.2.rel1-x86_64-arm-none-eabi"\n'
            'export PATH="$HOME/opt/ruby-3.2.6/bin:$ARMGCC_DIR/bin:$HOME/.local/bin:$PATH"\n'
            "```\n"
        )

        tools_section = (
            "## 3. 工程快捷命令与 ELF / RAM 分析\n\n"
            "在导出工程目录内直接运行 `mcx-cli` 子命令：\n\n"
            "```bash\n"
            "mcx-cli info\n"
            "mcx-cli build\n"
            "mcx-cli clean\n"
            "mcx-cli bin\n"
            "mcx-cli size\n"
            f"{mem_md}"
            f"{flash_commands}"
            f"{set_sdk_md}"
            "```\n\n"
            "手动指令：\n\n"
            "```bash\n"
            f'arm-none-eabi-objcopy -O binary "{art["linux_elf"]}" "{art["linux_bin"]}"\n'
            f'arm-none-eabi-objcopy -O ihex   "{art["linux_elf"]}" "{linux_hex}"\n'
            f'arm-none-eabi-objcopy -O srec   "{art["linux_elf"]}" "{linux_srec}"\n'
            "\n"
            f'arm-none-eabi-size -B "{art["linux_elf"]}"\n'
            f'arm-none-eabi-size -A -x "{art["linux_elf"]}"\n'
            f'arm-none-eabi-nm --size-sort --reverse-sort -C "{art["linux_elf"]}" | head -n 20\n'
            f'arm-none-eabi-objdump -h "{art["linux_elf"]}"\n'
            "```\n"
        )
        west_flash_md = (
            ""
            if export_type == "standalone"
            else (
                "\n### 方式 B — WSL2 `west flash`（调试器接入 WSL2 后可用）\n\n"
                "```bash\n"
                f'cd "{sdk.mcuxsdk_dir}" && west flash -d "{out_dir}/build_debug"\n'
                "```\n"
            )
        )
        ide_section = (
            "## 5. Windows MCUXpresso for VS Code 与 GUI 工程\n\n"
            "- 已生成 `.vscode/` 与 `CMakePresets.json` / `mcux_include.json`，可直接用 Windows VS Code 打开（默认关闭 `cmake.configureOnOpen`）。\n"
            "- 如需导出 IAR / MCUXpresso IDE 工程：\n\n"
            "```bash\n"
            f'cd "{sdk.mcuxsdk_dir}" && west build -b {board} {ex.rel_path} --toolchain iar -t guiproject{core_flag_gui} --pristine\n'
            "```\n"
        )

    if device_id:
        flash_section = (
            f"## 4. J-Link 烧录（目标设备 `{device_id}`）\n\n"
            "### 方式 A — J-Link SWD\n\n"
            f"```{'bat' if win_jlink else 'bash'}\n"
            f"{jlink_disp_cmd} -device {device_id} -if SWD -speed 4000 -autoconnect 1\n"
            "```\n\n"
            "在 `J-Link>` 交互提示符中依次输入以下命令。\n\n"
            "```text\n"
            "r\nh\n"
            f'loadfile "{art["win_elf"] if win_jlink else art["linux_elf"]}"\n'
            "r\ng\nq\n"
            "```\n"
            f"{west_flash_md}"
        )
    else:
        flash_section = "## 4. 烧录\n\n未确认 J-Link 目标，已停用 `mcx-cli jlink` 和 `mcx-cli flash`。\n"
    flash_section += "\n" + "\n".join(f"- {line}" for line in flash.notes) + "\n"

    md_content = (
        f"# MCX-CLI 导出工程使用说明 (`{ex.name}`)\n\n"
        "## 1. 工程与产物信息\n\n"
        f"{info_table}\n\n"
        f"{env_section}\n"
        f"{tools_section}\n"
        f"{flash_section}\n"
        f"{ide_section}"
    )
    (out_dir / "help.md").write_text(md_content, encoding="utf-8")


def write_help_script(
    out_dir: Path,
    sdk: SdkInfo,
    board: str,
    ex: ExampleInfo,
    export_type: str,
    jobs: int = DEFAULT_JOBS,
    jlink_path: Optional[Path] = None,
    build_config: str = "debug",
) -> None:
    flash = _flash_help(out_dir, sdk, board, ex, jlink_path)
    eff_cfg = (build_config or "debug").strip() or "debug"
    art = detect_artifact_names(out_dir, ex, export_type, build_config=eff_cfg)
    meta = ProjectMeta(
        root=out_dir,
        export_type=export_type,
        board=board,
        core_id=ex.core_id,
        example_name=ex.name,
        example_rel_path=ex.rel_path,
        sdk_name=sdk.name,
        sdk_version=sdk.version,
        sdk_path=str(sdk.path),
        sdk_mcuxsdk_dir=str(sdk.mcuxsdk_dir) if sdk.mcuxsdk_dir else "",
        elf_name=art["elf_name"],
        bin_name=art["bin_name"],
        srec_name=art["srec_name"],
        jlink_device=flash.device,
        notes=flash.notes,
        default_jobs=max(1, jobs),
        default_build_config=eff_cfg,
        created_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    )
    write_project_meta(out_dir, meta)
    write_help_md(
        out_dir,
        sdk,
        board,
        ex,
        export_type,
        jobs=jobs,
        jlink_path=jlink_path,
        flash=flash,
        build_config=eff_cfg,
    )


def write_default_gitignore(out_dir: Path) -> None:
    """Create or append default MCUXpresso build/cache ignore rules in out_dir/.gitignore."""
    marker = "# mcx-cli default ignores"
    rules = "\n".join(
        [
            marker,
            "# Root-anchored build directories & top-level generated files",
            "/build/",
            "/build_*/",
            "/debug/",
            "/release/",
            "/flexspi_nor_debug/",
            "/flexspi_nor_release/",
            "/Makefile",
            "/linker.ld",
            "/.mcx_cli_standalone_build/",
            "",
            "# Unambiguous CMake / Ninja / J-Link build artifacts (any depth)",
            "CMakeFiles/",
            "CMakeCache.txt",
            "cmake_install.cmake",
            "build.ninja",
            "rules.ninja",
            ".ninja_deps",
            ".ninja_log",
            "compile_commands.json",
            "build_log.txt",
            "flash.jlink",
            ".jlink_sn",
            "*.ld.bak",
            "",
            "# Compiled intermediates & firmware outputs (any depth; never ignore prebuilt *.a libraries)",
            "*.o",
            "*.obj",
            "*.d",
            "*.su",
            "*.cyclo",
            "*.elf",
            "*.axf",
            "*.bin",
            "*.hex",
            "*.srec",
            "*.s19",
            "*.map",
            "*.lst",
            "*.lss",
            "*.dmp",
            "",
        ]
    )
    gitignore_path = out_dir / ".gitignore"
    if gitignore_path.is_file():
        existing = gitignore_path.read_text(encoding="utf-8", errors="ignore").replace("\r\n", "\n")
        if marker in existing:
            return
        sep = "" if (not existing or existing.endswith("\n")) else "\n"
        content = f"{existing}{sep}\n{rules}"
    else:
        content = rules
    with gitignore_path.open("w", encoding="utf-8", newline="\n") as f:
        f.write(content)


def init_git_repo(
    out_dir: Path,
    sdk: SdkInfo,
    board: str,
    ex: ExampleInfo,
    export_type: str,
    allow_auto_commit: bool = True,
) -> None:
    """Initialize a Git repo in out_dir and create an initial baseline commit if safe."""
    if shutil.which("git") is None:
        print("[警告] 未检测到 git，跳过 Git 初始化。")
        return

    if (out_dir / ".git").exists():
        print("[信息] 目标目录已存在 Git 仓库，跳过 git init 与自动提交（请使用 git status 查看变更）。")
        return

    if not allow_auto_commit:
        print(
            "[安全提示] 目标目录在导出前已包含既有文件，已写入 .gitignore 但跳过自动 git init / git commit，"
            "避免误提交目录内原有无关文件。"
        )
        return

    def _run_git(args: List[str]) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", *args],
            cwd=str(out_dir),
            capture_output=True,
            text=True,
        )

    def _warn_fail(step: str, proc: subprocess.CompletedProcess) -> None:
        detail = (proc.stderr or proc.stdout or "").strip()
        msg = f" ({detail})" if detail else ""
        print(f"[警告] {step} 失败 (退出码 {proc.returncode}){msg}，跳过后续 Git 提交。")

    res = _run_git(["init"])
    if res.returncode != 0:
        _warn_fail("git init", res)
        return

    res = _run_git(["symbolic-ref", "HEAD", "refs/heads/main"])
    if res.returncode != 0:
        _warn_fail("git symbolic-ref HEAD refs/heads/main", res)
        return

    for key, fallback in (("user.name", "mcx-cli"), ("user.email", "mcx-cli@local")):
        cfg_res = _run_git(["config", key])
        if cfg_res.returncode != 0 or not cfg_res.stdout.strip():
            set_res = _run_git(["config", "--local", key, fallback])
            if set_res.returncode != 0:
                _warn_fail(f"git config --local {key}", set_res)
                return

    res = _run_git(["add", "-A"])
    if res.returncode != 0:
        _warn_fail("git add -A", res)
        return

    status_res = _run_git(["status", "--porcelain"])
    if status_res.returncode != 0:
        _warn_fail("git status --porcelain", status_res)
        return
    if not status_res.stdout.strip():
        print("[信息] 工作区无待提交文件，已完成 git init。")
        return

    sdk_desc = f"{sdk.name} ({sdk.version})" if sdk.version else sdk.name
    commit_msg = f"chore: initial export {ex.name} ({board}, {export_type}) from {sdk_desc}"
    res = _run_git(["commit", "-m", commit_msg])
    if res.returncode != 0:
        _warn_fail("git commit", res)
        return

    print(f">>> 已初始化 Git 仓库并创建基线提交: {commit_msg}")


def get_west_version() -> str:
    """Read west version directly via Python API without spawning a subprocess."""
    return str(WEST_VERSION)


def run_west_api(argv: List[str], cwd: Path, env: Dict[str, str]) -> int:
    """Execute a west command in-process via WestApp Python API for full observability and state control."""
    ver = str(WEST_VERSION)
    orig_cwd = os.getcwd()
    orig_env = dict(os.environ)
    orig_sys_path = list(sys.path)
    root_logger = logging.getLogger()
    orig_handlers = list(root_logger.handlers)
    orig_level = root_logger.level
    app: Optional[WestApp] = None
    rc = 0
    t0 = time.monotonic()

    try:
        os.chdir(str(cwd))
        os.environ.clear()
        os.environ.update(env)
        app = WestApp()
        try:
            app.run(argv)
        except SystemExit as exc:
            if isinstance(exc.code, int):
                rc = exc.code
            elif exc.code is None:
                rc = 0
            else:
                print(exc.code, file=sys.stderr)
                rc = 1
        except Exception as exc:
            print(f"[错误] west API 执行异常: {exc}", file=sys.stderr)
            rc = 1
    finally:
        os.chdir(orig_cwd)
        os.environ.clear()
        os.environ.update(orig_env)
        sys.path[:] = orig_sys_path
        root_logger.handlers[:] = orig_handlers
        root_logger.setLevel(orig_level)
        elapsed = time.monotonic() - t0
        topdir = app.topdir if app is not None and app.topdir else cwd
        print(f">>> west API ({ver}) 完成: topdir={topdir}, rc={rc}, 耗时={elapsed:.2f}s")

    return rc


def execute_export(plan: ExportPlan, jlink_path: Optional[Path] = None) -> bool:
    sdk = plan.sdk
    board = plan.board
    ex = plan.example
    export_type = plan.export_type
    out_dir = plan.out_dir

    assert sdk.mcuxsdk_dir is not None
    jobs = max(1, plan.jobs)
    build_config = (plan.build_config or "debug").strip() or "debug"
    env = build_tool_env(jobs)
    had_preexisting_files = out_dir.is_dir() and any(out_dir.iterdir())
    out_dir.mkdir(parents=True, exist_ok=True)
    src_arg = ex.rel_path

    if export_type == "repo":
        write_build_scripts_for_repo_or_freestanding(
            out_dir, sdk, board, ex, "repo", jobs=jobs, build_config=build_config
        )
        write_vscode_compat_files(out_dir, sdk, board, ex, "repo")
        write_help_script(
            out_dir, sdk, board, ex, "repo", jobs=jobs, jlink_path=jlink_path, build_config=build_config
        )
        write_default_gitignore(out_dir)
        init_git_repo(out_dir, sdk, board, ex, "repo", allow_auto_commit=not had_preexisting_files)
        return True

    if export_type == "freestanding":
        if had_preexisting_files:
            print(f"[信息] 复用/覆盖目标目录: {out_dir}")
        west_argv = [
            "export_app",
            src_arg,
            "-b",
            board,
            "-o",
            str(out_dir),
            "--bf",
        ]
        if ex.core_id:
            west_argv.extend(["--", f"-Dcore_id={ex.core_id}"])
        print(f"\n>>> 调用 west Python API (并行度=-j{jobs}): (cwd={sdk.mcuxsdk_dir}) west {' '.join(west_argv)}\n")
        rc = run_west_api(west_argv, cwd=sdk.mcuxsdk_dir, env=env)
        if rc != 0:
            print(f"\n[错误] west export_app 失败 (退出码 {rc})。")
            return False
        write_build_scripts_for_repo_or_freestanding(
            out_dir, sdk, board, ex, "freestanding", jobs=jobs, build_config=build_config
        )
        write_vscode_compat_files(out_dir, sdk, board, ex, "freestanding")
        write_help_script(
            out_dir, sdk, board, ex, "freestanding", jobs=jobs, jlink_path=jlink_path, build_config=build_config
        )
        write_default_gitignore(out_dir)
        init_git_repo(out_dir, sdk, board, ex, "freestanding", allow_auto_commit=not had_preexisting_files)
        return True

    if export_type == "standalone":
        # Generate in-place under out_dir staging subdir, then flatten armgcc/ via zero-copy move
        stage_dir = out_dir / ".mcx_cli_standalone_build"
        if stage_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)

        west_argv = [
            "build",
            "-p",
            "always",
            "-b",
            board,
            src_arg,
            "-d",
            str(stage_dir),
            "-t",
            "standalone_project",
            "--toolchain",
            "armgcc",
            "--config",
            build_config,
            f"-o=-j{jobs}",
        ]
        if ex.core_id:
            west_argv.extend(["--", f"-Dcore_id={ex.core_id}"])

        print(f"\n>>> 在目标目录原地调用 west Python API 生成 standalone 工程 (并行度=-j{jobs}, config={build_config}):")
        print(f"    (cwd={sdk.mcuxsdk_dir}) west {' '.join(west_argv)}\n")
        try:
            rc = run_west_api(west_argv, cwd=sdk.mcuxsdk_dir, env=env)
            if rc != 0:
                print(f"\n[错误] west build -t standalone_project 失败 (退出码 {rc})。")
                return False

            armgcc_sub = stage_dir / "armgcc"
            copy_src = armgcc_sub if (armgcc_sub.is_dir() and (armgcc_sub / "CMakeLists.txt").is_file()) else stage_dir
            print(f"\n>>> 正在展开工程文件到目标目录: {out_dir} (源: {copy_src.name}/) ...")
            for item in copy_src.iterdir():
                dst = out_dir / item.name
                if dst.is_symlink() or dst.exists():
                    if dst.is_dir() and not dst.is_symlink():
                        shutil.rmtree(dst)
                    else:
                        dst.unlink()
                shutil.move(str(item), str(dst))
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)

        enhance_standalone_scripts(out_dir, jobs=jobs)
        write_vscode_compat_files(out_dir, sdk, board, ex, "standalone")
        write_help_script(
            out_dir, sdk, board, ex, "standalone", jobs=jobs, jlink_path=jlink_path, build_config=build_config
        )
        write_default_gitignore(out_dir)
        init_git_repo(out_dir, sdk, board, ex, "standalone", allow_auto_commit=not had_preexisting_files)
        return True

    print(f"[错误] 未知导出类型: {export_type}")
    return False


def _quote_cli_arg(val: str) -> str:
    if IS_WINDOWS:
        if not val or any(ch in val for ch in (" ", "\t", '"', "&", "|", "(", ")")):
            escaped = val.replace('"', '\\"')
            return f'"{escaped}"'
        return val
    return shlex.quote(val)


def format_export_command(plan: ExportPlan) -> str:
    """Format a copy-ready one-click `mcx-cli export` command for the given plan."""
    parts = [
        "mcx-cli",
        "export",
        "--sdk",
        _quote_cli_arg(str(plan.sdk.path)),
        "--board",
        _quote_cli_arg(plan.board),
        "--example",
        _quote_cli_arg(plan.example.rel_path),
    ]
    if plan.example.core_id:
        parts.extend(["--core", _quote_cli_arg(plan.example.core_id)])
    if plan.build_config and plan.build_config != "debug":
        parts.extend(["--config", _quote_cli_arg(plan.build_config)])
    parts.extend(
        [
            "--type",
            _quote_cli_arg(plan.export_type),
            "--out",
            _quote_cli_arg(str(plan.out_dir)),
            "-j",
            str(max(1, plan.jobs)),
        ]
    )
    return " ".join(parts)
