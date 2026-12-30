"""Unified toolchain, environment PATH, and SEGGER J-Link Commander discovery."""

import os
import re
import shlex
import shutil
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from mcx_cli.utils import IS_WINDOWS, is_wsl, wsl_to_win_path

DEFAULT_LOCAL_BIN = Path.home() / ".local" / "bin"


def _glob_sorted_desc(root: Path, pattern: str) -> List[Path]:
    if not root.is_dir():
        return []
    try:
        return sorted(root.glob(pattern), reverse=True)
    except OSError:
        return []


def detect_armgcc_dir(home_dir: Optional[Path] = None) -> Optional[Path]:
    """Detect Arm GNU Toolchain root directory across Windows and Linux/WSL2."""
    gcc_exe = "arm-none-eabi-gcc.exe" if IS_WINDOWS else "arm-none-eabi-gcc"
    env_dir = os.environ.get("ARMGCC_DIR", "").strip()
    if env_dir:
        p = Path(env_dir).expanduser()
        if (p / "bin" / gcc_exe).is_file():
            return p

    base_home = home_dir if home_dir is not None else Path.home()
    candidates: List[Path] = []
    search_roots = [
        base_home / ".mcuxpressotools",
        base_home / "opt",
        base_home / "toolchains",
    ]
    if not IS_WINDOWS and home_dir is None:
        search_roots.append(Path("/opt"))

    for sroot in search_roots:
        candidates.extend(_glob_sorted_desc(sroot, "arm-gnu-toolchain-*"))

    for cand in candidates:
        if (cand / "bin" / gcc_exe).is_file():
            return cand

    if home_dir is None:
        gcc_in_path = shutil.which(gcc_exe) or shutil.which("arm-none-eabi-gcc")
        if gcc_in_path:
            return Path(gcc_in_path).resolve().parent.parent
    return None


def detect_preferred_ruby_bin(home_dir: Optional[Path] = None) -> Optional[Path]:
    """Detect Ruby 3.x bin directory required for standalone project generation."""
    ruby_exe = "ruby.exe" if IS_WINDOWS else "ruby"
    base_home = home_dir if home_dir is not None else Path.home()
    candidates: List[Path] = []

    if IS_WINDOWS:
        for p in _glob_sorted_desc(base_home / ".mcuxpressotools", "ruby*"):
            candidates.append(p / "bin")
        if home_dir is None:
            for p in _glob_sorted_desc(Path("C:/"), "Ruby*"):
                candidates.append(p / "bin")
    else:
        for p in _glob_sorted_desc(base_home / "opt", "ruby-*"):
            candidates.append(p / "bin")

    for cand in candidates:
        if (cand / ruby_exe).is_file():
            return cand

    if home_dir is None:
        ruby_in_path = shutil.which(ruby_exe) or shutil.which("ruby")
        if ruby_in_path:
            return Path(ruby_in_path).resolve().parent
    return None


def build_tool_env(
    jobs: Optional[int] = None,
    armgcc_dir: Optional[Path] = None,
) -> Dict[str, str]:
    """Assemble consistent environment variables and PATH for west/cmake/ninja/armgcc."""
    env = os.environ.copy()
    prepend_dirs: List[str] = []

    armgcc = armgcc_dir if armgcc_dir is not None else detect_armgcc_dir()
    if armgcc is not None:
        env["ARMGCC_DIR"] = str(armgcc)
        if str(armgcc) not in ("/usr", "/"):
            prepend_dirs.append(str(armgcc / "bin"))

    ruby_bin = detect_preferred_ruby_bin()
    if ruby_bin is not None and str(ruby_bin) not in ("/usr/bin", "/bin"):
        prepend_dirs.append(str(ruby_bin))

    py_bin_dir = str(Path(sys.executable).resolve().parent)
    if py_bin_dir not in ("/usr/bin", "/bin"):
        prepend_dirs.append(py_bin_dir)

    home = Path.home()
    if IS_WINDOWS:
        mcux_tools = home / ".mcuxpressotools"
        if mcux_tools.is_dir():
            for tool_dir in (mcux_tools / "ninja", mcux_tools / "cmake" / "bin"):
                if tool_dir.is_dir():
                    prepend_dirs.append(str(tool_dir))
            for cand in _glob_sorted_desc(mcux_tools, "cmake*"):
                if (cand / "bin").is_dir():
                    prepend_dirs.append(str(cand / "bin"))
    else:
        pyenv_shims = home / ".pyenv" / "shims"
        if pyenv_shims.is_dir():
            prepend_dirs.append(str(pyenv_shims))
        local_bin = home / ".local" / "bin"
        if local_bin.is_dir():
            prepend_dirs.append(str(local_bin))

    old_parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    merged: List[str] = []
    for p in prepend_dirs + old_parts:
        if p not in merged:
            merged.append(p)
    env["PATH"] = os.pathsep.join(merged)
    if jobs is not None:
        env["CMAKE_BUILD_PARALLEL_LEVEL"] = str(max(1, jobs))
    return env


def is_valid_jlink_executable(candidate: Path) -> bool:
    """Verify candidate is SEGGER JLink.exe / JLinkExe (rejecting OpenJDK /usr/bin/jlink)."""
    try:
        if not candidate.is_file():
            return False
        if not IS_WINDOWS and candidate.suffix.lower() != ".exe" and not os.access(candidate, os.X_OK):
            return False
        names = {candidate.name.lower()}
        try:
            names.add(candidate.resolve().name.lower())
        except OSError:
            pass
        return bool(names & {"jlink.exe", "jlinkexe"})
    except OSError:
        return False


def _resolve_jlink_candidate_path(raw_path: Path, prefer_win: bool) -> Optional[Path]:
    """Expand a file or directory path into a validated SEGGER J-Link binary."""
    if raw_path.is_dir():
        order = ("JLink.exe", "JLinkExe") if prefer_win else ("JLinkExe", "JLink.exe")
        for exe_name in order:
            cand = raw_path / exe_name
            if is_valid_jlink_executable(cand):
                return cand
        return None
    if is_valid_jlink_executable(raw_path):
        return raw_path
    return None


def parse_bash_jlink_alias(bashrc_path: Optional[Path] = None) -> Optional[Path]:
    """Read a literal J-Link Commander path from `alias jlink=...` without sourcing shell files."""
    target_rc = bashrc_path if bashrc_path is not None else (Path.home() / ".bashrc")
    definition = ""
    try:
        with target_rc.open(encoding="utf-8", errors="ignore") as stream:
            for line in stream:
                if re.match(r"^\s*alias\s+jlink=", line):
                    definition = line.partition("=")[2]
        if not definition:
            return None
        values = shlex.split(definition, comments=True)
        if len(values) != 1:
            return None
        command = shlex.split(values[0])
    except (OSError, ValueError):
        return None
    if not command:
        return None
    candidate = Path(command[0]).expanduser()
    if not candidate.is_absolute():
        return None
    if is_valid_jlink_executable(candidate):
        return candidate
    return None


def _display_jlink_cmd(exe_path: Path, from_path_short: Optional[str] = None) -> str:
    """Format J-Link executable command string runnable in the current host shell."""
    if from_path_short:
        return from_path_short
    if IS_WINDOWS:
        return f'"{wsl_to_win_path(exe_path, chr(92))}"'
    return f'"{exe_path}"'


def resolve_jlink(
    config_jlink_path: Optional[Path] = None,
    bashrc_path: Optional[Path] = None,
) -> Tuple[Optional[str], str, bool]:
    """
    Resolve SEGGER J-Link Commander executable consistently across export and project ops.
    Returns (exec_path_or_none, display_cmd, is_win_exe).
    """
    wsl = is_wsl()
    win = IS_WINDOWS
    default_win = win or wsl
    short_cmd = "JLink.exe" if default_win else "JLinkExe"

    # 1. Explicit JLINK_EXE environment variable
    env_jlink = os.environ.get("JLINK_EXE", "").strip()
    if env_jlink:
        which_hit = shutil.which(env_jlink)
        raw_cand = Path(which_hit) if which_hit else Path(env_jlink).expanduser()
        resolved = _resolve_jlink_candidate_path(raw_cand, prefer_win=default_win)
        if resolved is not None:
            is_win_exe = win or resolved.suffix.lower() == ".exe"
            return str(resolved), _display_jlink_cmd(resolved), is_win_exe

    # 2. System PATH (JLink.exe / JLinkExe)
    path_names = ("JLink.exe", "JLinkExe") if default_win else ("JLinkExe", "JLink.exe")
    for pname in path_names:
        if pname == "JLinkExe" and wsl and config_jlink_path is not None:
            # Prefer user's configured Windows JLink_path over fallback Linux JLinkExe on WSL
            continue
        in_path = shutil.which(pname)
        if in_path:
            p_obj = Path(in_path)
            if is_valid_jlink_executable(p_obj):
                is_win_exe = win or p_obj.suffix.lower() == ".exe"
                return str(p_obj), pname, is_win_exe

    # 3. Configured jlink_path from ~/.mcx-cli/config.json
    if config_jlink_path is not None:
        resolved_cfg = _resolve_jlink_candidate_path(config_jlink_path.expanduser(), prefer_win=default_win)
        if resolved_cfg is not None:
            is_win_exe = win or resolved_cfg.suffix.lower() == ".exe"
            return str(resolved_cfg), _display_jlink_cmd(resolved_cfg), is_win_exe

    # 4. WSL fallback to Linux JLinkExe in PATH when config_jlink_path didn't resolve
    if wsl and config_jlink_path is not None:
        alt_linux = shutil.which("JLinkExe")
        if alt_linux and is_valid_jlink_executable(Path(alt_linux)):
            return alt_linux, "JLinkExe", False

    # 5. ~/.bashrc literal `alias jlink=...` on Linux/WSL
    if not win:
        alias_hit = parse_bash_jlink_alias(bashrc_path)
        if alias_hit is not None:
            is_win_exe = alias_hit.suffix.lower() == ".exe"
            return str(alias_hit), _display_jlink_cmd(alias_hit), is_win_exe

    # 6. Standard SEGGER installation directories (newest version first)
    segger_roots: List[Path] = []
    if win:
        for env_var in ("ProgramFiles", "ProgramFiles(x86)"):
            val = os.environ.get(env_var, "").strip()
            if val:
                segger_roots.append(Path(val) / "SEGGER")
        if not segger_roots:
            segger_roots.extend([Path("C:/Program Files/SEGGER"), Path("C:/Program Files (x86)/SEGGER")])
    elif wsl:
        segger_roots.extend(
            [
                Path("/mnt/c/Program Files/SEGGER"),
                Path("/mnt/c/Program Files (x86)/SEGGER"),
                Path("/opt/SEGGER"),
            ]
        )
    else:
        segger_roots.append(Path("/opt/SEGGER"))

    for sroot in segger_roots:
        if not sroot.is_dir():
            continue
        direct_order = ("JLink.exe", "JLinkExe") if default_win else ("JLinkExe", "JLink.exe")
        for jdir in _glob_sorted_desc(sroot, "JLink*"):
            for ename in direct_order:
                cand = jdir / ename
                if is_valid_jlink_executable(cand):
                    is_win_exe = win or cand.suffix.lower() == ".exe"
                    return str(cand), _display_jlink_cmd(cand), is_win_exe

    return None, short_cmd, default_win


def find_jlink_executable(
    config_jlink_path: Optional[Path] = None,
    bashrc_path: Optional[Path] = None,
) -> Optional[Path]:
    """Return validated J-Link Commander executable Path if available, else None."""
    exe_str, _, _ = resolve_jlink(config_jlink_path=config_jlink_path, bashrc_path=bashrc_path)
    return Path(exe_str) if exe_str else None
